# -*- coding: utf-8 -*-
"""bridge.persona_v4 — V4 记忆装配层（精简 / 完整 + 分层压缩）

设计边界（v6.4.1）：
  · 完整模式：角色自身历史原文 + 当前会话原文；优先全量。
  · 超限不直接截断：先保角色设定/时间线/关键事件，再对旧对话做分层汇总；
    汇总 cache 化；摘要保留时间线、参与者、决定/承诺、客户需求与待办。
  · 精简模式：沿用 v3 卡片/摘要检索 + chat_digest 汇总。
  · 群聊/商家可分别选 full/compact；full 时只加载会话记忆，不加载角色私密历史。
  · 输入上限来自 DeepSeek /models：context_window_tokens=1,048,576，
    max_output_tokens=393,216；字符上限不是官方固定值，按 token 保守估算。
"""
from __future__ import annotations

import copy
import hashlib
import logging
import os
import queue
import re
import tempfile
import threading
import time
from datetime import datetime

from bridge import paths
from bridge.reader import load_config
from bridge import persona_core as pc

LOG = logging.getLogger("v4")

DEFAULTS = {
    "enabled": True,
    "memory_mode": "full",
    
    "context_window_tokens": 1048576,
    "max_output_tokens": 393216,
    "output_reserve_tokens": 8192,
    "safety_tokens": 4096,
    "chars_per_token": 1.0,       
    "image_tokens": 1600,         
    "persona_history_max_chars": 600000,
    "full_docs_chars": 600000,
    "chat_full_max_chars": 300000,
    "full_history_chars": 300000,
    "full_max_messages": 20000,
    "chat_compact_max_chars": 12000,
    "compact_max_chars": 12000,
    "chat_memory_chars": 300000,   
    "group_memory_mode": "compact",
    "business_memory_mode": "compact",
    "judge_enabled": True,
    "judge_modes": ["roleplay"],
    
    
    "judge_mode": "rewrite",     
    "correction_check": True,    
    "scene_director": True,
    "group_persona_mode": "public",    
    "business_persona_mode": "public", 
    
    
    "shadow_enabled": False,
    "shadow_chats": "",        
    "shadow_max_turns": 20,    
    "shadow_file": "v4_shadow.jsonl",
    
    "include_private_archive": False,
    
    
    
    
    
    "context_position": "tail",
    
    
    
    
    
    "chat_budget_group_chars": 80000,
    "chat_budget_business_chars": 40000,
    
    
    
    
    
    
    "history_soft_limit_chars": 12000,
    "history_full_window_days": 7,
    "history_group_window_days": 3,
    "history_business_window_days": 3,
    
    
    
    
    
    
    "history_digest_budget_seconds": 0,
}

_DOC_FILES = ("bio.md", "timeline.md")







_PRIVATE_ARCHIVE = "memory_archive.md"
_DOC_HEAD = "【角色完整历史·原文/压缩】"
_CACHE_DIR = os.path.join(str(paths.DATA_DIR), "v4_cache")
_TOKEN_FILE = os.path.join(str(paths.DATA_DIR), "v4_token.json")


def _cfg() -> dict:
    try:
        c = load_config(os.path.join(str(paths.ROOT), "config.yaml")) or {}
    except Exception:  
        c = {}
    raw = dict((c.get("v4") or {}))
    out = dict(DEFAULTS)
    out.update({k: v for k, v in raw.items() if v is not None})
    for k, lo, hi in (("context_window_tokens", 1000, 10_000_000),
                      ("max_output_tokens", 256, 2_000_000),
                      ("output_reserve_tokens", 256, 2_000_000),
                      ("safety_tokens", 256, 200_000),
                      ("image_tokens", 100, 100_000),
                      ("shadow_max_turns", 0, 10000),
                      ("persona_history_max_chars", 1000, 5_000_000),
                      ("chat_full_max_chars", 500, 5_000_000),
                      ("full_max_messages", 20, 200000),
                      ("chat_compact_max_chars", 500, 5_000_000),
                      ("chat_memory_chars", 500, 5_000_000),
                      ("history_soft_limit_chars", 0, 5_000_000),
                      ("history_full_window_days", 0, 3650),
                      ("history_group_window_days", 0, 3650),
                      ("history_business_window_days", 0, 3650),
                      ("history_digest_budget_seconds", -1, 600)):
        try:
            out[k] = max(lo, min(hi, int(out.get(k) if out.get(k) is not None else DEFAULTS[k])))
        except Exception:  
            out[k] = DEFAULTS[k]
    out["full_docs_chars"] = out["persona_history_max_chars"]
    out["full_history_chars"] = out["chat_full_max_chars"]
    out["compact_max_chars"] = out["chat_compact_max_chars"]
    return out


def chat_budget(mode: str = "full", kind: str = "") -> int:
    """每次加载的聊天记录预算：全局硬上限与模式预算取小。

    kind（v6.5.0）：`chat` / `group` / `business`。群与商家走更紧的预算——
    群消息实测 599 字/条、多人噪声高，同等字数信息密度远低于私聊；
    商家对话模板化程度高。缺省 0 = 不覆盖，回落全局值。
    """
    c = _cfg()
    cap = int(c.get("chat_memory_chars") or 300000)
    if str(mode) == "compact":
        return min(cap, int(c.get("chat_compact_max_chars") or 12000))
    base = int(c.get("chat_full_max_chars") or 300000)
    k = str(kind or "").strip().lower()
    if k == "group":
        try:
            v = int(c.get("chat_budget_group_chars") or 0)
        except Exception:  
            v = 0
        if v > 0:
            base = min(base, v)
    elif k == "business":
        try:
            v = int(c.get("chat_budget_business_chars") or 0)
        except Exception:  
            v = 0
        if v > 0:
            base = min(base, v)
    return min(cap, base)


def enabled(chat_id: str = "") -> bool:
    """该会话是否走 v4（按会话灰度时可能与全局不同）。"""
    return bool(_cfg().get("enabled", True)) and pc.engine(chat_id) == "v4"


def input_limit_tokens() -> int:
    c = _cfg()
    return max(1000, int(c["context_window_tokens"]) -
               int(c["output_reserve_tokens"]) - int(c["safety_tokens"]))


def _measured_ratio() -> float:
    try:
        import json
        d = json.load(open(_TOKEN_FILE, encoding="utf-8"))
        r = float(d.get("chars_per_token") or 0)
        return r if 0 < r < 10 else 0.0
    except Exception:  
        return 0.0


def chars_per_token() -> float:
    """保守比例：配置值 vs 实际 API usage 校准值取更小。"""
    cfgv = float(_cfg().get("chars_per_token") or 1.0)
    m = _measured_ratio()
    return min(cfgv, m) if m else cfgv


def input_limit_chars() -> int:
    """不是官方固定字符数；按 chars_per_token（配置/实测）保守换算。"""
    return max(1000, int(input_limit_tokens() * chars_per_token()))


def record_usage(prompt_chars: int, usage: dict) -> None:
    """用 API 返回的 prompt_tokens 校准 chars/token；失败忽略。"""
    try:
        pt = int((usage or {}).get("prompt_tokens") or 0)
        pc = max(1, int(prompt_chars or 0))
        if pt < 100:
            return
        r = pc / pt
        import json
        old = _measured_ratio()
        nr = (old * 0.7 + r * 0.3) if old else r
        os.makedirs(os.path.dirname(_TOKEN_FILE), exist_ok=True)
        with open(_TOKEN_FILE, "w", encoding="utf-8") as f:
            json.dump({"chars_per_token": round(nr, 6), "prompt_chars": pc,
                       "prompt_tokens": pt, "ts": int(time.time())}, f)
    except Exception:  
        pass


def estimate_tokens(text: str) -> int:
    """保守估算：中日韩字符≈1 token/字，其他≈4 字符/token。"""
    s = str(text or "")
    cjk = sum(1 for ch in s if "\u4e00" <= ch <= "\u9fff")
    other = max(0, len(s) - cjk)
    return int(cjk + (other + 3) // 4)



_XML_HEAD = ("<msg", "<?xml")


_XML_HEAD = ("<msg", "<?xml")




_SENDER_HEAD = re.compile(
    r"^(wxid_[A-Za-z0-9_-]+|[^\s:：\n]{1,24})\s*[:：]\s*\n?\s*(?=<\?xml|<msg)", re.I)




_ATTACH_KEEP = (
    ("【链接正文", 900),
    ("【视频语音转写", 700),
    ("【视频画面", 500),
    ("【视频号", 400),
    ("【图片", 400),
)


def summarize_attachments(text: str) -> str:
    """把超长的附件正文段落截到"够理解"的长度，并标明原文规模。

    只处理带明确标记的段落（链接正文 / 视频转写 / 视频画面 / 图片描述），
    不碰纯文字消息——用户要的是"附件概括、文字保留"。
    """
    s = str(text or "")
    if not any(m in s for m in (k for k, _ in _ATTACH_KEEP)):
        return s
    for mark, keep in _ATTACH_KEEP:
        i = s.find(mark)
        while i >= 0:
            
            j = s.find("【", i + len(mark))
            j = len(s) if j < 0 else j
            seg = s[i:j]
            if len(seg) > keep:
                s = (s[:i] + seg[:keep].rstrip()
                     + "…（该附件原文 %d 字，已概括）\n" % len(seg)
                     + (s[j:] if j < len(s) else ""))
                j = i + keep + 24
            i = s.find(mark, j)
    return s




_LEGACY_PHRASE = (
    ("（对方发了一个表情）", "（发了一个表情）"),
    ("（对方发了一张图片）", "（发了一张图片）"),
    ("（对方发了一段视频）", "（发了一段视频）"),
    ("（对方发了一段语音）", "（发了一段语音）"),
    ("（对方发来一个卡片/链接）", "（发来一个卡片/链接）"),
    ("（对方发来一条无法直接阅读的消息）", "（无法直接阅读的消息）"),
    ("（你发了一个表情）", "（发了一个表情）"),
    ("（你发了一张图片）", "（发了一张图片）"),
    ("（你发了一段视频）", "（发了一段视频）"),
    ("（你发了一段语音）", "（发了一段语音）"),
    ("（你发了一条卡片", "（发了一条卡片"),
    ("（对方发了一条卡片", "（发了一条卡片"),
    ("（对方分享了一条：", "（分享了一条："),
    ("（对方分享了一个卡片：", "（分享了一个卡片："),
)


def normalize_content(text: str) -> str:
    """把微信原始报文压成一句人话；非报文原样返回。

    ★ v6.4.1（P1 虚高 + 隐私）：原始 XML（`<msg><emoji fromusername=… aeskey=…>`、
    红包/卡片 `<appmsg>`）对模型没有语义价值（aeskey / fromusername 读不懂），
    还带着 wxid，属于纯浪费 + 隐私暴露。原始报文保留在 `messages` 表
    （图片/视频解析仍要用），账本只存可读文本。

    ★ v6.5.0（成本 P1-3，用户提出）：修两处漏网——
      ① 群聊 content 带 `wxid_xxx:\\n` 发送者前缀，XML 识别被它挡住，
         实测 225 条 / 539,016 字符（占账本 65.7%）整段进了上下文；
      ② 带标记的附件正文（链接/视频转写/图片描述）过长时按 `_ATTACH_KEEP`
         概括，只留"够理解"的部分。纯文字消息一个字不动。
    """
    s = str(text or "")
    if not s:
        return text

    
    sender = ""
    body = s
    m = _SENDER_HEAD.match(s)
    if m:
        sender = m.group(1) + "："
        body = s[m.end():]
    head = body.lstrip()[:8].lower()
    if head.startswith(_XML_HEAD):
        low = body.lower()
        note = "（无法直接阅读的消息）"
        if "<emoji" in low:
            note = "（发了一个表情）"
        elif "<img" in low:
            note = "（发了一张图片）"
        elif "<videomsg" in low:
            note = "（发了一段视频）"
        elif "<voicemsg" in low:
            note = "（发了一段语音）"
        elif "<appmsg" in low:
            note = "（发来一个卡片/链接）"
            try:
                t = re.search(r"<title><!\[CDATA\[(.*?)\]\]></title>", body, re.S)
                if not t:
                    t = re.search(r"<title>(.*?)</title>", body, re.S)
                if t and t.group(1).strip():
                    note = "（分享了一条：「" + t.group(1).strip()[:60] + "」）"
                else:
                    d = re.search(r"<des><!\[CDATA\[(.*?)\]\]></des>", body, re.S)
                    if d and d.group(1).strip():
                        note = "（分享了一个卡片：" + d.group(1).strip()[:60] + "）"
            except Exception:  
                pass
        return sender + note

    
    out = text
    for a, b in _LEGACY_PHRASE:
        if a in out:
            out = out.replace(a, b)
    return summarize_attachments(out)



def shadow_wanted(chat_id: str = "") -> bool:
    """是否对该会话启用影子对比：总开关 + 会话白名单（空=全部）。"""
    c = _cfg()
    if not bool(c.get("shadow_enabled")):
        return False
    chats = str(c.get("shadow_chats") or "").strip()
    if not chats:
        return True
    want = [x.strip() for x in chats.replace("，", ",").split(",") if x.strip()]
    return str(chat_id or "") in want


def _shadow_path() -> str:
    return os.path.join(str(paths.DATA_DIR),
                        str(_cfg().get("shadow_file") or "v4_shadow.jsonl"))


def shadow_append(record: dict) -> str:
    """追加一条影子对比记录；失败返回 ""（绝不影响主流程）。"""
    try:
        import json
        p = _shadow_path()
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "a", encoding="utf-8") as f:
            f.write(json.dumps(record, ensure_ascii=False) + "\n")
        return p
    except Exception:  
        return ""


def shadow_stats(limit: int = 100) -> dict:
    """读最近 N 条影子记录（工作台展示用）。"""
    import json
    p = _shadow_path()
    rows: list = []
    try:
        with open(p, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    rows.append(json.loads(line))
                except Exception:  
                    continue
    except Exception:  
        return {"file": p, "count": 0, "rows": []}
    return {"file": p, "count": len(rows),
            "rows": rows[-max(1, int(limit)):],
            "enabled": bool(_cfg().get("shadow_enabled"))}



class ContextOverflow(RuntimeError):
    """装配后仍超上下文上限。

    人格历史按要求**不压缩、不分片**，所以本地直接失败，绝不把超限请求发出去
    （这是「不再出现 400 context_length_exceeded」的实现方式）。
    """

    def __init__(self, msg: str, report: dict | None = None):
        super().__init__(msg)
        self.report = report or {}


def _part_tokens(part: dict, img_tokens: int) -> int:
    if not isinstance(part, dict):
        return 0
    if part.get("type") == "image_url":
        return img_tokens
    return estimate_tokens(part.get("text") or part.get("content") or "")


def msg_tokens(m: dict, img_tokens: int = 0) -> int:
    if img_tokens <= 0:
        img_tokens = int(_cfg().get("image_tokens") or 1600)
    c = (m or {}).get("content")
    if isinstance(c, list):
        return sum(_part_tokens(p, img_tokens) for p in c)
    return estimate_tokens(str(c or ""))


def total_tokens(messages: list, img_tokens: int = 0) -> int:
    """整段 token 估算。

    ★ v6.5.1（性能 P0）：原来逐条调 `msg_tokens`，而 `msg_tokens` 在
    `img_tokens<=0` 时**每条**都去读一次配置（`_cfg()`→`load_config()`）。
    1,389 条消息 = 1,389 次配置解析。这里先取一次，再传下去。
    """
    if img_tokens <= 0:
        try:
            img_tokens = int(_cfg().get("image_tokens") or 1600)
        except Exception:  
            img_tokens = 1600
    return sum(msg_tokens(m, img_tokens) for m in (messages or []))


def strip_images(messages: list) -> tuple[list, int]:
    """把多模态 user 消息降级成纯文字（图最贵，先丢它）。返回 (新消息, 丢掉的张数)。"""
    out: list = []
    dropped = 0
    for m in (messages or []):
        c = (m or {}).get("content")
        if isinstance(c, list):
            texts, imgs = [], 0
            for p in c:
                if not isinstance(p, dict):
                    continue
                if p.get("type") == "image_url":
                    imgs += 1
                else:
                    t = str(p.get("text") or "")
                    if t:
                        texts.append(t)
            dropped += imgs
            t = "\n".join(texts)
            if imgs:
                t += ("\n" if t else "") + f"（对方发了 {imgs} 张图片，本轮没附上）"
            out.append({**m, "content": t})
        else:
            out.append(m)
    return out, dropped


def drop_docs_segment(messages: list) -> list:
    """极端兜底：剥掉 system 内的角色完整历史段，保住人格核心与运行规则。"""
    out: list = []
    for m in (messages or []):
        if (m or {}).get("role") == "system":
            s = str(m.get("content") or "")
            i = s.find(_DOC_HEAD)
            if i >= 0:
                s = s[:i].rstrip()
            out.append({**m, "content": s})
        else:
            out.append(m)
    return out


def enforce_budget(messages: list, *, limit_tokens: int = 0,
                   tag: str = "") -> tuple[list, dict]:
    """装配后硬门禁：超限就地削，削不动就抛 ContextOverflow。

    削减顺序（伤害从小到大）：① 图片降级为文字 ② 最旧的历史对话（system 与
    末条 user 永不丢）。人格历史段**不动**。
    返回 (messages, report)；report 供审计与工作台展示。
    """
    limit = int(limit_tokens or input_limit_tokens())
    msgs = list(messages or [])
    before = total_tokens(msgs)
    rep = {"tag": tag, "limit": limit, "before": before, "after": before,
           "dropped_msgs": 0, "dropped_images": 0, "overflow": False,
           "docs_dropped": False}
    if before <= limit:
        return msgs, rep
    msgs, rep["dropped_images"] = strip_images(msgs)
    n_sys = 0
    while n_sys < len(msgs) and (msgs[n_sys].get("role") == "system"):
        n_sys += 1
    while len(msgs) > n_sys + 1 and total_tokens(msgs) > limit:
        del msgs[n_sys]
        rep["dropped_msgs"] += 1
    rep["after"] = total_tokens(msgs)
    if rep["after"] > limit:
        rep["overflow"] = True
        raise ContextOverflow(
            "V4 上下文超限：估算 %d tokens > 上限 %d（请求未发出）。"
            "人格历史不压缩，请调大 v4.context_window_tokens 或调小 "
            "persona_history_max_chars / chat_full_max_chars。tag=%s"
            % (rep["after"], limit, tag), rep)
    return msgs, rep



def _mode_type(cfg: dict, chat_id: str) -> str:
    cid = str(chat_id or "")
    if cid.endswith("@chatroom"):
        
        for g in (((cfg.get("wechat") or {}).get("groups") or {}).get("allow") or []):
            if str(g.get("chatroom") or "") == cid:
                if str(g.get("kind") or "chat").strip().lower() == "business":
                    return "business"
                break
        return "chat"
    for c in ((cfg.get("wechat") or {}).get("contacts") or []):
        if str(c.get("wxid") or "") == cid:
            return str(c.get("mode_type") or "chat")
    return "chat"


def memory_mode(chat_id: str = "", *, mode_type: str = "") -> str:
    """full/compact。群聊/商家各自可配；联系人可覆盖。"""
    c = _cfg()
    cid = str(chat_id or "")
    _env = os.environ.get("PROJECTA_V4_MODE", "").strip().lower()
    if _env in ("full", "compact"):
        return _env
    mt = str(mode_type or "")
    cfg = {}
    try:
        cfg = load_config(os.path.join(str(paths.ROOT), "config.yaml")) or {}
    except Exception:  
        cfg = {}
    if not mt:
        mt = _mode_type(cfg, cid)
    if mt == "business":
        return str(c.get("business_memory_mode") or "compact")
    if cid.endswith("@chatroom"):
        return str(c.get("group_memory_mode") or "compact")
    for x in ((cfg.get("wechat") or {}).get("contacts") or []):
        if str(x.get("wxid") or "") == cid:
            m = str(x.get("v4_memory_mode") or "").strip().lower()
            if m in ("full", "compact"):
                return m
            break
    m = str(c.get("memory_mode") or "full").strip().lower()
    return m if m in ("full", "compact") else "full"


def full_for(chat_id: str = "", *, mode_type: str = "") -> bool:
    
    
    
    
    return enabled(chat_id) and memory_mode(chat_id, mode_type=mode_type) == "full"





UNTIL_UNKNOWN = "?"


_SAFE_HEADS = ("序", "前言", "楔子", "设定", "人物", "角色", "世界", "说明",
               "目录", "关系", "用语", "口癖", "外观", "性格", "背景")


def _until_from_period(profile: str, period: str) -> str:
    """分期上限（YYYY-MM-DD 当天）。""=没有分期；`?`=有分期但读不出边界。

    ★ v6.5.14（三次审核 P0-02）：原来读不出边界就返回空串，等价于"不过滤"，
      整份年表（含后期事件）照发。现在把两种情况分开：边界未知时只放
      无日期的设定段落，事件类内容一律不进上下文——宁可少说，不提前期不存在的事。
    """
    if not period:
        return ""
    try:
        from bridge.persona_core import story as _story
        import calendar
        info = _story.period_info(pc.build_dir(profile), period) or {}
        cands = [str(info.get("label") or ""), str(period)]
        
        for src in cands:
            m = re.search(r"(\d{4})\D{0,3}(\d{1,2})\D{1,6}?"
                          r"(?:→|->|—|–|~|至|到)\s*(\d{4})\D{0,3}(\d{1,2})", src)
            if m:
                y, mo = int(m.group(3)), int(m.group(4))
                if 1000 <= y <= 2999 and 1 <= mo <= 12:
                    return f"{y:04d}-{mo:02d}-{calendar.monthrange(y, mo)[1]:02d}"
        
        for src in cands:
            m = re.search(r"(?:^|[^0-9])(\d{4})(\d{2})\D{0,3}(\d{4})(\d{2})", src)
            if m:
                y, mo = int(m.group(3)), int(m.group(4))
                if 1000 <= y <= 2999 and 1 <= mo <= 12:
                    return f"{y:04d}-{mo:02d}-{calendar.monthrange(y, mo)[1]:02d}"
        
        for src in cands:
            m = re.search(r"(\d{4})\D{0,3}(\d{1,2})", src)
            if m:
                y, mo = int(m.group(1)), int(m.group(2))
                if 1000 <= y <= 2999 and 1 <= mo <= 12:
                    return f"{y:04d}-{mo:02d}-{calendar.monthrange(y, mo)[1]:02d}"
    except Exception:  
        pass
    return UNTIL_UNKNOWN


_YEAR = r"(?:1\d{3}|2\d{3})"


def _section_date(head: str) -> str:
    """从标题取日期（YYYY-MM）。也认 `## 2024`、`## 2024年`、`### 第3章 2024-05`。"""
    s = str(head or "").lstrip("#").strip()
    m = re.search(_YEAR + r"\s*[年./\-]\s*(\d{1,2})", s)
    if m:
        mo = int(m.group(1))
        if 1 <= mo <= 12:
            y = re.search(_YEAR, s).group(0)
            return f"{int(y):04d}-{mo:02d}"
    m = re.search(_YEAR, s)
    return f"{int(m.group(0)):04d}-01" if m else ""


_LINE_DATE_RE = re.compile(
    r"^\s*(?:>\s*)?(?:[-*+\u2022]\s*)?(?:\|\s*)?(?:\*\*|__)?"
    r"(?P<y>" + _YEAR + r")(?:\s*[\u5e74./\-]\s*(?P<m>\d{1,2}))?")
_YMD_ANY = re.compile(r"(" + _YEAR + r")\s*[\u5e74./\-]\s*(\d{1,2})")


def _line_date(line: str) -> str:
    """行内日期（容忍项目符号、**Markdown 表格首格**、加粗）。取行内**最晚**的月份。

    ★ v6.5.14（三次审核 P0-02）：原来只认 `- 2024-03` 这种行首写法，**不认表格**
      （`| 2024-03 | … |`）——12 套导入角色里 11 套的年表是表格，首期请求因此
      把后期事件整段带进上下文。表格行改为扫全行取最晚月份：一行里出现后期
      年份，无论在第几列，都按后期处理（宁可少说）。
    """
    s = str(line or "")
    m = _LINE_DATE_RE.match(s)
    is_table = s.lstrip().startswith("|")
    if m:
        y = int(m.group("y"))
        mo = m.group("m")
        if mo:
            mo = int(mo)
            if 1 <= mo <= 12:
                if is_table:
                    return _max_ym(s) or f"{y:04d}-{mo:02d}"
                return f"{y:04d}-{mo:02d}"
        else:
            tail = s[m.end("y"):m.end("y") + 1]
            if tail == "年" or is_table or s.lstrip().startswith(("**", "__")):
                return (_max_ym(s) or f"{y:04d}-01") if is_table else f"{y:04d}-01"
    if is_table:
        return _max_ym(s)
    return ""


def _max_ym(s: str) -> str:
    """一行里所有 `YYYY-MM` 的最大值（表格行用）。"""
    best = ""
    for mm in _YMD_ANY.finditer(s or ""):
        y, mo = int(mm.group(1)), int(mm.group(2))
        if 1000 <= y <= 2999 and 1 <= mo <= 12:
            v = f"{y:04d}-{mo:02d}"
            if v > best:
                best = v
    return best


def _filter_sections(text: str, until: str) -> str:
    unknown = (until == UNTIL_UNKNOWN)
    parts = re.split(r"(?m)^(?=##\s)", text or "")
    kept = []
    for part in parts:
        head = part.splitlines()[0] if part.splitlines() else ""
        d = _section_date(head)
        if unknown:
            
            if d:
                continue
            if head.lstrip("# ").strip() and \
                    not head.lstrip("# ").strip().startswith(_SAFE_HEADS):
                continue
            kept.append(part)
            continue
        if d and until and d > until:
            continue
        if not d and kept and until:
            if any(_section_date(x.splitlines()[0] if x.splitlines() else "") for x in kept):
                continue
        kept.append(part)
    body = "".join(kept)
    
    
    if until:
        body = "".join(ln for ln in body.splitlines(True)
                       if not (_line_date(ln)
                               and (unknown or _line_date(ln) > until)))
    return body


def _filter_bio(text: str, profile: str, until: str) -> str:
    if not until:
        return text
    unknown = (until == UNTIL_UNKNOWN)
    try:
        import yaml
        mp = {}
        fp = os.path.join(pc.input_dir(profile), "chapter_dates.yaml")
        if os.path.isfile(fp):
            d = yaml.safe_load(open(fp, encoding="utf-8")) or {}
            for k, v in (d.get("chapters") or {}).items():
                mp[str(k).strip()] = str(v)[:10]
        parts = re.split(r"(?m)^(?=##\s)", text or "")
        heads = [p.splitlines()[0].lstrip("# ").strip() if p.splitlines() else ""
                 for p in parts]
        
        
        if mp and not any(h in mp for h in heads):
            mp = {}
        kept = []
        for part, head in zip(parts, heads):
            d = mp.get(head, "") or _section_date(head)
            if unknown:
                if d:
                    continue
                if head and not head.startswith(_SAFE_HEADS):
                    continue
                kept.append(part)
                continue
            if d and d > until:
                continue
            if not d:
                if mp and head and not head.startswith(_SAFE_HEADS):
                    
                    continue
                if (not mp) and kept and any(
                        _section_date(x.splitlines()[0] if x.splitlines() else "")
                        for x in kept):
                    if head and not head.startswith(_SAFE_HEADS):
                        continue
            kept.append(part)
        body = "".join(kept)
        
        def _keep_line(ln: str) -> bool:
            d = _line_date(ln)
            if not d:
                return True
            return not (unknown or d > until)
        return "".join(ln for ln in body.splitlines(True) if _keep_line(ln))
    except Exception:  
        
        
        _u = UNTIL_UNKNOWN if until == UNTIL_UNKNOWN else until
        return "".join(
            ln for ln in (text or "").splitlines(True)
            if not (_line_date(ln) and (_u == UNTIL_UNKNOWN or _line_date(ln) > _u))
        )


def read_world(profile: str = "") -> dict:
    try:
        import yaml
        p = os.path.join(pc.input_dir(profile), "world.yaml")
        return (yaml.safe_load(open(p, encoding="utf-8")) or {}) if os.path.isfile(p) else {}
    except Exception:  
        return {}


def world_block(profile: str = "", until: str = "") -> str:
    w = read_world(profile)
    if not isinstance(w, dict) or not w:
        return ""
    lines = ["【世界规则】"]
    
    
    
    for k, label in (("era", "时代"), ("places", "地点"), ("factions", "阵营"),
                     ("rules", "规则"), ("lexicon", "用语"),
                     ("opening_relation", "你与对方的关系")):
        if k == "opening_relation":
            v = w.get(k)
            if v:
                lines.append(f"- {label}：{v}")
            continue
        v = w.get(k)
        if isinstance(v, list) and v:
            lines.append(f"- {label}：" + "、".join(str(x) for x in v[:20]))
        elif v:
            lines.append(f"- {label}：{v}")
    
    
    if until:
        try:
            _uy = int(str(until)[:4])
            _keep = []
            for _ln in lines:
                _ys = [int(_y) for _y in re.findall(r"(1[0-9]{3}|2[0-9]{3})", _ln)]
                
                
                if _ys and max(_ys) > _uy:
                    continue
                _keep.append(_ln)
            lines = _keep
        except Exception:  
            pass
    return "\n".join(lines) if len(lines) > 1 else ""


_BIRTH_RE = re.compile(r"(?:出生于|生于|出生日期[:：]?|出生)[^\d]{0,8}(\d{4})")
_BIRTH_CACHE: dict = {}


def _birth_year(profile: str) -> int:
    """从材料里取出生年；取不到返回 0（绝不猜）。

    ★ v6.5.19（四次审核 P0-03）：角色核心的 `identity.age` 是**写作时快照**，
      故事时点早于/晚于写作年时，直接照搬就是"未来年龄"。有出生年才能算准，
      没有就不报数字（宁缺勿造）。
    """
    try:
        key = (profile, pc.build_dir(profile))
        mtime = 0.0
        for rel in ("persona.yaml",):
            p = os.path.join(pc.input_dir(profile), rel)
            if os.path.isfile(p):
                mtime = max(mtime, os.path.getmtime(p))
        hit = _BIRTH_CACHE.get(key)
        if hit and hit[0] == mtime:
            return int(hit[1])
        year = 0
        for _name, text in (read_docs(profile) or [])[:6]:
            m = _BIRTH_RE.search(str(text or ""))
            if m:
                y = int(m.group(1))
                if 1000 <= y <= 2999:
                    year = y
                    break
        _BIRTH_CACHE[key] = (mtime, year)
        return year
    except Exception:  
        return 0


def _dated_after(item, until: str) -> bool:
    """条目自带日期且晚于截止 → True。读不出日期一律 False（不当成未来）。

    ★ 边界未知（`?`）时按**有日期即不投影**处理：与 docs 的
      「事件类一律不进、只放设定段」保持同一语义，宁可少说。
    """
    if until == "":
        return False
    try:
        free = (until == UNTIL_UNKNOWN)
        if isinstance(item, dict):
            for k in ("date", "at", "when", "period", "year", "时间"):
                v = item.get(k)
                if v:
                    d = _line_date(str(v)) or _max_ym(str(v))
                    if free:
                        return bool(d)
                    return bool(d and d > until)
            return False
        d = _line_date(str(item)) or _max_ym(str(item))
        if free:
            return bool(d)
        return bool(d and d > until)
    except Exception:  
        return False


def period_view(store, profile: str = "", period: str = "", *,
                mode: str = "roleplay", alter: str = "", scope: str = "",
                chat_id: str = "", origin: dict | None = None,
                cfg: dict | None = None, persona: dict | None = None) -> dict:
    """**统一时期视图**：核心、年龄、传记、年表、事实边界、裁判共用一份。

    四次审核 P0-03 的机制是"每个入口各自装配"：正文按分期裁了，核心照搬写作时
    快照（未来年份/年龄），裁判直接读最新分期产物（未发生的机关/经历）。
    这里把投影收敛成一个入口，调用方只允许取 `data` / `text` / `until`，
    不得再各自 `core()`。

    RUN-04 / F-086 / F-096：本函数现在是**授权后的视图**。
      · 有当轮运行归属（contextvar 里的 processing origin、显式 origin、
        或显式 chat_id）时，以 `persona_v4_store.authorized_view` 为唯一权威：
        有效档案、作用域、副格与记忆可见性全部从同一授权视图读取；
        主回复、短话、裁判、assessor、场景读到的是同一份档案与 scope。
      · 副格 `memory_visibility=none` 只能拿到最低受权输出（空 data/text，
        notes=["alter_memory_none"]），绝不读主格历史核心/暗号/票据。
      · 档案/作用域/副格失效或与传入不一致 → 最低受权输出（text/data 为空，
        authorized=False），不回退到默认主格或旧 core。
      · 没有任何会话归属的离线调用（测试/统计工具）保留显式参数旧语义。

    返回键：
      · `period` / `run` / `label` / `until`：故事时点与截止（`?` 表示分期存在但读不出边界）
      · `data`：按截止投影后的核心数据（可能移除无法换算的年龄）
      · `boundary`：给模型的事实边界说明（无分期时为空串）
      · `text`：`build_core_prompt(data)` + boundary，供短话/评估/裁判直接使用
      · `notes`：投影时做过的取舍（用于审计，不进正文以外的推断）
      · `authorized` / `reason` / `alter` / `scope` / `visibility`：授权回执
    """
    from bridge import persona_v4_store as _st
    from bridge.persona_core import story as _story

    prof = str(profile or "")
    p = str(period or "")
    auth = None
    try:
        _active = None
        if origin is None and not chat_id and store is not None:
            try:
                from bridge.store import _active_origin as _AO
                _cur = _AO.get()
                if isinstance(_cur, dict) and _cur.get("chat_id"):
                    _active = _cur
            except Exception:  
                _active = None
        if origin is not None or chat_id or _active is not None:
            _origin = origin if origin is not None else _active
            _cid = str(chat_id or (_origin or {}).get("chat_id") or "")
            auth = _st.authorized_view(store, _cid, cfg, profile=prof, period=p,
                                       mode=mode, alter=alter, scope=scope,
                                       origin=_origin, persona=persona)
    except Exception as _exc:  
        auth = _st._unauthorized_view("view_error:" + type(_exc).__name__)
    if auth is not None and not auth.get("authorized"):
        reason = str(auth.get("reason") or "unauthorized")
        LOG.debug("period_view 未授权，返回最低受权输出: %s", reason)
        return {"profile": "", "period": "", "run": "", "label": "", "until": "",
                "data": {}, "text": "", "boundary": "",
                "notes": ["authorization_failed:" + reason],
                "version": 0, "hash": "", "alter": "", "scope": "",
                "visibility": "none", "authorized": False, "reason": reason}
    if auth is not None:
        prof = str(auth.get("profile") or "")
        p = str(auth.get("period") or "")
        mode = str(auth.get("mode") or "friend")
        alter = str(auth.get("alter") or "")
        scope = str(auth.get("scope") or "")
        _run = str(auth.get("run") or "main")
        _visibility = str(auth.get("visibility") or "all")
        if _visibility == "none":
            
            return {"profile": prof, "period": p, "run": _run, "label": "", "until": "",
                    "data": {}, "text": "", "boundary": "",
                    "notes": ["alter_memory_none"], "version": 0, "hash": "",
                    "alter": alter, "scope": scope, "visibility": "none",
                    "authorized": True, "reason": ""}
    else:
        _run = None
        _visibility = "all"
        
        if alter:
            try:
                import yaml as _yaml
                from bridge.persona_core import alter as _alm
                _py: dict = {}
                _pp = os.path.join(pc.input_dir(prof), "persona.yaml")
                if os.path.isfile(_pp):
                    _py = _yaml.safe_load(open(_pp, encoding="utf-8")) or {}
                _info = _alm.get(_py, alter) or {}
                _vis = str(_info.get("memory_visibility") or "").strip().lower()
                if _vis == "none":
                    return {"profile": prof, "period": p, "run": "", "label": "", "until": "",
                            "data": {}, "text": "", "boundary": "",
                            "notes": ["alter_memory_none"], "version": 0, "hash": "",
                            "alter": alter, "scope": scope, "visibility": "none",
                            "authorized": True, "reason": ""}
            except Exception:  
                pass

    until = _until_from_period(prof, p) if (p and str(mode) == "roleplay") else ""
    ci = _st.core(store, prof) if store is not None else {"data": {}, "version": 0, "hash": ""}
    raw = ci.get("data") if isinstance(ci.get("data"), dict) else {}
    data = copy.deepcopy(raw) if raw else {}
    notes: list[str] = []

    if until and data:
        ident = data.get("identity")
        if isinstance(ident, dict) and ident.get("age"):
            m = re.search(r"\d+", str(ident.get("age")))
            age0 = int(m.group(0)) if m else 0
            birth = _birth_year(prof)
            story_y = int(until[:4]) if until != UNTIL_UNKNOWN and until[:4].isdigit() else 0
            now_y = datetime.now().year
            if age0 and birth and story_y:
                age1 = story_y - birth
                if 0 < age1 <= 150:
                    ident["age"] = age1
                    notes.append(f"年龄按出生年 {birth} 推算为 {age1}")
                else:
                    ident.pop("age", None)
                    notes.append("按出生年推算的年岁不合理，已移除年龄数字")
            elif age0 and story_y and story_y != now_y:
                
                ident.pop("age", None)
                notes.append("材料无出生年，故事时点与写作年不同，已移除年龄数字")

        
        for bucket in ("examples", "self_knowledge", "cognition"):
            v = data.get(bucket)
            if isinstance(v, list):
                kept = [x for x in v if not _dated_after(x, until)]
                if len(kept) != len(v):
                    data[bucket] = kept
                    notes.append(f"{bucket} 裁掉 {len(v) - len(kept)} 条晚于 {until} 的内容")
            elif isinstance(v, dict):
                for k2, v2 in list(v.items()):
                    if isinstance(v2, list):
                        kept = [x for x in v2 if not _dated_after(x, until)]
                        if len(kept) != len(v2):
                            v[k2] = kept
                            notes.append(f"{bucket}.{k2} 裁掉 {len(v2) - len(kept)} 条")

    boundary = ""
    label = ""
    if p and str(mode) == "roleplay":
        info = _story.period_info(pc.build_dir(prof), p) or {}
        label = str(info.get("label") or p)
        if until == UNTIL_UNKNOWN:
            boundary = ("【故事时间】" + label + "（材料未给出可核对的截止点）\n"
                        "- 只能用能确定发生在此前的内容；读不出日期的经历不得当成已发生，"
                        "不得报具体年份、年岁或数量。")
        elif until:
            boundary = (f"【故事时间】{label}（截止 {until}）\n"
                        f"- 此刻还没发生 {until} 之后的事：不得提及、暗示或推断此后的经历、"
                        "人物变化、消息与结果。\n"
                        "- 对方没给日期时不要替他补日期；材料里没有的数字不要造。")
        if notes:
            boundary += "\n- 本期取材说明：" + "；".join(notes[:4]) + "。"

    if _run is None:
        run = "main"
        try:
            run = str((_story.get_context(store, prof) or {}).get("run") or "main") if store else "main"
        except Exception:  
            run = "main"
    else:
        run = _run or "main"

    text = ""
    try:
        text = build_core_prompt(data, int(ci.get("version") or 0), str(ci.get("hash") or ""))
    except Exception:  
        text = ""
    if boundary:
        text = (text + "\n\n" + boundary).strip() if text else boundary
    return {"profile": prof, "period": p, "run": run, "label": label, "until": until,
            "data": data, "text": text, "boundary": boundary, "notes": notes,
            "version": int(ci.get("version") or 0), "hash": str(ci.get("hash") or ""),
            "alter": alter, "scope": scope, "visibility": _visibility,
            "authorized": True, "reason": ""}


def allowed_doc_names() -> tuple:
    """允许注入模型的人格历史文件。

    默认只有 bio.md（全化名传记）+ timeline.md；原始档案
    `memory_archive.md`（含真名/真地址/真学校）必须由
    `v4.include_private_archive: true` 显式打开才注入。
    """
    names = list(_DOC_FILES)
    try:
        if bool(_cfg().get("include_private_archive")):
            names.append(_PRIVATE_ARCHIVE)
    except Exception:  
        pass
    return tuple(names)


def _clean_timeline(text: str) -> str:
    """把"回忆脚手架"清洗成可直接给模型读的事件时间线。

    ★ v6.4.1（P1 模板/草稿混入）：timeline.md 开头自己写着
    「这是给你自己用的**回忆脚手架**，不是书稿」，表格最后一列是空的「你的补充」。
    原样注入等于把工作草稿和"请补充"的提示带进人格上下文——既浪费字数，
    也会让模型把"待补空白"当成已知事实。这里去掉说明行与空列。
    """
    out: list[str] = []
    drop_last = False
    for raw in str(text or "").splitlines():
        s = raw.rstrip()
        if s.startswith(">"):
            continue                      
        if s.startswith("|"):
            cells = [c.strip() for c in s.strip("|").split("|")]
            if "你的补充" in cells:
                drop_last = True
            if drop_last and len(cells) > 1:
                cells = cells[:-1]
            out.append("| " + " | ".join(cells) + " |")
            continue
        out.append(s)
    return "\n".join(out)


_AUTHOR_NOTE_RE = re.compile(
    r"^\s*(?:>\s?|(?:作者|作者注|注|说明|设定说明|使用说明|写作说明)\s*[:：]"
    r"|【(?:说明|用法|用途|注)】)")


def _strip_author_notes(text: str) -> str:
    """去掉写给写作者看的行（引用块、作者注、用法说明）。

    ★ v6.5.14（三次审核 P2-04）：实测角色会把"作者注/以下为设定"当成自己知道的
      事讲出来，一句话就把沉浸感打破。这类行本来也不是人物事实。
    """
    return "\n".join(ln for ln in str(text or "").splitlines()
                      if not _AUTHOR_NOTE_RE.match(ln))


def read_docs(profile: str = "", until: str = "", store=None) -> list[tuple[str, str]]:
    base = ""
    try:
        base = pc.input_dir(profile)
    except Exception:  
        return []
    allow = allowed_doc_names()
    out: list[tuple[str, str]] = []
    if store is not None:
        try:
            from bridge import persona_v4_store as _v4st
            rows = _v4st.ledger_docs(store, profile)
            if rows:
                for name, text in rows:
                    if name not in allow:
                        continue
                    if until:
                        if name == "bio.md":
                            text = _filter_bio(text, profile, until)
                        elif name == "timeline.md":
                            text = _filter_sections(text, until)
                        else:
                            continue
                    text = _strip_author_notes(text)
                    if name == "timeline.md":
                        text = _clean_timeline(text)
                    if text.strip():
                        out.append((name, text))
                return out
        except Exception:  
            pass
    for name in allow:
        try:
            p = os.path.join(base, name)
            if not os.path.isfile(p):
                continue
            with open(p, encoding="utf-8", errors="replace") as f:
                t = f.read()
            if until:
                if name == "bio.md":
                    t = _filter_bio(t, profile, until)
                elif name == "timeline.md":
                    t = _filter_sections(t, until)
                else:
                    
                    continue
            t = _strip_author_notes(t)
            if name == "timeline.md":
                t = _clean_timeline(t)
            if t.strip():
                out.append((name, t))
        except Exception:  
            continue
    return out



def _summarize(text: str, llm, *, kind: str, target_chars: int = 4000) -> str:
    """LLM 分层压缩；失败返回空，由调用方走 outline/已有摘要。"""
    if not llm or not text:
        return ""
    prompt = (
        "把下面的记忆压缩成可供角色长期使用的摘要。必须保留：\n"
        "1) 完整时间顺序与日期；2) 人物/商家设定、称呼、关系；\n"
        "3) 重要事件、决定、承诺、订单/房号/客户需求、投诉与待办；\n"
        "4) 未完成事项与结论；5) 能影响后续对话的原话要点。\n"
        "普通寒暄、重复内容可合并；不得编造；不得丢掉时间线节点。\n"
        f"目标不超过 {target_chars} 字。\n\n【原文】\n{text}")
    
    
    
    
    
    for _attempt in range(2):
        try:
            out = str(llm.chat([{"role": "user", "content": prompt}],
                               max_tokens=4000, temperature=0.1) or "").strip()
            if out:
                return out
        except Exception:  
            pass
    return ""


class PersonaHistoryOverflow(ValueError):
    """人格历史超过独立字数预算。

    ★ v6.5.2（P1-13）：原来抛的是裸 ValueError，上层 `except Exception` 把它
      和"渲染失败"混为一谈，降级成 v3 基础段后**照常请求生成**——界面写着
      「超限直接报错」，实际却静默降级成另一个人格。用专用类型让上层能区分：
      这个异常必须阻止本轮生成，不能降级。
    """

    def __init__(self, total: int, limit: int):
        self.total = int(total)
        self.limit = int(limit)
        super().__init__(
            f"人格历史 {total} 字超过预算 {limit} 字；按要求不压缩不截断，"
            "请提高 v4.persona_history_max_chars 或换更大上下文模型")


def docs_block(profile: str = "", max_chars: int = 600000, until: str = "",
               llm=None, store=None, chat_id: str | None = None) -> str:
    """角色自身历史在两种模式下都完整注入；绝不摘要/改写/截断。

    超过 persona_history_max_chars 时抛错，由上层显式报“人格历史超出上下文”，
    不允许静默压缩或丢掉人设。

    ★ v6.5.4（P0-01）：`chat_id` 传入时，更正段只取**本会话**的更正 + 全局 canon。
    不传（命令行统计工具）保持旧行为=全量，便于对账。
    """
    docs = list(read_docs(profile, until=until, store=store))
    
    
    if store is not None:
        try:
            from bridge import persona_v4_store as _v4st
            _cl = [x for x in _v4st.active_events(store, profile, limit=60,
                                                  chat_id=chat_id)
                   if str(x.get("kind") or "") in ("correction", "canon")
                   
                   
                   and not _dated_after(
                       (str(x.get("title") or "") + " " + str(x.get("content") or "")).strip(),
                       until)]
            if _cl:
                _body = "\n".join("- " + str(x.get("content") or "")[:400]
                                  for x in reversed(_cl))
                docs.append(("用户更正与已确认设定（以此为准）", _body))
        except Exception:  
            pass
    if not docs:
        return ""
    total = sum(len(t) for _, t in docs)
    if total > max_chars:
        raise PersonaHistoryOverflow(total, max_chars)
    body = "\n\n".join(f"--- {n} ---\n{t}" for n, t in docs)
    
    
    
    
    return (_DOC_HEAD + "\n" + body +
            "\n\n【使用规则】以上是角色自身历史的**事实整理**（真实线 + if 线），"
            "不是逐字原文。事实、时间、人物、物件与若线结局都不得改动或编造；"
            "但可以用自己的话自然表达，不必逐字复述。"
            "没有写到的不要补；不确定就说记不清/不知道。")


def _bucket_rows(rows: list[dict], max_chars: int = 6000) -> list[list[dict]]:
    buckets: list[list[dict]] = []
    cur: list[dict] = []
    used = 0
    for r in rows:
        t = str(r.get("_raw") or r.get("content") or "")
        n = len(t) + 20
        if cur and used + n > max_chars:
            buckets.append(cur)
            cur, used = [], 0
        cur.append(r)
        used += n
    if cur:
        buckets.append(cur)
    return buckets




_PROMISE_RE = re.compile(
    r"(答应|承诺|说好|约定|定好|决定|一定要|必须|别忘|记得|到时候|明天|下周|月底)")


def _promise_lines(rows: list[dict], max_chars: int = 1400) -> str:
    """把老对话里的承诺/决定原话单独摘出来，作为**不参与压缩**的保底段。"""
    out: list[str] = []
    used = 0
    for r in rows:
        t = str(r.get("_raw") or r.get("content") or "").replace("\n", " ").strip()
        if not t or not _PROMISE_RE.search(t):
            continue
        try:
            d = time.strftime("%m-%d %H:%M", time.localtime(int(r.get("ts") or 0)))
        except Exception:  
            d = "?"
        line = "· %s %s：%s" % (d, str(r.get("sender") or "")[:10], t[:120])
        if used + len(line) > max_chars:
            break
        out.append(line)
        used += len(line) + 1
    if not out:
        return ""
    return "【承诺与决定·保底摘录（不参与压缩）】\n" + "\n".join(out)


def _fallback_summary(rows: list[dict], is_group: bool = False) -> str:
    if not rows:
        return ""
    def _d(r):
        try:
            return time.strftime("%Y-%m-%d %H:%M", time.localtime(int(r.get("ts") or 0)))
        except Exception:  
            return "?"
    who = []
    for r in rows:
        s = str(r.get("sender") or "")
        if s and s not in who:
            who.append(s)
    lines = [f"【{_d(rows[0])} → {_d(rows[-1])}】共 {len(rows)} 条；参与者："
             + ("、".join(who[:12]) or "未知")]
    
    for r in rows[-20:]:
        t = str(r.get("_raw") or r.get("content") or "").replace("\n", " ")
        lines.append(f"{_d(r)} {str(r.get('sender') or '')[:12]}：{t[:120]}")
    if len(rows) > 20:
        lines.append(f"（前 {len(rows)-20} 条已折叠；时间线见上，摘要器不可用时仅保留骨架，不丢弃时间信息）")
    return "\n".join(lines)


def _cache_key(rows: list[dict], tag: str) -> str:
    
    
    
    h = hashlib.sha1()
    h.update(tag.encode("utf-8"))
    h.update(b"|v2|")   
    for r in rows:
        h.update(str(r.get("msg_key") or r.get("ts") or "").encode("utf-8"))
        h.update(b"\x1f")
        h.update(str(r.get("content") or "").encode("utf-8"))
        h.update(b"\x1f")
        h.update(str(r.get("sender") or "").encode("utf-8"))
        h.update(b"\x1f")
        h.update(str(r.get("direction") or "").encode("utf-8"))
        h.update(b"\x1e")
    return h.hexdigest()[:24]


def _gen_file() -> str:
    return os.path.join(_CACHE_DIR, ".generation")


def _read_persisted_generation() -> int:
    """F-226：磁盘持久世代（跨进程/重启仍能拒绝旧在途结果）。"""
    try:
        with open(_gen_file(), encoding="utf-8") as f:
            return max(0, int(str(f.read() or "0").strip() or 0))
    except Exception:  
        return 0


def _current_generation_locked() -> int:
    """在 _DIGEST_LOCK 内取世代：内存与磁盘取较大值，兼容其他进程已递增。"""
    global _CACHE_GENERATION
    disk = _read_persisted_generation()
    if disk > _CACHE_GENERATION:
        _CACHE_GENERATION = disk
    return _CACHE_GENERATION


def _bump_generation_locked() -> int:
    """在 _DIGEST_LOCK 内递增世代并持久化（同盘临时文件 + os.replace）。"""
    global _CACHE_GENERATION
    nxt = max(_CACHE_GENERATION, _read_persisted_generation()) + 1
    _CACHE_GENERATION = nxt
    try:
        os.makedirs(_CACHE_DIR, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix=".gen_", dir=_CACHE_DIR, text=True)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(str(nxt))
            os.replace(tmp, _gen_file())
        finally:
            try:
                if os.path.exists(tmp):
                    os.remove(tmp)
            except OSError:
                pass
    except Exception:  
        pass
    return nxt


def _publish_digest(fp: str, text: str, gen: int) -> bool:
    """F-226：发布前在同一把锁内原子核对世代并写回。

    核对与 os.replace 不可分割：会话删除/新世代只能在锁外等待，不能在两者间插入。
    """
    if not text or not fp:
        return False
    with _DIGEST_LOCK:
        try:
            cur = _current_generation_locked()
            if int(gen) != int(cur):
                return False
            try:
                os.makedirs(_CACHE_DIR, exist_ok=True)
            except OSError:
                pass
            _write_digest_cache(fp, text)
            return True
        except Exception:  
            return False


def drop_chat_cache(chat_id: str = "") -> int:
    """清掉分层摘要缓存（删除会话时调用）。

    缓存键是「内容哈希」而不是 chat_id，无法精确按会话清；摘要本身可重建，
    所以整体清空最安全——最坏情况是下次重新生成一次摘要。

    ★ F-226：先递增**持久**世代令牌（使在途/排队中的旧 worker 发布失效），
      再清空磁盘缓存。两者与 `_publish_digest` 的核对+写回共用同一把锁，
      保证删除返回后旧结果不可能再被原子替换回缓存目录（跨进程/重启同样生效）。
    """
    n = 0
    with _DIGEST_LOCK:
        _bump_generation_locked()
        try:
            for f in os.listdir(_CACHE_DIR):
                if f.endswith(".txt"):
                    try:
                        os.remove(os.path.join(_CACHE_DIR, f))
                        n += 1
                    except OSError:
                        pass
        except OSError:
            pass
    return n







_DIGEST_QUEUE: "queue.Queue" = queue.Queue(maxsize=64)
_DIGEST_LOCK = threading.Lock()
_DIGEST_PENDING: set[str] = set()
_DIGEST_STARTED = False

_CACHE_GENERATION = 0


def _digest_raw(rows: list[dict]) -> str:
    return "\n".join(
        f"{time.strftime('%Y-%m-%d %H:%M', time.localtime(int(r.get('ts') or 0)))} "
        f"{str(r.get('sender') or ('我' if str(r.get('direction'))=='out' else '对方'))}: "
        f"{str(r.get('_raw') or r.get('content') or '')[:1200]}"
        for r in rows)


def _write_digest_cache(fp: str, text: str) -> None:
    
    
    fd, tmp = tempfile.mkstemp(prefix=".digest_", dir=_CACHE_DIR, text=True)
    fd_owned = True
    try:
        f = os.fdopen(fd, "w", encoding="utf-8")
        fd_owned = False  
        with f:
            f.write(text)
        os.replace(tmp, fp)
    finally:
        if fd_owned:
            try:
                os.close(fd)
            except OSError:
                pass
        try:
            if os.path.exists(tmp):
                os.remove(tmp)
        except OSError:
            pass


def _digest_worker() -> None:
    while True:
        item = _DIGEST_QUEUE.get()
        fp = ""
        try:
            rows, llm, is_group, target_chars, fp, gen = item
            sm = _summarize(_digest_raw(rows), llm,
                            kind="商家客户群" if is_group else "一对一",
                            target_chars=target_chars)
            if sm:
                
                _publish_digest(fp, sm, gen)
        except Exception as exc:  
            LOG.debug("历史摘要后台预热失败: %s", type(exc).__name__)
        finally:
            with _DIGEST_LOCK:
                _DIGEST_PENDING.discard(fp)
            _DIGEST_QUEUE.task_done()


def _enqueue_digest(rows: list[dict], llm, is_group: bool, target_chars: int, fp: str) -> bool:
    """入队后台摘要；返回是否成功接收。F-227：任何失败都不向上传播。"""
    global _DIGEST_STARTED
    
    
    try:
        with _DIGEST_LOCK:
            if fp in _DIGEST_PENDING:
                return False
            if not _DIGEST_STARTED:
                threading.Thread(target=_digest_worker, daemon=True, name="v4-digest").start()
                _DIGEST_STARTED = True
            _DIGEST_PENDING.add(fp)
            
            gen = _current_generation_locked()
        worker_llm = llm
        if llm is not None and type(llm).__module__ == "bridge.llm":
            from bridge.llm import LLMClient
            worker_llm = LLMClient(llm.cfg)
        _DIGEST_QUEUE.put_nowait((rows, worker_llm, is_group, target_chars, fp, gen))
        return True
    except queue.Full:
        with _DIGEST_LOCK:
            _DIGEST_PENDING.discard(fp)
    except Exception as exc:  
        with _DIGEST_LOCK:
            _DIGEST_PENDING.discard(fp)
            
            if not _DIGEST_PENDING:
                _DIGEST_STARTED = False
        LOG.debug("历史摘要后台任务入队失败: %s", type(exc).__name__)
    return False



def _summary_cached(rows: list[dict], llm, *, tag: str, is_group: bool = False,
                    target_chars: int = 1400, deadline: float | None = None) -> str:
    key = _cache_key(rows, tag)
    os.makedirs(_CACHE_DIR, exist_ok=True)
    fp = os.path.join(_CACHE_DIR, key + ".txt")
    try:
        if os.path.isfile(fp):
            return open(fp, encoding="utf-8").read()
    except Exception:  
        pass
    
    
    if deadline is not None and time.time() >= deadline:
        _enqueue_digest(rows, llm, is_group, target_chars, fp)
        return _fallback_summary(rows, is_group=is_group)
    with _DIGEST_LOCK:
        _gen0 = _current_generation_locked()
    sm = _summarize(_digest_raw(rows), llm,
                    kind="商家客户群" if is_group else "一对一",
                    target_chars=target_chars)
    if not sm:
        sm = _fallback_summary(rows, is_group=is_group)
    if sm:
        
        _publish_digest(fp, sm, _gen0)
    return sm


def _digest_deadline(cfg: dict) -> float | None:
    """F-225：预算→轮内截止时间。正值同样立即转后台（LLM 调用不可中断）。"""
    secs = int(cfg.get("history_digest_budget_seconds") or 0)
    return None if secs < 0 else time.time() - 1


def _compress_older(older: list[dict], max_chars: int, recent_budget: int,
                    llm, is_group: bool, business: bool,
                    deadline: float | None = None) -> str:
    """把老对话压成分层摘要（时间线/决定/承诺保底）；prepare_history 两条分支共用。"""
    buckets = _bucket_rows(older, 6000)
    summaries = []
    for b in buckets:
        summaries.append(_summary_cached(b, llm, tag="v4h", is_group=is_group,
                                         target_chars=1400, deadline=deadline))
    limit = max(1000, max_chars - recent_budget)
    guard = 0
    while len(summaries) > 1 and len("\n".join(summaries)) > limit and guard < 4:
        if deadline is not None and time.time() >= deadline:
            break  
        nxt = []
        for i in range(0, len(summaries), 2):
            pair = summaries[i:i + 2]
            if len(pair) == 1:
                nxt.append(pair[0])
                continue
            _merged = _summarize("\n".join(pair), llm, kind="merge",
                                 target_chars=max(600, limit // max(1, len(summaries))))
            if _merged:
                nxt.append(_merged)
            else:
                nxt.extend(pair)
        summaries = nxt
        guard += 1
    text = "\n\n".join(x for x in summaries if x)
    if len(text) > limit:
        kept, used = [], 0
        for ln in text.splitlines():
            if used + len(ln) + 1 > limit:
                break
            kept.append(ln)
            used += len(ln) + 1
        text = "\n".join(kept)
    head = "【V4 分层压缩记忆·旧对话（保留时间线/决定/承诺/客户事项）】"
    _promise = _promise_lines(older)
    parts = [p for p in (head, text, _promise) if p]
    return "\n".join(parts) if parts else ""


def prepare_history(rows: list[dict], max_chars: int, max_messages: int = 20000,
                    *, llm=None, store=None, chat_id: str = "", is_group: bool = False,
                    business: bool = False) -> tuple[list[dict], str]:
    """返回 (最近原文, 分层压缩摘要)；超限不直接截断。

    ★ 2026-12-12（聊天历史注入方式）：总量在软上限内 → 全部原文（不压缩）；
      超过软上限 → 最近 N 天原文全量 + 更早的走分层压缩摘要。
      软上限 0 = 关闭，退回旧的"按字符预算取 recent"行为。
      只改变聊天历史的呈现，不改人格传记/故事线（那是 docs_block 的事）。
    """
    rows = list(rows or [])
    if not rows:
        return [], ""

    
    
    max_chars = max(0, int(max_chars or 0))
    max_messages = max(0, int(max_messages or 0))

    def _fit(recent: list[dict], summary: str) -> tuple[list[dict], str]:
        rs = list(recent or [])
        sm = str(summary or "")
        
        rs = rs[-max_messages:] if max_messages > 0 else []
        
        def _chars(xs):
            return sum(len(str(r.get("_raw") or r.get("content") or "")) for r in xs)
        while rs and _chars(rs) + len(sm) > max_chars:
            rs.pop(0)
        over = _chars(rs) + len(sm) - max_chars
        if over > 0 and sm:
            sm = sm[:max(0, len(sm) - over)] + "【历史摘要已按硬预算截断】"
            sm = sm[:max_chars]
        return rs, sm

    c = _cfg()
    
    
    soft = int(c.get("history_soft_limit_chars") or 0)
    def _window(key: str, default: int) -> int:
        raw = c.get(key)
        if raw is None:
            return max(0, int(default))
        try:
            v = int(raw)
        except (TypeError, ValueError):
            return max(0, int(default))
        return max(0, min(3650, v))
    if business:
        window_days = _window("history_business_window_days", 3)
    elif is_group:
        window_days = _window("history_group_window_days", 3)
    else:
        window_days = _window("history_full_window_days", 7)
    total_chars = sum(len(str(r.get("_raw") or r.get("content") or "")) for r in rows)
    if soft > 0 and total_chars > soft:
        
        
        _now = int(time.time())
        
        if window_days <= 0:
            _recent, _older = [], rows
        else:
            _cut = _now - window_days * 86400
            _recent = [r for r in rows if int(r.get("ts") or 0) >= _cut]
            _older = [r for r in rows if int(r.get("ts") or 0) < _cut]
        if _older and not _recent:
            
            
            _recent, _older = rows[-1:], rows[:-1]
        if _older:
            _digest_budget = min(int(c.get("chat_compact_max_chars") or 12000), 6000)
            
            
            
            _dl = _digest_deadline(c)
            return _fit(_recent, _compress_older(
                _older, max_chars, max_chars - _digest_budget, llm, is_group, business,
                deadline=_dl))
        return _fit(_recent, "")
    
    
    if soft > 0:
        return _fit(rows, "")
    
    recent_budget = max(2000, int(max_chars * 0.55))
    recent: list[dict] = []
    used = 0
    for r in reversed(rows):
        if len(recent) >= max_messages:
            break
        n = len(str(r.get("_raw") or r.get("content") or "")) + 20
        if recent and used + n > recent_budget:
            break
        recent.append(r)
        used += n
    recent.reverse()
    older = rows[:len(rows) - len(recent)]
    if not older:
        return _fit(recent, "")
    
    
    _dl = _digest_deadline(c)
    summary = _compress_older(older, max_chars, recent_budget, llm, is_group, business,
                              deadline=_dl)
    return _fit(recent, summary)


def history_limit(kind: str = "") -> tuple[int, int]:
    """(字符预算, 最多条数)。kind 见 chat_budget。"""
    c = _cfg()
    return int(chat_budget("full", kind)), int(c.get("full_max_messages") or 20000)


def compact_summary(store, chat_id: str = "", max_chars: int = 1200) -> str:
    if not store or not chat_id:
        return ""
    try:
        from bridge import chat_memory as cm
        d = cm.load(store, chat_id) or {}
    except Exception:  
        return ""
    rows = []
    for k, label in (("user_profile", "对方"), ("preferences", "偏好"),
                     ("ongoing_threads", "还没完"), ("recurring_topics", "常聊")):
        v = d.get(k) or []
        if isinstance(v, list) and v:
            rows.append(f"- {label}：" + "；".join(str(x) for x in v[:6]))
    if not rows:
        return ""
    txt = "【精简记忆·汇总（仅摘要，不是事实源）】\n" + "\n".join(rows)
    return txt[:max_chars]


_DENY_CACHE: dict = {"key": None, "words": []}


def _deny_words() -> list[str]:
    """读取本机禁词表（`private/import_policy.yaml`，不随包）。

    只用于群/商家场景的**段落级过滤**：含禁词的段落整段不注入，而不是把词
    替换成怪异字符——改写文本会让人格读起来变形，整段跳过更安全。
    文件不存在（交付机）时返回空表，此时按"无需过滤"处理。
    """
    fp = os.path.join(str(paths.ROOT), "private", "import_policy.yaml")
    try:
        st = os.stat(fp)
        key = (int(st.st_mtime), int(st.st_size))
    except Exception:  
        return []
    if _DENY_CACHE.get("key") == key:
        return list(_DENY_CACHE.get("words") or [])
    words: list[str] = []
    try:
        import yaml
        d = yaml.safe_load(open(fp, encoding="utf-8")) or {}
        if bool(d.get("enabled", True)):
            words = [str(x).strip() for x in (d.get("deny_strings") or []) if str(x).strip()]
    except Exception as e:  
        LOG.debug("禁词表读取失败（按空处理）: %r", e)
        words = []
    _DENY_CACHE.update({"key": key, "words": words})
    return list(words)


def public_docs(text: str, profile: str = "") -> str:
    """群/商家用的传记：**整段**剔除含真实身份指代的段落，其余原样保留。

    为什么不是全文不注入：用户要求所有模式下都记得自己的经历；群/商家也一样。
    为什么不是逐词替换：替换会造出读不通的句子，人格会变形。
    段落级过滤能保住绝大部分传记，同时不把真名/真地名带进群上下文。
    """
    t = str(text or "")
    if not t:
        return ""
    deny = _deny_words()
    if not deny:
        return t
    kept, dropped = [], 0
    for para in t.split("\n\n"):
        if any(w in para for w in deny):
            dropped += 1
            continue
        kept.append(para)
    if dropped:
        LOG.info("群/商家传记脱敏：%d 段含真实身份，已跳过（%s）", dropped, profile or "-")
    return "\n\n".join(kept)


def system_augment(base: str, *, chat_id: str = "", profile: str = "",
                   mode_type: str = "", mode: str = "friend",
                   period: str = "", llm=None, store=None) -> str:
    if not base:
        return base
    c = _cfg()
    mt = str(mode_type or "")
    if not mt:
        try:
            mt = _mode_type(load_config(os.path.join(str(paths.ROOT), "config.yaml")) or {},
                            chat_id)
        except Exception:  
            mt = "chat"
    
    
    
    _needs_public = (
        (str(chat_id or "").endswith("@chatroom")
         and str(c.get("group_persona_mode") or "public") != "full")
        or (mt == "business"
            and str(c.get("business_persona_mode") or "public") != "full")
    )

    until = _until_from_period(profile, period) if str(mode) == "roleplay" else ""
    docs = docs_block(profile, int(c.get("full_docs_chars") or 600000), until=until,
                      llm=llm, store=store, chat_id=chat_id or None)
    if _needs_public and docs:
        docs = public_docs(docs, profile)
    world = world_block(profile, until=until)
    if not docs and not world:
        return base
    if world:
        docs = (world + ("\n\n" + docs if docs else ""))
    
    
    
    
    
    _mark = "\n## 硬规则（违反即为失败）"
    if _mark in base:
        _head, _rest = base.split(_mark, 1)
        return _head.rstrip() + "\n\n" + docs + _mark + _rest
    return base.rstrip() + "\n\n" + docs


def status(profile: str = "") -> dict:
    c = _cfg()
    docs = read_docs(profile)
    return {
        "enabled": enabled(), "engine": pc.engine(),
        "memory_mode": str(c.get("memory_mode") or "full"),
        "input_limit_tokens": input_limit_tokens(),
        "input_limit_chars": input_limit_chars(),
        "chars_per_token": chars_per_token(),
        "image_tokens": int(c.get("image_tokens") or 1600),
        "context_window_tokens": int(c.get("context_window_tokens") or 0),
        "max_output_tokens": int(c.get("max_output_tokens") or 0),
        "persona_history_max_chars": int(c.get("persona_history_max_chars") or 0),
        "chat_full_max_chars": int(c.get("chat_full_max_chars") or 0),
        "chat_compact_max_chars": int(c.get("chat_compact_max_chars") or 0),
        "chat_memory_chars": int(c.get("chat_memory_chars") or 0),
        "settings": c,
        "docs": [{"file": n, "chars": len(t)} for n, t in docs],
        "docs_total": sum(len(t) for _, t in docs),
        "group_memory_mode": c.get("group_memory_mode", "compact"),
        "business_memory_mode": c.get("business_memory_mode", "compact"),
        "judge_enabled": bool(c.get("judge_enabled", True)),
        "judge_modes": list(c.get("judge_modes") or ["roleplay"]),
        "judge_mode": c.get("judge_mode") or "rewrite",
        "scene_director": bool(c.get("scene_director", True)),
        "group_persona_mode": c.get("group_persona_mode") or "public",
        "business_persona_mode": c.get("business_persona_mode") or "public",
        "shadow_enabled": bool(c.get("shadow_enabled")),
        "shadow_chats": str(c.get("shadow_chats") or ""),
        "shadow_max_turns": int(c.get("shadow_max_turns") or 0),
    }


def now() -> int:
    return int(time.time())


def build_core_prompt(data: dict, version: int = 0, core_hash: str = "") -> str:
    """从 Character Core（persona.yaml 数据）生成 V4 人格核心段。

    只渲染核心字段，不读 v3 产物；v3 规则段由调用方单独拼接。
    """
    d = data if isinstance(data, dict) else {}
    ident = d.get("identity") or {}
    lang = d.get("language") or {}
    per = d.get("personality") or {}
    val = d.get("values") or {}
    bnd = d.get("boundaries") or {}
    cog = d.get("cognition") or {}
    nar = str(d.get("narration") or "reliable").lower()
    lines = [f"# {ident.get('name') or '角色'}｜V4 Core"
             + (f"｜v{version}" if version else "")
             + (f"｜{str(core_hash)[:12]}" if core_hash else "")]
    name = str(ident.get("name") or "").strip()
    if name:
        bits = [f"你是{name}"]
        if ident.get("gender"):
            bits.append(str(ident["gender"]))
        if ident.get("age"):
            bits.append(str(ident["age"]))
        if ident.get("occupation"):
            bits.append("身份：" + str(ident["occupation"]))
        if ident.get("appearance"):
            bits.append("外形：" + str(ident["appearance"]))
        lines.append("。".join(bits) + "。")
    if lang.get("sentence_length"):
        lines.append("【说话方式】句子长度：" + str(lang["sentence_length"]))
    if lang.get("rhetoric"):
        lines.append("- 修辞/语气：" + "、".join(str(x) for x in (lang["rhetoric"] or [])[:6]))
    if lang.get("catchphrases"):
        lines.append("- 口头禅：" + "、".join(str(x) for x in (lang["catchphrases"] or [])[:8]))
    if per.get("traits"):
        lines.append("【性格】" + "、".join(str(x) for x in (per["traits"] or [])[:10]))
    if per.get("flaws"):
        lines.append("- 缺点：" + "、".join(str(x) for x in (per["flaws"] or [])[:8]))
    if val.get("never_do"):
        lines.append("【底线】绝不做：" + "、".join(str(x) for x in (val["never_do"] or [])[:8]))
    if bnd.get("never_say"):
        lines.append("- 绝不说：" + "、".join(str(x) for x in (bnd["never_say"] or [])[:8]))
    exp = []
    for x in (cog.get("expert") or [])[:5]:
        exp.append(str(x.get("domain") if isinstance(x, dict) else x))
    if exp:
        lines.append("【认知】精通：" + "、".join(exp))
    unk = [str(x.get("domain") if isinstance(x, dict) else x) for x in (cog.get("unknown") or [])[:8]]
    if unk:
        lines.append("- 明确不知道：" + "、".join(unk))
    if nar == "unreliable":
        lines.append("【叙事】你对过去的讲述可以前后不一致，不要强行圆回来。")
    sk = d.get("self_knowledge") or []
    if isinstance(sk, list) and sk:
        lines.append("【你知道的自己】" + "；".join(str(x) for x in sk[:8]))
    return "\n".join(lines).strip()
