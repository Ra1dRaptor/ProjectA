# -*- coding: utf-8 -*-
"""bridge.report — 老板汇报（实时提醒 + 每日汇总）

★ 2026-11-19 新建。为什么要有这个模块：

  商家用这个程序，图的不是"客人有回复"，是"我不用一直盯着手机"。
  机器人答得再好，只要有一件事需要老板本人拍板（退款、例外、特殊安排），
  而老板不知道，损失就发生了。反过来，如果每句都推给老板，等于把机器人
  退化成传声筒，一点人工也没省。

  所以只做两种形态：
    · 实时：只报"需要人决定"的事，一条一句话，不刷屏；
    · 每日：一天一次，重点是末段「我答不上来的问题」——
      老板补一句知识库，明天就少一次打扰，这才是省人工的闭环。

设计约束（通用性）：
  · 文案里不出现任何具体行业词（房间/案号/项目），字段名全部走配置；
  · 所有阈值可配（business.report.*），默认值取"宁可少报"的保守侧。
"""
from __future__ import annotations

import json
import logging
import time

LOG = logging.getLogger("report")


KIND_LABEL = {
    "complain": "投诉/退款",
    "need": "客人有要求",
    "escalate": "我答不上来",
    "order": "新客户/新单",
    "chase": "客人在催",
}


def ensure(store) -> None:
    with store._lock:
        store.conn.executescript("""
        CREATE TABLE IF NOT EXISTS owner_reports(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ts INTEGER,
            day TEXT,
            chat_id TEXT DEFAULT '',
            guest TEXT DEFAULT '',
            kind TEXT DEFAULT '',
            reason TEXT DEFAULT '',
            text TEXT DEFAULT '',
            notified INTEGER DEFAULT 0,
            digested INTEGER DEFAULT 0,
            owner TEXT DEFAULT '');
        CREATE INDEX IF NOT EXISTS idx_reports_day ON owner_reports(day, kind);
        CREATE INDEX IF NOT EXISTS idx_reports_chat ON owner_reports(chat_id, ts);
        """)
        store.conn.commit()


def _biz(cfg: dict) -> dict:
    return cfg.get("business") or {}


def _rcfg(cfg: dict) -> dict:
    """汇报子配置：business.report。"""
    return (_biz(cfg).get("report") or {})


def _quiet_now(cfg: dict) -> bool:
    """当前是否处于免打扰时段（默认 23:00-08:00）。

    ★ v6.5.2（P1-07 衍生）：`quiet_hours: ""` 原来被 `or` 当成"未配置"而回落
      默认时段，于是用户**显式清空**也关不掉免打扰。现在区分两者：
      键不存在 → 用默认；键存在但为空 → 关闭免打扰。
    """
    _raw = _rcfg(cfg).get("quiet_hours")
    h = ("23:00-08:00" if _raw is None else str(_raw)).strip()
    if not h or "-" not in h:
        return False
    try:
        a, b = [x.strip() for x in h.split("-", 1)]
        cur = time.strftime("%H:%M")
        return (a <= cur <= b) if a <= b else (cur >= a or cur <= b)
    except Exception:  
        return False


def _day(ts: float | None = None) -> str:
    return time.strftime("%Y-%m-%d", time.localtime(ts or time.time()))


def record(store, cfg: dict, kind: str, chat_id: str, guest: str,
           text: str, reason: str = "") -> int:
    """落一条汇报事项。返回记录 id（用于后续标记已通知）。"""
    ensure(store)
    with store._lock:
        cur = store.conn.execute(
            "INSERT INTO owner_reports(ts,day,chat_id,guest,kind,reason,text,owner)"
            " VALUES(?,?,?,?,?,?,?,?)",
            (int(time.time()), _day(), str(chat_id or ""), str(guest or ""),
             str(kind or "need"), str(reason or ""), str(text or "")[:500],
             str(_biz(cfg).get("owner_name") or "")))
        store.conn.commit()
        return int(cur.lastrowid)


def _recent(store, chat_id: str, kind: str, minutes: int) -> dict:
    """同一个人同一类事，minutes 分钟内是否已经报过（防刷屏）。"""
    ensure(store)
    lo = int(time.time()) - max(1, int(minutes)) * 60
    with store._lock:
        r = store.conn.execute(
            "SELECT * FROM owner_reports WHERE chat_id=? AND kind=? AND ts>=?"
            " ORDER BY id DESC LIMIT 1", (str(chat_id or ""), str(kind or ""), lo)).fetchone()
    return dict(r) if r else {}


def _mark(store, rid: int, field: str) -> None:
    if field not in ("notified", "digested"):
        return
    with store._lock:
        store.conn.execute(f"UPDATE owner_reports SET {field}=1 WHERE id=?", (int(rid),))
        store.conn.commit()


def live_text(cfg: dict, rec: dict) -> str:
    """实时提醒文本：一条，短，老板扫一眼就知道要不要动手。"""
    labels = _biz(cfg).get("field_labels") or {}
    try:
        from bridge.business import titles as _titles
        _t = _titles(cfg)
    except Exception:  
        _t = {"guest": "客户", "owner": "老板"}
    who = rec.get("guest") or labels.get("guest_name") or f"一位{_t['guest']}"
    kind = str(rec.get("kind") or "need")
    body = str(rec.get("text") or "").strip().replace("\n", " ")[:80]
    head = {
        "complain": f"⚠️ {who}有投诉/退款",
        "escalate": f"❓ {who}问的我答不了",
        "order": f"📝 {who}（新）",
        "chase": f"⏳ {who}在催",
        "need": f"📌 {who}有要求",
    }.get(kind, f"📌 {who}")
    tail = f"（会话 {str(rec.get('chat_id') or '')[-6:]}）"
    return f"{head}：{body}{tail}"


def business_on(guards, chat_id: str = "") -> bool:
    """商家链路总闸（v5.1.0）。

    为什么不用 `_business_active` 一刀切：
      · `_business_active` 要求"至少有一条绑定"，是给**日报**用的（没客人就别发报）；
      · 新客第一次咨询时没有绑定，但配了 `default_scope` 就该接客、该通知老板。
    所以这里宽一档：身份已配 + （配了 default_scope 或 该会话有绑定 或 库里已有绑定）。
    身份没配一律 False —— 这是 v4.6.7 修过的红线：好友会话里说"帮我送两瓶水"
    不能被当商家请求。
    """
    try:
        cfg = guards.cfg or {}
        if not bool(_biz(cfg).get("enabled")):
            return False
        
        
        
        if chat_id:
            from bridge import persona_v4_store as _bzj
            if not _bzj.is_business_chat(str(chat_id), cfg):
                return False
        role = (_biz(cfg).get("role") or {})
        if not (str(role.get("shop_name") or "").strip()
                or str(role.get("staff_title") or "").strip()):
            return False
        if str(_biz(cfg).get("default_scope") or "").strip():
            return True
        from bridge import business as _bizmod
        if chat_id and _bizmod.get_binding(guards.store, chat_id):
            return True
        with guards.store._lock:
            row = guards.store.conn.execute(
                "SELECT chat_id FROM bindings LIMIT 1").fetchone()
        return bool(row and _bizmod.get_binding(guards.store, str(row["chat_id"])))
    except Exception:  
        return False


def classify_escalation(llm, text: str) -> str:
    """判断"这句回复是不是把球踢给了老板"，返回 KIND_LABEL 的键或空串。

    ★ v5.1.0：替代已删除的 `detect_kind()`（四条正则）。
      LLM 不可用 → 返回空串（不猜、不误报）；这比"漏一条提醒"更安全：
      宁可这条不补发，也不要在好友会话里凭空给 owner 发汇报。
    """
    try:
        from bridge import semantic as _sem
        k = _sem.report_kind(llm, text)
    except Exception:  
        return ""
    k = str(k or "").strip().lower()
    return k if k in KIND_LABEL else ""


def notify(guards, kind: str, chat_id: str, guest: str, text: str,
           reason: str = "", urgent: bool = False) -> str:
    """实时通知结果区分确认、静默排队、配额、失败及提交不明。"""
    store = guards.store
    try:
        cfg = guards.cfg
        if not business_on(guards, chat_id) or not _rcfg(cfg).get("live", True):
            return "unavailable"
        quiet = not urgent and _quiet_now(cfg)
        owner = guards._owner_name() if not quiet else ""
        if not quiet and (not owner or str(owner) == str(guest or "")):
            return "unavailable"
        cooldown = max(1, int(_rcfg(cfg).get("dedupe_minutes", 30) or 30)) * 60
        key = json.dumps([str(chat_id or ""), str(kind or "need")], ensure_ascii=False)
        token, state = store.reserve_activity("report", key, int(time.time()), cooldown=cooldown,
                                             limit=int(_rcfg(cfg).get("max_per_hour", 4)), counted=not quiet)
        if not token:
            return state
        outcome, rid, audit = "failed", 0, None
        try:
            existing = _recent(store, chat_id, kind, cooldown // 60)
            rid = existing.get("id") or record(store, cfg, kind, chat_id, guest, text, reason)
            if quiet:
                outcome = "quiet"
                return "quiet_queued"
            if existing.get("notified"):
                return "deduped"
            content = live_text(cfg, {"guest": guest, "kind": kind, "text": text, "chat_id": chat_id})
            outcome = "unknown"
            result = guards.sender.send_text(content, to_name=owner, requeue=False) or {}
            if result.get("unknown") or result.get("queued") or result.get("requeued"):
                return "unknown"
            if result.get("ok") and not result.get("dry_run"):
                outcome = "confirmed"
                audit = ("owner_notify", f"{kind} {chat_id} {str(text)[:60]}")
                return "sent"
            outcome = "failed"
            return "failed"
        finally:
            if not store.settle_activity(token, int(time.time()), outcome=outcome, cooldown=cooldown,
                                         audit=audit, report_id=rid):
                LOG.warning("老板汇报的预留已失效：%s", kind)
    except Exception as exc:  
        LOG.warning("老板汇报未能确认：%s", type(exc).__name__)
        return "unknown"







def _today_rows(store, day: str) -> list[dict]:
    ensure(store)
    with store._lock:
        rows = store.conn.execute(
            "SELECT * FROM owner_reports WHERE day=? ORDER BY id", (day,)).fetchall()
    return [dict(r) for r in rows]


def digest_text(guards, day: str | None = None) -> str:
    """每日汇总正文。没有内容返回空串（不发空消息）。"""
    cfg = guards.cfg
    store = guards.store
    day = day or _day()
    rows = _today_rows(store, day)

    
    n_guest, n_msg = 0, 0
    try:
        with store._lock:
            r = store.conn.execute(
                "SELECT COUNT(DISTINCT chat_id) g, COUNT(*) n FROM messages"
                
                " WHERE direction='in' AND content NOT LIKE '%sysmsg%'"
                " AND ts>=? AND ts<?",
                (int(time.mktime(time.strptime(day, "%Y-%m-%d"))),
                 int(time.mktime(time.strptime(day, "%Y-%m-%d")) + 86400))).fetchone()
        n_guest, n_msg = int(r["g"] or 0), int(r["n"] or 0)
    except Exception:  
        pass

    
    def _pick(kinds):
        seen, out = set(), []
        for x in rows:
            if x.get("kind") not in kinds:
                continue
            k = (x.get("chat_id"), str(x.get("text"))[:24])
            if k in seen:
                continue
            seen.add(k)
            out.append(x)
        return out

    ask = _pick({"complain", "escalate", "need", "chase"})
    orders = _pick({"order"})

    
    waiting = []
    try:
        from bridge import business as _biz
        names = {c.get("wxid"): c.get("name") for c in (getattr(guards, "contacts", None) or [])}
        with store._lock:
            brows = store.conn.execute("SELECT chat_id FROM bindings").fetchall()
        for b in brows:
            cid = b["chat_id"]
            if _biz.paused(store, cid):
                waiting.append(names.get(cid) or str(cid)[-6:])
    except Exception:  
        pass

    
    n_follow = 0
    try:
        from bridge import business as _biz
        n_follow = len(_biz.followups_due(store, cfg, within_hours=30))
    except Exception:  
        pass

    
    gaps, seen_gap = [], set()
    for x in ask:
        if x.get("kind") != "escalate":
            continue
        t = str(x.get("text") or "").strip().replace("\n", " ")[:40]
        if t and t not in seen_gap:
            seen_gap.add(t)
            gaps.append(t)

    if not (ask or orders or waiting or n_follow or n_guest):
        return ""

    try:
        from bridge.business import titles as _titles
        _t = _titles(cfg)
    except Exception:  
        _t = {"guest": "客户", "owner": "老板"}
    _who = _t["guest"]
    L = [f"📋 今日汇总 {day[5:]}"]
    if n_guest:
        L.append(f"{_who} {n_guest} 位 · 消息 {n_msg} 条")
    if ask:
        L.append(f"\n需要你看一眼 {len(ask)} 件：")
        for x in ask[:6]:
            body = str(x.get("text") or "").strip().replace("\n", " ")[:44]
            L.append(f" · {x.get('guest') or _who}：{body}")
    if orders:
        L.append(f"\n新{_who} {len(orders)} 个：")
        for x in orders[:4]:
            L.append(f" · {x.get('guest') or _who}：{str(x.get('text') or '')[:40]}")
    if waiting:
        L.append(f"\n还在等你接管 {len(waiting)} 个：" + "、".join(waiting[:5]))
    if n_follow:
        L.append(f"\n近 30 小时该跟进 {n_follow} 条（已排好，我到点发）")
    if gaps:
        L.append("\n❓ 这几句我答不上来，你有空补进知识库：")
        for g in gaps[:5]:
            L.append(f" · {g}")
    return "\n".join(L)


def _business_active(guards) -> bool:
    """★ v4.7.0：与个人陪伴场景隔离——只有真的配了商家身份、且有绑定会话时才汇报。

    实锤（11-19 21:05 / 11-20 21:01）：`business.enabled: true` 是本机默认开，
    旧 tick() 只看这两个开关，于是个人陪伴用户的 M 会话每天 21:00 收到
    「📋 今日汇总 / 客户 N 位」这种商家话术。门控口径与
    `guards._business_handoff` 保持一致：绑定非空 + 身份已配置。
    """
    try:
        cfg = guards.cfg or {}
        role = (_biz(cfg).get("role") or {})
        if not (str(role.get("shop_name") or "").strip()
                or str(role.get("staff_title") or "").strip()):
            return False
        
        
        
        if str(_biz(cfg).get("default_scope") or "").strip():
            return True
        from bridge import business as _bizmod
        with guards.store._lock:
            row = guards.store.conn.execute(
                "SELECT chat_id FROM bindings LIMIT 1").fetchone()
        if not row:
            return False
        return bool(_bizmod.get_binding(guards.store, str(row["chat_id"])))
    except Exception:  
        return False


def tick(guards) -> None:
    """定时任务：发每日汇总 + 补发夜间积压。每轮轮询调用，内部节流。"""
    now = time.time()
    if now < getattr(guards, "_next_report_tick", 0):
        return
    guards._next_report_tick = now + 300
    try:
        cfg = guards.cfg
        if not bool(_biz(cfg).get("enabled")):
            return
        if not _rcfg(cfg).get("digest", True):
            return
        if not _business_active(guards):
            return
        at = str(_rcfg(cfg).get("digest_at") or "21:00").strip()
        today = _day()
        cur = time.strftime("%H:%M")
        if cur < at:
            return
        if store_state(guards, f"report:digest:{today}"):
            return
        owner = guards._owner_name()
        if not owner:
            return
        txt = digest_text(guards, today)
        if not txt:
            store_set(guards, f"report:digest:{today}", at)
            return
        r = guards.sender.send_text(txt, to_name=owner)
        if (r or {}).get("ok"):
            
            
            
            try:
                guards.store.add_message(
                    msg_key=f"bizdigest:{today}:{int(time.time() * 1000)}",
                    chat_id=str(owner), sender="self", direction="out",
                    msg_type="文本", content=txt, ts=int(time.time()))
            except Exception as _e:  
                LOG.debug("日报写库失败: %r", _e)
            store_set(guards, f"report:digest:{today}", at)
            guards.store.audit("owner_digest", f"{today} {len(txt)}字")
            with guards.store._lock:
                guards.store.conn.execute(
                    "UPDATE owner_reports SET digested=1 WHERE day=?", (today,))
                guards.store.conn.commit()
            LOG.info("📋 每日汇总已发老板：%s", today)
    except Exception as e:  
        LOG.debug("每日汇总失败（忽略）: %r", e)


def store_state(guards, key: str) -> dict:
    try:
        return guards.store.get_state(key) or {}
    except Exception:  
        return {}


def store_set(guards, key: str, at: str) -> None:
    try:
        guards.store.set_state(key, {"at": at, "ts": int(time.time())})
    except Exception:  
        pass
