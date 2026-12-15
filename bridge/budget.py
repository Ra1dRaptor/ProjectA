# -*- coding: utf-8 -*-
"""bridge.budget — 每月 token 用量上限（v4 基础版）

只做“看得见、拦得住”：
  · 读 data/llm_usage.json（按天累计的 prompt/completion）；
  · 超过月度 token 上限后，停掉**可选花钱功能**（联网检索、评估器），聊天本体不拦；
  · 不猜人民币单价——不同中转/本地模型价格不同，硬算会误导。
"""
from __future__ import annotations

import json
import logging
import os
import time

LOG = logging.getLogger("budget")
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PATH = os.path.join(ROOT, "data", "llm_usage.json")


def month_used() -> int | None:
    """本月用量；返回 None 表示账本存在但不可读/损坏（与"新装零用量"区分）。
    ★ F-080：账本故障不能当零用量放行可选花费。文件不存在才是合法的 0。
    """
    if not os.path.exists(PATH):
        return 0
    try:
        with open(PATH, encoding="utf-8") as f:
            d = json.load(f)
    except Exception:  
        return None
    if not isinstance(d, dict):
        return None                      
    prefix = time.strftime("%Y-%m")
    total = 0
    for day, row in d.items():
        if str(day).startswith(prefix) and isinstance(row, dict):
            try:
                total += int(row.get("total") or 0)
            except (TypeError, ValueError):
                return None              
    return total


def status(cfg: dict) -> dict:
    b = (cfg.get("budget") or {})
    cap = int(b.get("monthly_tokens") or 0)
    used = month_used()
    unreadable = (used is None)
    if unreadable:
        used = 0
    ratio = (used / cap) if cap > 0 else 0.0
    
    return {"enabled": bool(b.get("enabled", False)), "cap": cap,
            "used": used, "ratio": round(ratio, 3), "unreadable": unreadable,
            "over": bool(unreadable or (cap > 0 and used >= cap))}


def over(cfg: dict) -> bool:
    st = status(cfg)
    return bool(st["enabled"] and st["over"])
