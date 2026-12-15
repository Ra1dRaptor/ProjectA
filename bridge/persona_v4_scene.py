# -*- coding: utf-8 -*-
"""bridge.persona_v4_scene — V4 场景导演（LLM，单角色一对一）

输入当前场景 + 用户/回复；输出下一 beat、目标状态、场景摘要/结束。
失败不猜；由调用方回退到轻量 beat 推进。
"""
from __future__ import annotations

import json
import logging

LOG = logging.getLogger("v4scene")

_PROMPT = """你是单角色一对一场景导演。只输出 JSON，不要解释。
根据【当前场景】和【本轮对话】，判断场景是否推进、目标是否完成/受阻、是否结束。
按语义判断，不要依赖固定关键词。

【当前场景】
{scene}

【用户】
{user}

【角色回复】
{reply}

输出：
{{"beat_index": 0, "goal_status": "active|done|blocked", "ended": false,
  "summary": "最多80字，概括本轮发生的事；没有推进可为空",
  "reason": "20字内"}}
"""


def direct(llm, store, chat_id: str, user_text: str, reply: str) -> dict:
    from bridge import persona_v4_store as v4s
    scene = v4s.get_scene(store, chat_id)
    if not scene or not llm:
        return {}
    try:
        d = llm.chat_json(
            [{"role": "user", "content": _PROMPT.format(
                scene=json.dumps(scene, ensure_ascii=False)[:3000],
                user=(user_text or "")[:800], reply=(reply or "")[:1600])}],
            max_tokens=260, temperature=0.1, thinking="disabled")
    except Exception as e:  
        LOG.debug("场景导演失败: %r", e)
        return {}
    if not isinstance(d, dict) or d.get("_parse_error"):
        return {}
    out = {}
    try:
        beats = scene.get("beats") or []
        idx = int(d.get("beat_index"))
        if beats:
            idx = max(0, min(len(beats) - 1, idx))
            out["beat_index"] = idx
    except Exception:  
        pass
    gs = str(d.get("goal_status") or "active").lower()
    if gs not in ("active", "done", "blocked"):
        gs = "active"
    out["goal_status"] = gs
    out["ended"] = bool(d.get("ended"))
    out["summary"] = str(d.get("summary") or "")[:300]
    out["turns"] = int(scene.get("turns") or 0) + 1
    try:
        merged = dict(scene)
        merged.update(out)
        store.set_state("v4:scene:" + str(chat_id), merged)
        if out.get("ended") and out.get("summary"):
            store.audit("v4_scene_end", f"{chat_id} {out['summary'][:120]}")
        return out
    except Exception:  
        return {}
