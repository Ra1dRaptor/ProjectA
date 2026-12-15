# -*- coding: utf-8 -*-
"""bridge/micro_adjust.py — 五维微调的幅度钳制（v3 S3）

只钳制**单轮**变化量，不改 state_engine 内部演化（用户 2026-10-27 决策 2A）。
单独成模块的原因：loop.py 有 850 行红线（v2.5.0 D9-3），这类新逻辑不该继续往主循环里堆。
"""
from __future__ import annotations

import logging

LOG = logging.getLogger("micoadj")

MAX_REL_STEP = 3.0      
MAX_EMO_STEP = 0.05     


def clamp(se, chat_id: str, before_r: dict, before_e: dict) -> None:
    """把这一轮的关系/情绪变化压到阈值内；地板仍由 state_engine 保证。"""
    try:
        after = se.relationship(chat_id)
        d = float(after.get("intimacy") or 0) - float(before_r.get("intimacy") or 0)
        if abs(d) > MAX_REL_STEP:
            capped = float(before_r.get("intimacy") or 0) + (
                MAX_REL_STEP if d > 0 else -MAX_REL_STEP)
            after["intimacy"] = se._apply_intimacy_floor(chat_id, capped)
            se.store.set_state(se._rkey(chat_id), after)
            LOG.info("🎚 微调钳制：亲密度单轮 %+.1f → %+.1f", d,
                     after["intimacy"] - float(before_r.get("intimacy") or 0))
    except Exception as e:  
        LOG.debug("亲密度钳制失败: %r", e)
    try:
        after_e = se.emotion(chat_id)
        de = float(after_e.get("valence") or 0) - float(before_e.get("valence") or 0)
        if abs(de) > MAX_EMO_STEP:
            after_e["valence"] = float(before_e.get("valence") or 0) + (
                MAX_EMO_STEP if de > 0 else -MAX_EMO_STEP)
            after_e["mood"] = se.mood_label(after_e["valence"], after_e.get("arousal") or 0.5)
            se.store.set_state(se._ekey(chat_id), after_e)
            LOG.info("🎚 微调钳制：情绪单轮 %+.2f → %+.2f", de,
                     MAX_EMO_STEP if de > 0 else -MAX_EMO_STEP)
    except Exception as e:  
        LOG.debug("情绪钳制失败: %r", e)
