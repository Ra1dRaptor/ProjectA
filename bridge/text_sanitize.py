# -*- coding: utf-8 -*-
"""bridge.text_sanitize — 对外文本的统一清洗（身份泄露防线）

2026-11-12：群历史里的 [HH:MM] 被模型照抄，属于系统性 AI 身份暴露。
这里只做确定性替换，不依赖模型是否听话。
"""
from __future__ import annotations

import re


_RECORD_TS = re.compile(r"\[\d{1,2}:\d{2}\]\s*|\[\d{4}-\d{1,2}-\d{1,2}[ T]\d{1,2}:\d{2}\]\s*")
_LINE_TS = re.compile(
    r"(?m)^\s*(?:\d{4}[-/]\d{1,2}[-/]\d{1,2}[ T])?\d{1,2}[:：]\d{2}\s+")


def strip_chat_timestamps(text: str) -> str:
    """去掉模型从聊天记录照抄的时间戳；正常句子里的 8:30 不受影响。"""
    t = str(text or "")
    t = _RECORD_TS.sub("", t)
    t = _LINE_TS.sub("", t)
    return t.strip()
