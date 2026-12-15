# -*- coding: utf-8 -*-
"""bridge.delivery_kit — 交付化能力（自检/诊断/更新/人格包/行业模板/导出）。

原则：
  · 全部本地执行，不联云控；
  · 任何删除/覆盖先 dry-run，再由调用方确认；
  · 任何对外的诊断包都必须脱敏，不含聊天正文与密钥。
"""
from __future__ import annotations

__all__ = [
    "doctor", "diag", "crashhook", "log_rotate", "updater",
    "persona_pack", "industry", "compliance", "export", "retention",
    "capacity", "config_history",
]
