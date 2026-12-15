# -*- coding: utf-8 -*-
"""bridge.group_memory — 群聊长期记忆（v4.4.0）

目标（所有者 2026-11-11）：
  · 500 人群，保留至少 1 年聊天记录；
  · 原始消息全量留在 messages 表（不删）；
  · 每天一份摘要（summary/topics/members/open_questions），不是整年压成一段；
  · 回复时：相关日摘要 + 当前相关原始消息 + 最近上下文；
  · 控制台/私聊问“总结这个群”时，能按天汇总。

设计边界：
  · 只读 messages，不改消息表；
  · 摘要失败不覆盖旧摘要，记审计；
  · 群摘要不注入非 owner 私聊（避免把群内容泄漏给朋友）。
"""
from __future__ import annotations

import datetime as _dt
import json
import logging
import re
import time

LOG = logging.getLogger("group_memory")

TABLE_SQL = """
CREATE TABLE IF NOT EXISTS group_digest(
    chat_id TEXT NOT NULL,
    day TEXT NOT NULL,
    summary TEXT NOT NULL,
    topics TEXT,
    members TEXT,
    open_questions TEXT,
    msg_count INTEGER DEFAULT 0,
    first_ts INTEGER DEFAULT 0,
    last_ts INTEGER DEFAULT 0,
    updated_at INTEGER DEFAULT 0,
    PRIMARY KEY(chat_id, day)
);
CREATE INDEX IF NOT EXISTS idx_group_digest_day ON group_digest(chat_id, day);
"""

SUMMARY_PROMPT = """你在整理一个微信群某一天的聊天记忆。只输出 JSON，不要多余文字：
{{
  "summary": "这一天群里发生了什么（≤800字，按话题分段，不要逐条复述）",
  "topics": ["话题1", "话题2"],
  "members": ["发言人/被提到的人名，最多10个"],
  "open_questions": ["还没解决的事，没有就空数组"]
}}
规则：
- 只写记录里真实出现的内容，禁止推测、禁止编造；
- 区分不同发言人，不要把多人的话合成一个人；
- 有明确结论/决定要写；闲聊可压缩；
- 没有内容的字段给空数组。
聊天记录：
{dialogue}
"""

MERGE_PROMPT = """把同一群同一天的旧摘要和新摘要合并成一份，只输出 JSON：
{{
  "summary": "合并后的当天摘要（≤800字）",
  "topics": ["去重后的话题"],
  "members": ["去重后的成员"],
  "open_questions": ["去重后的未解决事项"]
}}
旧摘要：
{old}
新摘要：
{new}
只写两边真实出现过的内容；冲突时以新摘要为准。
"""


def ensure(store) -> None:
    with store._lock:
        store.conn.executescript(TABLE_SQL)


def _day_str(ts: int | None = None) -> str:
    return time.strftime("%Y-%m-%d", time.localtime(int(ts or time.time())))


def _day_bounds(day: str) -> tuple[int, int]:
    d = _dt.datetime.strptime(day, "%Y-%m-%d")
    start = int(time.mktime(d.timetuple()))
    return start, start + 86400


def _start_ts(store, chat_id: str) -> int:
    """群记忆起点：只从实际接入当天开始，不回补安装前的历史。

    - 已有摘要的群（版本升级）：沿用最早摘要的 first_ts，不丢旧记忆；
    - 新群：首次调用时设为今天 00:00；之后固定，不随重启回补。
    """
    ensure(store)
    key = f"group_memory_start:{chat_id}"
    try:
        d = store.get_state(key) or {}
        
        
        if d.get("all") is True:
            return 0
        if int(d.get("ts") or 0) > 0:
            return int(d["ts"])
    except Exception:  
        pass
    start = 0
    with store._lock:
        r = store.conn.execute(
            "SELECT MIN(first_ts) t FROM group_digest WHERE chat_id=?", (chat_id,)).fetchone()
    if r and int(r["t"] or 0) > 0:
        start = int(r["t"])
    if not start:
        start = _day_bounds(_day_str())[0]
    try:
        store.set_state(key, {"ts": start})
    except Exception:  
        pass
    return start


def _tok(text: str) -> set[str]:
    t = re.sub(r"@\S+", " ", text or "")
    t = re.sub(r"\[.*?\]", " ", t)
    cn = re.findall(r"[\u4e00-\u9fff]", t)
    bg = {a + b for a, b in zip(cn, cn[1:])}
    return bg | set(re.findall(r"[a-z0-9]{2,}", t.lower()))


def _media_label(msg_type: str) -> str:
    mt = str(msg_type or "")
    if "图片" in mt:
        return "[图片]"
    if "表情" in mt:
        return "[表情]"
    if "文件" in mt:
        return "[文件]"
    if "语音" in mt:
        return "[语音]"
    if "视频" in mt:
        return "[视频]"
    return ""


def _latest_day(store, chat_id: str) -> str:
    """最近一条群消息所在的日期；跨午夜后仍能补前一天。"""
    with store._lock:
        r = store.conn.execute(
            "SELECT strftime('%Y-%m-%d', MAX(ts), 'unixepoch', 'localtime') d"
            " FROM messages WHERE chat_id=? AND dup_of IS NULL", (chat_id,)).fetchone()
    return str((r["d"] if r else "") or "")


_NAME_CACHE: dict[str, dict[str, str]] = {}


def _member_names(store, chat_id: str) -> dict[str, str]:
    """从群系统消息解析 username→nickname；500 人群也用同一张表，不额外查人。"""
    if chat_id in _NAME_CACHE:
        return _NAME_CACHE[chat_id]
    names: dict[str, str] = {}
    try:
        with store._lock:
            rows = store.conn.execute(
                "SELECT content FROM messages WHERE chat_id=? AND dup_of IS NULL"
                " AND (msg_type LIKE '%系统%' OR content LIKE '%sysmsg%')", (chat_id,)).fetchall()
        for r in rows:
            c = str(r["content"] or "")
            for m in re.finditer(
                    r"<username><!\[CDATA\[(.*?)\]\]></username>.*?"
                    r"<nickname><!\[CDATA\[(.*?)\]\]></nickname>", c, re.S):
                u, n = m.group(1).strip(), m.group(2).strip()
                if u and n:
                    names.setdefault(u, n)
    except Exception:  
        pass
    _NAME_CACHE[chat_id] = names
    return names


def _rows_for_day(store, chat_id: str, day: str) -> list[dict]:
    start, end = _day_bounds(day)
    mem_start = _start_ts(store, chat_id)
    with store._lock:
        rows = store.conn.execute(
            "SELECT * FROM messages WHERE chat_id=? AND dup_of IS NULL"
            " AND ts>=? AND ts<? AND ts>=? ORDER BY ts, id",
            (chat_id, start, end, mem_start)).fetchall()
    names = _member_names(store, chat_id)
    out = []
    for r in rows:
        r = dict(r)
        c = str(r.get("content") or "")
        mt = str(r.get("msg_type") or "")
        if "sysmsg" in c or "系统" in mt:
            continue
        sender = str(r.get("sender") or "")
        raw = c.strip()
        if sender and raw.startswith(sender + ":"):
            raw = raw[len(sender) + 1:].lstrip()
        label = _media_label(mt)
        if label:
            raw = label
        if not raw:
            continue
        r["_raw"] = raw
        r["_sender"] = sender
        r["_name"] = names.get(sender) or sender
        out.append(r)
    return out


def _dialogue(rows: list[dict], limit: int = 12000) -> str:
    lines = []
    for r in rows:
        hhmm = time.strftime("%H:%M", time.localtime(int(r.get("ts") or 0)))
        lines.append(f"[{hhmm}] {r.get('_name') or r.get('_sender') or '?'}：{r.get('_raw') or ''}")
    text = "\n".join(lines)
    return text[:limit]


def _chunks(rows: list[dict], size: int = 80) -> list[list[dict]]:
    return [rows[i:i + size] for i in range(0, len(rows), size)]


def _clean_list(v, maxn: int = 10) -> list[str]:
    if not isinstance(v, list):
        return []
    out = []
    for x in v:
        s = str(x or "").strip()
        if s and s not in out:
            out.append(s[:60])
    return out[:maxn]


def _normalize(d: dict) -> dict:
    if not isinstance(d, dict) or d.get("_parse_error"):
        return {}
    return {
        "summary": str(d.get("summary") or "").strip()[:1200],
        "topics": _clean_list(d.get("topics"), 12),
        "members": _clean_list(d.get("members"), 12),
        "open_questions": _clean_list(d.get("open_questions"), 10),
    }


def _merge(llm, old: dict, new: dict) -> dict:
    if not old:
        return new
    try:
        raw = llm.chat_json([{"role": "user", "content": MERGE_PROMPT.format(
            old=json.dumps(old, ensure_ascii=False)[:3000],
            new=json.dumps(new, ensure_ascii=False)[:3000])}],
            max_tokens=2000, temperature=0.1, thinking="disabled")
        m = _normalize(raw)
        if m:
            return m
    except Exception as e:  
        LOG.warning("群摘要合并失败（拼接兜底）：%r", e)
    s = (old.get("summary") or "") + "\n" + (new.get("summary") or "")
    return {"summary": s.strip()[:1200],
            "topics": list(dict.fromkeys((old.get("topics") or []) + (new.get("topics") or [])))[:12],
            "members": list(dict.fromkeys((old.get("members") or []) + (new.get("members") or [])))[:12],
            "open_questions": list(dict.fromkeys((old.get("open_questions") or []) +
                                                 (new.get("open_questions") or [])))[:10]}


def _summarize(llm, rows: list[dict], chat_id: str, day: str) -> dict:
    parts = []
    for chunk in _chunks(rows):
        try:
            raw = llm.chat_json([{"role": "user", "content": SUMMARY_PROMPT.format(
                dialogue=_dialogue(chunk))}],
                max_tokens=2000, temperature=0.1, thinking="disabled")
            d = _normalize(raw)
            if d and d.get("summary"):
                parts.append(d)
        except Exception as e:  
            LOG.warning("群摘要分块失败（跳过该块）：%r", e)
    if not parts:
        return {}
    merged = parts[0]
    for p in parts[1:]:
        merged = _merge(llm, merged, p)
    return merged


_JSON_FIELDS = ("topics", "members", "open_questions")


def _decode_fields(d: dict, *, chat_id: str, day: str) -> bool:
    """把 group_digest 行的 3 个 JSON 文本字段解码为 list。

    ★ 审核 B-1：任一字段损坏 → 记 warning 并返回 corrupt=True，且**不改写 DB**。
      内存里用空列表占位仅供只读渲染；损坏原文留在库里，由调用方决定是否覆盖。
    """
    corrupt = False
    for k in _JSON_FIELDS:
        raw = d.get(k)
        if raw in (None, ""):
            d[k] = []
            continue
        try:
            d[k] = json.loads(raw)
        except Exception as e:  
            LOG.warning("群摘要 JSON 字段损坏 chat=%s day=%s field=%s: %r；本次不覆盖旧行",
                        chat_id, day, k, e)
            d[k] = []
            corrupt = True
    return corrupt


def _load(store, chat_id: str, day: str) -> dict:
    """兼容旧调用：只返回摘要 dict（损坏字段内存里置空，供只读/存在性判断用）。"""
    d, _ = _load_checked(store, chat_id, day)
    return d


def _load_checked(store, chat_id: str, day: str) -> tuple[dict, bool]:
    """返回 (摘要, 是否损坏)。对齐 chat_memory.load_checked 的 fail-closed 口径。"""
    with store._lock:
        r = store.conn.execute(
            "SELECT * FROM group_digest WHERE chat_id=? AND day=?", (chat_id, day)).fetchone()
    if not r:
        return {}, False
    d = dict(r)
    corrupt = _decode_fields(d, chat_id=chat_id, day=day)
    return d, corrupt


def _load_days(store, chat_id: str, days: int = 365) -> list[dict]:
    since = _day_str(max(time.time() - max(1, days) * 86400, _start_ts(store, chat_id)))
    with store._lock:
        rows = store.conn.execute(
            "SELECT * FROM group_digest WHERE chat_id=? AND day>=? ORDER BY day DESC",
            (chat_id, since)).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        _decode_fields(d, chat_id=chat_id, day=str(d.get("day") or "?"))
        out.append(d)
    return out



def recent_block(store, chat_id: str, days: int = 3, max_chars: int = 900) -> str:
    """最近若干天的群记忆摘要，供回复上下文注入（2026-12-09 补）。

    背景：`group_digest` 一直在随聊天更新，但**回复链路从未读取它**
    （只在 group_memory 内部生成/查询、控制台展示）。于是"群记忆在更新"
    与"回复记得"是两件事：模型只拿到最近 28 条原文 + 3 条召回片段。
    """
    try:
        rows = _load_days(store, chat_id, days=max(1, int(days)))
    except Exception:  
        return ""
    lines = []
    for d in rows:
        day = str(d.get("day") or "")
        summ = str(d.get("summary") or "").strip().replace("\n", " ")
        topics = d.get("topics") or []
        if isinstance(topics, str):
            topics = [topics]
        head = ("· %s：%s" % (day, summ))[:260]
        if topics:
            head += "（话题：%s）" % "、".join(str(t) for t in list(topics)[:5])
        lines.append(head)
    if not lines:
        return ""
    body = "\n".join(lines)
    if len(body) > max_chars:
        body = body[:max_chars] + "…"
    return ("【这个群最近的记忆】（按天摘要，只作背景；与本轮无关就不要提）\n" + body)


def _upsert(store, chat_id: str, day: str, d: dict, rows_all: list[dict]) -> None:
    now = int(time.time())
    first = int(rows_all[0].get("ts") or 0) if rows_all else 0
    last = int(rows_all[-1].get("ts") or 0) if rows_all else 0
    with store._lock:
        store.conn.execute(
            "INSERT INTO group_digest(chat_id,day,summary,topics,members,open_questions,"
            "msg_count,first_ts,last_ts,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?)"
            " ON CONFLICT(chat_id,day) DO UPDATE SET summary=excluded.summary,"
            " topics=excluded.topics, members=excluded.members,"
            " open_questions=excluded.open_questions, msg_count=excluded.msg_count,"
            " first_ts=excluded.first_ts, last_ts=excluded.last_ts, updated_at=excluded.updated_at",
            (chat_id, day, d.get("summary") or "",
             json.dumps(d.get("topics") or [], ensure_ascii=False),
             json.dumps(d.get("members") or [], ensure_ascii=False),
             json.dumps(d.get("open_questions") or [], ensure_ascii=False),
             len(rows_all), first, last, now))
    try:
        store.audit("group_digest", f"{chat_id} {day} n={len(rows_all)}")
    except Exception:  
        pass


def missing_days(store, chat_id: str, *, days: int = 365) -> list[str]:
    """最近 N 天里有消息、但没有日摘要的日期（升序）。"""
    ensure(store)
    since = _day_str(time.time() - max(1, days) * 86400)
    start = _start_ts(store, chat_id)
    with store._lock:
        rows = store.conn.execute(
            "SELECT DISTINCT strftime('%Y-%m-%d', ts, 'unixepoch', 'localtime') d"
            " FROM messages WHERE chat_id=? AND dup_of IS NULL AND ts>=? AND ts>=?"
            " ORDER BY d", (chat_id, int(time.time()) - max(1, days) * 86400, start)).fetchall()
        have = {r["day"] for r in store.conn.execute(
            "SELECT day FROM group_digest WHERE chat_id=? AND day>=?", (chat_id, since)).fetchall()}
    return [str(r["d"]) for r in rows if str(r["d"]) not in have]


def update(store, llm, chat_id: str, *, force: bool = False) -> dict:
    """更新“今天”的群摘要；增量追加，失败不覆盖旧摘要。"""
    ensure(store)
    latest = _latest_day(store, chat_id) or _day_str()
    
    if force or not _load(store, chat_id, latest) or pending(store, chat_id) > 0:
        day = latest
    else:
        miss = missing_days(store, chat_id, days=365)
        if not miss:
            return {"ok": True, "skipped": True, "reason": "没有新消息/缺口", "day": latest}
        day = miss[0]
    old, corrupt = _load_checked(store, chat_id, day)
    if corrupt:
        
        
        try:
            store.audit("group_memory_update_failed",
                        f"{chat_id} {day} 摘要 JSON 字段损坏，已跳过（未覆盖）")
        except Exception:  
            pass
        return {"ok": False, "reason": "旧摘要 JSON 损坏，已停止更新（不覆盖）；建议重建", "day": day}
    all_rows = _rows_for_day(store, chat_id, day)
    if not all_rows:
        return {"ok": True, "skipped": True, "reason": "今天没有消息", "day": day}
    since = int(old.get("last_ts") or 0) if old else 0
    new_rows = all_rows if (force or not old) else [r for r in all_rows
                                                    if int(r.get("ts") or 0) > since]
    if not new_rows:
        return {"ok": True, "skipped": True, "reason": "没有新消息", "day": day}
    new = _summarize(llm, new_rows, chat_id, day)
    if not new:
        return {"ok": False, "reason": "摘要失败（保留旧摘要）", "day": day}
    merged = _merge(llm, old, new) if old and not force else new
    _upsert(store, chat_id, day, merged, all_rows)
    return {"ok": True, "day": day, "new": len(new_rows), "total": len(all_rows),
            "summary": merged.get("summary") or ""}


def rebuild(store, llm, chat_id: str, *, days: int = 365) -> dict:
    """按天重建最近 N 天有消息的群摘要（供控制台/工具）。"""
    ensure(store)
    since = max(int(time.time()) - max(1, days) * 86400, _start_ts(store, chat_id))
    with store._lock:
        rows = store.conn.execute(
            "SELECT DISTINCT strftime('%Y-%m-%d', ts, 'unixepoch', 'localtime') d"
            " FROM messages WHERE chat_id=? AND dup_of IS NULL AND ts>=? ORDER BY d",
            (chat_id, since)).fetchall()
    done = 0
    for r in rows:
        day = r["d"]
        if not _rows_for_day(store, chat_id, day):
            continue
        res = update(store, llm, chat_id, force=True) if day == _day_str() else None
        if res is None:
            
            all_rows = _rows_for_day(store, chat_id, day)
            d = _summarize(llm, all_rows, chat_id, day)
            if d:
                _upsert(store, chat_id, day, d, all_rows)
                done += 1
        elif res.get("ok"):
            done += 1
    return {"ok": True, "days": len(rows), "written": done}


def has_digest(store, chat_id: str) -> bool:
    """最新消息日是否已有摘要；没有则后台应先补一次，不看 pending 阈值。"""
    ensure(store)
    day = _latest_day(store, chat_id)
    return bool(day and _load(store, chat_id, day))


def pending(store, chat_id: str) -> int:
    ensure(store)
    day = _latest_day(store, chat_id) or _day_str()
    old = _load(store, chat_id, day)
    since = int(old.get("last_ts") or 0) if old else 0
    start, end = _day_bounds(day)
    mem_start = _start_ts(store, chat_id)
    with store._lock:
        r = store.conn.execute(
            "SELECT COUNT(*) n FROM messages WHERE chat_id=? AND dup_of IS NULL"
            " AND ts>=? AND ts<? AND ts>? AND ts>=?",
            (chat_id, start, end, since, mem_start)).fetchone()
    return int(r["n"] or 0)


def render_relevant(store, chat_id: str, query: str, *, days: int = 365,
                    limit: int = 3) -> str:
    """相关日摘要；无相关时取最近 2 天。"""
    ensure(store)
    rows = _load_days(store, chat_id, days)
    if not rows:
        return ""
    q = _tok(query)
    if q:
        now = time.time()
        scored = []
        for d in rows:
            blob = (d.get("summary") or "") + " " + " ".join(d.get("topics") or [])
            rel = len(q & _tok(blob))
            if rel <= 0:
                continue
            try:
                age = max(0.0, (now - time.mktime(time.strptime(d["day"], "%Y-%m-%d"))) / 86400.0)
            except Exception:  
                age = 365.0
            scored.append((rel / max(1, len(q)) * 4 + 1 / (1 + age), d))
        scored.sort(key=lambda x: x[0], reverse=True)
        rows = [d for _, d in scored[:limit]] or rows[:2]
    else:
        rows = rows[:2]
    lines = ["- 【群聊长期记忆·近一年（按天摘要）】"]
    for d in rows:
        topics = "；".join((d.get("topics") or [])[:5])
        lines.append(f"  {d['day']}：{d.get('summary') or ''}"
                     + (f"（话题：{topics}）" if topics else ""))
    return "\n".join(lines)


def render_all(store, chat_id: str, *, days: int = 365, limit: int = 14) -> str:
    ensure(store)
    rows = _load_days(store, chat_id, days)[:max(1, limit)]
    if not rows:
        return ""
    lines = [f"- 【群聊长期记忆·最近 {len(rows)} 天摘要】"]
    for d in rows:
        lines.append(f"  {d['day']}：{d.get('summary') or ''}")
    return "\n".join(lines)


def render_year(store, chat_id: str, *, days: int = 365, months: int = 12) -> str:
    """近一年按月视图：每月取最后一份日摘要，避免 365 条日摘要撑爆 prompt。"""
    ensure(store)
    rows = _load_days(store, chat_id, days)
    if not rows:
        return ""
    buckets: dict[str, dict] = {}
    for d in reversed(rows):              
        buckets[str(d["day"])[:7]] = d
    keys = sorted(buckets)[-max(1, months):]
    lines = [f"- 【群聊长期记忆·近一年（按月，{len(keys)} 个月）】"]
    for k in keys:
        d = buckets[k]
        lines.append(f"  {k}：{d.get('summary') or ''}")
    return "\n".join(lines)


def summary(store, chat_id: str, *, days: int = 365, limit: int = 31) -> dict:
    ensure(store)
    rows = _load_days(store, chat_id, days)[:max(1, limit)]
    return {"chat_id": chat_id, "days": days, "count": len(rows), "days_data": rows}
