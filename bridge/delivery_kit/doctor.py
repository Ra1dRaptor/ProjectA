# -*- coding: utf-8 -*-
"""bridge.delivery_kit.doctor — 七项体检（D1/A3/A6/A7）。

只读：不启停服务、不改配置、不连模型（network=False 默认）。
输出固定结构，控制台/诊断包/CLI 共用：
    {"ok": bool, "items": [{"id","name","status","detail","hint"}], "ts": int}
status: ok / warn / fail
"""
from __future__ import annotations

import json
import os
import re
import sqlite3
import time

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
MIN_WECHAT = (4, 0, 0)


def _item(i, name, status, detail="", hint=""):
    return {"id": i, "name": name, "status": status, "detail": str(detail)[:300],
            "hint": str(hint)[:300]}


def _version_tuple(s: str):
    m = re.search(r"(\d+)\.(\d+)\.(\d+)", str(s or ""))
    return tuple(int(x) for x in m.groups()) if m else None


def _db_path(cfg: dict) -> str:
    rel = str(((cfg.get("storage") or {}).get("db_path")) or "data/bridge.db")
    return rel if os.path.isabs(rel) else os.path.join(ROOT, rel)


def _latest_runlog() -> dict:
    d = os.path.join(ROOT, "logs")
    if not os.path.isdir(d):
        return {}
    fs = sorted([f for f in os.listdir(d) if f.startswith("runlog_") and f.endswith(".jsonl")])
    for f in reversed(fs):
        try:
            lines = [ln for ln in open(os.path.join(d, f), encoding="utf-8") if ln.strip()]
            if lines:
                return json.loads(lines[-1])
        except Exception:  
            continue
    return {}


_WX_NAMES = ("weixin", "weixin.exe", "wechat", "wechat.exe")


def _wechat_running() -> tuple[bool, str]:
    """微信进程是否在跑 → (running, exe)。

    ★ v6.5.15（三次审核 P1-08「安装体检未达标」）：原实现一次
      `process_iter(["name","exe"])` 里同时取 exe，某个进程拒读（AccessDenied）
      就整轮抛异常被吞掉 → 明明微信开着也报「未检测到 Weixin.exe」。
      实测本机 5 个 Weixin 进程时仍报未运行。现在：① 只取 name，exe 单独 try；
      ② 单个进程失败不影响其它；③ 再兜一层 tasklist（psutil 被安全软件挡住时）。
    """
    exe = ""
    try:
        import psutil
        for p in psutil.process_iter(["name"]):
            try:
                name = str((p.info or {}).get("name") or "").lower()
            except Exception:  
                continue
            if name in _WX_NAMES:
                try:
                    exe = str(p.exe() or "")
                except Exception:  
                    exe = ""
                return True, exe
    except Exception:  
        pass
    try:                                    
        import subprocess
        r = subprocess.run(["tasklist", "/FI", "IMAGENAME eq Weixin.exe"],
                           capture_output=True, text=True, timeout=8,
                           encoding="utf-8", errors="replace")
        if "Weixin.exe" in (r.stdout or ""):
            return True, ""
        r = subprocess.run(["tasklist", "/FI", "IMAGENAME eq WeChat.exe"],
                           capture_output=True, text=True, timeout=8,
                           encoding="utf-8", errors="replace")
        if "WeChat.exe" in (r.stdout or ""):
            return True, ""
    except Exception:  
        pass
    return False, ""


def _wechat_info() -> dict:
    """进程 + 注册表版本（只读）。拿不到版本不算失败。"""
    out = {"running": False, "version": "", "exe": ""}
    try:
        out["running"], out["exe"] = _wechat_running()
    except Exception:  
        out["running"], out["exe"] = False, ""
    
    if out.get("exe"):
        try:
            import win32api
            info = win32api.GetFileVersionInfo(out["exe"], "\\")
            ms, ls = int(info["FileVersionMS"]), int(info["FileVersionLS"])
            out["version"] = f"{ms >> 16}.{ms & 0xFFFF}.{ls >> 16}.{ls & 0xFFFF}"
            if out["version"]:
                return out
        except Exception:  
            pass
    try:
        import winreg
        for hive, key in (
            (winreg.HKEY_CURRENT_USER, r"Software\Tencent\WeChat"),
            (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\WOW6432Node\Tencent\WeChat"),
            (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Tencent\WeChat"),
        ):
            try:
                with winreg.OpenKey(hive, key) as k:
                    for name in ("Version", "DisplayVersion"):
                        try:
                            v, _ = winreg.QueryValueEx(k, name)
                            if v:
                                out["version"] = str(v)
                                return out
                        except OSError:
                            continue
            except OSError:
                continue
    except Exception:  
        pass
    return out


def run(network: bool = False) -> dict:
    from bridge.reader import load_config
    items = []

    
    try:
        os.makedirs(os.path.join(ROOT, "data"), exist_ok=True)
        
        import tempfile
        fd, probe = tempfile.mkstemp(prefix=".doctor_probe_", dir=os.path.join(ROOT, "data"))
        try:
            os.write(fd, b"ok")
        finally:
            os.close(fd)
            try:
                os.remove(probe)
            except OSError:
                pass
        items.append(_item("paths", "目录与写入权限", "ok", ROOT))
    except Exception as e:  
        items.append(_item("paths", "目录与写入权限", "fail", repr(e), "换到有写权限的目录（不要放 Program Files）"))

    cfg = {}
    try:
        cfg = load_config(os.path.join(ROOT, "config.yaml")) or {}
        items.append(_item("config", "配置文件", "ok", "config.yaml 可解析"))
    except Exception as e:  
        items.append(_item("config", "配置文件", "fail", repr(e), "恢复 config.yaml 或从 00 归档解压"))

    
    try:
        sec = cfg.get("security") or {}
        ok = bool(sec.get("confirm_phrase_hash") or sec.get("confirm_phrase"))
        items.append(_item("phrase", "任务执行词", "ok" if ok else "fail",
                           "已设置" if ok else "未设置", "" if ok else "控制台 → 设置 → 任务执行词"))
    except Exception as e:  
        items.append(_item("phrase", "任务执行词", "warn", repr(e)))

    
    db = _db_path(cfg)
    try:
        if not os.path.exists(db):
            raise FileNotFoundError(db)
        con = sqlite3.connect("file:%s?mode=ro" % db.replace("\\", "/"), uri=True, timeout=5)
        chk = con.execute("pragma quick_check").fetchone()[0]
        n = con.execute("select count(*) from messages").fetchone()[0]
        con.close()
        st = "ok" if chk == "ok" else "fail"
        items.append(_item("db", "数据库", st, f"quick_check={chk}, messages={n}",
                           "" if st == "ok" else "控制台 → 维护 → 恢复最近的 db_* 备份"))
    except Exception as e:  
        items.append(_item("db", "数据库", "fail", repr(e), "检查 data/bridge.db 与 -wal/-shm 权限"))

    
    hb = {}
    try:
        hb = json.load(open(os.path.join(ROOT, "data", "heartbeat.json"), encoding="utf-8"))
    except Exception:  
        hb = {}
    if hb.get("ts"):
        age = int(time.time()) - int(hb.get("ts") or 0)
        if age > 180:
            items.append(_item("service", "服务心跳", "fail", f"heartbeat 已 {age}s 未更新",
                               "控制台 → 概览 → 启动助手"))
        elif age > 90:
            items.append(_item("service", "服务心跳", "warn", f"心跳 {age}s 未更新",
                               "观察；持续 >3 分钟建议重启"))
        else:
            items.append(_item("service", "服务心跳", "ok",
                               f"pid={hb.get('pid')} age={age}s"))
    else:
        rl = _latest_runlog()
        if not rl:
            items.append(_item("service", "服务心跳", "warn", "没有 heartbeat/runlog",
                               "双击 启动控制台.bat → 启动助手"))
        else:
            age = int(time.time()) - int(rl.get("ts") or 0)
            hb2 = rl.get("heartbeat_age_s")
            if age > 600:
                items.append(_item("service", "服务心跳", "fail", f"runlog 已 {age}s 未更新",
                                   "控制台 → 概览 → 启动助手"))
            elif hb2 is not None and int(hb2) > 120:
                items.append(_item("service", "服务心跳", "warn", f"心跳 {hb2}s",
                                   "观察；持续 >2 分钟建议重启"))
            else:
                items.append(_item("service", "服务心跳", "ok",
                                   f"pid={rl.get('pid')} ver={rl.get('version')} hb={hb2}s"))

    
    wx = _wechat_info()
    if not wx["running"]:
        
        
        
        
        _fresh = 0
        try:
            import sqlite3 as _sq          
            import time as _t
            db = _db_path(cfg)             
            if os.path.exists(db):
                con = _sq.connect(f"file:{db}?mode=ro", uri=True)
                row = con.execute("SELECT MAX(ts) FROM messages").fetchone()
                con.close()
                _fresh = int(_t.time()) - int((row or [0])[0] or 0)
        except Exception:  
            _fresh = 0
        if _fresh and _fresh < 1800:
            items.append(_item("wechat", "微信客户端", "ok",
                               f"通过最近消息确认在运行（{_fresh // 60} 分钟前还有新消息；进程不可见）"))
        else:
            items.append(_item("wechat", "微信客户端", "fail",
                               "未检测到 Weixin.exe/WeChat.exe",
                               "登录微信后再启动助手"))
    else:
        ver = wx.get("version") or ""
        vt = _version_tuple(ver)
        if vt and vt < MIN_WECHAT:
            items.append(_item("wechat", "微信客户端", "fail", f"版本 {ver} < 4.0",
                               "升级到微信 4.x；3.x 不支持"))
        else:
            items.append(_item("wechat", "微信客户端", "ok",
                               f"运行中 {('v' + ver) if ver else '(版本未知)'}"))

    
    llm = cfg.get("llm") or {}
    key = str(llm.get("api_key") or "").strip()
    base = str(llm.get("base_url") or "").strip()
    if not key and "localhost" not in base and "127.0.0.1" not in base:
        items.append(_item("llm", "模型接口", "fail", "未配置 api_key", "控制台 → 设置 → 模型与接口"))
    else:
        items.append(_item("llm", "模型接口", "ok",
                           f"model={llm.get('model') or '?'} base={base[:60] or '默认'}"))

    
    try:
        import shutil
        du = shutil.disk_usage(ROOT)
        free_gb = du.free / (1 << 30)
        st = "ok" if free_gb >= 5 else ("warn" if free_gb >= 2 else "fail")
        items.append(_item("disk", "磁盘空间", st, f"可用 {free_gb:.1f} GB",
                           "" if st == "ok" else "清理 logs/inbox/backup 或换盘"))
    except Exception as e:  
        items.append(_item("disk", "磁盘空间", "warn", repr(e)))

    
    if network:
        try:
            from bridge.llm import LLMClient
            c = LLMClient(cfg)
            t0 = time.time()
            d = c.chat_json([{"role": "user", "content": '只输出 {"ok":true}'}],
                            max_tokens=20, temperature=0.0, thinking="disabled")
            ok = isinstance(d, dict)
            items.append(_item("llm_live", "模型连通性", "ok" if ok else "fail",
                               f"{(time.time() - t0) * 1000:.0f}ms"))
        except Exception as e:  
            items.append(_item("llm_live", "模型连通性", "fail", repr(e), "检查 Key/余额/base_url"))

    bad = [x for x in items if x["status"] == "fail"]
    return {"ok": not bad, "items": items, "ts": int(time.time()),
            "version": _read_version(), "fails": len(bad)}


def _read_version() -> str:
    try:
        raw = open(os.path.join(ROOT, "VERSION.txt"), encoding="utf-8").read()
        m = re.search(r"version\s*=\s*([0-9.]+)", raw)
        return m.group(1) if m else "?"
    except Exception:  
        return "?"


def main() -> int:
    import sys
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    r = run(network="--network" in sys.argv)
    for x in r["items"]:
        print(f"[{x['status'].upper():4}] {x['name']}: {x['detail']}" +
              (f"  → {x['hint']}" if x["hint"] else ""))
    print("OK" if r["ok"] else f"FAIL {r['fails']}")
    return 0 if r["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
