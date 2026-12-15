# -*- coding: utf-8 -*-
"""bridge.taboo — 人设禁区出站检查（v4.2.3）

背景（2026-11-10 实测）：用户直接问“以前是不是叫过别的名字”，模型回了旧名。
人设 `boundaries.never_say` 明写“不主动提 …；被问到也不细说”，
提示词里有【不碰的话题】但没有拦住。

本模块只做**出站兜底**：从 persona 读“不主动提/封闭话题/旧名”，
回复里出现就整条替换成不细说。不做语义判断，不猜。
"""
from __future__ import annotations

import re


def tokens_from_persona(persona: dict) -> set[str]:
    """从 persona dict 抽禁区词（与 proactive._persona_tokens 同口径）。"""
    toks: set[str] = set()
    p = persona or {}
    sk = p.get("self_knowledge") or {}
    for n in (sk.get("prior_names") or []):
        s = str(n).strip()
        if 2 <= len(s) <= 12:
            toks.add(s)
    b = p.get("boundaries") or {}
    for t in (b.get("topics_closed") or []):
        s = str(t).strip()
        if 2 <= len(s) <= 20:
            toks.add(s)
    for line in (b.get("never_say") or []):
        s = str(line)
        if "提" not in s:
            continue
        tail = s.split("提", 1)[1].lstrip("及：: ")
        for part in re.split(r"[、，,；;。]", tail):
            part = part.strip(" 　")
            if 2 <= len(part) <= 12 and "被问" not in part and "细说" not in part:
                toks.add(part)
    return toks


def find_leak(text: str, tokens: set[str]) -> str:
    """返回命中的第一个禁区词；没命中返回空串。"""
    low = (text or "").lower()
    for t in tokens:
        if t and t.lower() in low:
            return t
    return ""
