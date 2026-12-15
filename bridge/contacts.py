# -*- coding: utf-8 -*-
"""bridge/contacts.py — 会话白名单（从 loop.py 抽出，S7 精简 D9-3）

只做一件事：把配置里的联系人整理成白名单，并**显式拒绝群聊**。
放在单独模块里，是为了让 loop.py 守住 850 行红线，也方便单独测。
"""
from __future__ import annotations

import logging

LOG = logging.getLogger("contacts")



_MODE_TYPE_MAP = {
    "chat": "chat", "chat_only": "chat", "full": "chat",
    "roleplay": "roleplay", "rp": "roleplay",
    "business": "business", "biz": "business",
}


def _normalize_mode_type(c: dict) -> None:
    """把 config 的 `mode` 归一成运行期认的 `mode_type`（2026-12-09 B2 审核发现）。

    实测：所有联系人的 mode_type 都是 None —— 配置里写的是 `mode: chat_only/full`，
    而 RelationRuntime.mode_type() 只认 `mode_type`，于是每个会话都回落到全局
    relation.mode，按会话分模式（chat/roleplay/business）从未生效。
    """
    mt = str(c.get("mode_type") or "").strip().lower()
    if not mt:
        mt = _MODE_TYPE_MAP.get(str(c.get("mode") or "").strip().lower(), "chat")
    c["mode_type"] = mt if mt in ("chat", "roleplay", "business") else "chat"

def load_contacts(cfg: dict) -> list[dict]:
    """构建会话白名单。兼容旧的单会话配置（target_wxid）。

    ⚠️ 必须保留 `relation` 字段——它决定该联系人的起点亲密度、语气与下限。
       （曾因这里只挑了三个字段，导致配置里的 relation 被丢弃、
        所有人回落成默认的「刚认识」。）
    """
    w = cfg.get("wechat", {}) or {}
    default_rel = (((cfg.get("persona", {}) or {}).get("default_relation"))
                   or "acquaintance")
    contacts = w.get("contacts") or []
    if not contacts and w.get("target_wxid"):
        contacts = [{"wxid": w["target_wxid"],
                     "name": w.get("send_name") or w.get("target_display") or w["target_wxid"],
                     "mode": "full"}]
    out = []
    group_out = []
    
    groups = w.get("groups") or {}
    if bool(groups.get("enabled")):
        for g in (groups.get("allow") or []):
            cid = str(g.get("chatroom") or g.get("wxid") or "").strip()
            if not cid.endswith("@chatroom"):
                continue
            group_out.append({
                "wxid": cid,
                "name": g.get("name") or g.get("alias") or cid,
                "mode": "chat_only",                 
                "relation": g.get("relation") or "friend",
                "is_group": True,
                "require_mention": bool(groups.get("require_mention", True)),
                
                "max_replies_per_hour": int(
                    g.get("max_replies_per_hour",
                          groups.get("max_replies_per_hour", 10)) or 10),
                "mention_names": list(g.get("mention_names") or []),
                
                
                
                "reply_mode": str(g.get("reply_mode") or
                                  ("mention_only" if groups.get("require_mention", True) else "auto")),
                "keywords": list(g.get("keywords") or []),
                "business_hours": str(g.get("business_hours") or ""),
            })
    for c in contacts:
        if not c.get("wxid"):
            continue
        
        
        if str(c["wxid"]).endswith("@chatroom"):
            LOG.warning("跳过群聊白名单项：%s（v3 不支持群聊）", c["wxid"])
            continue
        out.append({
            "wxid": c["wxid"],
            "name": c.get("name") or c.get("wxid"),
            "mode": c.get("mode", "chat_only"),
            "relation": c.get("relation") or default_rel,
            
            "proactive": bool(c.get("proactive", False)),
        })
    out.extend(group_out)          
    for _c in out:
        _normalize_mode_type(_c)
    return out

def resolve_alias_to_wxid(cfg: dict) -> list[dict]:
    """把配置里写的"微信号/别名"解析成内部 wxid（2026-12-09 事故根治）。

    事故：接入新联系人时写了微信号 `_Psc000`，而微信内部 chat_id 是
    内部 wxid（省略，示例不写实际值）；轮询/读取按 wxid 精确匹配 → 一条都取不到 →
    助手收不到消息、也回不了，用户看到"发了但查不到"。
    这里在启动时用只读副本的 search_contact 做一次解析，解析不到就原样保留。
    """
    fixed = []
    try:
        from bridge.reader import ReplicaReader
        rd = ReplicaReader(self_wxid=str((cfg.get("wechat") or {}).get("self_wxid") or ""))
        db = getattr(rd, "db", None)
    except Exception:  
        return fixed
    if db is None or not hasattr(db, "search_contact"):
        return fixed
    for c in ((cfg.get("wechat") or {}).get("contacts") or []):
        wid = str(c.get("wxid") or "").strip()
        if not wid or wid.startswith("wxid_") or wid.endswith("@chatroom"):
            continue
        try:
            hit = db.search_contact(wid) or []
        except Exception:  
            continue
        for h in hit:
            u = str(h.get("username") or "")
            if u.startswith("wxid_"):
                c["wxid"] = u
                if not c.get("alias"):
                    c["alias"] = wid
                fixed.append({"name": c.get("name"), "from": wid, "to": u})
                break
    return fixed
