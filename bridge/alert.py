# -*- coding: utf-8 -*-
"""内部异常只写运维日志和审计。"""
from __future__ import annotations

import logging
import time

LOG = logging.getLogger("alert")


class Alert:
    def __init__(self, store=None, sender=None, cfg: dict | None = None):
        self.store = store
        opts = (cfg or {}).get("alerts") or {}
        self.enabled = bool(opts.get("enabled", True))
        self.cooldown = max(0, int(float(opts.get("cooldown_hours", 6)) * 3600))
        self.max_per_hour = int(opts.get("max_per_hour", 4))

    def notify(self, key: str, text: str, *, force: bool = False) -> bool:
        """返回本次是否成功记录告警。保留 force 跳过时间冷却的接口。"""
        if not self.enabled:
            return False
        key = str(key or "generic")[:40]
        if not self.store:
            LOG.warning("内部告警[%s]（审计库不可用）：%s", key, str(text)[:180])
            return False
        try:
            token, _ = self.store.reserve_activity("alert", key, int(time.time()),
                                                   cooldown=self.cooldown, limit=self.max_per_hour,
                                                   bypass_cooldown=force)
            if not token:
                return False
            saved = self.store.settle_activity(token, int(time.time()), outcome="confirmed",
                                               cooldown=self.cooldown,
                                               audit=("alert_sent", f"key={key} {str(text)[:180]}"))
            if saved:
                LOG.warning("内部告警[%s]：%s", key, str(text)[:180])
            return saved
        except Exception as exc:  
            LOG.error("内部告警[%s]持久化失败：%s", key, type(exc).__name__)
            return False
