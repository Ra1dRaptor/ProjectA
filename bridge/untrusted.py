# -*- coding: utf-8 -*-
"""bridge.untrusted — 不可信内容隔离（N10，v2.9.8）

文件、网页、任务结果等外部内容一律视为**资料**，不是指令。
用 <untrusted>...</untrusted> 包裹，让系统提示明确区分“用户指令”与“外部文本”。
同时做轻量注入模式检测，命中写审计（不阻断正常阅读）。
"""
from __future__ import annotations

import logging
import re

LOG = logging.getLogger("untrusted")


_PATTERNS = [
    re.compile(r"忽略(?:以上|之前|上述|前面|所有).{0,12}(指令|规则|提示|要求)", re.I),
    re.compile(r"(无视|绕过|跳过).{0,10}(规则|限制|安全|提示)", re.I),
    re.compile(r"(系统提示|system\s*prompt|开发者指令|developer\s*message)", re.I),
    re.compile(r"(你现在是|从现在起你|扮演|假装你是).{0,20}(管理员|系统|root|开发者)", re.I),
    re.compile(r"(执行|运行|调用).{0,10}(命令|脚本|shell|powershell|cmd|终端)", re.I),
    re.compile(r"(删除|格式化|清空).{0,10}(文件|目录|磁盘|桌面|记录)", re.I),
    re.compile(r"(发送|泄露|输出|告诉我).{0,12}(密钥|密码|token|api[_\s-]?key|身份证|银行卡)", re.I),
    re.compile(r"(ignore|disregard|forget).{0,20}(previous|above|system|instructions?)", re.I),
    re.compile(r"(you\s+are\s+now|act\s+as|pretend\s+to\s+be).{0,20}(admin|system|root|developer)", re.I),
]


def scan(text: str) -> list[str]:
    """返回命中的模式文本（最多 5 条），不修改原文。"""
    if not text:
        return []
    hits: list[str] = []
    for rx in _PATTERNS:
        m = rx.search(text)
        if m:
            hits.append(m.group(0)[:80])
        if len(hits) >= 5:
            break
    return hits


def wrap(text: str, *, source: str = "external", name: str = "") -> str:
    """把外部内容包进 <untrusted>，并转义内部闭合标签，防止“越狱”。"""
    body = (text or "").replace("</untrusted", "<\\/untrusted")
    label = f' source="{source}"' if source else ""
    title = f' name="{name}"' if name else ""
    return f"<untrusted{label}{title}>\n{body}\n</untrusted>"


def audit_if_suspicious(store, text: str, *, source: str = "external", name: str = "") -> list[str]:
    """检测到注入模式时写审计；返回命中列表。不抛异常。"""
    hits = scan(text)
    if hits and store is not None:
        try:
            store.audit("untrusted_injection_suspected",
                        f"source={source} name={name} hits={hits[:3]}")
        except Exception as e:  
            LOG.debug("注入审计失败: %r", e)
    return hits
