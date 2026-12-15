# -*- coding: utf-8 -*-
"""tools/soak_log.py — 实机长跑采样器

每 60 秒把一条 JSON 追加到 `data/soak/soak_YYYYMMDD.jsonl`，用于事后分析：
心跳新鲜度、助手进程完整性级别、ERROR 增量、待发/未知队列、内存占用、键鼠通道成败计数。

只读，不改任何业务数据；异常只记录不抛出，保证采样器自身不拖垮助手。
"""
from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import psutil  

INTERVAL = int(os.environ.get("SOAK_INTERVAL", "60"))


def _integrity(pid: int) -> str:
    try:
        import win32api
        import win32security
        h = win32api.OpenProcess(0x1000, False, pid)
        t = win32security.OpenProcessToken(h, win32security.TOKEN_QUERY)
        sid, _ = win32security.GetTokenInformation(t, win32security.TokenIntegrityLevel)
        return hex(sid.GetSubAuthority(sid.GetSubAuthorityCount() - 1))
    except Exception:  
        return "?"


def _log_errors(day: str) -> int:
    p = ROOT / "logs" / f"loop_{day}.log"
    if not p.exists():
        return -1
    try:
        with p.open("r", encoding="utf-8", errors="replace") as fh:
            return sum(1 for line in fh if "[ERROR]" in line)
    except Exception:  
        return -1


def _keymouse_stats(day: str) -> dict:
    p = ROOT / "logs" / f"loop_{day}.log"
    out = {"ok": 0, "presubmit_fail": 0, "unverified": 0}
    if not p.exists():
        return out
    try:
        with p.open("r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                if "已发送[纯键鼠]" in line:
                    out["ok"] += 1
                elif "纯键鼠提交前失败" in line:
                    out["presubmit_fail"] += 1
                elif "keymouse:unverified" in line or "send_unverified" in line:
                    out["unverified"] += 1
    except Exception:  
        pass
    return out


def _queue_stats() -> dict:
    try:
        from bridge.store import Store
        st = Store(str(ROOT / "data" / "bridge.db"))
        try:
            q = st.conn.execute("SELECT COUNT(*) FROM outbox_queue").fetchone()[0]
            u = st.conn.execute("SELECT COUNT(*) FROM outbox_delivery WHERE state='unknown'").fetchone()[0]
        finally:
            st.close()
        return {"queue": int(q), "unknown": int(u)}
    except Exception:  
        return {"queue": -1, "unknown": -1}


def main() -> int:
    outdir = ROOT / "data" / "soak"
    outdir.mkdir(parents=True, exist_ok=True)
    while True:
        now = int(time.time())
        day = time.strftime("%Y%m%d", time.localtime(now))
        rec = {"ts": now, "time": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(now))}
        try:
            hb = json.loads((ROOT / "data" / "heartbeat.json").read_text(encoding="utf-8"))
            rec["hb_pid"] = hb.get("pid")
            rec["hb_age_s"] = now - int(hb.get("ts") or 0)
            rec["loop_il"] = _integrity(int(hb.get("pid") or 0))
            try:
                proc = psutil.Process(int(hb.get("pid") or 0))
                rec["rss_mb"] = round(proc.memory_info().rss / 1048576, 1)
                rec["threads"] = proc.num_threads()
            except Exception:  
                rec["rss_mb"] = None
        except Exception as e:  
            rec["hb_error"] = repr(e)
        rec["log_errors"] = _log_errors(day)
        rec.update(_keymouse_stats(day))
        rec.update(_queue_stats())
        try:
            with (outdir / f"soak_{day}.jsonl").open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
        except Exception:  
            pass
        time.sleep(INTERVAL)


if __name__ == "__main__":
    raise SystemExit(main())
