# -*- coding: utf-8 -*-
"""bridge.delivery_kit.config_history — 配置版本历史（F6）。

每次控制台写 config.override.yaml 前快照到 backup/config_history/（保留 30 份）。
list/diff/restore；restore 前会再快照当前版本。
"""
from __future__ import annotations

import difflib
import os
import shutil
import time

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
OV = os.path.join(ROOT, "config.override.yaml")
HIST = os.path.join(ROOT, "backup", "config_history")


def snapshot(tag: str = "", out_dir: str = "") -> str:
    
    hist = out_dir or HIST
    if not os.path.exists(OV):
        return ""
    os.makedirs(hist, exist_ok=True)
    name = "override_" + time.strftime("%Y%m%d_%H%M%S") + (f"_{tag}" if tag else "") + ".yaml"
    p = os.path.join(hist, name)
    shutil.copy2(OV, p)
    fs = sorted(f for f in os.listdir(hist) if f.endswith(".yaml"))
    for old in fs[:-30]:
        try:
            os.remove(os.path.join(hist, old))
        except OSError:
            pass
    return p


def list_versions(out_dir: str = "") -> list[dict]:
    hist = out_dir or HIST
    if not os.path.isdir(hist):
        return []
    out = []
    for f in sorted(os.listdir(hist), reverse=True):
        if not f.endswith(".yaml"):
            continue
        p = os.path.join(hist, f)
        out.append({"file": f, "bytes": os.path.getsize(p),
                    "time": time.strftime("%m-%d %H:%M", time.localtime(os.path.getmtime(p)))})
    return out[:30]


def diff(name: str, out_dir: str = "") -> str:
    p = os.path.join(out_dir or HIST, os.path.basename(name))
    if not os.path.exists(p):
        raise ValueError("快照不存在")
    a = open(p, encoding="utf-8").read().splitlines()
    b = open(OV, encoding="utf-8").read().splitlines() if os.path.exists(OV) else []
    return "\n".join(list(difflib.unified_diff(a, b, fromfile=name, tofile="当前", lineterm=""))[:400])


def restore(name: str) -> dict:
    p = os.path.join(HIST, os.path.basename(name))
    if not os.path.exists(p):
        raise ValueError("快照不存在")
    snapshot("before_restore")
    shutil.copy2(p, OV)
    return {"ok": True, "restored": os.path.basename(name)}
