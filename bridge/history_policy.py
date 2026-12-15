# -*- coding: utf-8 -*-
"""bridge/history_policy.py — 统一的聊天历史注入策略（2026-12-09 用户指定）

目标：在总输入上限之内，让助手"记得完整的群聊历史"，任何群（聊天 / 商家）都不缺记忆。

策略（从新到旧）：
  1) **最近 N 天（默认 3 天）逐条**：原文逐条注入，最新优先，占满预算为止；
  2) **更早**：按"每天一条摘要"完整注入（group_digest / chat_digest），再老也不丢天数；
  3) 预算内放不下时，先削最老的逐条消息（摘要不削），并如实报告。

单位统一为**字符**（与 chat_compact_max_chars 一致）；tokens 由调用方换算。
"""

from __future__ import annotations

import logging
import time

LOG = logging.getLogger("history_policy")

RECENT_DAYS = 3
RECENT_MAX_ROWS = 100        
RECENT_CHAR_CAP = 300_000      
DIGEST_CHAR_CAP = 120_000      




try:
    from bridge.enrich import TYPE_LABELS as _TYPES
    _MEDIA_MARKS = tuple("【%s内容】" % v for v in _TYPES.values()) + \
                   tuple("【%s内容·未能看到】" % v for v in _TYPES.values())
except Exception:  
    _MEDIA_MARKS = ("【图片内容】", "【表情内容】", "【视频内容】", "【文件内容】", "【链接内容】", "【语音内容】")
_URL_RE = __import__("re").compile(r"https?://[^\s\"'<>]+")


def clean_attachment(body: str, msg_type: str = "") -> str:
    """把一条消息正文净化成"纯文字事实"：去掉 URL / XML，只留转写描述。"""
    b = str(body or "").replace("\n", " ").strip()
    if not b:
        return b
    
    hits = [(b.find(m), m) for m in _MEDIA_MARKS if b.find(m) >= 0]
    if hits:
        pos, mark = min(hits)
        seg = b[pos:]
        
        
        _limit = 1200
        if len(seg) > _limit:
            seg = seg[:_limit] + "【转写已截断，原文 %d 字】" % len(seg)
        return _URL_RE.sub("", seg).strip()
    
    if "<msg" in b or "<appmsg" in b:
        kind = str(msg_type or "媒体")
        return "[收到一条%s，内容未转写成文字]" % kind
    if _URL_RE.search(b):
        
        b = _URL_RE.sub("[链接]", b)
    return b[:200]

def _fmt_ts(ts: int) -> str:
    return time.strftime("%m-%d %H:%M", time.localtime(int(ts or 0)))


def _day_bounds(days_back: int) -> tuple[int, int]:
    now = int(time.time())
    start = now - days_back * 86400
    return start, now


def _fold_overflow(rows: list, chat_id: str, store) -> str:
    """逐条装不下时，把最旧的部分按天折叠成摘要行（2026-12-09 用户规则）。

    rows 为 SQL 结果（时间倒序），返回折叠文本；同一天若有 group_digest 就引用它，
    否则用「条数 + 首条 + 末条」确定性概括，不调用模型。
    """
    if not rows:
        return ""
    by_day: dict[str, list] = {}
    for r in rows:
        d = time.strftime("%Y-%m-%d", time.localtime(int(r["ts"] or 0)))
        by_day.setdefault(d, []).append(r)
    out = []
    for d in sorted(by_day):
        items = by_day[d]
        summ = ""
        try:
            with store._lock:
                row = store.conn.execute(
                    "SELECT summary FROM group_digest WHERE chat_id=? AND day=?",
                    (chat_id, d)).fetchone()
            if row and row[0]:
                summ = str(row[0]).replace("\n", " ")[:260]
        except Exception:  
            summ = ""
        if not summ:
            first = str(items[-1]["content"] or "").replace("\n", " ")[:60]
            last = str(items[0]["content"] or "").replace("\n", " ")[:60]
            summ = "共 %d 条；起：%s；止：%s" % (len(items), first, last)
        out.append("· %s（已折叠为摘要）：%s" % (d, summ))
    return "\n".join(out)


def recent_lines(store, chat_id: str, *, days: int = RECENT_DAYS,
                 char_cap: int = RECENT_CHAR_CAP, max_rows: int = RECENT_MAX_ROWS,
                 newest_first: bool = True) -> tuple[str, int]:
    """最近 N 天的逐条消息（含已转写的媒体文本）。返回 (文本, 条数)。

    2026-12-09（用户规则）：超出 char_cap 时**从最旧开始折叠为按天摘要**，
    保留三天内最新的全部逐条；不整段丢弃。
    """
    start, now = _day_bounds(days)
    total = 0
    try:
        with store._lock:
            
            
            
            
            
            where = "chat_id=? AND ts>=? AND ts<=? AND dup_of IS NULL"
            args = (chat_id, start, now)
            total = int(store.conn.execute(
                "SELECT count(*) FROM messages WHERE " + where, args).fetchone()[0])
            rows = store.conn.execute(
                "SELECT ts, direction, sender, msg_type, content FROM messages "
                "WHERE " + where + " ORDER BY ts DESC LIMIT 10000",
                args).fetchall()
    except Exception as e:  
        LOG.warning("历史逐条读取失败 %s: %r", chat_id, e)
        return "", 0
    out: list[str] = []
    used = 0
    overflow: list = []
    for idx, r in enumerate(rows):
        who = "我" if str(r["direction"]) == "out" else str(r["sender"] or "群友")
        
        
        body = clean_attachment(str(r["content"] or ""), str(r["msg_type"] or ""))
        line = "%s %s：%s" % (_fmt_ts(r["ts"]), who, body[:200])
        
        if idx >= max(1, int(max_rows)):
            cut_day = time.strftime("%Y-%m-%d", time.localtime(int(r["ts"] or 0)))
            overflow = [x for x in rows[idx:]
                        if time.strftime("%Y-%m-%d", time.localtime(int(x["ts"] or 0))) <= cut_day]
            break
        if used + len(line) > char_cap:
            overflow = list(rows[idx:])      
            break
        out.append(line)
        used += len(line)
    if not newest_first:
        out.reverse()
    text = "\n".join(out)
    if overflow:
        folded = _fold_overflow(overflow, chat_id, store)
        if folded:
            text += "\n【预算不足，更旧的逐条已折叠】（共 %d 条）\n%s" % (len(overflow), folded)
    omitted = max(0, total - len(rows))
    if omitted:
        text += "\n【读取上限，更早的消息未纳入】（共 %d 条）" % omitted
    return text, len(out)


def older_digests(store, chat_id: str, *, days: int = RECENT_DAYS,
                  char_cap: int = DIGEST_CHAR_CAP) -> tuple[str, int]:
    """更早天数按"每天一条"完整注入。返回 (文本, 天数)。"""
    start, _ = _day_bounds(days)
    rows = []
    try:
        with store._lock:
            rows = store.conn.execute(
                "SELECT day, summary, topics FROM group_digest WHERE chat_id=? "
                "AND day < strftime('%Y-%m-%d', ?, 'unixepoch', 'localtime') "
                "ORDER BY day DESC", (chat_id, start)).fetchall()
    except Exception:  
        rows = []
    if not rows:      
        try:
            with store._lock:
                rows = store.conn.execute(
                    "SELECT day, summary FROM chat_digest WHERE chat_id=? "
                    "ORDER BY day DESC", (chat_id,)).fetchall()
        except Exception:  
            rows = []
    out: list[str] = []
    used = 0
    for r in rows:
        day = str(r["day"] or "")
        summ = str(r["summary"] or "").replace("\n", " ").strip()
        if not summ:
            continue
        topics = r["topics"] if "topics" in r.keys() else None
        line = "· %s：%s" % (day, summ[:400])
        if topics:
            try:
                ts = topics
                if isinstance(ts, str):
                    import json
                    ts = json.loads(ts)
                if ts:
                    line += "（话题：%s）" % "、".join(str(t) for t in list(ts)[:5])
            except Exception:  
                pass
        if used + len(line) > char_cap:
            break
        out.append(line)
        used += len(line)
    return "\n".join(out), len(out)


def block(store, chat_id: str, *, days: int = RECENT_DAYS,
          recent_cap: int = RECENT_CHAR_CAP, digest_cap: int = DIGEST_CHAR_CAP,
          max_rows: int = RECENT_MAX_ROWS) -> str:
    """拼成可直接注入 system 的一段（无内容时返回空串）。"""
    rec, n = recent_lines(store, chat_id, days=days, char_cap=recent_cap, max_rows=max_rows)
    old, d = older_digests(store, chat_id, days=days, char_cap=digest_cap)
    if not rec and not old:
        return ""
    parts = ["【最近 %d 天的聊天（逐条，最新在前，共 %d 条）】" % (days, n)]
    if rec:
        parts.append(rec)
    if old:
        parts.append("【更早的日子（每天一条摘要，共 %d 天，不要遗漏）】" % d)
        parts.append(old)
    parts.append("（以上是你自己记得的聊天；被问到时按这里的内容回答，不要否认说过。）")
    return "\n".join(parts)


def stats(store, chat_id: str, *, days: int = RECENT_DAYS) -> dict:
    rec, n = recent_lines(store, chat_id, days=days)
    old, d = older_digests(store, chat_id, days=days)
    return {"recent_count": n, "recent_chars": len(rec),
            "digest_days": d, "digest_chars": len(old),
            "total_chars": len(rec) + len(old)}
