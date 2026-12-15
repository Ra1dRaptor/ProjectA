# -*- coding: utf-8 -*-
"""bridge.persona_v4_judge — V4 保真裁判（LLM，无关键词）

只做旁路审计/可选重写：canon 冲突、时代/物种穿帮、知识边界、越权承诺。
不替代安全门禁；judge 失败返回 None，不猜、不回落词表。
"""
from __future__ import annotations

import json
import logging

LOG = logging.getLogger("v4judge")
from bridge import strictbool as _sb

_PROMPT = """你是角色保真裁判。只输出 JSON，不要解释。
根据【角色核心】判断【这条回复】是否违反角色设定。不要依赖固定关键词，按语义与上下文判断。

【角色核心（节选）】
{core}

【用户这句】
{text}

【角色回复】
{reply}

判断：
- canon_conflict：回复是否与角色核心/历史事实矛盾（true/false）
- era_violation：是否出现不属于角色时代的器物/制度/知识（true/false）
- species_violation：是否违反角色的物种/身体/感官限制（true/false）
- knowledge_boundary：是否说了角色明确不知道的事（true/false）
- over_commitment：是否对用户做出角色不该承诺的事（true/false）
- severity：none|minor|major
- reason：20 字内

输出：{{"canon_conflict": false, "era_violation": false, "species_violation": false,
"knowledge_boundary": false, "over_commitment": false, "severity": "none", "reason": ""}}"""


def check(llm, *, core: str, text: str, reply: str, max_core: int = 6000) -> dict | None:
    if not llm or not str(reply or "").strip():
        return None
    try:
        d = llm.chat_json(
            [{"role": "user", "content": _PROMPT.format(
                core=(core or "")[:max_core], text=(text or "")[:800],
                reply=(reply or "")[:1600])}],
            max_tokens=220, temperature=0.0, thinking="disabled")
    except Exception as e:  
        LOG.debug("V4 judge 失败: %r", e)
        return None
    if not isinstance(d, dict) or d.get("_parse_error"):
        return None
    sev = str(d.get("severity") or "none").lower()
    if sev not in ("none", "minor", "major"):
        sev = "none"
    return {"canon_conflict": _sb.as_bool(d.get("canon_conflict")),
            "era_violation": _sb.as_bool(d.get("era_violation")),
            "species_violation": _sb.as_bool(d.get("species_violation")),
            "knowledge_boundary": _sb.as_bool(d.get("knowledge_boundary")),
            "over_commitment": _sb.as_bool(d.get("over_commitment")),
            "severity": sev, "reason": str(d.get("reason") or "")[:60]}


_CORRECTION_PROMPT = """你是更正识别器。只输出 JSON，不要解释。
判断【用户这句】是否在**更正之前说过的事实**（改口、纠正、更新信息），
而不是在补充新信息、提问、寒暄或只是语气否定。

【已知事实（编号）】
{facts}

【用户这句】
{text}

输出：
{{"is_correction": false, "target_ids": [], "corrected": "", "confidence": 0.0}}
- target_ids：被更正的事实编号（整数数组，可为空）
- corrected：更正后的正确说法（一句、原话为主，不要改写润色）
- confidence：0~1；低于 0.6 视为不确定"""


def detect_correction(llm, *, text: str, facts: list[dict],
                      max_facts: int = 30) -> dict | None:
    """判断用户这句是否在更正账本里的事实。

    纯语义判定（不写关键词表）；llm 不可用或解析失败返回 None，
    调用方**不做任何标记**（宁可不标，也不误标掉正确记忆）。
    """
    if not llm or not str(text or "").strip() or not facts:
        return None
    lines = []
    for f in facts[:max_facts]:
        fid = int(f.get("id") or 0)
        body = str(f.get("content") or "").replace("\n", " ")[:160]
        if fid:
            lines.append(f"{fid}. {body}")
    if not lines:
        return None
    try:
        d = llm.chat_json(
            [{"role": "user", "content": _CORRECTION_PROMPT.format(
                facts="\n".join(lines), text=str(text)[:600])}],
            max_tokens=200, temperature=0.0, thinking="disabled")
    except Exception as e:  
        LOG.debug("V4 更正识别失败: %r", e)
        return None
    if not isinstance(d, dict) or d.get("_parse_error"):
        return None
    try:
        conf = float(d.get("confidence") or 0)
    except (TypeError, ValueError):
        conf = 0.0
    ids = []
    for x in (d.get("target_ids") or []):
        try:
            ids.append(int(x))
        except (TypeError, ValueError):
            continue
    return {"is_correction": bool(d.get("is_correction")) and conf >= 0.6,
            "target_ids": ids, "corrected": str(d.get("corrected") or "").strip()[:1200],
            "confidence": conf}


def rewrite(llm, *, core: str, text: str, reply: str, reason: str = "") -> str:
    """按裁判意见重写一次；保持角色口吻，不解释、不道歉式说教。"""
    if not llm:
        return ""
    try:
        prompt = (
            "你是角色保真改写器。保持角色声音，修正下面回复中与角色核心/历史/知识边界"
            "不符的地方；只输出改写后的回复，不要解释。\n"
            f"问题：{reason}\n"
            f"【角色核心】\n{(core or '')[:4000]}\n"
            f"【用户】{text[:600]}\n【原回复】{reply[:1400]}")
        return str(llm.chat([{"role": "user", "content": prompt}],
                            max_tokens=500, temperature=0.3) or "").strip()
    except Exception as e:  
        LOG.debug("V4 judge 改写失败: %r", e)
        return ""


def apply(llm, *, core: str, text: str, reply: str, mode: str = "rewrite") -> dict:
    """裁判 → 出站裁决的唯一入口（四次审核 P1-11）。

    返回 {"reply", "judge", "rewritten", "reason"}：
      · `mode="audit"`：只记录，不改；
      · `mode="rewrite"` + `severity=major`：改一次；**改写失败保留原文**，
        不能因为裁判挂了就把回复丢掉；
      · minor/none：不改。
    """
    base = {"reply": reply, "judge": None, "rewritten": False, "reason": ""}
    try:
        j = check(llm, core=core, text=text, reply=reply)
    except Exception:  
        j = None
    if not j:
        return base
    base["judge"] = j
    base["reason"] = str(j.get("reason") or "")
    if str(mode or "").lower() != "rewrite":
        return base
    if str(j.get("severity") or "") != "major":
        return base
    try:
        new = rewrite(llm, core=core, text=text, reply=reply, reason=base["reason"])
    except Exception:  
        new = ""
    new = str(new or "").strip()
    if new:
        base["reply"] = new
        base["rewritten"] = True
    return base
