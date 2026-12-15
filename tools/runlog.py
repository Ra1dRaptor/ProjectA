# -*- coding: utf-8 -*-
"""tools/runlog.py — 长期运行日志（v4.2.1）

背景（所有者 2026-11-10）：
  「以后不用再做浸泡，这个助手一直挂在虚拟机上，基本不关机；你只需要做好运行 log 记录。」
  所以不再用一次性的 24h 浸泡报告，而是**常驻记录**：每 5 分钟一行 JSONL，
  出问题时能回答"什么时候开始不对、内存涨没涨、有没有重启、队列积压多少"。

记录内容（每行一个 JSON）：
  ts / time / event / version
  procs[]（pid, role, rss_mb, create_time）/ rss_total_mb
  heartbeat_ts / heartbeat_age_s / heartbeat_pid
  db_mb / messages / dup_out / outbox_pending / outbox_claimed
  proactive_today / audit_1h（send_unknown / send_giveup / input_occluded）
  disk_free_gb / loop_uptime_h

用法：
    python tools/runlog.py --once              # 立刻记一行
    python tools/runlog.py --report            # 最近 24h 汇总
    python tools/runlog.py --report --hours 72
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import sqlite3
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if sys.stdout is not None:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
LOG_DIR = os.path.join(ROOT, "logs")
KEEP_DAYS = 30


def _version() -> str:
    try:
        import re
        raw = open(os.path.join(ROOT, "VERSION.txt"), encoding="utf-8").read()
        m = re.search(r"version\s*=\s*([\w.]+)", raw)
        return m.group(1) if m else "?"
    except Exception:  
        return "?"


def _db_path() -> str:
    try:
        from bridge.reader import load_config
        cfg = load_config(os.path.join(ROOT, "config.yaml"))
        p = str((cfg.get("storage") or {}).get("db_path") or "data/bridge.db")
        return p if os.path.isabs(p) else os.path.join(ROOT, p)
    except Exception:  
        return os.path.join(ROOT, "data", "bridge.db")


def _procs() -> list[dict]:
    out: list[dict] = []
    try:
        import psutil
    except Exception:  
        return out
    root = os.path.abspath(ROOT).lower()
    me = os.getpid()
    for p in psutil.process_iter(["pid", "cmdline", "cwd", "create_time", "memory_info"]):
        try:
            cmd = " ".join(p.info.get("cmdline") or [])
            low = cmd.lower()
            if "bridge.web.console" in low:
                continue
            role = ""
            if "tools\\supervisor.py" in low or "tools/supervisor.py" in low:
                role = "supervisor"
            elif "bridge\\loop.py" in low or "bridge/loop.py" in low:
                role = "loop"
            if not role:
                continue
            cwd = str(p.info.get("cwd") or "").lower()
            if cwd != root and root not in low:
                continue
            rss = float(getattr(p.info.get("memory_info"), "rss", 0) or 0) / 1048576
            out.append({
                "pid": int(p.info["pid"]),
                "role": role,
                "rss_mb": round(rss, 1),
                "create_time": int(p.info.get("create_time") or 0),
                "self": int(p.info["pid"]) == me,
            })
        except Exception:  
            continue
    return sorted(out, key=lambda x: (x["role"], x["pid"]))


def _db_stats() -> dict:
    p = _db_path()
    d: dict = {"db_mb": round(os.path.getsize(p) / 1048576, 2) if os.path.exists(p) else 0}
    if not os.path.exists(p):
        return d
    try:
        con = sqlite3.connect(f"file:{p}?mode=ro", uri=True, timeout=3)
        con.row_factory = sqlite3.Row
        d["messages"] = con.execute("SELECT COUNT(*) c FROM messages").fetchone()["c"]
        d["dup_out"] = con.execute(
            "SELECT COUNT(*) c FROM messages WHERE dup_of IS NOT NULL AND direction='out'"
        ).fetchone()["c"]
        try:
            d["outbox_pending"] = con.execute(
                "SELECT COUNT(*) c FROM outbox_queue").fetchone()["c"]
        except sqlite3.OperationalError:
            d["outbox_pending"] = -1
        try:
            d["outbox_claimed"] = con.execute(
                "SELECT COUNT(*) c FROM outbox_queue WHERE COALESCE(claimed_at,0)>0"
            ).fetchone()["c"]
        except sqlite3.OperationalError:
            d["outbox_claimed"] = -1
        try:
            t0 = int(time.mktime(time.localtime()[:3] + (0, 0, 0, 0, 0, -1)))
            d["proactive_today"] = con.execute(
                "SELECT COUNT(*) c FROM proactive_log WHERE sent_at>=?", (t0,)
            ).fetchone()["c"]
        except sqlite3.OperationalError:
            d["proactive_today"] = -1
        try:
            h1 = int(time.time()) - 3600
            d["audit_1h"] = {
                a: con.execute("SELECT COUNT(*) c FROM audit WHERE action=? AND ts>=?",
                               (a, h1)).fetchone()["c"]
                for a in ("send_unknown", "send_giveup", "input_occluded")
            }
        except sqlite3.OperationalError:
            d["audit_1h"] = {}
        con.close()
    except Exception as e:  
        d["db_error"] = repr(e)[:120]
    return d


def _heartbeat() -> dict:
    p = os.path.join(ROOT, "data", "heartbeat.json")
    try:
        d = json.load(open(p, encoding="utf-8"))
        ts = int(d.get("ts") or 0)
        return {"heartbeat_ts": ts, "heartbeat_age_s": int(time.time()) - ts if ts else -1,
                "heartbeat_pid": d.get("pid")}
    except Exception:  
        return {"heartbeat_ts": 0, "heartbeat_age_s": -1, "heartbeat_pid": None}


def _prune() -> None:
    try:
        cutoff = time.time() - KEEP_DAYS * 86400
        for fn in os.listdir(LOG_DIR):
            if fn.startswith("runlog_") and fn.endswith(".jsonl"):
                p = os.path.join(LOG_DIR, fn)
                if os.path.getmtime(p) < cutoff:
                    os.remove(p)
    except Exception:  
        pass


def snapshot(event: str = "periodic") -> dict:
    """写一行运行日志；任何异常都不向外抛（监控不能拖垮主进程）。"""
    try:
        now = int(time.time())
        procs = _procs()
        
        
        logical: dict[str, float] = {}
        for x in procs:
            logical[x["role"]] = max(logical.get(x["role"], 0.0), float(x["rss_mb"]))
        
        
        
        
        
        _loop_start = max([int(x["create_time"]) for x in procs
                           if x["role"] == "loop"] or [0])
        rec = {
            "ts": now,
            "time": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(now)),
            "event": event,
            "version": _version(),
            "version_source": "VERSION.txt",   
            "loop_started_at": (time.strftime("%Y-%m-%d %H:%M:%S",
                                              time.localtime(_loop_start))
                                if _loop_start else ""),
            "supervisor_pid": os.getpid(),
            "procs": procs,
            "rss_total_mb": round(sum(logical.values()), 1),
            "loop_uptime_h": round(max([now - x["create_time"] for x in procs
                                        if x["role"] == "loop"] or [0]) / 3600, 2),
        }
        rec.update(_heartbeat())
        rec.update(_db_stats())
        try:
            rec["disk_free_gb"] = round(shutil.disk_usage(ROOT).free / 1073741824, 2)
        except Exception:  
            rec["disk_free_gb"] = -1
        os.makedirs(LOG_DIR, exist_ok=True)
        fn = os.path.join(LOG_DIR, "runlog_" + time.strftime("%Y%m%d") + ".jsonl")
        with open(fn, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        if now % 3600 < 300:
            _prune()
        return rec
    except Exception as e:  
        return {"error": repr(e)[:200]}


def report(hours: int = 24) -> int:
    cutoff = time.time() - max(1, hours) * 3600
    rows: list[dict] = []
    try:
        for fn in sorted(os.listdir(LOG_DIR)):
            if not (fn.startswith("runlog_") and fn.endswith(".jsonl")):
                continue
            p = os.path.join(LOG_DIR, fn)
            if os.path.getmtime(p) < cutoff - 86400:
                continue
            for line in open(p, encoding="utf-8", errors="replace"):
                try:
                    d = json.loads(line)
                except Exception:  
                    continue
                if int(d.get("ts") or 0) >= cutoff:
                    rows.append(d)
    except Exception as e:  
        print(f"读取失败：{e!r}")
        return 1
    print("=" * 62)
    print(f"运行日志汇总（最近 {hours}h，{len(rows)} 个采样点）")
    print("=" * 62)
    if not rows:
        print("没有采样点。先跑一次 `python tools/runlog.py --once`，或确认守护进程已启动。")
        return 0
    rss = [float(r.get("rss_total_mb") or 0) for r in rows]
    ages = [int(r.get("heartbeat_age_s") or -1) for r in rows]
    disks = [float(r.get("disk_free_gb") or -1) for r in rows if float(r.get("disk_free_gb") or -1) >= 0]

    def _loop_pid(r: dict):
        loops = [x for x in (r.get("procs") or []) if x.get("role") == "loop"]
        if not loops:
            return None
        
        return max(loops, key=lambda x: float(x.get("rss_mb") or 0)).get("pid")

    pids = [_loop_pid(r) for r in rows]
    uniq: list = []
    for p in pids:
        if p and p not in uniq:
            uniq.append(p)
    print(f" 采样：{rows[0].get('time')} → {rows[-1].get('time')}")
    print(f" RSS：首 {rss[0]:.1f} MB｜末 {rss[-1]:.1f} MB｜最小 {min(rss):.1f}｜最大 {max(rss):.1f}｜"
          f"变化 {rss[-1]-rss[0]:+.1f} MB")
    print(f" 心跳最大间隔：{max(ages)}s（-1=无心跳）")
    print(f" 磁盘剩余：最小 {min(disks):.2f} GB" if disks else " 磁盘剩余：无数据")
    print(f" loop 进程：{len(uniq)} 个（{uniq[:6]}）→ " +
          ("未重启" if len(uniq) <= 1 else f"发生 {len(uniq)-1} 次重启"))
    last = rows[-1]
    print(f" 最新：messages={last.get('messages')}｜outbox={last.get('outbox_pending')}"
          f"（claimed {last.get('outbox_claimed')}）｜今日主动={last.get('proactive_today')}")
    
    prev = None
    for r in rows:
        cur = _loop_pid(r)
        if prev is not None and cur and prev and cur != prev:
            print(f"  ⚠️ 重启：{r.get('time')} loop {prev} → {cur}")
        if cur:
            prev = cur
    return 0


def main() -> int:
    ap = argparse.ArgumentParser()
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--once", action="store_true", help="立刻记一行")
    g.add_argument("--report", action="store_true", help="汇总最近 N 小时")
    ap.add_argument("--hours", type=int, default=24)
    a = ap.parse_args()
    if a.once:
        rec = snapshot(event="manual")
        print(json.dumps(rec, ensure_ascii=False, indent=1))
        return 0 if "error" not in rec else 1
    return report(a.hours)


if __name__ == "__main__":
    raise SystemExit(main())
