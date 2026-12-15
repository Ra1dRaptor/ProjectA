# -*- coding: utf-8 -*-
"""bridge.pricing — LLM 用量计价（v2.8.0）

背景（用户 2026-10-21）：
    "加入 llm token 价格估算机制，记录大概已经消耗多少 token、估计消耗多少钱"。
    价格表由用户提供（DeepSeek V4.1 Flash，人民币/百万 tokens）：
      输入缓存命中  空闲 0.02 / 高峰 0.04
      输入缓存未命中 空闲 1.00 / 高峰 2.00
      输出          空闲 4.00 / 高峰 8.00
    高峰 = 北京时间工作日 09:00–12:00、14:00–18:00；其余（含周末/节假日）空闲。

设计：
  · 每次 LLM 调用（聊天 / CLI 任务）写一条明细到 data/usage_detail.jsonl；
  · 记录时按当时时段算好费用，汇率/单价变化时改配置即可，不改历史；
  · `summary()` 供 `projecta cost` 汇总。
"""
from __future__ import annotations

import json
import os
import threading
import time

_LOCK = threading.Lock()
_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

DEFAULTS = {
    "currency": "CNY",
    "per_million": {
        "input_cached": {"peak": 0.04, "offpeak": 0.02},
        "input_miss": {"peak": 2.0, "offpeak": 1.0},
        "output": {"peak": 8.0, "offpeak": 4.0},
    },
    "peak_windows": ["09:00-12:00", "14:00-18:00"],
    "peak_weekdays_only": True,
    "holidays": [],
}


def _detail_path() -> str:
    return os.path.join(_ROOT, "data", "usage_detail.jsonl")


def _cfg(cfg: dict | None) -> dict:
    p = ((cfg or {}).get("pricing") or {})
    out = json.loads(json.dumps(DEFAULTS))
    for k, v in p.items():
        if k == "per_million" and isinstance(v, dict):
            for kk, vv in v.items():
                out["per_million"].setdefault(kk, {}).update(vv or {})
        else:
            out[k] = v
    return out


def _parse_hm(s: str) -> tuple[int, int]:
    a, b = s.split("-")
    h1, m1 = a.strip().split(":")
    h2, m2 = b.strip().split(":")
    return (int(h1) * 60 + int(m1), int(h2) * 60 + int(m2))


def is_peak(ts: float | None = None, cfg: dict | None = None) -> bool:
    """是否高峰时段（北京时间，工作日，非节假日）。"""
    c = _cfg(cfg)
    t = time.localtime(ts or time.time())
    if bool(c.get("peak_weekdays_only", True)) and t.tm_wday >= 5:
        return False
    day = time.strftime("%Y-%m-%d", t)
    if day in (c.get("holidays") or []):
        return False
    cur = t.tm_hour * 60 + t.tm_min
    for w in (c.get("peak_windows") or []):
        try:
            a, b = _parse_hm(str(w))
        except Exception:  
            continue
        if a <= cur < b:
            return True
    return False


def estimate(prompt: int, cached: int, completion: int,
             ts: float | None = None, cfg: dict | None = None) -> dict:
    """按 token 数估算一次调用费用（元）。"""
    c = _cfg(cfg)
    prompt = max(0, int(prompt or 0))
    cached = max(0, min(int(cached or 0), prompt))
    completion = max(0, int(completion or 0))
    miss = prompt - cached
    peak = is_peak(ts, cfg)
    key = "peak" if peak else "offpeak"
    pm = c.get("per_million") or {}
    rc = float((pm.get("input_cached") or {}).get(key, 0))
    rm = float((pm.get("input_miss") or {}).get(key, 0))
    ro = float((pm.get("output") or {}).get(key, 0))
    cost = (cached * rc + miss * rm + completion * ro) / 1_000_000
    return {"prompt": prompt, "cached": cached, "miss": miss,
            "completion": completion, "peak": peak,
            "cost": round(cost, 6), "currency": c.get("currency", "CNY")}


def record(kind: str, model: str, prompt: int, cached: int, completion: int,
           ts: float | None = None, cfg: dict | None = None) -> dict:
    """记录一次调用明细（聊天 kind=chat，后台任务 kind=task）。"""
    e = estimate(prompt, cached, completion, ts=ts, cfg=cfg)
    row = {"ts": int(ts or time.time()), "kind": kind, "model": model, **e}
    try:
        p = _detail_path()
        os.makedirs(os.path.dirname(p), exist_ok=True)
        line = json.dumps(row, ensure_ascii=False)
        with _LOCK:
            with open(p, "a", encoding="utf-8") as f:
                f.write(line + "\n")
            if os.path.getsize(p) > 4 * 1024 * 1024:
                with open(p, encoding="utf-8") as f:
                    lines = f.readlines()[-5000:]
                with open(p, "w", encoding="utf-8") as f:
                    f.writelines(lines)
    except Exception:  
        pass
    return row


def recent(days: int = 30) -> list[dict]:
    since = time.time() - max(1, days) * 86400
    out = []
    try:
        with open(_detail_path(), encoding="utf-8") as f:
            for ln in f:
                try:
                    r = json.loads(ln)
                except Exception:  
                    continue
                if int(r.get("ts") or 0) >= since:
                    out.append(r)
    except OSError:
        return []
    return out


def summary(days: int = 30) -> dict:
    rows = recent(days)
    kind = {}
    for r in rows:
        k = r.get("kind") or "chat"
        d = kind.setdefault(k, {"calls": 0, "prompt": 0, "cached": 0, "miss": 0,
                                "completion": 0, "cost": 0.0})
        d["calls"] += 1
        for f in ("prompt", "cached", "miss", "completion"):
            d[f] += int(r.get(f) or 0)
        d["cost"] += float(r.get("cost") or 0)
    today = time.strftime("%Y-%m-%d")
    today_cost = sum(float(r.get("cost") or 0) for r in rows
                     if time.strftime("%Y-%m-%d", time.localtime(int(r.get("ts") or 0))) == today)
    total = sum(d["cost"] for d in kind.values())
    return {"days": days, "rows": len(rows), "by_kind": kind,
            "today_cost": round(today_cost, 6), "total_cost": round(total, 6)}


def fmt(cost: float) -> str:
    """金额格式化：小于 0.01 元也给出可读值。"""
    c = float(cost or 0)
    if c >= 1:
        return f"¥{c:.2f}"
    if c >= 0.01:
        return f"¥{c:.3f}"
    return f"¥{c:.4f}"


def legacy() -> dict:
    """历史（v2.8 之前）只有总量、没有缓存拆分，单独展示，避免与明细重复计费。"""
    try:
        with open(os.path.join(_ROOT, "data", "llm_usage.json"), encoding="utf-8") as f:
            data = json.load(f)
    except Exception:  
        return {}
    out = {}
    for day, d in data.items():
        if not isinstance(d, dict):
            continue
        out[day] = {"calls": int(d.get("calls") or 0),
                    "prompt": int(d.get("prompt") or 0),
                    "completion": int(d.get("completion") or 0),
                    "cli": d.get("cli") or {}}
    return out
