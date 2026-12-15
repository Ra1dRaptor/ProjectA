# -*- coding: utf-8 -*-
"""bridge.memory_ledger — 两年记忆的 L1 事件账本 + L2 月报（v4.1.0 B2）

设计依据：`docs/人格系统审核与优化方案_v4.1.md` §8。

为什么单独一个模块：
  · `chat_digest` 是"画像/摘要"，每次合并都会整体重写；跑两年会重写几百次，
    早期细节被反复压缩掉。
  · 事件账本 `memory_events` **append-only**：一条 = 日期 + 主体 + 做了什么 +
    实体 + 原话锚点；不参与重写，所以"2027 年 3 月那次搬家"永远在原处。
  · 月报 `memory_months` 每月一条 ≤200 字；过去的月份写完不改（final=1），
    当月可补写；替代 `timeline` 的 300 条硬顶。

约束：
  · 只动自己的两张表，**不改 `store.py` 的 `_SCHEMA`**（设计 §1.4）；
  · 读只走 SQL + 规则，**0 次模型调用**；
  · 写失败只记日志与审计，不影响主流程（宁可停更，不写坏数据）。
"""
from __future__ import annotations

import hashlib
import logging
import re
import time
from typing import Any

LOG = logging.getLogger("memory_ledger")

_SCHEMA = """
CREATE TABLE IF NOT EXISTS memory_events (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    chat_id      TEXT NOT NULL,
    date         TEXT NOT NULL,              -- YYYY-MM-DD / YYYY-MM / 空串
    subject      TEXT DEFAULT '',            -- 谁（他/你/旁人）
    action       TEXT NOT NULL,              -- 做了什么（一句话）
    entities     TEXT DEFAULT '',            -- 人/物/地点
    quote        TEXT DEFAULT '',            -- 原话锚点（可空）
    source_msg_id INTEGER DEFAULT 0,
    created_at   INTEGER NOT NULL,
    dedupe_key   TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_mem_events
    ON memory_events(chat_id, dedupe_key);
CREATE INDEX IF NOT EXISTS idx_mem_events_date
    ON memory_events(chat_id, date);

CREATE TABLE IF NOT EXISTS memory_months (
    chat_id      TEXT NOT NULL,
    month        TEXT NOT NULL,              -- YYYY-MM
    summary      TEXT NOT NULL,
    source_count INTEGER DEFAULT 0,
    final        INTEGER DEFAULT 0,          -- 1=该月已结束，永不重写
    created_at   INTEGER NOT NULL,
    updated_at   INTEGER NOT NULL,
    PRIMARY KEY (chat_id, month)
);
"""

_YM = re.compile(r"^(\d{4})-(\d{2})")
_CN_YEAR = {"〇": "0", "零": "0", "一": "1", "二": "2", "三": "3", "四": "4",
            "五": "5", "六": "6", "七": "7", "八": "8", "九": "9"}


_STOP = (
    "为什么", "是不是", "有没有", "还记得", "记得", "以前", "那次", "那个", "这个",
    "什么", "怎么", "我们", "你们", "他们", "你还", "不是", "后来", "现在", "当时",
    "吗", "呢", "吧", "啊", "呀", "的", "了", "过", "我", "你", "他", "她",
)


def ensure(store) -> None:
    """建表（幂等）。放在 chat_memory.ensure() 同层，不动 store.py。"""
    with store._lock:
        store.conn.executescript(_SCHEMA)
        store.conn.commit()


def _clean(s: Any, n: int = 200) -> str:
    return re.sub(r"\s+", " ", str(s or "")).strip()[:n]


def _norm_date(raw: str) -> str:
    """只接受 YYYY-MM-DD / YYYY-MM / YYYY；其余返回空串（不猜）。"""
    s = str(raw or "").strip()
    m = re.match(r"^(\d{4})[-/年](\d{1,2})(?:[-/月](\d{1,2}))?", s)
    if not m:
        return ""
    y, mo, d = m.group(1), int(m.group(2)), m.group(3)
    if not 1 <= mo <= 12:
        return ""
    if d:
        dd = int(d)
        if 1 <= dd <= 31:
            return f"{y}-{mo:02d}-{dd:02d}"
    return f"{y}-{mo:02d}"


def _dedupe(chat_id: str, date: str, action: str, entities: str,
            subject: str = "", quote: str = "", source_msg_id: int = 0) -> str:
    
    
    key = f"{chat_id}|{date}|{action}|{entities}|{subject}|{quote}|{source_msg_id}"
    return hashlib.sha1(key.encode("utf-8")).hexdigest()[:20]


def append_events(store, chat_id: str, events: list[dict],
                  *, source_msg_id: int = 0) -> int:
    """追加事件（append-only）。重复的自动忽略；返回真正写入条数。"""
    if not events:
        return 0
    ensure(store)
    now = int(time.time())
    n = 0
    with store._lock:
        for e in events:
            if not isinstance(e, dict):
                continue
            action = _clean(e.get("action") or e.get("event") or "", 200)
            if not action:
                continue
            date = _norm_date(str(e.get("date") or ""))
            subject = _clean(e.get("subject") or "", 20)
            entities = _clean(e.get("entities") or "", 80)
            quote = _clean(e.get("quote") or "", 120)
            key = _dedupe(chat_id, date, action, entities, subject, quote,
                          int(source_msg_id or 0))
            cur = store.conn.execute(
                "INSERT OR IGNORE INTO memory_events"
                "(chat_id,date,subject,action,entities,quote,source_msg_id,created_at,dedupe_key)"
                " VALUES(?,?,?,?,?,?,?,?,?)",
                (chat_id, date, subject, action, entities, quote,
                 int(source_msg_id or 0), now, key))
            n += cur.rowcount or 0
        store.conn.commit()
    if n:
        try:
            store.audit("memory_events_append", f"{chat_id} +{n}")
        except Exception:  
            pass
    return n


def set_month(store, chat_id: str, month: str, summary: str,
              *, source_count: int = 0) -> bool:
    """写月报。

    规则（§8.2）：过去的月份写完不改；当月可补写。
    `final` 在月份滚动后由 `finalize_past_months()` 置 1。
    """
    month = str(month or "")[:7]
    if not re.match(r"^\d{4}-\d{2}$", month):
        return False
    text = _clean(summary, 200)
    if not text:
        return False
    ensure(store)
    now = int(time.time())
    cur_month = time.strftime("%Y-%m")
    with store._lock:
        row = store.conn.execute(
            "SELECT final FROM memory_months WHERE chat_id=? AND month=?",
            (chat_id, month)).fetchone()
        if row is None:
            store.conn.execute(
                "INSERT INTO memory_months"
                "(chat_id,month,summary,source_count,final,created_at,updated_at)"
                " VALUES(?,?,?,?,?,?,?)",
                (chat_id, month, text, int(source_count or 0),
                 0 if month >= cur_month else 1, now, now))
        else:
            if int(row["final"] or 0) == 1:
                return False
            store.conn.execute(
                "UPDATE memory_months SET summary=?, source_count=?, updated_at=?"
                " WHERE chat_id=? AND month=?",
                (text, int(source_count or 0), now, chat_id, month))
        store.conn.commit()
    try:
        store.audit("memory_month_set", f"{chat_id} {month} {len(text)}字")
    except Exception:  
        pass
    return True


def finalize_past_months(store, chat_id: str = "") -> int:
    """把已结束月份标成 final=1（之后永不重写）。"""
    ensure(store)
    cur = time.strftime("%Y-%m")
    with store._lock:
        if chat_id:
            cur_obj = store.conn.execute(
                "UPDATE memory_months SET final=1 WHERE chat_id=? AND month<? AND final=0",
                (chat_id, cur))
        else:
            cur_obj = store.conn.execute(
                "UPDATE memory_months SET final=1 WHERE month<? AND final=0", (cur,))
        store.conn.commit()
        return cur_obj.rowcount or 0



def _grams(s: str) -> set[str]:
    t = "".join(ch for ch in str(s or "") if ch.strip())
    return {t[i:i + 2] for i in range(len(t) - 1)} or ({t} if t else set())


def _strip(q: str) -> str:
    s = str(q or "")
    for w in sorted(_STOP, key=len, reverse=True):
        s = s.replace(w, " ")
    return " ".join(s.split())


def _time_hints(query: str, now: float | None = None) -> set[str]:
    """把时间词解析成 YYYY-MM 前缀集合。解析不到返回空集（不猜）。"""
    now = now or time.time()
    y = int(time.strftime("%Y", time.localtime(now)))
    m = int(time.strftime("%m", time.localtime(now)))
    q = str(query or "")
    out: set[str] = set()

    def add(year: int, mm: int | None = None):
        if 1990 <= year <= 2100:
            out.add(f"{year:04d}" + (f"-{mm:02d}" if mm else ""))

    if "前年" in q:
        add(y - 2)
    if "去年" in q:
        add(y - 1)
    if "今年" in q:
        add(y)
    if "上个月" in q:
        
        add(y - 1, 12) if m == 1 else add(y, m - 1)
    for mm in re.finditer(r"(20\d{2})\s*[年\-/]\s*(\d{1,2})?", q):
        add(int(mm.group(1)), int(mm.group(2)) if mm.group(2) else None)
    for mm in re.finditer(r"(二[〇零][一二三四五六七八九][〇零一二三四五六七八九])年", q):
        digits = "".join(_CN_YEAR.get(ch, "") for ch in mm.group(1))
        if len(digits) == 4:
            add(int(digits))
    return out


def retrieve(store, chat_id: str, query: str, *, t: str | None = None,
             limit: int = 6, now: float | None = None) -> list[dict]:
    """账本召回：事件 + 月报。按 bigram 命中 + 时间词加权 + 近期优先。"""
    if store is None or not chat_id:
        return []
    try:
        ensure(store)
    except Exception as e:  
        LOG.debug("memory_ledger ensure 失败: %r", e)
        return []

    q = _grams(_strip(query)) or _grams(query)
    hints = _time_hints(query, now=now)
    out: list[dict] = []

    try:
        with store._lock:
            rows = store.conn.execute(
                "SELECT id,date,subject,action,entities,quote FROM memory_events"
                " WHERE chat_id=? ORDER BY date DESC, id DESC LIMIT 2000",
                (chat_id,)).fetchall()
    except Exception as e:  
        LOG.debug("memory_events 读取失败: %r", e)
        rows = []

    scored: list[tuple[float, dict]] = []
    for r in rows:
        d = str(r["date"] or "")
        if t and d and d[:10] > str(t):
            continue
        text = "，".join(x for x in (
            str(r["subject"] or ""), str(r["action"] or ""),
            str(r["entities"] or ""), str(r["quote"] or "")) if x)
        hit = len(q & _grams(text)) if q else 0.0
        
        
        
        if hit <= 0:
            continue
        boost = 0.0
        if hints and d:
            for h in hints:
                if d.startswith(h):
                    boost = 0.5
                    break
        scored.append((hit + boost, {
            "src": "event", "text": text[:160], "ref": f"ev:{r['id']}",
            "when": d, "score": hit + boost}))
    scored.sort(key=lambda x: (-x[0], x[1]["when"]), reverse=False)
    out.extend([x[1] for x in scored[:limit]])

    try:
        with store._lock:
            mrows = store.conn.execute(
                "SELECT month,summary FROM memory_months WHERE chat_id=?"
                " ORDER BY month DESC LIMIT 36", (chat_id,)).fetchall()
    except Exception as e:  
        LOG.debug("memory_months 读取失败: %r", e)
        mrows = []
    mscored: list[tuple[float, dict]] = []
    for r in mrows:
        mo = str(r["month"] or "")
        if t and mo and mo > str(t)[:7]:
            continue
        text = str(r["summary"] or "")
        hit = len(q & _grams(text)) if q else 0.0
        
        if hit <= 0:
            continue
        boost = 0.0
        if hints:
            for h in hints:
                if mo.startswith(h):
                    boost = 0.5
                    break
        mscored.append((hit + boost, {
            "src": "month", "text": f"{mo} 月报：{text}"[:200], "ref": f"mo:{mo}",
            "when": mo, "score": hit + boost}))
    mscored.sort(key=lambda x: (-x[0], x[1]["when"]), reverse=False)
    out.extend([x[1] for x in mscored[:max(2, limit // 2)]])
    return out


def backfill_from_digest(store, chat_id: str = "") -> dict:
    """把现有 `chat_digest.timeline` 转成事件账本（确定性，不调模型）。

    用途：升级到 4.1.0 时，历史摘要里的时间线立刻可用，不必等模型重新跑。
    """
    ensure(store)
    with store._lock:
        if chat_id:
            rows = store.conn.execute(
                "SELECT chat_id,payload FROM chat_digest WHERE chat_id=?",
                (chat_id,)).fetchall()
        else:
            rows = store.conn.execute("SELECT chat_id,payload FROM chat_digest").fetchall()
    import json
    total_ev = 0
    total_mo = 0
    for r in rows:
        try:
            d = json.loads(r["payload"] or "{}")
        except Exception:  
            continue
        cid = str(r["chat_id"])
        evs = []
        for x in (d.get("timeline") or []):
            if not isinstance(x, dict):
                continue
            action = _clean(x.get("event") or "", 200)
            if not action:
                continue
            evs.append({"date": x.get("date") or "", "action": action,
                        "subject": "", "entities": "", "quote": ""})
        total_ev += append_events(store, cid, evs)
        
        by_month: dict[str, list[str]] = {}
        for e in evs:
            mo = _norm_date(e["date"])[:7]
            if mo:
                by_month.setdefault(mo, []).append(e["action"])
        for mo, items in by_month.items():
            summary = "；".join(items[:4])[:200]
            if set_month(store, cid, mo, summary, source_count=len(items)):
                total_mo += 1
    finalize_past_months(store, chat_id)
    return {"events": total_ev, "months": total_mo}


def stats(store, chat_id: str = "") -> dict:
    ensure(store)
    with store._lock:
        if chat_id:
            ev = store.conn.execute(
                "SELECT COUNT(*) c FROM memory_events WHERE chat_id=?", (chat_id,)).fetchone()["c"]
            mo = store.conn.execute(
                "SELECT COUNT(*) c FROM memory_months WHERE chat_id=?", (chat_id,)).fetchone()["c"]
        else:
            ev = store.conn.execute("SELECT COUNT(*) c FROM memory_events").fetchone()["c"]
            mo = store.conn.execute("SELECT COUNT(*) c FROM memory_months").fetchone()["c"]
    return {"events": int(ev), "months": int(mo)}


def main() -> int:
    import argparse
    import os
    import sys

    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    if root not in sys.path:
        sys.path.insert(0, root)
    from bridge.reader import load_config
    from bridge.store import Store

    ap = argparse.ArgumentParser(description="记忆账本：回填 / 统计")
    ap.add_argument("--backfill", action="store_true", help="从 chat_digest.timeline 回填")
    ap.add_argument("--chat", default="", help="只处理某个会话")
    ap.add_argument("--stats", action="store_true", help="打印条数")
    args = ap.parse_args()

    cfg = load_config(os.path.join(root, "config.yaml"))
    st = Store(os.path.join(root, (cfg.get("storage") or {}).get("db_path", "data/bridge.db")))
    try:
        if args.backfill:
            print(backfill_from_digest(st, args.chat))
        if args.stats or not args.backfill:
            print(stats(st, args.chat))
    finally:
        st.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
