# -*- coding: utf-8 -*-
"""bridge.attribution_review — 归属语义校对（提示词驱动，不维护名词表）

原实现用固定词表替换“我妈/我家”，名词覆盖不全且会误伤。这里改为：
主提示词给通用归属原则；生成后再让 LLM 做一次最小改写的语义校对。
"""
from __future__ import annotations

import logging

LOG = logging.getLogger("attribution")

SYSTEM = """你是聊天回复的“归属校对器”。只做一件事：
检查草稿有没有把“谁的经历、关系、物品、住处、身份”写到错的人身上。

规则：
1. 只修归属错误；语气、长度、内容、标点都不要改。
2. 对方说的是“我的/我家/我妈…”，草稿却写成“我的/我家/我妈…”，改成“你的/你家/你妈…”。
3. 对方说的是“他/她/某人的…”，草稿却写成第一人称，改成“他/她的…”或“对方的…”。
4. **反向也要查**：草稿把“我（你本人）的经历、职业、习惯、爱好、关系、宠物、住处”
   写成“你的/你也/你以前/你平时…”，而对方**没有**在对话里说过自己有 → 
   改回第一人称，或改成询问（“你平时…吗”）。
   判断依据是这段对话里谁说的，不是你的常识。
5. 如果草稿本来就是正确的，原样返回。
6. 不确定时不要猜，保留原句。
7. 你没有任何固定名词表；按语义判断，不要只匹配关键词。

只输出 JSON，不要解释：
{"ok": true/false, "text": "校对后的完整草稿"}"""


def review(client, user_text: str, draft: str, *, max_tokens: int = 800) -> tuple[str, bool]:
    """返回 (最终文本, 是否修改)。失败时原样返回草稿，绝不阻断回复。"""
    d = str(draft or "").strip()
    u = str(user_text or "").strip()
    if not d or not u or client is None:
        return d, False
    try:
        out = client.chat_json([
            {"role": "system", "content": SYSTEM},
            {"role": "user", "content":
             f"对方原话：\n{u[:1500]}\n\n你的草稿：\n{d[:1500]}"},
        ], max_tokens=max_tokens, temperature=0.1, thinking="disabled")
        if not isinstance(out, dict) or out.get("_parse_error"):
            return d, False
        fixed = str(out.get("text") or "").strip()
        if out.get("ok") is True or not fixed:
            return d, False
        return fixed, fixed != d
    except Exception as e:  
        LOG.debug("归属校对失败（保留原稿）: %r", e)
        return d, False

CHECK_SYSTEM = """你在做“事实归属”判定，只判断一件事：
草稿有没有把“我的身份/经历”说成“对方的”，而对方在对话里没有说过自己有。

我的身份/经历：
{self_facts}

判断标准：
- 只依据对话原文和上面的“我的身份/经历”，不要用常识补。
- 对方明确说过自己有类似经历 → 不算违规。
- 草稿用“你/你也/你以前/你平时”把上面某一项套给对方 → 违规。
- 只要草稿用“你/你以前/你也/你平时”描述上面某一项经历，**即使语气是玩笑，也算违规**。
- 只有“你平时…吗”这种纯提问、没有替对方断言，才算不违规。

只输出 JSON：{{"violation": true/false, "evidence": "草稿原句", "reason": "一句话"}}"""


def check_reverse(client, user_text: str, draft: str, self_facts: str, *,
                  max_tokens: int = 400) -> dict:
    """判定反向归属。只有收到明确布尔结论才返回 decided。"""
    d = str(draft or "").strip()
    u = str(user_text or "").strip()
    f = str(self_facts or "").strip()
    if not d or not u or not f or client is None:
        return {"status": "inconclusive", "violation": None, "reason": "missing_input"}
    try:
        system = CHECK_SYSTEM.format(self_facts=f[:600])
    except (ValueError, KeyError, IndexError) as exc:
        LOG.error("反向归属模板构造失败: %s", type(exc).__name__)
        return {"status": "construction_failed", "violation": None, "reason": "invalid_template"}
    try:
        out = client.chat_json([
            {"role": "system", "content": system},
            {"role": "user", "content": f"对话原文：\n{u[:1200]}\n\n草稿：\n{d[:800]}"},
        ], max_tokens=max_tokens, temperature=0.0, thinking="disabled")
    except Exception as exc:  
        LOG.debug("反向归属判定调用失败: %s", type(exc).__name__)
        return {"status": "inconclusive", "violation": None, "reason": "model_error"}
    if (not isinstance(out, dict) or out.get("_parse_error")
            or not isinstance(out.get("violation"), bool)):
        return {"status": "inconclusive", "violation": None, "reason": "invalid_result"}
    return {**out, "status": "decided"}
