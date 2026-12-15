# -*- coding: utf-8 -*-
"""bridge.relation_runtime — 关系/情绪运行期分派（v5.0.0：按会话分模式）

背景：
    v3.0.4 把"按模式分派"集中到这里，但模式是**全局** `relation.mode`——
    切一次所有联系人都变，用户无法"A 用聊天、B 演角色、C 走商家"。
    v4.8.0 人工审核（REVIEW_mode_entry.md）把这条列为 P0-1：角色模式无用户入口。

v5.0.0 改为**按会话**：
    · 模式来源优先级：contacts[].mode_type（控制台可改）> 全局 relation.mode（默认）
    · mode_type: "chat"（好友）/ "roleplay"（角色）/ "business"（商家）
      —— business 在关系层等同 friend（关系照样积累），商家话术由 guards 负责
    · 角色模式的"故事时期"读 `rp:ctx:<aud>` 指针（修 P0-2：原先 brain 传静态
      `relation.period`，人设取最新分期、状态取指针分期，两套打架）

刻意不做的事（沿用 v3.0.4 决策）：
    · 不在角色模式下跑好友的微调钳制与评估器（键与语义都不同，混用会串味）；
    · 不把角色状态写进 friendship/emotion 键（隔离是设计红线）；
    · 缺 store 时显式报错，不静默退回好友。
"""
from __future__ import annotations

import logging

LOG = logging.getLogger("relation")


RELPY_MODES = ("friend", "roleplay")
CONTACT_MODES = ("chat", "roleplay", "business")


class RelationRuntime:
    """按会话解析模式，并分派 context_block / on_turn。"""

    def __init__(self, cfg: dict, store, state_engine, persona: dict | None = None, llm=None):
        self.cfg = cfg or {}
        self.llm = llm
        self.store = store
        self.state_engine = state_engine          
        r = (self.cfg.get("relation") or {})
        
        self.default_mode = str(r.get("mode") or "friend").strip().lower()
        if self.default_mode not in RELPY_MODES:
            raise ValueError(f"未知 relation.mode：{self.default_mode!r}（只允许 friend / roleplay）")
        self.period = str(r.get("period") or "").strip()   
        self.persona = persona
        self._rp = None

    
    def _contacts(self) -> list:
        """联系人列表在 `wechat.contacts`，不是顶层。

        ★ v5.0.0 修：初版写成 `cfg["contacts"]`，恒为 None → 所有会话都被判成
          chat 模式，控制台切了也不生效。端到端验证时实测发现。
        """
        return list(((self.cfg.get("wechat") or {}).get("contacts") or []))

    def contact(self, chat_id: str) -> dict:
        cid = str(chat_id or "")
        for c in self._contacts():
            if str(c.get("wxid") or "") == cid:
                return c
        return {}

    def mode_type(self, chat_id: str) -> str:
        """控制台语义的三选一：chat / roleplay / business。"""
        mt = str(self.contact(chat_id).get("mode_type") or "").strip().lower()
        if mt in CONTACT_MODES:
            return mt
        
        return "roleplay" if self.default_mode == "roleplay" else "chat"

    def mode_for(self, chat_id: str) -> str:
        """关系引擎维度：friend / roleplay（business 走 friend）。"""
        return "roleplay" if self.mode_type(chat_id) == "roleplay" else "friend"

    def is_roleplay_for(self, chat_id: str) -> bool:
        return self.mode_for(chat_id) == "roleplay"

    def period_for(self, chat_id: str) -> str:
        """角色模式的当前分期。

        ★ 修 P0-2：必须与 RoleplayEngine 的状态键同源（都读 `rp:ctx` 指针），
          否则人设取最新分期、状态取指针分期，用户在旧故事里看到新记忆。
        """
        if not self.is_roleplay_for(chat_id):
            return ""
        try:
            from bridge.persona_core import story as _story
            return str((_story.get_context(self.store, chat_id) or {}).get("period") or "")
        except Exception as e:  
            LOG.debug("读故事指针失败（回落全局分期）: %r", e)
            return self.period

    def run_for(self, chat_id: str) -> str:
        if not self.is_roleplay_for(chat_id):
            return "main"
        try:
            from bridge.persona_core import story as _story
            return str((_story.get_context(self.store, chat_id) or {}).get("run") or "main")
        except Exception:  
            return "main"

    def alter_for(self, chat_id: str) -> str:
        """当前副格 id（无副格返回空串）。**V4 账本按它分柜**。

        ★ v6.5.14（第三次全盘审核 P0-03 / V4 专项 v02）：
          原来 V4 scope 只有 `rp:<period>:<run>`，副格不进键 —— 切到副格后
          读的还是主格账本，于是副格说出了主格私聊里、从没对它说过的事。
          副格必须有独立柜子，切回主格再读回自己的。
        """
        if not self.is_roleplay_for(chat_id):
            return ""
        try:
            from bridge.persona_core import alter as _al
            return str(_al.current(self.store, chat_id) or "")
        except Exception:  
            return ""

    def has_any_roleplay(self) -> bool:
        if self.default_mode == "roleplay":
            return True
        return any(str(c.get("mode_type") or "").lower() == "roleplay"
                   for c in self._contacts())

    @property
    def rp(self):
        """懒加载角色引擎：一个角色联系人都没有时不构造，省内存。"""
        if self._rp is None and self.has_any_roleplay():
            from bridge.persona_core.relation import RoleplayEngine
            if self.store is None:
                raise RuntimeError("roleplay 模式需要 store（状态键 rp:*）")
            self._rp = RoleplayEngine(self.store, cfg=self.cfg, persona=self.persona)
        return self._rp

    @property
    def is_roleplay(self) -> bool:
        """全局是否可能进角色模式（兼容旧调用；新代码请用 is_roleplay_for(chat_id)）。"""
        return self.has_any_roleplay()

    
    def context_block(self, chat_id: str) -> str:
        if self.is_roleplay_for(chat_id):
            eng = self.rp
            if eng is not None:
                return eng.context_block(chat_id) or ""
        return self.state_engine.context_block(chat_id) or ""

    def on_turn(self, chat_id: str, user_text: str, reply_text: str = "",
                assess: dict | None = None) -> dict:
        """一轮结束后的状态推进。异常不外抛（主流程优先）。"""
        t = user_text or ""
        if self.is_roleplay_for(chat_id):
            eng = self.rp
            if eng is None:
                return {}
            try:
                return eng.on_turn(chat_id, assess, text=t)
            except Exception as e:  
                LOG.warning("角色模式状态推进失败（忽略）: %r", e)
                return {}

        
        try:
            before_r = dict(self.state_engine.relationship(chat_id))
            before_e = dict(self.state_engine.emotion(chat_id))
            self.state_engine.on_turn(chat_id)
            _s = {}
            try:
                from bridge import intent as _it
                _s = (_it.classify(self.llm, t) or {}).get("sentiment") or {}
            except Exception:  
                _s = {}
            
            from bridge import strictbool as _sb
            _praise = _sb.as_bool(_s.get("praise"))
            _conflict = _sb.as_bool(_s.get("conflict"))
            _lively = _sb.as_bool(_s.get("lively"))
            if _praise:
                self.state_engine.on_event(chat_id, "praised", cause="对方夸了我")
            elif _conflict:
                self.state_engine.on_event(chat_id, "conflict", cause="对方语气不太好的样子")
            elif _lively:
                self.state_engine.on_event(chat_id, "lively_topic", cause="聊得挺热闹")
            try:
                from bridge.micro_adjust import clamp as _clamp
                _clamp(self.state_engine, chat_id, before_r, before_e)
            except Exception:  
                pass
        except Exception as e:  
            LOG.debug("好友状态推进失败（忽略）: %r", e)
        return {}
