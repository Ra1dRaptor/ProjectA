# -*- coding: utf-8 -*-
"""tools/supervisor.py — 常驻守护进程（看门狗）

需求对应：长期稳定运行（本机永不关机，仅定时重启；重启后能方便恢复）。

职责：
  · 以子进程方式拉起 bridge/loop.py，崩溃后自动重启（指数退避）
  · 启动前做健康自检（微信在跑？数据库可读？配置完整？）
  · 日志按天轮转，保留 N 天
  · 收到停止信号时优雅退出
  · 单实例锁：避免重复启动导致重复回复

用法：
    python tools/supervisor.py                 # 前台守护
    python tools/supervisor.py --check         # 只做健康自检后退出
"""
from __future__ import annotations

import argparse
import logging
import os
import signal
import subprocess
import sys
import time
from datetime import datetime, timedelta

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)



os.environ.setdefault("PYTHONIOENCODING", "utf-8")
os.environ.setdefault("PYTHONUTF8", "1")



for _stream in (sys.stdout, sys.stderr):
    if _stream is not None and hasattr(_stream, "reconfigure"):
        try:
            _stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:  
            pass

log = logging.getLogger("supervisor")

LOG_DIR = os.path.join(ROOT, "logs")
INBOX_DIR = os.path.join(ROOT, "inbox")
OUTBOX_DIR = os.path.join(ROOT, "outbox")
LOCK_FILE = os.path.join(ROOT, "data", "supervisor.lock")

_MUTEX_NAME = "Local\\ProjectA_Supervisor_SingleInstance"
_MUTEX_HANDLE = None
_LOCK_TOKEN = None
PY = sys.executable

_running = True


def _stop(signum, frame):  
    global _running
    _running = False


def setup_logging() -> logging.Logger:
    os.makedirs(LOG_DIR, exist_ok=True)
    day = time.strftime("%Y%m%d")
    path = os.path.join(LOG_DIR, f"supervisor_{day}.log")
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(message)s",
        handlers=[logging.StreamHandler(sys.stdout)],
    )
    try:
        from bridge import dailylog as _dl
        _dl.install(LOG_DIR, "supervisor")
    except Exception:  
        pass
    return logging.getLogger("supervisor")





def _tasklist_pids(image: str) -> list[int]:
    """用系统 tasklist 找进程（psutil 看不到时的兜底）。

    ★ v6.5.7：实测在受限会话/部分权限下，psutil 只能枚举到十几二十个进程，
      而 `tasklist` 仍能列出 Weixin.exe。守护进程因此误判"微信未启动"、
      卡在等待里。这里多一路，不改变原来的 psutil 优先顺序。
    """
    try:
        import subprocess
        r = subprocess.run(
            ["tasklist", "/FI", "IMAGENAME eq " + image, "/NH", "/FO", "CSV"],
            capture_output=True, text=True, encoding="mbcs", errors="replace",
            timeout=8,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        out: list[int] = []
        for line in (r.stdout or "").splitlines():
            cols = [x.strip().strip('"') for x in line.split(",")]
            if len(cols) >= 2 and cols[0].lower() == image.lower():
                try:
                    out.append(int(cols[1]))
                except Exception:  
                    continue
        return out
    except Exception:  
        return []


def _wechat_pids() -> list[int]:
    """当前运行的微信主进程（v2.9.3 抽出，供自检与等待复用）。

    ★ v6.5.7：psutil 优先，拿不到再走 tasklist。两条都失败才算"没开"。
    """
    try:
        import psutil
        out: list[int] = []
        for p in psutil.process_iter(["name"]):
            try:
                _n = (p.info.get("name") or "").lower()
                
                if _n in ("weixin.exe", "weixin", "wechat.exe", "wechat"):
                    out.append(p.pid)
            except Exception:  
                continue
        if out:
            return out
    except Exception:  
        pass
    for _img in ("Weixin.exe", "WeChat.exe"):
        _p = _tasklist_pids(_img)
        if _p:
            return _p
    return []


def _assume_wechat() -> bool:
    """`service.assume_wechat_running=true`：跳过"找进程"，直接认为微信在。

    ★ v6.5.7：给受限会话/检测异常留的明确开关。打开后仍会检查数据目录，
      只是不再因为"枚举不到进程"卡住或退出。
    """
    try:
        from bridge.reader import load_config
        cfg = load_config(os.path.join(ROOT, "config.yaml"))
        return bool((cfg.get("service", {}) or {}).get("assume_wechat_running", False))
    except Exception:  
        return False


def _wait_wechat_seconds() -> int:
    try:
        from bridge.reader import load_config
        cfg = load_config(os.path.join(ROOT, "config.yaml"))
        return int((cfg.get("service", {}) or {}).get("wait_wechat_seconds", 600))
    except Exception:  
        return 600


def wechat_access_probe(pids: list[int]) -> tuple[bool, str]:
    """助手能否**操作**微信：同级权限才可能。

    ★ v6.5.20：微信以管理员运行时，助手（计划任务 Limited）连
      `OpenProcess(PROCESS_QUERY_INFORMATION)` 都会被拒；随后热激活 UIA 失败、
      键鼠被 UIPI 挡住，表现为"消息收到了、回复生成了、就是发不出去"，
      而日志只有一句 `winsdk 缺失`，极易误判成依赖问题。
    """
    import ctypes
    from ctypes import wintypes

    QUERY = 0x0400
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    k32.OpenProcess.restype = wintypes.HANDLE
    k32.CloseHandle.argtypes = [wintypes.HANDLE]
    if not pids:
        try:
            import ctypes
            from ctypes import wintypes
            u32 = ctypes.WinDLL("user32", use_last_error=True)
            found: list[int] = []

            def _cb(hwnd, _):
                if not u32.IsWindowVisible(hwnd):
                    return True
                n = u32.GetWindowTextLengthW(hwnd)
                if n <= 0:
                    return True
                buf = ctypes.create_unicode_buffer(n + 1)
                u32.GetWindowTextW(hwnd, buf, n + 1)
                if buf.value.strip() == "微信":
                    pid = wintypes.DWORD()
                    u32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
                    found.append(int(pid.value))
                return True

            u32.EnumWindows(ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND,
                                               wintypes.LPARAM)(_cb), 0)
            pids = found
        except Exception:  
            pids = []
    denied = 0
    for pid in pids or []:
        h = k32.OpenProcess(QUERY, False, int(pid))
        if h:
            k32.CloseHandle(h)
        else:
            denied += 1
    if not pids:
        return True, "无微信进程可探（按假定运行处理）"
    if denied == len(pids):
        return False, "微信以更高权限运行，助手无法读写其窗口（请用普通权限重启微信）"
    if denied:
        return True, f"{denied}/{len(pids)} 个微信进程权限不可读（可能有多开）"
    return True, "权限同级"


def wait_for_wechat(log, timeout: int = 600, interval: float = 5.0) -> bool:
    """开机自启时等微信起来（最多 timeout 秒）。已运行则立即返回。"""
    if _assume_wechat():
        log.warning("已配置 service.assume_wechat_running=true：跳过微信进程等待")
        return True
    if _wechat_pids():
        return True
    log.info("微信尚未启动，等待最多 %d 秒（开机自启/手动先启动守护时）…", timeout)
    t0 = time.time()
    last = 0.0
    while time.time() - t0 < timeout:
        time.sleep(interval)
        if _wechat_pids():
            log.info("微信已启动（等待 %.0f 秒），继续启动", time.time() - t0)
            return True
        if time.time() - last >= 30:
            last = time.time()
            log.info("仍在等待微信…（已等 %.0f 秒）", time.time() - t0)
    log.warning("等待微信进程超过 %d 秒", timeout)
    return False


def replica_prerequisites(cfg: dict) -> tuple[bool, str]:
    """检查副本读取器实际使用的临时目录，不占用固定探针文件。"""
    import tempfile

    wechat = cfg.get("wechat") or {}
    data_dir = str(wechat.get("data_dir") or os.path.join(os.path.expanduser("~"), "Documents", "xwechat_files"))
    if not os.path.isdir(data_dir):
        return False, "微信数据目录缺失或不可读"
    try:
        cache_dir = os.path.join(tempfile.gettempdir(), "wechatauto_db")
        os.makedirs(cache_dir, exist_ok=True)
        with tempfile.TemporaryFile(dir=cache_dir) as probe:
            probe.write(b"projecta")
            probe.seek(0)
            if probe.read() != b"projecta":
                return False, "解密缓存探针回读不一致"
    except OSError as exc:
        return False, f"解密缓存目录不可写（{type(exc).__name__}, errno={exc.errno}）"
    return True, "微信数据目录存在；读取器缓存探针回读一致"


def healthcheck(verbose: bool = True, *, require_process: bool = True) -> tuple[bool, list[str]]:
    """启动前自检。返回 (是否可运行, 问题列表)。"""
    problems: list[str] = []
    checks: list[tuple[str, bool, str]] = []

    
    try:
        pids = _wechat_pids()
        ok = len(pids) > 0 or _assume_wechat()
        checks.append(("微信进程运行", ok,
                       f"{len(pids)} 个进程" if pids else
                       ("按配置假定在运行" if ok else "0 个进程")))
        if not ok and require_process:
            problems.append("微信未运行或未登录")
        
        _acc_ok, _acc_detail = wechat_access_probe(list(pids))
        checks.append(("助手可操作微信窗口", _acc_ok, _acc_detail))
        if not _acc_ok:
            globals()["_ACCESS_WARNING"] = _acc_detail
        if not _acc_ok:
            
            
            globals()["_ACCESS_WARNING"] = _acc_detail
    except Exception as e:  
        checks.append(("微信进程检查", False, type(e).__name__))
        if require_process:
            problems.append("微信进程检查失败")

    
    try:
        from bridge.reader import load_config
        cfg = load_config(os.path.join(ROOT, "config.yaml"))
        llm = cfg.get("llm", {}) or {}
        ok = bool(llm.get("base_url")) and bool(llm.get("api_key")) and bool(llm.get("model"))
        checks.append(("大模型配置", ok, f"{llm.get('model')}"))
        if not ok:
            problems.append("llm 配置不完整（base_url / api_key / model）")
    except Exception as e:  
        checks.append(("配置加载", False, repr(e)[:60]))
        problems.append("配置加载失败")
        return (not problems), problems

    
    try:
        from bridge.store import Store
        db_path = (_cfg().get("storage", {}) or {}).get("db_path", "data/bridge.db")
        st = Store(os.path.join(ROOT, db_path))
        st.stats()
        st.close()
        checks.append(("数据库可读写", True, "OK"))
    except Exception as e:  
        checks.append(("数据库可读写", False, repr(e)[:60]))
        problems.append("数据库不可用")

    
    
    
    
    
    
    
    try:
        engine = (cfg.get("reader") or {}).get("engine", "replica")
        if engine == "replica":
            ok, detail = replica_prerequisites(cfg)
            checks.append(("微信数据/解密目录", ok, detail))
            if not ok:
                problems.append(detail)
        else:
            checks.append(("微信数据/解密目录", True, "由所选读取器验证"))
    except Exception as e:  
        checks.append(("微信数据/解密目录", False, type(e).__name__))
        problems.append("解密前置检查异常")

    if verbose:
        print("=" * 56)
        print(" 启动自检")
        print("=" * 56)
        for name, ok, detail in checks:
            print(f"  [{'OK ' if ok else 'FAIL'}] {name:16s} {detail}")
        print("=" * 56)
        if problems:
            for p in problems:
                print("  [警告]", p)
        else:
            _w = globals().get("_ACCESS_WARNING")
            print("  全部通过，可以启动" + ("（有 1 项非阻塞告警，见上）" if _w else ""))
            if _w:
                print("  [告警] 发送会失败：", _w)
    return (not problems), problems


_CFG_CACHE = {}


def _cfg() -> dict:
    if not _CFG_CACHE:
        from bridge.reader import load_config
        _CFG_CACHE.update(load_config(os.path.join(ROOT, "config.yaml")))
    return _CFG_CACHE


HEARTBEAT = os.path.join(ROOT, "data", "heartbeat.json")
HEARTBEAT_TIMEOUT = 180      
RESOURCE_CHECK_INTERVAL = 600


def heartbeat_age() -> float | None:
    """返回心跳距今秒数；无心跳文件返回 None。"""
    try:
        import json
        with open(HEARTBEAT, encoding="utf-8") as f:
            d = json.load(f)
        return max(0.0, time.time() - float(d.get("ts") or 0))
    except Exception:  
        return None


def _kill_tree(p: subprocess.Popen) -> None:
    """★ v2.3.1（审核 3.2）：杀整棵进程树。

    背景：venv python.exe 是 launcher shim（逻辑进程=2 PID，v2.1.x 锤定事实），
    Popen.terminate() 只杀 shim PID，真实 loop 子进程可能存活为孤儿
    （持 replica 连接、耗 LLM）。优先 psutil 按树杀；无 psutil 时退回 taskkill /T。"""
    children: list = []
    try:
        import psutil
        try:
            parent = psutil.Process(p.pid)
            children = parent.children(recursive=True)
        except Exception:  
            children = []
    except ImportError:
        pass
    try:
        p.terminate()
        p.wait(timeout=8)
    except Exception:  
        try:
            p.kill()
        except Exception:  
            pass
        try:
            subprocess.run(["taskkill", "/T", "/F", "/PID", str(p.pid)],
                           capture_output=True, timeout=10)
        except Exception:  
            pass
    for c in children:
        try:
            if c.is_running():
                c.terminate()
        except Exception:  
            continue


def check_resources(log) -> tuple[bool, str]:
    """P0-4 资源保护。返回 (是否允许继续, 说明)。

    阈值来自本机实测约束（可用内存约 1.6GB），保守取值：
      磁盘 < 200MB → 不允许继续（DB 写入会失败）
      内存占用 > 900MB → 告警但继续（由任务并发上限兜底）
    """
    msgs = []
    blocked = False
    try:
        import shutil as _sh
        free = _sh.disk_usage(ROOT).free
        mb = free / 1024 / 1024
        if mb < 200:
            blocked = True
            msgs.append(f"磁盘仅剩 {mb:.0f}MB（<200MB）")
        elif mb < 500:
            msgs.append(f"磁盘偏低 {mb:.0f}MB")
    except Exception as e:  
        msgs.append(f"磁盘检查失败 {e!r}")

    try:
        import psutil
        total = 0
        
        
        root_low = ROOT.lower()
        for p in psutil.process_iter(["name", "memory_info", "cmdline"]):
            try:
                if (p.info.get("name") or "").lower() != "python.exe":
                    continue
                cl = " ".join(p.info.get("cmdline") or []).lower()
                if "projecta" not in cl and root_low not in cl:
                    continue
                total += p.info["memory_info"].rss
            except Exception:  
                continue
        mb = total / 1024 / 1024
        if mb > 900:
            msgs.append(f"ProjectA Python 进程内存合计 {mb:.0f}MB（偏高）")
    except Exception:  
        pass

    if msgs:
        log.warning("资源检查：%s", "；".join(msgs))
    return (not blocked), "；".join(msgs)





def rotate_logs(keep_days: int = 30, dry_run: bool = False) -> int:
    cutoff = datetime.now() - timedelta(days=keep_days)
    removed = 0
    for base in (LOG_DIR, os.path.join(LOG_DIR, "archive")):
        if not os.path.isdir(base):
            continue
        for fn in os.listdir(base):
            p = os.path.join(base, fn)
            if not os.path.isfile(p) or not fn.endswith(".log"):
                continue
            try:
                if datetime.fromtimestamp(os.path.getmtime(p)) < cutoff:
                    if not dry_run:
                        os.remove(p)
                    removed += 1
            except Exception:  
                pass
    return removed


def cleanup_data(cfg: dict | None = None, keep_days: int | None = None,
                 dry_run: bool = False) -> dict:
    """数据保留策略（默认假设：媒体文件保留 90 天，超期删除）。

    背景：inbox/ 里的图片与文件此前**无任何清理机制**，长期运行会单调增长。
    决策依据：聊天正文（messages 表）**永久保留**——它是"记忆"的底座；
    但媒体**原文件**体积大且可重新索取，保留 90 天后清理是合理默认。
    如需调整，改 config.storage.media_retention_days。

    返回 {"removed": n, "freed_kb": x, "kept_days": d}

    ★ F-031：过期不等于孤儿。先按 messages.media_path 与 outbox_queue（含
    发送中/重试中的内容）建立引用集，再标记孤儿，最后才回收。引用源不可读
    时 fail-closed，一个文件都不删。
    """
    import re as _re
    import sqlite3 as _sq
    import time as _t
    days = keep_days
    if days is None:
        days = int(((cfg or {}).get("storage", {}) or {}).get("media_retention_days", 90))
    if days <= 0:
        return {"removed": 0, "freed_kb": 0, "kept_days": days, "skipped": True}

    db_path = os.path.join(ROOT, "data", "bridge.db")
    try:
        refs: set[str] = set()
        con = _sq.connect(f"file:{db_path}?mode=ro", uri=True)
        try:
            for (mp,) in con.execute("SELECT media_path FROM messages "
                                     "WHERE media_path IS NOT NULL AND media_path<>''"):
                name = os.path.basename(str(mp or "").replace("\\", "/"))
                if name:
                    refs.add(name.lower())
            
            for (content,) in con.execute("SELECT content FROM outbox_queue"):
                text = str(content or "")
                for name in _re.findall(r"(?:inbox|outbox)[\\/]([^\s\\/]+)", text):
                    refs.add(name.lower())
                for name in _re.findall(
                        r"([A-Za-z0-9_.-]+\.(?:jpe?g|png|gif|webp|bmp|mp3|mp4|wav|pdf|docx?|txt))",
                        text, _re.I):
                    refs.add(name.lower())
        finally:
            con.close()
    except Exception as e:  
        logging.getLogger("supervisor").warning(
            "媒体引用检查不可用，跳过清理（fail-closed）: %r", e)
        return {"removed": 0, "freed_kb": 0, "kept_days": days,
                "skipped": True, "reason": "reference_check_unavailable"}

    cutoff = _t.time() - days * 86400
    orphans: list[tuple[str, int]] = []
    kept_referenced = 0
    for d in (INBOX_DIR, OUTBOX_DIR):
        if not os.path.isdir(d):
            continue
        for fn in os.listdir(d):
            p = os.path.join(d, fn)
            if not os.path.isfile(p):
                continue
            try:
                if os.path.getmtime(p) >= cutoff:
                    continue
                if fn.lower() in refs:
                    kept_referenced += 1
                    continue
                orphans.append((p, os.path.getsize(p)))   
            except Exception:  
                continue

    removed = 0
    freed = 0
    for p, size in orphans:
        try:
            if not dry_run:
                os.remove(p)
            freed += size
            removed += 1
        except Exception:  
            continue
    return {"removed": removed, "freed_kb": round(freed / 1024, 1),
            "kept_days": days, "referenced_kept": kept_referenced,
            "orphan_candidates": len(orphans)}


def cleanup_backups(cfg: dict | None = None, dry_run: bool = False) -> dict:
    """备份保留：最近 7 天全留 + 每周 1 份（默认 8）+ 每月 1 份（默认 6）。

    只管 `backup/db_YYYYMMDD_HHMMSS` 这类目录；`migrate_*` / `reset_*` /
    `versions/` 一律不动（历史件不删不改）。
    """
    import re
    import shutil

    root = os.path.join(ROOT, "backup")
    st = ((cfg or {}).get("storage", {}) or {})
    keep_w = int(st.get("backup_weekly_keep", 8))
    keep_m = int(st.get("backup_monthly_keep", 6))
    if not os.path.isdir(root):
        return {"removed": 0, "kept": 0, "freed_mb": 0.0, "dry_run": dry_run}

    dated: list[tuple[datetime, str]] = []
    for name in os.listdir(root):
        m = re.match(r"^db_(\d{8})_(\d{6})$", name)
        if not m:
            continue
        try:
            dt = datetime.strptime(m.group(1) + m.group(2), "%Y%m%d%H%M%S")
        except ValueError:
            continue
        dated.append((dt, name))
    dated.sort(key=lambda x: x[0], reverse=True)

    keep: set[str] = set()
    now = datetime.now()
    for dt, name in dated:
        if (now - dt).days < 7:
            keep.add(name)                       
    weeks: set[tuple[int, int]] = set()
    months: set[tuple[int, int]] = set()
    for dt, name in dated:
        if name in keep:
            continue
        iso = dt.isocalendar()
        wk = (iso[0], iso[1])
        if len(weeks) < keep_w and wk not in weeks:
            weeks.add(wk)
            keep.add(name)
    for dt, name in dated:
        if name in keep:
            continue
        mo = (dt.year, dt.month)
        if len(months) < keep_m and mo not in months:
            months.add(mo)
            keep.add(name)

    removed, freed = 0, 0
    for dt, name in dated:
        if name in keep:
            continue
        p = os.path.join(root, name)
        try:
            size = sum(os.path.getsize(os.path.join(dp, f))
                       for dp, _, fs in os.walk(p) for f in fs)
        except OSError:
            size = 0
        removed += 1
        freed += size
        if not dry_run:
            try:
                shutil.rmtree(p)
            except OSError:
                pass
    return {"removed": removed, "kept": len(keep), "freed_mb": round(freed / 1048576, 2),
            "dry_run": dry_run}


def run_cleanup(cfg: dict | None = None, *, dry_run: bool = False,
                with_db: bool = True) -> dict:
    """一次完整清理（启动时 + 每 24h）。返回各项计数，便于审计。"""
    cfg = cfg or _cfg()
    st = (cfg.get("storage") or {})
    log_days = int(((cfg.get("logging") or {}).get("keep_days")) or 30)
    audit_days = int(st.get("audit_retention_days") or 180)
    out = {
        "logs": rotate_logs(log_days, dry_run=dry_run),
        "media": cleanup_data(cfg, dry_run=dry_run),
        "backups": cleanup_backups(cfg, dry_run=dry_run),
    }
    if with_db:
        try:
            from bridge.store import Store
            db = st.get("db_path", "data/bridge.db")
            s = Store(os.path.join(ROOT, db))
            try:
                out["audit"] = s.prune_audit(keep_days=audit_days, dry_run=dry_run)
            finally:
                s.close()
        except Exception as e:  
            out["audit"] = f"失败: {e!r}"[:120]
        try:
            from bridge import memory_ledger as _ml
            s = Store(os.path.join(ROOT, st.get("db_path", "data/bridge.db")))
            try:
                out["months_finalized"] = 0 if dry_run else _ml.finalize_past_months(s)
            finally:
                s.close()
        except Exception as e:  
            out["months_finalized"] = f"失败: {e!r}"[:120]
    return out





START_FLAG = os.path.join(ROOT, "data", "starting.flag")


def _parent_is_supervisor() -> bool:
    """父进程本身是 supervisor → 本进程是重复实例，直接退出。

    2026-12-02 实测：双击 bat 触发 UAC 后出现过 "supervisor 父 → supervisor 子"
    的并存链（pid 5416 → 12968），两个 loop 同时抢到待发消息，同一条消息发了两遍
    （06:37:36 与 06:37:40 各一条 G1）。锁与互斥标记都拦不住这种父子链，
    因此在启动最开始按父进程身份做一次硬判定。
    """
    try:
        import psutil
        parent = psutil.Process(os.getppid())
        cl = " ".join(parent.cmdline() or []).lower()
        name = (parent.name() or "").lower()
        return "python" in name and "supervisor.py" in cl
    except Exception:  
        return False


SOAK_PID = os.path.join(ROOT, "data", "soak.pid")


def ensure_soak() -> None:
    """保证采样器在跑：没跑就拉起（虚拟机重启/被误杀后自愈）。"""
    try:
        import psutil
        if os.path.exists(SOAK_PID):
            try:
                pid = int(open(SOAK_PID, encoding="utf-8").read().strip() or 0)
            except Exception:  
                pid = 0
            if pid and psutil.pid_exists(pid):
                cl = " ".join(psutil.Process(pid).cmdline() or [])
                if "soak_log.py" in cl:
                    return
        import subprocess as sp
        out = sp.Popen([sys.executable, "-u", os.path.join(ROOT, "tools", "soak_log.py")],
                       cwd=ROOT, stdout=sp.DEVNULL, stderr=sp.DEVNULL, close_fds=True,
                       creationflags=0x00000208)
        os.makedirs(os.path.dirname(SOAK_PID), exist_ok=True)
        with open(SOAK_PID, "w", encoding="utf-8") as f:
            f.write(str(out.pid))
        logging.getLogger("supervisor").info("采样器已拉起 pid=%s", out.pid)
    except Exception as e:  
        logging.getLogger("supervisor").debug("采样器拉起失败: %r", e)


def claim_start_slot(window: float = 8.0) -> bool:
    """启动互斥：8 秒内的第二次启动直接退出。

    背景（2026-12-02 实测）：手快连点两次 run_bridge.bat 时，两个实例几乎同时执行
    reclaim_orphans、又都晚于抢锁，结果双 supervisor + 双 loop 并存，同一句话发两遍。
    这里用一个短时效标记挡住并发窗口；标记超过 window 秒视为陈旧，允许接管。
    """
    os.makedirs(os.path.dirname(START_FLAG), exist_ok=True)
    for _ in range(2):
        try:
            
            fd = os.open(START_FLAG, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            try:
                if time.time() - os.path.getmtime(START_FLAG) >= window:
                    os.remove(START_FLAG)
                    continue
            except OSError:
                pass
            return False
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(str(os.getpid()))
        return True
    return False


def release_start_slot() -> None:
    try:
        os.remove(START_FLAG)
    except OSError:
        pass


def reclaim_orphans() -> int:
    """启动前清掉本项目的残留 supervisor/loop。

    背景：点 X 关窗口只杀 cmd，python 子进程会变孤儿并继续持有单实例锁，
    导致下一次启动静默退出、屏幕上只剩一个空控制台（2026-12-02 实测 11 个残留）。
    这里按"命令行包含本项目根目录"精确匹配，只杀本项目进程，不动其他 Python 程序。
    """
    try:
        import psutil
    except Exception:  
        return 0
    me = os.getpid()
    killed = 0
    root_tag = os.path.abspath(ROOT).lower()
    for proc in psutil.process_iter(["pid", "name", "cmdline"]):
        try:
            if proc.info["pid"] == me:
                continue
            name = (proc.info["name"] or "").lower()
            if "python" not in name:
                continue
            cl = " ".join(proc.info["cmdline"] or []).lower().replace("/", "\\")
            if root_tag.replace("/", "\\") not in cl:
                continue
            if "supervisor.py" not in cl and "loop.py" not in cl:
                continue
            proc.kill()
            killed += 1
        except Exception:  
            continue
    if killed:
        time.sleep(2.0)
        logging.getLogger("supervisor").warning(
            "启动前清理残留进程 %d 个（孤儿 supervisor/loop）", killed)
    try:
        if os.path.exists(LOCK_FILE):
            os.remove(LOCK_FILE)
    except OSError:
        pass
    return killed


def acquire_lock() -> bool:
    """F-201：以 Windows 命名 mutex 为唯一互斥源；锁文件只作诊断。"""
    global _MUTEX_HANDLE, _LOCK_TOKEN
    try:
        import win32event
        h = win32event.CreateMutex(None, False, _MUTEX_NAME)
        rc = win32event.WaitForSingleObject(h, 0)
        
        if rc not in (0, 128):
            win32event.CloseHandle(h)
            return False
        _MUTEX_HANDLE = h  
    except Exception as _me:  
        logging.getLogger("supervisor").error("命名 mutex 不可用，拒绝启动: %r", _me)
        return False
    import uuid
    _LOCK_TOKEN = uuid.uuid4().hex
    os.makedirs(os.path.dirname(LOCK_FILE), exist_ok=True)
    try:
        with open(LOCK_FILE, "w", encoding="utf-8") as f:
            f.write("%s %s" % (os.getpid(), _LOCK_TOKEN))
    except OSError:
        pass
    return True


def release_lock() -> None:
    """F-201：只删自己写的标记，避免旧进程误删新持有者的诊断文件。"""
    global _MUTEX_HANDLE, _LOCK_TOKEN
    try:
        owned = False
        if _LOCK_TOKEN and os.path.exists(LOCK_FILE):
            with open(LOCK_FILE, encoding="utf-8") as f:
                owned = _LOCK_TOKEN in (f.read() or "")
        
        
        if owned:
            os.remove(LOCK_FILE)
    except Exception:  
        pass
    try:
        if _MUTEX_HANDLE is not None:
            import win32event
            win32event.ReleaseMutex(_MUTEX_HANDLE)
            win32event.CloseHandle(_MUTEX_HANDLE)
    except Exception:  
        pass
    _MUTEX_HANDLE, _LOCK_TOKEN = None, None


def _runlog(event: str) -> dict:
    """写一行运行日志（v4.2.1）；失败不影响守护主循环。"""
    try:
        from tools.runlog import snapshot
        return snapshot(event)
    except Exception:  
        return {}





def _wait_start_ready(log, *, require_process: bool) -> bool:
    """登录或缓存尚未就绪时保留守护；配置或持久库故障明确失败。"""
    delays = 5
    while _running:
        ok, problems = healthcheck(verbose=False, require_process=require_process)
        if ok:
            return True
        if not problems or any(not item.startswith(("微信", "解密")) for item in problems):
            log.error("启动自检失败：%s", problems)
            return False
        log.warning("等待读取前置条件：%s；%d 秒后重试", problems, delays)
        for _ in range(delays):
            if not _running:
                return False
            time.sleep(1)
        delays = min(60, delays * 2)
    return False


def supervise(seconds_per_run: int = 0) -> int:
    global _running
    log = setup_logging()
    log.info("微信 AI 好友 · 守护进程启动")
    
    
    
    
    try:
        import psutil as _ps
        _parent_old = time.time() - _ps.Process(os.getppid()).create_time() > 15
    except Exception:  
        _parent_old = False
    if _parent_is_supervisor() and _parent_old:
        log.warning("父进程也是 supervisor 且已运行超过 15 秒，判定为重复实例，退出 pid=%s ppid=%s",
                    os.getpid(), os.getppid())
        return 0
    log.info("启动诊断：pid=%s ppid=%s argv0=%s", os.getpid(), os.getppid(),
             os.path.basename(sys.argv[0] or "-"))
    
    
    
    
    if not acquire_lock():
        release_start_slot()
        log.warning("已有守护进程在运行（单实例锁），本次退出")
        return 2
    if not claim_start_slot():
        log.warning("已有另一次启动正在进行（8 秒互斥），本次退出 pid=%s ppid=%s", os.getpid(), os.getppid())
        return 0
    log.info("启动诊断：已取得启动互斥标记")
    _reclaimed = reclaim_orphans()
    ensure_soak()
    try:
        from bridge.store import Store as _Store
        _st = _Store(os.path.join(ROOT, "data", "bridge.db"))
        _n = _st.normalize_reminder_states()
        _st.close()
        if _n:
            logging.getLogger("supervisor").warning("提醒状态归一 active->pending %d 条", _n)
    except Exception as _e:  
        logging.getLogger("supervisor").warning("提醒归一失败: %r", _e)
    log.info("启动诊断：清理残留 %d 个", _reclaimed)
    _last_cleanup = time.time()
    _last_runlog = 0.0
    backoff = 5
    try:
        try:
            require = bool((_cfg().get("service") or {}).get("require_wechat", False))
        except Exception:  
            log.error("启动配置无法加载")
            return 1
        if not wait_for_wechat(log, timeout=_wait_wechat_seconds()) and not require:
            log.warning("继续验证读取条件，由实际读取器判断是否就绪")
        if not _wait_start_ready(log, require_process=require):
            return 1 if _running else 0
        log.info("启动前检查就绪；读取器将独立验证接入")
        _acc = globals().get("_ACCESS_WARNING")
        if _acc:
            log.error("⚠ 发送会被系统拒绝：%s", _acc)
            log.error("   处理：关闭微信后**用普通权限**重新打开（不要以管理员运行），再重启助手。")
        _runlog("startup")
        while _running:
            day = time.strftime("%Y%m%d")
            out_path = os.path.join(LOG_DIR, f"loop_{day}.log")
            
            
            
            cmd = [PY, "-u", os.path.join(ROOT, "bridge", "loop.py")]
            if seconds_per_run:
                cmd += ["--seconds", str(seconds_per_run)]

            log.info("拉起监听进程…")
            t0 = time.time()
            try:
                with open(out_path, "a", encoding="utf-8") as out:
                    
                    
                    
                    
                    try:
                        if os.path.exists(HEARTBEAT):
                            os.remove(HEARTBEAT)
                    except OSError:
                        pass
                    proc_started = time.time()
                    p = subprocess.Popen(cmd, cwd=ROOT, stdout=out,
                                         stderr=subprocess.STDOUT,
                                         env=os.environ.copy(),
                                         creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
                    last_res_check = 0.0
                    while _running and p.poll() is None:
                        time.sleep(2)

                        
                        
                        
                        _sf = os.path.join(ROOT, "data", "loop_stop.flag")
                        if os.path.exists(_sf):
                            log.info("收到停止标志，重启监听进程…")
                            try:
                                os.remove(_sf)
                            except OSError:
                                pass
                            _kill_tree(p)
                            break

                        
                        if time.time() - _last_runlog > 300:
                            _last_runlog = time.time()
                            _rl = _runlog("periodic")
                            if _rl and not _rl.get("error"):
                                log.info("运行日志：rss=%.1fMB 心跳=%ss 队列=%s",
                                         float(_rl.get("rss_total_mb") or 0),
                                         _rl.get("heartbeat_age_s"),
                                         _rl.get("outbox_pending"))

                        
                        
                        if time.time() - _last_cleanup > 86400:
                            _last_cleanup = time.time()
                            try:
                                _rep = run_cleanup(_cfg())
                                log.info("每日清理：日志 %s / 媒体 %s / 备份 %s / 审计 %s",
                                         _rep.get("logs"), _rep.get("media"),
                                         _rep.get("backups"), _rep.get("audit"))
                            except Exception as e:  
                                log.warning("每日清理失败（不影响服务）: %r", e)

                        
                        
                        age = heartbeat_age()
                        if (age is not None and age > HEARTBEAT_TIMEOUT
                                and time.time() - proc_started > HEARTBEAT_TIMEOUT):
                            log.error("⚠️ 心跳停止 %.0fs（阈值 %ds）——判定为假死，强制重启",
                                      age, HEARTBEAT_TIMEOUT)
                            _kill_tree(p)   
                            break

                        
                        if time.time() - last_res_check > RESOURCE_CHECK_INTERVAL:
                            last_res_check = time.time()
                            ok, _ = check_resources(log)
                            if not ok:
                                log.error("资源不足，暂停服务（避免数据损坏）")
                                _kill_tree(p)   
                                _running = False
                                break

                    if _running:
                        _kill_tree(p)   
                rc = p.returncode
            except Exception as e:  
                log.error("拉起失败: %r", e)
                rc = -1

            alive = time.time() - t0
            if not _running:
                break
            if alive > 300:
                backoff = 5           
            log.warning("监听进程退出 rc=%s（存活 %.0fs），%ds 后重启", rc, alive, backoff)
            for _ in range(backoff):
                if not _running:
                    break
                time.sleep(1)
            backoff = min(backoff * 2, 300)   
    finally:
        _runlog("exit")
        release_lock()
        log.info("守护进程已退出")
    return 0


def main() -> None:
    try:
        from bridge.delivery_kit import crashhook
        crashhook.install()
    except Exception:  
        pass
    ap = argparse.ArgumentParser()
    ap.add_argument("--check", action="store_true", help="只做自检")
    ap.add_argument("--seconds-per-run", type=int, default=0,
                    help="每轮监听时长（0=一直跑）")
    args = ap.parse_args()

    if args.check:
        ok, _ = healthcheck(verbose=True)
        sys.exit(0 if ok else 1)

    signal.signal(signal.SIGINT, _stop)
    try:
        signal.signal(signal.SIGTERM, _stop)
    except Exception:
        pass
    sys.exit(supervise(seconds_per_run=args.seconds_per_run))


if __name__ == "__main__":
    main()
