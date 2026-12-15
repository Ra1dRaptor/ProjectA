# -*- coding: utf-8 -*-
"""bridge.delivery_kit.capacity — 容量报告（I6）。只读。"""
from __future__ import annotations

import os

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def report() -> dict:
    dirs = ["data", "logs", "backup", "dist", "delivery", "models", "bin", "inbox", "outbox", "output"]
    out, total = [], 0
    for d in dirs:
        p = os.path.join(ROOT, d)
        if not os.path.isdir(p):
            continue
        n = size = 0
        for dp, dn, fn in os.walk(p):
            for f in fn:
                n += 1
                try:
                    size += os.path.getsize(os.path.join(dp, f))
                except OSError:
                    pass
        total += size
        out.append({"dir": d, "files": n, "bytes": size, "mb": round(size / (1 << 20), 1)})
    out.sort(key=lambda x: x["bytes"], reverse=True)
    
    big = []
    for dp, dn, fn in os.walk(ROOT):
        if any(x in dp for x in (".venv", ".git", "__pycache__", "models")):
            continue
        for f in fn:
            p = os.path.join(dp, f)
            try:
                sz = os.path.getsize(p)
            except OSError:
                continue
            if sz > 5 << 20:
                big.append({"path": os.path.relpath(p, ROOT), "mb": round(sz / (1 << 20), 1)})
    big.sort(key=lambda x: x["mb"], reverse=True)
    try:
        import shutil
        free = shutil.disk_usage(ROOT).free
    except Exception:  
        free = 0
    return {"ok": True, "total_mb": round(total / (1 << 20), 1),
            "free_gb": round(free / (1 << 30), 1), "dirs": out, "big": big[:10]}
