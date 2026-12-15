# -*- coding: utf-8 -*-
"""bridge.metrics — 分阶段耗时记录（v2.7.1）

目的（用户 2026-10-21）：
    把「轮等待（有意）/ 模型生成 / 发送」分开打点，优化时只看软件层开销，
    不以"优化"为名缩短拟人等待。

存储：`data/metrics.jsonl`，每轮一行 JSON；只追加，不覆盖。
字段：ts/chat/items/chars/wait_ms/gen_ms/send_ms/first_ms/total_ms/bubbles
      + v2.9.14：bubble_ms[]（每条投递耗时）/ gap_ms[]（每条前的有意等待）
"""
from __future__ import annotations

import json
import os
import threading
import time

_LOCK = threading.Lock()
_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _path() -> str:
    return os.path.join(_ROOT, "data", "metrics.jsonl")


def record(entry: dict) -> None:
    """追加一条轮次耗时记录（失败不影响主流程）。"""
    try:
        e = {"ts": int(time.time()), **(entry or {})}
        p = _path()
        os.makedirs(os.path.dirname(p), exist_ok=True)
        line = json.dumps(e, ensure_ascii=False)
        with _LOCK:
            with open(p, "a", encoding="utf-8") as f:
                f.write(line + "\n")
            
            if os.path.getsize(p) > 2 * 1024 * 1024:
                with open(p, encoding="utf-8") as f:
                    lines = f.readlines()[-2000:]
                with open(p, "w", encoding="utf-8") as f:
                    f.writelines(lines)
    except Exception:  
        pass


def recent(n: int = 50) -> list[dict]:
    try:
        with open(_path(), encoding="utf-8") as f:
            lines = f.readlines()[-max(1, n):]
    except OSError:
        return []
    out = []
    for ln in lines:
        try:
            out.append(json.loads(ln))
        except Exception:  
            continue
    return out


def _pct(vals: list[float], q: float) -> float:
    if not vals:
        return 0.0
    s = sorted(vals)
    k = max(0, min(len(s) - 1, int(round((len(s) - 1) * q))))
    return float(s[k])


def summary(n: int = 50) -> dict:
    rows = recent(n)
    keys = ("wait_ms", "gen_ms", "send_ms", "first_ms", "total_ms")
    out = {"count": len(rows)}
    
    
    
    def _num(v):
        try:
            f = float(v)
            return f if f == f and f not in (float("inf"), float("-inf")) else 0.0
        except (TypeError, ValueError):
            return None
    for k in keys:
        vals = [x for x in (_num(r.get(k) if r.get("ok") else None) for r in rows)
                if x is not None]
        out[k] = {
            "avg": int(sum(vals) / len(vals)) if vals else 0,
            "p50": int(_pct(vals, 0.5)),
            "p90": int(_pct(vals, 0.9)),
            "max": int(max(vals)) if vals else 0,
        }
    
    
    
    for key, field in (("bubble_ms", "bubble_ms"), ("gap_ms", "gap_ms")):
        
        
        vals = [float(sum(r.get(field) or [])) for r in rows
                if r.get("ok") and isinstance(r.get(field), list) and r.get(field)]
        out[key] = {
            "avg": int(sum(vals) / len(vals)) if vals else 0,
            "p50": int(_pct(vals, 0.5)),
            "p90": int(_pct(vals, 0.9)),
            "max": int(max(vals)) if vals else 0,
            "n": len(vals),
        }
    return out
