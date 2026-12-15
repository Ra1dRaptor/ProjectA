# -*- coding: utf-8 -*-
"""bridge.agent_router — 多 Agent 路由（v4）

  agent.selected = workbuddy（默认）| codex
  · 两者同接口（enabled / start_task / continue_task / run），TaskFlow 不用改；
  · codex 支持官方账户登录，也支持中转站（base_url + api_key）；
  · 关掉 agent 只影响"派任务"，聊天、天气、联网检索照常。
"""
from __future__ import annotations

import logging

from bridge.agent import AgentRunner

LOG = logging.getLogger("agent")


class AgentRouter:
    def __init__(self, cfg: dict, store=None):
        self.cfg = cfg or {}
        self.store = store
        a = self.cfg.get("agent") or {}
        self.selected = str(a.get("selected") or "workbuddy").strip().lower()
        self._wb = AgentRunner(cfg, store)
        self._codex = None
        self._dsh = None

    def _active(self):
        if self.selected == "codex":
            if self._codex is None:
                from bridge.agent_codex import CodexRunner
                self._codex = CodexRunner(self.cfg, self.store)
            return self._codex
        if self.selected == "dsh":
            if self._dsh is None:
                from bridge.agent_dsh import DshRunner
                self._dsh = DshRunner(self.cfg, self.store)
            return self._dsh
        return self._wb

    @property
    def enabled(self) -> bool:
        try:
            return bool((self.cfg.get("agent") or {}).get("enabled", True)) and self._active().enabled
        except Exception as e:  
            LOG.warning("Agent 可用性检查失败: %r", e)
            return False

    def start_task(self, *a, **k):
        return self._active().start_task(*a, **k)

    def continue_task(self, *a, **k):
        return self._active().continue_task(*a, **k)

    def __getattr__(self, name):
        if name.startswith("_"):
            raise AttributeError(name)
        return getattr(self._active(), name)
