# -*- coding: utf-8 -*-
"""bridge.delivery_kit.compliance — 商家话术边界（H3）。

只拦四类**明确承诺**，不做意图判断（意图仍归 semantic）：
  · 价格/退款：全网最低、保证最便宜、百分百退款、包退
  · 医疗：根治、保证痊愈、无副作用、包治
  · 法律：保证胜诉、包赢、一定赢
  · 收益：保本、稳赚、保证收益、零风险

动作：block=整条替换为安全话术；rewrite=把承诺句替换为"以实际为准"。
所有命中都返回 rule，调用方可审计；不静默改写用户原话（只改助手输出）。
"""
from __future__ import annotations

import re

_RULES = [
    ("price", re.compile(r"(全网最低|保证最低价|最便宜|百分百退款|100%退款|包退|绝对划算)"), "block"),
    ("medical", re.compile(r"(根治|保证痊愈|包治|无副作用|百分百治愈|永久有效)"), "block"),
    ("legal", re.compile(r"(保证胜诉|包赢|一定赢|百分百胜诉|肯定能赢)"), "block"),
    ("finance", re.compile(r"(保本|稳赚|保证收益|零风险|稳赚不赔)"), "block"),
    ("absolute", re.compile(r"(绝对没问题|肯定没问题|一定可以|百分百可以)"), "rewrite"),
]

SAFE = {
    "price": "价格和退款这块我不能替老板打包票，具体以门店当天的说法为准，我先帮您问一下。",
    "medical": "治疗效果要看个体情况，我不能保证结果，具体让医生给您评估。",
    "legal": "案件结果要看证据和法院认定，我不能承诺输赢，具体让律师给您分析。",
    "finance": "收益和风险我不能保证，具体以合同和实际为准。",
    "absolute": "这个我不敢打包票，具体以实际为准。",
}


def scan(text: str) -> dict:
    t = str(text or "")
    for name, rx, act in _RULES:
        m = rx.search(t)
        if m:
            return {"action": act, "rule": name, "hit": m.group(0),
                    "clean": SAFE.get(name, t)}
    return {"action": "pass", "rule": "", "hit": "", "clean": t}


def guard(text: str, *, enabled: bool = True) -> tuple[str, dict]:
    if not enabled:
        return text, {"action": "pass", "rule": ""}
    r = scan(text)
    if r["action"] == "block":
        return r["clean"], r
    if r["action"] == "rewrite":
        
        return re.sub(_RULES[-1][1], "以实际为准", str(text or "")), r
    return text, r
