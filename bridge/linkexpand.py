# -*- coding: utf-8 -*-
"""bridge/linkexpand.py — 入站链接/卡片的正文展开

背景（2026-12-07 家庭群实测）：微信把公众号/微博等做成 `<appmsg>` 卡片，
库里只有原始 XML，模型读不到里面的诗/文章，只能回"只看到个地图链接"这类空话。

展开顺序：
  1. 交给 `Brain._link_body()` 抓网页正文（带缓存）；微博等反爬站点常返回空；
  2. 抓不到就退回卡片自带的 `<title>` / `<des>`——实测微博卡片的 title
     本身就是全文（"忆工商管理 改革开放浪潮扬…"），足够让模型读懂。
失败一律保留原消息，不阻塞入库。
"""
from __future__ import annotations

import html as _html
import re

_MAX_BODY = 800
_MIN_BODY = 20


def _pick(raw: str, tag: str) -> str:
    m = re.search(r"<%s>(.*?)</%s>" % (tag, tag), raw, re.S)
    if not m:
        return ""
    v = m.group(1)
    v = re.sub(r"<!\[CDATA\[(.*?)\]\]>", lambda mm: mm.group(1), v, flags=re.S)
    return _html.unescape(re.sub(r"<[^>]+>", " ", v)).strip()


def looks_like_card(text: str) -> bool:
    t = text or ""
    return ("<url>" in t) or ("<appmsg" in t and "http" in t)


def expand(text: str, brain=None) -> str:
    """返回展开后的文本（原文本 + 【链接正文】…）；无卡片或失败则原样返回。"""
    raw = text or ""
    if not looks_like_card(raw):
        return text
    body = ""
    if brain is not None:
        try:
            body = str(brain._link_body(raw) or "").strip()
        except Exception:  
            body = ""
    if len(body) < _MIN_BODY:
        title, desc = _pick(raw, "title"), _pick(raw, "des")
        body = (title + ("  " + desc if desc else "")).strip()
    if len(body) < _MIN_BODY:
        return text
    return raw + "【链接正文】" + body[:_MAX_BODY]
