# -*- coding: utf-8 -*-
"""bridge.quoteparse — 解析微信引用消息（v2.9.11）

wx-cli 的 history 只给 `[链接] 标题`，拿不到 refermsg；replica 的原始 XML 里有
`<refermsg><content>...`。本模块把引用内容转成给模型看的文本，并提取被引用图片 md5。
"""
from __future__ import annotations

import html
import re
import xml.etree.ElementTree as ET


def _text(node) -> str:
    return "".join(node.itertext()).strip() if node is not None else ""


def parse_quote_xml(raw: str) -> dict | None:
    """解析 appmsg 引用；不是引用返回 None。"""
    if not raw or "<refermsg" not in raw:
        return None
    s = html.unescape(raw)
    
    try:
        root = ET.fromstring(s)
    except ET.ParseError:
        return None
    refer = root.find(".//refermsg")
    if refer is None:
        return None
    cnode = refer.find("content")
    content = _text(cnode)
    if cnode is not None and not content:
        
        try:
            content = ET.tostring(cnode, encoding="unicode")
        except Exception:  
            content = ""
    title = _text(root.find(".//appmsg/title"))
    display = _text(refer.find("displayname")) or _text(refer.find("fromusr"))
    rtype = _text(refer.find("type"))
    svrid = _text(refer.find("svrid"))
    md5 = ""
    m = re.search(r'\bmd5\s*=\s*"([0-9a-fA-F]{32})"', content)
    if m:
        md5 = m.group(1).lower()
    
    ref_text = ""
    try:
        croot = ET.fromstring(html.unescape(content))
        ref_text = _text(croot.find(".//title")) or _text(croot.find(".//des"))
    except Exception:  
        ref_text = re.sub(r"<[^>]+>", " ", content)
    ref_text = re.sub(r"\s+", " ", ref_text).strip()
    if not ref_text and not md5:
        return None
    return {
        "title": title, "displayname": display, "refer_type": rtype,
        "refer_text": ref_text[:500], "md5": md5, "svrid": svrid,
        "is_image": rtype == "3" or bool(md5),
    }


def format_quote(q: dict) -> str:
    who = q.get("displayname") or "对方"
    title = q.get("title") or ""
    txt = q.get("refer_text") or ""
    if q.get("is_image"):
        label = "[引用图片]"
        if q.get("md5"):
            label += f" md5={q['md5']}"
    else:
        label = "[引用消息]"
    parts = [label]
    if who:
        parts.append(f"来自 {who}")
    if title:
        parts.append(f"标题：{title}")
    if txt:
        parts.append(f"内容：{txt}")
    return "；".join(parts)
