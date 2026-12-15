# -*- coding: utf-8 -*-
"""bridge.delivery_kit.system — 运行资源看板（D6）。只读。"""
from __future__ import annotations

import os
import time

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def stats() -> dict:
    out = {"ok": True, "ts": int(time.time())}
    try:
        import psutil
        out["cpu_percent"] = psutil.cpu_percent(interval=0.2)
        out["cpu_count"] = psutil.cpu_count()
        vm = psutil.virtual_memory()
        out["mem_total_mb"] = round(vm.total / (1 << 20), 1)
        out["mem_used_percent"] = vm.percent
        du = psutil.disk_usage(ROOT)
        out["disk_free_gb"] = round(du.free / (1 << 30), 1)
        procs = []
        for p in psutil.process_iter(["pid", "name", "cmdline", "memory_info", "num_threads"]):
            try:
                cl = " ".join(p.info.get("cmdline") or [])
                if "ProjectA" not in cl and "bridge" not in cl and "supervisor" not in cl:
                    continue
                mi = p.info.get("memory_info")
                procs.append({"pid": p.info["pid"], "name": p.info.get("name"),
                              "rss_mb": round((mi.rss if mi else 0) / (1 << 20), 1),
                              "threads": p.info.get("num_threads")})
            except Exception:  
                continue
        out["procs"] = procs
        out["rss_total_mb"] = round(sum(x["rss_mb"] for x in procs), 1)
    except Exception as e:  
        out["ok"] = False
        out["error"] = repr(e)
    return out
