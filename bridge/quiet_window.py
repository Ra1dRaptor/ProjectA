# -*- coding: utf-8 -*-
"""静默时段统一判定（分钟级）。

★ v4.8.0：原先 `proactive._parse_quiet` 丢掉分钟（"23:30-07:30" → (23,7)），
`growth._in_quiet` 用字符串双端闭区间，两者在 07:00 整点就分叉；解析失败一个
默认静默、一个默认不静默。抽成单一实现，避免"绝不打扰"被静默放行。

口径（刻意明确）：
  · 分钟级精度；
  · 起点闭、终点开（[a, b)），与整天 24h 不重叠；
  · 跨午夜（a > b）时拆成 [a,24:00) ∪ [00:00,b)；
  · 解析失败 fail-closed = 视为静默（宁可不发，不打扰）。
"""
from __future__ import annotations


def _to_minutes(s: str) -> int | None:
    try:
        a, b = str(s).strip().split(":")
        h, m = int(a), int(b)
        if not (0 <= h <= 23 and 0 <= m <= 59):
            return None
        return h * 60 + m
    except Exception:  
        return None


def parse_window(quiet: str) -> tuple[int, int, bool]:
    """返回 (start_min, end_min, valid)。invalid 时调用方应 fail-closed。"""
    try:
        a, b = str(quiet or "").split("-", 1)
        x, y = _to_minutes(a), _to_minutes(b)
        if x is None or y is None:
            return 0, 0, False
        return x, y, True
    except Exception:  
        return 0, 0, False


def in_quiet(hhmm_or_hour, quiet: str) -> bool:
    """判断当前是否在静默时段。

    hhmm_or_hour: "HH:MM" 字符串，或 0–23 的整数小时（按 :00 处理）。
    """
    x, y, valid = parse_window(quiet)
    if not valid:
        return True      
    if isinstance(hhmm_or_hour, str) and ":" in hhmm_or_hour:
        now = _to_minutes(hhmm_or_hour)
        if now is None:
            return True
    else:
        try:
            now = int(hhmm_or_hour) * 60
        except Exception:  
            return True
    if x <= y:
        return x <= now < y
    return now >= x or now < y
