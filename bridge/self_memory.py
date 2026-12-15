# -*- coding: utf-8 -*-
"""bridge.self_memory — 跨会话"自我发言"共享（B-2 方案）

背景（2026-11-13 一次会话审查）：
    同一人格绑定了群聊与私聊，但记忆按 chat_id 隔离。群里的出站
    某句发言在私聊完全不记得，被追问时甚至断言「我没说过」。

边界（用户批准的 B-2）：
    **只共享该人格自己的出站发言**，不共享任何入站（他人发言）。
    这样能认出"这句话是我说的"，又不会把群友的私事带进私聊。

启用条件：
    persona.profiles.<profile>.allowed_chats 存在，且数量 ≤3；
    share_self_utterances 显式 false 时不启用。
"""
from __future__ import annotations

import re
import time


_SKIP_PREFIX = ("【", "[", "<msg", "<?xml")


_CHALLENGE = re.compile(r"(群里|说过|是不是你|你说过|你之前说|你昨天|截图|你不是说)")


def is_challenge(text: str) -> bool:
    return bool(_CHALLENGE.search(str(text or "")))


def _profile_cfg(cfg: dict, profile: str) -> dict:
    return (((cfg or {}).get("persona") or {}).get("profiles") or {}).get(profile) or {}


def chats_for(cfg: dict, profile: str) -> list[str]:
    """该人格允许的会话列表；不满足共享条件返回空。"""
    p = _profile_cfg(cfg, profile)
    if p.get("share_self_utterances") is False:
        return []
    chats = [str(x).strip() for x in (p.get("allowed_chats") or []) if str(x).strip()]
    if not chats or len(chats) > 3:
        return []
    return chats


def _name_of(cfg: dict, chat_id: str) -> str:
    w = (cfg or {}).get("wechat") or {}
    for g in ((w.get("groups") or {}).get("allow") or []):
        if str(g.get("chatroom") or g.get("wxid") or "") == chat_id:
            return str(g.get("name") or "")
    for c in (w.get("contacts") or []):
        if str(c.get("wxid") or "") == chat_id:
            return str(c.get("name") or "")
    return "另一个会话"


def _bigrams(text: str) -> set[str]:
    t = "".join(str(text or "").split())
    return {t[i:i + 2] for i in range(len(t) - 1)} if len(t) >= 2 else set()


def score(query: str, text: str) -> int:
    """查询与发言的字符 bigram 重叠数；用于相关度排序。"""
    q = _bigrams(query)
    if not q:
        return 0
    return len(q & _bigrams(text))


def is_public_target(cfg: dict, chat_id: str) -> bool:
    """该会话是否属于「有第三方在场」的公开场景（群聊 / 商家）。

    ★ v6.5.2（P0-02）：跨会话共享原来只按 `allowed_chats` 白名单取，不看目标
      是群还是私聊。实测：把某群和某私聊加进同一人格的共享名单后，群提示里
      出现了另一个私聊中助手提到的私有项目编号——实际发送取决于模型，但
      风险在**进入模型请求**那一刻就已成立。
    """
    cid = str(chat_id or "")
    if not cid:
        return False
    if cid.endswith("@chatroom"):
        return True
    try:
        from bridge import persona_v4_store as _v4
        return bool(_v4.is_business_chat(cid, cfg))
    except Exception:  
        return False


def recent(store, cfg: dict, profile: str, *, exclude_chat: str = "",
           limit: int = 8, days: int = 7, scan: int = 60,
           query: str = "", target_chat: str = "") -> list[dict]:
    """取该人格在**其他会话**说过的话（只出站）。

    query 非空时按相关度优先、时间次之；否则按时间倒序。

    ★ v6.5.2（P0-02）：`target_chat` 是**要发往哪个会话**。目标是群聊或商家
      会话时（有第三方在场），默认**不共享任何私聊内容**；要开必须在人格配置里
      显式写 `share_to_public: true`，那时也只共享来自同样公开场景的发言。
      私聊目标不受影响，仍按 `allowed_chats` 白名单共享。
    """
    chats = [c for c in chats_for(cfg, profile) if c != exclude_chat]
    if not chats or store is None:
        return []
    if target_chat and is_public_target(cfg, target_chat):
        p = _profile_cfg(cfg, profile)
        if p.get("share_to_public") is not True:
            return []                       
        chats = [c for c in chats if is_public_target(cfg, c)]
    since = int(time.time()) - max(1, int(days)) * 86400
    q = ("SELECT chat_id,content,ts FROM messages"
         " WHERE direction='out' AND dup_of IS NULL"
         f" AND chat_id IN ({','.join('?' for _ in chats)})"
         " AND ts>=? ORDER BY ts DESC LIMIT ?")
    try:
        rows = store.conn.execute(q, (*chats, since, max(1, int(scan)))).fetchall()
    except Exception:  
        return []
    out: list[dict] = []
    seen: set[str] = set()
    for r in rows:
        c = str(r["content"] if hasattr(r, "keys") else r[1] or "").strip()
        cid = str(r["chat_id"] if hasattr(r, "keys") else r[0] or "")
        ts = int(r["ts"] if hasattr(r, "keys") else r[2] or 0)
        
        if not c or len(c) < 5 or len(c) > 80:
            continue
        if any(k in c for k in ("打不开", "看不到", "看不清", "没取到", "读不到")):
            continue
        if c.startswith(_SKIP_PREFIX) or "\n" in c:
            continue
        if c in seen:
            continue
        seen.add(c)
        out.append({"chat_id": cid, "content": c, "ts": ts})
    if query:
        
        out.sort(key=lambda x: (-score(query, x["content"]), -int(x["ts"])))
    return out[:max(1, int(limit))]


def render(utts: list[dict], cfg: dict) -> str:
    """渲染成提示词块；不暴露他人发言，只列自己的原话。"""
    if not utts:
        return ""
    lines = ["【你最近在别的会话说过的话】（同一个人格，只用于保持一致；"
             "对方没提就不要主动说，也不要说“我在别的群说过”这种解释）"]
    for u in utts:
        t = time.strftime("%m-%d %H:%M", time.localtime(int(u.get("ts") or 0)))
        who = _name_of(cfg, str(u.get("chat_id") or ""))
        lines.append(f"- {t} 在「{who}」你说过：{u.get('content')}")
    return "\n".join(lines)

_CHALLENGE_PROMPT = """判断对方这句话，是否在**质疑某句话是不是你说的**（归属质疑）。只输出 JSON。
{{"challenge": false}}

true：对方在问"这话是你说过的吗""你什么时候说过""这不像你说的""你昨天不是说过…"，
      或要求你解释/承认自己说过的某句话。
false：只是普通提到"说"这个字（例如"我说过了""你说得对"），或与归属无关的闲聊。
拿不准判 false（宁可不钉核对结果）。

【这句话】
{text}"""


def is_challenge_llm(llm, text: str) -> bool | None:
    """LLM 判定是否"质疑发言归属"（2026-12-09 P1-09：不再用关键词决定行为）。

    返回 True/False；LLM 不可用返回 None（调用方回落到词表，仅作兜底并留审计）。
    """
    q = str(text or "").strip()
    if not q:
        return None
    try:
        cli = llm if (llm is not None and hasattr(llm, "chat_json")) else None
        if cli is None:
            return None
        d = cli.chat_json([{"role": "user",
                            "content": _CHALLENGE_PROMPT.format(text=q[:400])}],
                          max_tokens=120, temperature=0.0)
        if not isinstance(d, dict) or d.get("_parse_error"):
            return None
        return bool(d.get("challenge"))
    except Exception:  
        return None
