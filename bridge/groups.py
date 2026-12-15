# -*- coding: utf-8 -*-
"""bridge.groups — 群聊支持（v4）

设计边界（有意保守）：
  · 默认关闭；只有 `wechat.groups.enabled=true` 且群在 `allow` 白名单里才响应；
  · 只聊天，**永不**给任务权限（群成员不可信）；
  · 默认必须 @ 才回；被 @ 后去掉 @ 前缀再交给模型；
  · 每群每小时回复上限（默认 10），超了不回复并写审计；
  · 不参与主动问候、长期记忆摘要、情景抽取（避免群聊污染一对一记忆）。

CO-R9-006：群 @ 优先使用消息原文中的可追溯 `<atuserlist>` 账号清单；无该证据时
才回退到文本解析。文本规则要求 @ 出现在起点或分隔符后，完整昵称精确匹配，且昵称后
不得紧跟字母/数字/下划线/连字符等续写字符，因此普通邮件地址、URL 片段、带点号/空格
昵称、引用内容与窄空白均可正确处理。
"""
from __future__ import annotations

import html as _html
import logging
import re
import threading
import time

LOG = logging.getLogger("groups")

_LOCK = threading.Lock()
_SENT: dict[str, list[float]] = {}

_REFERMSG_RE = re.compile(r"<refermsg[\s\S]*?</refermsg>", re.I)
_REFERMSG_ESC_RE = re.compile(r"&lt;refermsg[\s\S]*?&lt;/refermsg&gt;", re.I)
_ATUSERLIST_RE = re.compile(r"<atuserlist[^>]*>(.*?)</atuserlist>", re.I | re.S)
_ACCOUNT_RE = re.compile(r"[A-Za-z0-9_\-]{2,}")
_LEAD_AT_RE = re.compile(r"^\s*[@\uff20][^\s\u2005\u2009\u3000]+[\s\u2005\u2009\u3000]*")


def is_group(chat_id: str) -> bool:
    return str(chat_id or "").endswith("@chatroom")


def _names(contact: dict) -> list[str]:
    out = []
    for k in ("mention_names", "self_names", "name"):
        v = contact.get(k)
        if isinstance(v, (list, tuple)):
            out.extend(str(x).strip() for x in v if str(x).strip())
        elif v:
            out.append(str(v).strip())
    return [x for x in dict.fromkeys(out) if x]


def extract_mention_ids(raw_content: str) -> list[str] | None:
    """从可信来源 XML（消息库 source 字段）的 `<atuserlist>` 提取被 @ 的账号 id。

    返回 None 表示来源不可用/没有可追溯清单（允许按确切文本规则回退）；
    返回 [] 表示来源明确给出空的 @ 清单（确认没有 @ 任何人）。
    注意：调用方必须传入可信元数据来源，不得把消息正文或引用文本当作本函数输入。
    """
    if raw_content is None:
        return None
    raw = str(raw_content)
    if "atuserlist" not in raw:
        return None
    text = raw
    for _ in range(3):
        un = _html.unescape(text)
        if un == text:
            break
        text = un
    blocks = _ATUSERLIST_RE.findall(text)
    if not blocks:
        return None
    out: list[str] = []
    for block in blocks:
        inner = re.sub(r"<!\[CDATA\[(.*?)\]\]>", r"\1", str(block or ""), flags=re.S)
        for tok in _ACCOUNT_RE.findall(inner):
            if tok not in out:
                out.append(tok)
    return out


def _is_continuation(ch: str) -> bool:
    """昵称后的续写字符：字母/数字/下划线/连字符/全角字母数字均视为更长昵称。"""
    if not ch:
        return False
    return ch.isalnum() or ch in "_-@"


def _continuation_at(t: str, end: int) -> bool:
    """CO-R10-006：点号/间隔点后紧跟续写字符时也属于更长昵称（如 Fixture.Official）。

    句末单点/逗号等标点（后面是空白或结束）仍允许，兼顾昵称前后的正常标点。
    """
    if end >= len(t):
        return False
    ch = t[end]
    if _is_continuation(ch):
        return True
    if ch in ".·" and end + 1 < len(t) and _is_continuation(t[end + 1]):
        return True
    return False


def _prev_ok(ch: str) -> bool:
    """@ 只能出现在文本起点、空白或明确分隔标点后，排除邮件/URL 片段。"""
    if not ch:
        return True
    if ch.isspace():
        return True
    return ch in ",，。:：;；!！?？、\"'”’(（[【{<|｜"


def strip_mention(text: str, names: list[str]) -> tuple[bool, str]:
    """检测并去掉 @提及。返回 (是否被 @, 清理后的文本)。

    规则（CO-R9-006）：
      · 先移除引用块（含转义形式），引用里的旧 @ 不触发；
      · 全角＠按半角 @ 处理；仅接受文本起点、空白或分隔标点后的 @；
      · 完整昵称精确匹配（昵称本身可含点号、空格、下划线、连字符）；
      · 昵称后不得紧跟更长的续写字符；`@Alias_team`/`@Alias-team`/`@Alias员` 拒绝；
      · 普通地址/邮箱片段（如 foo@Bar.com）因 @ 前是字母而拒绝。
    """
    t = (text or "").strip()
    if not t:
        return False, ""
    t = t.replace("\uff20", "@")
    t = _REFERMSG_RE.sub(" ", t)
    t = _REFERMSG_ESC_RE.sub(" ", t)
    wanted = sorted({str(n).strip() for n in (names or []) if str(n).strip()},
                    key=len, reverse=True)
    if not wanted:
        return False, t

    for i, ch in enumerate(t):
        if ch != "@":
            continue
        if not _prev_ok(t[i - 1] if i > 0 else ""):
            continue
        for name in wanted:
            end = i + 1 + len(name)
            if t[i + 1:end] != name:
                continue
            if _continuation_at(t, end):
                continue
            cleaned = (t[:i] + t[end:]).strip()
            cleaned = cleaned.lstrip(" \t\r\n\u3000\u2005\u2009\u00a0，,：:;；、.。!！?？")
            return True, cleaned
    return False, t


def allow_reply(chat_id: str, limit_per_hour: int = 10, store=None) -> bool:
    """每群每小时回复上限。

    ★ v4.0.3（交叉审核 P2-10）：优先落 state_kv（重启不清零、进程间一致），
      没有 store 时退回进程内计数（自检/离线场景）。
    """
    now = time.time()
    with _LOCK:
        if store is not None:
            try:
                key = f"group_rl:{chat_id}"
                d = store.get_state(key) or {}
                arr = [float(t) for t in (d.get("ts") or []) if now - float(t) < 3600]
                if len(arr) >= max(1, int(limit_per_hour)):
                    store.set_state(key, {"ts": arr})
                    LOG.info("🤐 群回复限流：%s 已达 %d 条/小时", chat_id, int(limit_per_hour))
                    try:
                        store.audit("group_rate_limited",
                                    f"{chat_id} {len(arr)}/{int(limit_per_hour)} per hour")
                    except Exception:
                        pass
                    return False
                arr.append(now)
                store.set_state(key, {"ts": arr})
                return True
            except Exception:
                pass
        arr = [t for t in _SENT.get(chat_id, []) if now - t < 3600]
        if len(arr) >= max(1, int(limit_per_hour)):
            _SENT[chat_id] = arr
            return False
        arr.append(now)
        _SENT[chat_id] = arr
        return True


def group_prepare(text: str, contact: dict, self_names: list[str] | None = None,
                  store=None, has_recent_media: bool = False,
                  mention_ids: list[str] | None = None,
                  self_account_id: str = "",
                  mention_meta: str | None = None) -> tuple[bool, str]:
    """群消息预处理：白名单 / 回复策略 / 限流。返回 (是否处理, 文本)。

    reply_mode:
      mention_only（默认）→ 必须 @
      keywords            → 命中关键词就回（可同时 @）
      auto                → 每条都回（商家客服群用，风险最高）

    mention_ids（可追溯的 atuserlist 账号清单）优先于文本规则；传入时必须同时给出
    self_account_id，否则 fail closed。没有可核账号证据时零触发且不写限流状态。
    """
    _gn = str(contact.get("name") or "").strip()
    mode = str(contact.get("reply_mode") or
               ("mention_only" if contact.get("require_mention", True) else "auto")).lower()
    if mode not in ("mention_only", "keywords", "auto"):
        mode = "mention_only"

    names: list[str] = []
    if self_names is not None:
        names = [str(x).strip() for x in self_names if str(x).strip()]
        names = [x for x in dict.fromkeys(names) if x and x != _gn]
        if not names and mode == "mention_only":
            _raw = str(text or "") + " " + str(" ".join(mention_ids or []))
            if "@" in _raw or "\uff20" in _raw:
                try:
                    LOG.info("群 @ 忽略：本机账号昵称不可确认（群=%s）",
                             contact.get("wxid") or contact.get("chatroom") or "")
                except Exception:
                    pass
                try:
                    if store is not None:
                        store.audit("group_mention_identity_unavailable",
                                    f"group={contact.get('wxid') or contact.get('chatroom') or ''} reason=no_confirmed_self_identity")
                except Exception:
                    pass
            return False, ""
    else:
        _explicit = []
        for _k in ("mention_names", "self_names"):
            _v = contact.get(_k)
            if isinstance(_v, (list, tuple)):
                _explicit.extend(str(x).strip() for x in _v if str(x).strip())
            elif _v:
                _explicit.append(str(_v).strip())
        _explicit = [x for x in dict.fromkeys(_explicit) if x]
        if _explicit:
            names = [x for x in _explicit if x != _gn]
            if not names:
                names = [x for x in _names(contact) if x != _gn]
        else:
            names = [x for x in _names(contact) if x != _gn]

    if mention_meta == "unavailable":
        mention_ids = None
    if mention_ids is not None and mode == "mention_only":
        if mention_meta == "confirmed_empty":
            # 可信元数据明确给出空 @ 清单：确认没有 @ 本账号，零入轮零限流
            try:
                if store is not None:
                    store.audit("group_mention_empty_confirmed",
                                f"group={contact.get('wxid') or contact.get('chatroom') or ''}")
            except Exception:
                pass
            return False, ""
        account = str(self_account_id or "").strip()
        if not account:
            try:
                if store is not None:
                    store.audit("group_mention_identity_unavailable",
                                "reason=no_self_account_for_mention_list")
            except Exception:
                pass
            return False, ""
        mentioned = account in {str(x).strip() for x in mention_ids if str(x).strip()}
        if not mentioned:
            try:
                if store is not None:
                    store.audit("group_mention_other_accounts",
                                f"group={contact.get('wxid') or contact.get('chatroom') or ''} count={len(mention_ids)}")
            except Exception:
                pass
            return False, ""
        cleaned = str(text or "").strip()
        _ok_txt, _cleaned_txt = strip_mention(cleaned, names)
        if _ok_txt:
            cleaned = _cleaned_txt
        else:
            cleaned = _LEAD_AT_RE.sub("", cleaned).strip()
            cleaned = cleaned.lstrip(" \t\r\n\u3000\u2005\u2009\u00a0，,：:;；、.。!！?？")
    else:
        mentioned, cleaned = strip_mention(text, names)
    if mode == "mention_only" and not mentioned:
        return False, ""
    if mode == "keywords" and not mentioned:
        kws = [str(k).strip() for k in (contact.get("keywords") or []) if str(k).strip()]
        if not kws or not any(k in (text or "") for k in kws):
            return False, ""
    if not cleaned:
        if not mentioned:
            return False, ""
        if has_recent_media:
            cleaned = ("（对方刚发了图片/表情并@你，没有配文；先看上文最近几条，"
                       "判断他想让你看什么再回）")
        else:
            cleaned = ("（对方只发了一条@你，没带正文；立刻看上文里他最近说的话，"
                       "回应那个，别回空话）")

    _gid = str(contact.get("chatroom") or contact.get("wxid") or "")
    if not allow_reply(_gid,
                       int(contact.get("max_replies_per_hour", 10) or 10), store=store):
        return False, ""
    return True, cleaned


def resolve_self_account(reader, cfg: dict | None = None) -> dict:
    """从当前 reader / 同账号只读副本解析 (账号 wxid + 昵称) 的成对证据。

    CO-R9-006：必须同时具备非空账号 ID 与非空昵称，且账号与 reader/配置已知本人
    wxid 一致；缺任一字段、读取异常、账号不一致或只拿到昵称都返回 {}（零信任）。
    """
    if reader is None:
        return {}
    rid = str(getattr(reader, "self_wxid", "") or "").strip()
    try:
        cfg_id = str((((cfg or {}).get("wechat") or {}).get("self_wxid")) or "").strip()
    except Exception:
        cfg_id = ""
    if rid and cfg_id and rid != cfg_id:
        return {}
    want = rid or cfg_id

    def _pair(info, source: str) -> dict:
        if not isinstance(info, dict) or info.get("error"):
            return {}
        u = str(info.get("username") or "").strip()
        n = str(info.get("nick_name") or "").strip()
        if not u or not n:
            return {}
        if want and u != want:
            return {}
        return {"wxid": u, "nick_name": n, "source": source}

    try:
        info = reader.self_info()
    except Exception:
        info = None
    got = _pair(info, "self_info")
    if got:
        return got
    db = getattr(reader, "db", None)
    if db is None:
        return {}
    if hasattr(db, "get_self_info"):
        try:
            dbi = db.get_self_info()
        except Exception:
            dbi = None
        got = _pair(dbi, "replica_self_info")
        if got:
            return got
    if want and hasattr(db, "search_contact"):
        try:
            hits = db.search_contact(want) or []
        except Exception:
            hits = []
        for h in hits:
            if not isinstance(h, dict):
                continue
            got = _pair({"username": h.get("username"), "nick_name": h.get("nick_name")},
                        "replica_search")
            if got:
                return got
    return {}
