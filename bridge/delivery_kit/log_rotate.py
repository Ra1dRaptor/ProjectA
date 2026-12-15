# -*- coding: utf-8 -*-
"""bridge.delivery_kit.log_rotate — 日志轮转/压缩（D5）。

只处理 logs/*.log 中 **mtime 超过 keep_days** 的文件：
gzip 成 logs/archive/<name>.<ymd>.gz，再删除原文件。
当前进程正在写的日志（今天的）不会动。dry_run 默认 True。
"""
from __future__ import annotations

import gzip
import os
import shutil
import time

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def plan(keep_days: int = 14) -> list[dict]:
    d = os.path.join(ROOT, "logs")
    if not os.path.isdir(d):
        return []
    cut = time.time() - max(1, int(keep_days)) * 86400
    out = []
    for f in sorted(os.listdir(d)):
        p = os.path.join(d, f)
        if not (f.endswith(".log") or f.endswith(".jsonl")):
            continue
        try:
            st = os.stat(p)
        except OSError:
            continue
        if st.st_mtime < cut:
            out.append({"name": f, "bytes": st.st_size,
                        "mtime": time.strftime("%Y-%m-%d", time.localtime(st.st_mtime))})
    return out


def apply(keep_days: int = 14, dry_run: bool = True) -> dict:
    items = plan(keep_days)
    if dry_run:
        return {"ok": True, "dry_run": True, "count": len(items), "items": items,
                "bytes": sum(x["bytes"] for x in items)}
    ad = os.path.join(ROOT, "logs", "archive")
    os.makedirs(ad, exist_ok=True)
    done, freed = [], 0
    for x in items:
        src = os.path.join(ROOT, "logs", x["name"])
        dst = os.path.join(ad, x["name"] + "." + time.strftime("%Y%m%d") + ".gz")
        try:
            with open(src, "rb") as fi, gzip.open(dst, "wb") as fo:
                shutil.copyfileobj(fi, fo)
            os.remove(src)
            done.append(x["name"])
            freed += x["bytes"]
        except Exception:  
            continue
    return {"ok": True, "dry_run": False, "count": len(done), "files": done, "bytes": freed}
