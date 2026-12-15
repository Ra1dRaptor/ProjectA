# -*- coding: utf-8 -*-
"""bridge.growth — 「提升自己」支柱（v4 · A 案：陪伴式目标 + 周复盘）

原则：
  · 不做打卡 App：一次只问一件事，≤2 句，不列清单、不说教；
  · 所有触达共用主动聊天的闸门（暂停/静默/日上限/未回复降温）；
  · 只记录用户真的说过做过的事，复盘不编造；
  · 数据全部在本机 bridge.db，随包不含。
"""
from __future__ import annotations

import datetime as _dt
import logging
import re
import time

LOG = logging.getLogger("growth")





_HOUR = re.compile(r"(早上|上午|中午|下午|晚上|夜里|凌晨)?\s*([0-9]{1,2}|[一二两三四五六七八九十]{1,3})\s*[点:：]\s*([0-9]{1,2})?")
_WD = re.compile(r"(?:周|星期)([一二三四五六日天])(?!\s*[次回遍])")
_WD_MAP = {"一": 0, "二": 1, "三": 2, "四": 3, "五": 4, "六": 5, "日": 6, "天": 6}
_DAY_TIME_REPLY = re.compile(
    rf"(?:那就|就)?\s*(?:(?:每)?{_WD.pattern}\s*(?:的\s*)?)?"
    rf"(?:{_HOUR.pattern})?\s*(?:吧|可以)?\s*[。！!]?")
_USER_OWNERS = ("other", "you")
_CN = {"一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7,
       "八": 8, "九": 9, "十": 10, "十一": 11, "十二": 12}


def _ensure(store) -> None:
    with store._lock:
        store.conn.executescript("""
        CREATE TABLE IF NOT EXISTS goals(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            chat_id TEXT NOT NULL, kind TEXT DEFAULT 'habit',
            title TEXT NOT NULL, cadence TEXT DEFAULT 'daily',
            at_time TEXT DEFAULT '', active INTEGER DEFAULT 1,
            created_at INTEGER, archived_at INTEGER, last_ask_ts INTEGER DEFAULT 0);
        CREATE TABLE IF NOT EXISTS checkins(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            goal_id INTEGER NOT NULL, ts INTEGER NOT NULL,
            status TEXT DEFAULT 'done', note TEXT DEFAULT '', source TEXT DEFAULT 'user');
        CREATE TABLE IF NOT EXISTS reviews(
            id INTEGER PRIMARY KEY AUTOINCREMENT, chat_id TEXT NOT NULL,
            period_start INTEGER, period_end INTEGER,
            content TEXT, created_at INTEGER);
        """)
        cols = [r[1] for r in store.conn.execute("PRAGMA table_info(goals)")]
        if "weekday" not in cols:
            store.conn.execute("ALTER TABLE goals ADD COLUMN weekday INTEGER DEFAULT -1")
        if "owner" not in cols:
            store.conn.execute("ALTER TABLE goals ADD COLUMN owner TEXT NOT NULL DEFAULT ''")
        store.conn.commit()


def _hour(text: str):
    m = _HOUR.search(text or "")
    if not m:
        return ""
    part = m.group(1) or ""
    raw = m.group(2) or ""
    n = int(raw) if raw.isdigit() else _CN.get(raw)
    if n is None:
        return ""
    minute = int(m.group(3) or 0)
    if part in ("下午", "晚上", "夜里") and n < 12:
        n += 12
    if part == "中午" and n < 11:
        n += 12
    if 0 <= n <= 23 and 0 <= minute <= 59:
        return f"{n:02d}:{minute:02d}"
    return ""


def _weekday(text: str) -> int:
    match = _WD.search(text)
    return _WD_MAP[match[1]] if match else -1


def _goal_receipt(cadence: str, at: str, weekday: int) -> str:
    if cadence == "once":
        return "行，记下了。"
    if cadence == "weekly" and weekday < 0:
        return "每周哪天？" if at else "每周哪天、几点？"
    if not at:
        return "几点？你说了我按点问。"
    period = "每天" if cadence == "daily" else "每周" + "一二三四五六日"[weekday]
    return f"行，那我{period}{at}问你一句。"


def _goal_candidate(classified: dict) -> tuple[str, str, str, int] | None:
    goal = classified.get("goal") or {}
    owner = str(goal.get("owner") or "").strip().lower()
    title = str(goal.get("title") or "").strip()[:40]
    cadence = str(goal.get("cadence") or "").strip().lower()
    if ("goal" not in (classified.get("intents") or ()) or owner not in _USER_OWNERS
            or not title or cadence not in ("daily", "weekly", "once")):
        return None
    reminders = classified.get("reminders") or [classified.get("reminder") or {}]
    for item in reminders:
        if item.get("actor") == "me" or item.get("action") not in (None, "", "add"):
            continue
        same_goal = item.get("same_goal")
        if same_goal is True:
            return None
        if same_goal is None and item.get("actor") == "you":
            
            what = str(item.get("what") or "").strip()
            for prefix in ("提醒我", "叫我"):
                if what.startswith(prefix):
                    what = what[len(prefix):].lstrip()
                    break
            action = _action_title(title)
            if action and action == _action_title(what):
                return None
    raw_at = str(goal.get("at") or "").strip()
    at = _hour(raw_at) if re.fullmatch(r"[0-9]{1,2}[:：][0-9]{2}", raw_at) else ""
    weekday = goal.get("weekday")
    if cadence != "weekly":
        weekday = -1
    elif type(weekday) is not int or not 0 <= weekday <= 6:
        weekday = _weekday(title)
    return title, cadence, at, weekday


def capture(loop, chat_id: str, text: str, *, ctx: str = "", classified: dict | None = None) -> str:
    """使用本轮分类记录用户目标；传入 {} 表示已分类但不可用，不重试。"""
    try:
        _ensure(loop.store)
        t = (text or "").strip()
        at, weekday = (_hour(t), _weekday(t)) if _DAY_TIME_REPLY.fullmatch(t) else ("", -1)
        intents = (classified or {}).get("intents") or ()
        if (at or weekday >= 0) and not {"goal", "reminder"}.intersection(intents):
            with loop.store._lock:
                draft = loop.store.conn.execute(
                    "SELECT * FROM goals WHERE chat_id=? AND active=0 AND archived_at IS NULL "
                    "AND owner IN ('other','you') AND cadence IN ('daily','weekly') AND created_at>? "
                    "ORDER BY id DESC LIMIT 1", (chat_id, int(time.time()) - 600)).fetchone()
                if draft and ask_text(draft["title"], draft["cadence"], owner=draft["owner"]):
                    cadence = draft["cadence"]
                    if at or cadence == "weekly":
                        at = at or str(draft["at_time"] or "")
                        if cadence != "weekly":
                            weekday = -1
                        elif weekday < 0:
                            weekday = draft["weekday"] if draft["weekday"] is not None else -1
                        active = bool(at) and (cadence != "weekly" or weekday >= 0)
                        loop.store.conn.execute(
                            "UPDATE goals SET at_time=?, weekday=?, active=? WHERE id=?",
                            (at, weekday, int(active), draft["id"]))
                        loop.store.conn.commit()
                        if active:
                            loop.store.audit("goal_added", f"{chat_id} #{draft['id']} {draft['title']} {at}")
                        return _goal_receipt(cadence, at, weekday)
        if classified is None:
            from bridge import intent as _it
            classified = _it.classify(loop.brain.llm, text, ctx=ctx)
        candidate = _goal_candidate(classified)
        if not candidate:
            return ""
        title, cadence, at, weekday = candidate
        active = cadence == "once" or bool(at) and (cadence != "weekly" or weekday >= 0)
        with loop.store._lock:
            cur = loop.store.conn.execute(
                "INSERT INTO goals(chat_id,kind,title,cadence,at_time,active,created_at,weekday,owner)"
                " VALUES(?,?,?,?,?,?,?,?,?)",
                (chat_id, "habit", title, cadence, at, int(active), int(time.time()), weekday, "other"))
            loop.store.conn.commit()
        if active:
            loop.store.audit("goal_added", f"{chat_id} #{cur.lastrowid} {title} {at}")
        return _goal_receipt(cadence, at, weekday)
    except Exception as e:  
        LOG.warning("目标记录失败: %r", e)
        return ""


def _recent_ask(loop, chat_id: str):
    _ensure(loop.store)
    with loop.store._lock:
        row = loop.store.conn.execute(
            "SELECT id,title,last_ask_ts FROM goals WHERE chat_id=? AND active=1 "
            "ORDER BY last_ask_ts DESC LIMIT 1", (chat_id,)).fetchone()
    if not row:
        return None
    if int(row["last_ask_ts"] or 0) < int(time.time()) - 12 * 3600:
        return None
    return dict(row)


def checkin(loop, chat_id: str, text: str) -> str:
    """用户在回答目标询问时记一次；返回一句短回应。"""
    try:
        t = (text or "").strip()
        if not t or len(t) > 40:
            return ""
        g = _recent_ask(loop, chat_id)
        if not g:
            return ""
        
        
        
        status = ""
        try:
            from bridge import semantic as _sem
            _ctx = f"我问过：{g.get('title')}（{(g.get('title') and '每天') or ''}）"
            _st = _sem.checkin_state(loop.brain.llm, t, ctx=_ctx)
            if _st in ("done", "skip"):
                status = _st
        except Exception:  
            status = ""
        
        
        if not status:
            return ""
        with loop.store._lock:
            loop.store.conn.execute(
                "INSERT INTO checkins(goal_id,ts,status,note,source) VALUES(?,?,?,?, 'user')",
                (g["id"], int(time.time()), status, t[:60]))
            loop.store.conn.execute("UPDATE goals SET last_ask_ts=0 WHERE id=?", (g["id"],))
            loop.store.conn.commit()
        loop.store.audit("goal_checkin", f"{chat_id} #{g['id']} {status}")
        return "行，记下了。" if status == "done" else "没事，明天再说。"
    except Exception as e:  
        LOG.warning("打卡记录失败: %r", e)
        return ""


_FREQ_PREFIX = re.compile(r"^(?:每(?:个)?(?:周|星期)(?:[一二三四五六日天](?!\s*[次回遍]))?|每天|每日|天天|每晚)")
_LEGACY_ASSISTANT_PREFIX = ("推送", "提醒", "发给", "发", "叫", "通知", "播报", "报天气", "预报")


def _action_title(title: str) -> str:
    return _FREQ_PREFIX.sub("", str(title or "").strip(), count=1).strip()


def ask_text(title: str, cadence: str = "daily", *, owner: str = "") -> str:
    """显式归属的标题保留动作前缀；旧记录只采用保守的追问规则。"""
    t = _action_title(title)
    owner = str(owner or "").strip().lower()
    if not t or (owner and owner not in _USER_OWNERS):
        return ""
    if not owner:
        legacy_action = re.sub(r"^(?:早上|上午|下午|晚上|夜里|凌晨|中午)\s*", "", t)
        if legacy_action.startswith(_LEGACY_ASSISTANT_PREFIX):
            return ""
    return f"这周{t}了吗" if cadence == "weekly" else f"今天{t}了吗"


def _in_quiet(hhmm: str, quiet: str) -> bool:
    
    from bridge.quiet_window import in_quiet as _inq
    return _inq(hhmm, quiet)


def tick(loop) -> None:
    """每分钟检查一次：到点且今天没问过 → 用她的语气问一句。"""
    try:
        cfg = loop.cfg or {}
        if not bool((cfg.get("growth") or {}).get("enabled", True)):
            return
        if not loop._may_send():
            return
        now = _dt.datetime.now()
        hhmm = now.strftime("%H:%M")
        quiet = str((cfg.get("proactive") or {}).get("quiet_hours") or "00:00-07:00")
        if _in_quiet(hhmm, quiet):
            return
        _ensure(loop.store)
        with loop.store._lock:
            rows = loop.store.conn.execute(
                "SELECT * FROM goals WHERE active=1 AND cadence IN ('daily','weekly')").fetchall()
        for g in rows:
            if str(g["cadence"]) == "weekly" and int(g["weekday"] if g["weekday"] is not None else -1) != now.weekday():
                continue
            due = str(g["at_time"] or "")
            if not due or abs((now.hour * 60 + now.minute) - (int(due[:2]) * 60 + int(due[3:5]))) > 3:
                continue
            last = int(g["last_ask_ts"] or 0)
            if last and _dt.date.fromtimestamp(last) == now.date():
                continue
            
            with loop.store._lock:
                c = loop.store.conn.execute(
                    "SELECT COUNT(*) n FROM checkins WHERE goal_id=? AND ts>?",
                    (g["id"], int(time.time()) - 3 * 86400)).fetchone()
            if int(c["n"] or 0) == 0 and last and now.timestamp() - last < 3 * 86400:
                continue
            name = loop._name_of(str(g["chat_id"]))
            if not name:
                continue
            _ask = ask_text(g["title"], str(g["cadence"] or "daily"), owner=g["owner"])
            if not _ask:
                continue
            res = loop.sender.send_text(_ask, to_name=name)
            if (res or {}).get("ok"):
                with loop.store._lock:
                    loop.store.conn.execute("UPDATE goals SET last_ask_ts=? WHERE id=?",
                                            (int(time.time()), g["id"]))
                    loop.store.conn.commit()
                
                
                try:
                    loop.store.add_message(
                        msg_key=f"{g['chat_id']}:goal:{g['id']}:{int(time.time())}",
                        chat_id=str(g["chat_id"]), sender="self", direction="out",
                        msg_type="文本", content=_ask, ts=int(time.time()))
                except Exception as _e:  
                    LOG.debug("目标追问写库失败: %r", _e)
                loop.store.audit("goal_ask", f"{g['chat_id']} #{g['id']} {_ask[:30]}")
                LOG.info("🎯 目标询问已发：%s", g["title"])
        _weekly_tick(loop, now)
    except Exception as e:  
        LOG.debug("目标调度异常: %r", e)


def weekly_text(loop, chat_id: str) -> str:
    """本周复盘（确定性文本，不调模型、不编造）。"""
    try:
        _ensure(loop.store)
        since = int(time.time()) - 7 * 86400
        with loop.store._lock:
            gs = loop.store.conn.execute(
                "SELECT * FROM goals WHERE chat_id=? AND active=1", (chat_id,)).fetchall()
            lines = []
            for g in gs:
                c = loop.store.conn.execute(
                    "SELECT COUNT(*) n, SUM(status='done') d FROM checkins WHERE goal_id=? AND ts>?",
                    (g["id"], since)).fetchone()
                n = int(c["n"] or 0)
                d = int(c["d"] or 0)
                
                
                if not ask_text(g["title"], "weekly", owner=g["owner"]):
                    continue
                if n == 0:
                    lines.append(f"· {g['title']}：这周没记")
                else:
                    lines.append(f"· {g['title']}：记了 {n} 次，做到 {d} 次")
        if not lines:
            
            
            
            
            return ""
        return "这周你提过的事：\n" + "\n".join(lines) + "\n\n要不挑一件，下周继续？"
    except Exception as e:  
        LOG.warning("周复盘生成失败: %r", e)
        return ""


def api_payload(loop_or_store) -> dict:
    st = getattr(loop_or_store, "store", loop_or_store)
    _ensure(st)
    with st._lock:
        gs = [dict(r) for r in st.conn.execute("SELECT * FROM goals ORDER BY active DESC, id DESC").fetchall()]
        cs = [dict(r) for r in st.conn.execute(
            "SELECT goal_id, status, ts FROM checkins WHERE ts>? ORDER BY ts DESC",
            (int(time.time()) - 28 * 86400,)).fetchall()]
        rv = [dict(r) for r in st.conn.execute(
            "SELECT * FROM reviews ORDER BY id DESC LIMIT 8").fetchall()]
    return {"goals": gs, "checkins": cs, "reviews": rv}

def _weekly_tick(loop, now) -> None:
    """周日 20:00 发一次周复盘（每个一对一联系人一条；发过就不重复）。"""
    try:
        if not bool((loop.cfg.get("growth") or {}).get("weekly_review", True)):
            return
        if now.weekday() != 6 or now.hour != 20:
            return
        since = int(time.time()) - 7 * 86400
        for c in [x for x in (loop.contacts or []) if not x.get("is_group")]:
            with loop.store._lock:
                row = loop.store.conn.execute(
                    "SELECT id FROM reviews WHERE chat_id=? AND created_at>?",
                    (c["wxid"], since)).fetchone()
            if row:
                continue
            txt = weekly_text(loop, c["wxid"])
            if not txt:
                continue
            res = loop.sender.send_text(txt, to_name=c["name"])
            if (res or {}).get("ok"):
                with loop.store._lock:
                    loop.store.conn.execute(
                        "INSERT INTO reviews(chat_id,period_start,period_end,content,created_at)"
                        " VALUES(?,?,?,?,?)",
                        (c["wxid"], since, int(time.time()), txt, int(time.time())))
                    loop.store.conn.commit()
                loop.store.audit("weekly_review_sent", c["wxid"])
    except Exception as e:  
        LOG.debug("周复盘调度异常: %r", e)
