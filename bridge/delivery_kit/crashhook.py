# -*- coding: utf-8 -*-
"""bridge.delivery_kit.crashhook — 崩溃捕获（D4）。

写 logs/crash_YYYYmmdd_HHMMSS.txt（traceback + 版本 + 线程），
并在下次启动时由 doctor 提示"上次异常"（文件存在即可见）。
不联网、不上报。
"""
from __future__ import annotations

import os
import sys
import threading
import time
import traceback

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
_installed = False


def _write(exc_type, exc, tb, thread="", out_dir=""):
    try:
        
        d = out_dir or os.path.join(ROOT, "logs")
        os.makedirs(d, exist_ok=True)
        p = os.path.join(d, "crash_" + time.strftime("%Y%m%d_%H%M%S") + ".txt")
        ver = "?"
        try:
            raw = open(os.path.join(ROOT, "VERSION.txt"), encoding="utf-8").read()
            ver = raw.strip().splitlines()[1].split("=")[-1].strip()
        except Exception:  
            pass
        with open(p, "w", encoding="utf-8") as f:
            f.write(f"ProjectA crash report\nversion={ver}\ntime={time.strftime('%Y-%m-%d %H:%M:%S')}\n")
            f.write(f"thread={thread or threading.current_thread().name}\n\n")
            traceback.print_exception(exc_type, exc, tb, file=f)
        return p
    except Exception:  
        return ""


def install() -> bool:
    global _installed
    if _installed:
        return True
    old = sys.excepthook

    def _hook(exc_type, exc, tb):
        p = _write(exc_type, exc, tb)
        if p:
            try:
                print(f"[ProjectA] 崩溃已记录：{p}", file=sys.stderr)
            except Exception:  
                pass
        old(exc_type, exc, tb)

    sys.excepthook = _hook
    try:
        def _thook(args):
            _write(args.exc_type, args.exc_value, args.exc_traceback,
                   thread=getattr(args.thread, "name", ""))
        threading.excepthook = _thook
    except Exception:  
        pass
    _installed = True
    return True


def last_crash() -> str:
    d = os.path.join(ROOT, "logs")
    if not os.path.isdir(d):
        return ""
    fs = sorted(f for f in os.listdir(d) if f.startswith("crash_") and f.endswith(".txt"))
    return os.path.join(d, fs[-1]) if fs else ""
