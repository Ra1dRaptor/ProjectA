# -*- coding: utf-8 -*-
"""bridge.delivery_kit.retention — 保留策略（I4）。

只扫描 logs/ inbox/ outbox/ 下超过 N 天的文件；apply 时**移动到**
backup/retention_<ts>/（不永久删），并写 manifest。dry_run 默认 True。
"""
from __future__ import annotations

import json
import os
import shutil
import time

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def _files(days: int, dirs=("logs", "inbox", "outbox")):
    cut = time.time() - max(1, int(days)) * 86400
    out = []
    for d in dirs:
        base = os.path.join(ROOT, d)
        if not os.path.isdir(base):
            continue
        for dp, dn, fn in os.walk(base):
            for f in fn:
                p = os.path.join(dp, f)
                try:
                    st = os.stat(p)
                except OSError:
                    continue
                if st.st_mtime < cut:
                    out.append({"path": os.path.relpath(p, ROOT), "bytes": st.st_size,
                                "mtime": time.strftime("%Y-%m-%d", time.localtime(st.st_mtime))})
    return out


def plan(days: int = 90) -> dict:
    items = _files(days)
    return {"ok": True, "days": days, "count": len(items),
            "bytes": sum(x["bytes"] for x in items), "items": items[:200]}


def apply(days: int = 90, dry_run: bool = True) -> dict:
    
    
    items = _files(days)
    if dry_run:
        return {"ok": True, "days": days, "count": len(items),
                "bytes": sum(x["bytes"] for x in items), "items": items[:200],
                "dry_run": True}
    stamp = time.strftime("%Y%m%d_%H%M")
    dest = os.path.join(ROOT, "backup", f"retention_{stamp}")
    os.makedirs(dest, exist_ok=True)
    moved, failed = [], []
    for x in items:
        src = os.path.join(ROOT, x["path"])
        dst = os.path.join(dest, x["path"])
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        try:
            shutil.move(src, dst)
            moved.append(x)
        except Exception as e:  
            failed.append({"path": x["path"], "error": repr(e)[:200]})
    man = {"generated_at": stamp, "days": days, "moved": moved, "failed": failed,
           "note": "移动到 backup/retention_*，确认后可永久删除"}
    with open(os.path.join(dest, "manifest.json"), "w", encoding="utf-8") as f:
        f.write(json.dumps(man, ensure_ascii=False, indent=2))
    return {"ok": not failed, "dry_run": False, "count": len(moved), "dest": dest,
            "failed": failed, "total": len(items),
            "bytes": sum(x["bytes"] for x in moved)}
