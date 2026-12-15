# -*- coding: utf-8 -*-
"""bridge/shared_memory.py — 会话逐日摘要 + 显式授权的跨会话共享记忆

两组能力，边界不同：

1. **本会话自己的逐日摘要（F-068 / F-085）** → 表 `chat_daily`
   · 只读**当前会话** messages，按本地日期压成 1–3 句摘要，写回 `chat_daily`；
   · 每行记录该天已纳入的最大消息 id/ts（`last_id` / `last_ts`），配合
     `chat_daily_state` 持久水位：重复运行不重复写账、不重复调模型；
   · 模型失败/异常不写库、不推进水位，状态记为 failed，下一轮从同一水位续跑；
   · 过期（> DAILY_KEEP_DAYS）与删除会话（purge_chat）都会清理；
   · 注入时（`contact_block`）按现有模型 token 预算选日期与片段，并在正文和
     `chat_daily_view` 留下可回读的「已取/截断」标记与 token/耗时指标。

2. **跨会话共享记忆（F-069）** → 表 `shared_digest`
   · **默认关闭**（`shared_memory.enabled: false`）；只有配置里明确列出的
     `sources` 才被视为授权来源，并按统一解析器核定主体（consumer）、
     会话类别（chat/group）、Persona 与 scope（rp:/biz: 一律排除）；
   · 只消费可靠来源：本模块产出的逐日 `chat_daily`（及按天可靠落库的
     `group_digest`），不再使用滚动 `chat_digest`；旧的无来源凭证全局摘要
     （`auth_version=0` / 无 `source_meta`）不会被 `block()` 注入上下文；
   · `block()` 读取前逐条重新校验来源授权，任何来源失权整日跳过。
"""
from __future__ import annotations

import json
import logging
import os
import threading
import time

LOG = logging.getLogger("shared_memory")

MAX_CHARS = 0     
KEEP_DAYS = 400           


def _load_cfg() -> dict:
    try:
        from bridge.reader import load_config
        from bridge import paths
        return load_config(os.path.join(str(paths.ROOT), "config.yaml")) or {}
    except Exception:  
        return {}


def _root_cfg(cfg=None) -> dict:
    if isinstance(cfg, dict) and any(k in cfg for k in (
            "shared_memory", "memory", "wechat", "persona", "v4")):
        return cfg
    return _load_cfg()


def _settings(cfg=None) -> dict:
    """shared_memory 配置（缺省：逐日摘要开启、跨会话共享关闭）。"""
    root = _root_cfg(cfg)
    sm = root.get("shared_memory") if isinstance(root.get("shared_memory"), dict) else {}
    mem = root.get("memory") if isinstance(root.get("memory"), dict) else {}
    if not sm and isinstance(mem.get("shared_memory"), dict):
        sm = mem["shared_memory"]

    def _bool(v, default=False):
        if v is None:
            return default
        if isinstance(v, str):
            return v.strip().lower() not in ("0", "false", "no", "off", "")
        return bool(v)

    def _int(v, default):
        try:
            return int(v) if v is not None and str(v).strip() != "" else default
        except Exception:  
            return default

    sources = sm.get("sources")
    if sources is None:
        sources = sm.get("authorized_sources")
    if isinstance(sources, str):
        sources = [x.strip() for x in sources.replace("，", ",").split(",") if x.strip()]
    if not isinstance(sources, (list, tuple)):
        sources = []
    return {
        "enabled": _bool(sm.get("enabled"), False),
        "sources": [str(x).strip() for x in sources if str(x).strip()],
        "allow_groups": _bool(sm.get("allow_groups"), False),
        "cross_persona": _bool(sm.get("cross_persona"), False),
        "daily_enabled": _bool(sm.get("daily_enabled",
                                       mem.get("daily_digest_enabled")), True),
        "daily_token_budget": _int(sm.get("daily_token_budget"), 0),
        "daily_refresh_minutes": _int(sm.get("daily_refresh_minutes",
                                             mem.get("daily_digest_refresh_minutes")), 30),
        "daily_keep_days": max(1, _int(sm.get("daily_keep_days"), 400)),
    }


def _sstr(v) -> str:
    if isinstance(v, bytes):
        return v.decode("utf-8", "replace")
    return "" if v is None else str(v)



def _ensure_table(store) -> None:
    try:
        with store._lock:
            store.conn.execute(
                "CREATE TABLE IF NOT EXISTS shared_digest("
                " day TEXT PRIMARY KEY, summary TEXT, topics TEXT, chats TEXT, ts INTEGER)")
            cols = {r[1] for r in store.conn.execute(
                "PRAGMA table_info(shared_digest)").fetchall()}
            if "source_meta" not in cols:
                store.conn.execute(
                    "ALTER TABLE shared_digest ADD COLUMN source_meta TEXT DEFAULT ''")
            if "auth_version" not in cols:
                store.conn.execute(
                    "ALTER TABLE shared_digest ADD COLUMN auth_version INTEGER DEFAULT 0")
            store.conn.commit()
    except Exception as e:  
        LOG.debug("shared_digest 建表失败: %r", e)



def _active_origin_info() -> dict:
    try:
        from bridge.store import _active_origin
        o = _active_origin.get()
        return o if isinstance(o, dict) else {}
    except Exception:  
        return {}


def authorize_source(store, chat_id: str, *, cfg=None, consumer_chat: str = "",
                     consumer_profile: str = "", consumer_scope: str = "") -> dict:
    """统一授权解析：主体、会话类别、Persona、scope 四项都核定才返回 authorized。

    默认关闭；必须在 shared_memory.sources 里显式列出的会话才可能被授权。
    """
    st = _settings(cfg)
    root = _root_cfg(cfg)
    cid = str(chat_id or "")
    if not st["enabled"]:
        return {"authorized": False, "reason": "shared_disabled"}
    if not cid or cid not in st["sources"]:
        return {"authorized": False, "reason": "source_not_authorized"}
    try:
        from bridge import persona_v4_store as _v4s
        sc = _v4s.resolve_scope(store, cid, root)
        biz = bool(_v4s.is_business_chat(cid, root))
    except Exception:  
        return {"authorized": False, "reason": "scope_unavailable"}
    if biz or sc.startswith(("rp:", "biz:")):
        return {"authorized": False, "reason": "private_scope"}
    cat = "group" if (cid.endswith("@chatroom") or sc.startswith("group:")) else "chat"
    if cat == "group" and not st["allow_groups"]:
        return {"authorized": False, "reason": "group_not_allowed"}
    try:
        from bridge import persona_core as _pc
        src_prof = _pc.effective_profile(cid, cfg=root, scope=sc)
    except Exception:  
        src_prof = ""
    if not src_prof:
        return {"authorized": False, "reason": "source_profile_unauthorized"}
    cons = str(consumer_chat or "")
    cprof = str(consumer_profile or "")
    cscope = str(consumer_scope or "")
    if not cons:
        o = _active_origin_info()
        if o:
            cons = str(o.get("chat_id") or "")
            cprof = cprof or str(o.get("profile") or "")
            cscope = cscope or str(o.get("scope") or "")
    if not cons:
        return {"authorized": False, "reason": "consumer_missing"}
    if cscope.startswith(("rp:", "biz:")):
        return {"authorized": False, "reason": "consumer_scope_excluded"}
    if not cscope:
        try:
            cscope = _v4s.resolve_scope(store, cons, root)
        except Exception:  
            cscope = ""
    if cscope.startswith(("rp:", "biz:")):
        return {"authorized": False, "reason": "consumer_scope_excluded"}
    if not cprof:
        try:
            from bridge import persona_core as _pc
            cprof = _pc.effective_profile(cons, cfg=root, scope=cscope)
        except Exception:  
            cprof = ""
    if not cprof:
        return {"authorized": False, "reason": "consumer_profile_unavailable"}
    if str(cprof) != str(src_prof) and not st["cross_persona"]:
        return {"authorized": False, "reason": "persona_mismatch"}
    return {"authorized": True, "reason": "", "chat_id": cid, "profile": src_prof,
            "scope": sc, "category": cat, "consumer": cons,
            "consumer_profile": cprof, "consumer_scope": cscope}


def build_for_day(store, day: str, llm=None, *, exclude_prefixes=("rp:",),
                  cfg=None, consumer_chat: str = "", now=None) -> str:
    """把某一天已授权的可靠来源汇总成一条跨会话记忆；默认关闭时直接返回 ""。

    只消费 chat_daily（逐日可靠落库）与 group_digest（按天可靠落库），
    不再把滚动 chat_digest 当某一天的来源；写入时带 source_meta/auth_version=1。
    """
    _ensure_table(store)
    ensure_daily(store)
    st = _settings(cfg)
    if not st["enabled"]:
        return ""
    rows: list[tuple[str, str]] = []
    try:
        _ensure_table(store)
        with store._lock:
            cd = store.conn.execute(
                "SELECT chat_id, summary FROM chat_daily WHERE day=?", (day,)).fetchall()
            seen = set()
            for r in cd:
                cid = _sstr(r[0])
                seen.add(cid)
                rows.append((cid, _sstr(r[1])))
            try:
                gd = store.conn.execute(
                    "SELECT chat_id, summary FROM group_digest WHERE day=?", (day,)).fetchall()
            except Exception:  
                gd = []
            for r in gd:
                cid = _sstr(r[0])
                if cid in seen:
                    continue
                _pl = _sstr(r[1])
                if _pl.strip().startswith("{"):
                    try:
                        _d = json.loads(_pl)
                        _pl = str(_d.get("summary") or _d.get("digest")
                                  or next((v for v in _d.values() if isinstance(v, str)), ""))
                    except Exception:  
                        pass
                rows.append((cid, _pl))
    except Exception as e:  
        LOG.debug("读取日摘要失败: %r", e)
        return ""
    picked = []
    for cid, summ in rows:
        if not cid or any(cid.startswith(p) for p in (exclude_prefixes or ())):
            continue
        text = _clean_summary(summ)
        if not text:
            continue
        auth = authorize_source(store, cid, cfg=cfg, consumer_chat=consumer_chat)
        if not auth.get("authorized"):
            continue
        picked.append((cid, text, auth))
    if not picked:
        return ""
    raw = "\n".join("- [%s] %s" % (cid, t[:160]) for cid, t, _a in picked[:40])
    summary = ""
    if llm is not None:
        try:
            summary = str(llm.chat([
                {"role": "system", "content":
                 "把下面各会话当天发生的事合并成一段「共同记忆」：只留人物、事件、约定、"
                 "情绪变化，去掉寒暄；120 字内，不写编号，不写系统词。"},
                {"role": "user", "content": raw},
            ], max_tokens=400, temperature=0.3) or "").strip()
        except Exception as e:  
            LOG.debug("汇总调用失败，退回拼接: %r", e)
    if not summary.strip():
        summary = "；".join(t[:80] for _c, t, _a in picked[:6])
    summary = summary.strip()[:600]
    meta = [{"chat_id": a["chat_id"], "profile": a["profile"],
             "scope": a["scope"], "category": a["category"]}
            for _c, _t, a in picked[:40]]
    ts = int(now if now is not None else time.time())
    try:
        with store._lock:
            store.conn.execute(
                "INSERT OR REPLACE INTO shared_digest"
                "(day,summary,topics,chats,ts,source_meta,auth_version)"
                " VALUES(?,?,?,?,?,?,?)",
                (day, summary, "", json.dumps([c for c, _t, _a in picked], ensure_ascii=False),
                 ts, json.dumps(meta, ensure_ascii=False), 1))
            store.conn.commit()
    except Exception as e:  
        LOG.debug("写入汇总失败: %r", e)
    return summary


RECENT_DETAIL_DAYS = 30     


def _clean_summary(summ) -> str:
    """只清掉非聊天事实的公式/代码碎片；聊天内容一个字不删。"""
    import re as _re
    
    
    txt = _sstr(summ)
    txt = _re.sub(r"\$\$[\s\S]{0,400}?\$\$", "", txt)
    txt = _re.sub(r"由题意[:：][\s\S]{0,300}", "", txt)
    
    txt = _re.sub(r"[^；。]{0,160}\\([^)]{1,160}\\)[^；。]{0,80}[；。]?", "", txt)
    txt = _re.sub(r"[^；。]{0,40}分别为[^；。]{0,80}[；。]?", "", txt)
    return _re.sub(r"\s+", " ", txt).strip()



def _token_count(text: str) -> int:
    """按现有上下文管理的保守 token 估算（与 persona_v4 同一口径）。"""
    try:
        from bridge import persona_v4 as _v4
        return max(0, int(_v4.estimate_tokens(str(text or ""))))
    except Exception:  
        s = str(text or "")
        cjk = sum(1 for ch in s if "\u4e00" <= ch <= "\u9fff")
        return int(cjk + (len(s) - cjk + 3) // 4)


def _daily_token_budget(cfg=None, override=None) -> int:
    """逐日记忆注入预算：显式参数 > 配置 > 按现有模型输入预算取保守份额。"""
    if override is not None and int(override) > 0:
        return int(override)
    st = _settings(cfg)
    limit = 4096
    try:
        from bridge import persona_v4 as _v4
        limit = max(256, int(_v4.input_limit_tokens()))
    except Exception:  
        pass
    want = int(st.get("daily_token_budget") or 0)
    if want > 0:
        return max(32, min(want, max(32, limit // 4)))
    return max(64, min(DEFAULT_DAILY_TOKENS, max(64, limit // 8)))


def block(store, *, days: int = 400, max_chars: int = MAX_CHARS, cfg=None,
          chat_id: str = "", token_budget=None, now=None) -> str:
    """给模型注入的「其他聊天记忆」；默认关闭，无授权来源或无可靠凭证返回空串。"""
    st = _settings(cfg)
    if not st["enabled"]:
        return ""
    _ensure_table(store)
    try:
        with store._lock:
            rows = store.conn.execute(
                "SELECT day, summary, source_meta, auth_version FROM shared_digest"
                " ORDER BY day DESC LIMIT ?", (max(1, int(days)),)).fetchall()
    except Exception:  
        return ""
    if not rows:
        return ""
    valid: list[tuple[str, str]] = []
    for r in rows:
        try:
            ver = int(r["auth_version"] or 0)
            meta = json.loads(r["source_meta"] or "[]")
        except Exception:  
            continue
        
        if ver != 1 or not isinstance(meta, list) or not meta:
            continue
        ok = True
        for m in meta:
            if not isinstance(m, dict):
                ok = False
                break
            auth = authorize_source(store, str(m.get("chat_id") or ""), cfg=cfg,
                                    consumer_chat=chat_id)
            if (not auth.get("authorized")
                    or str(auth.get("profile") or "") != str(m.get("profile") or "")
                    or str(auth.get("scope") or "") != str(m.get("scope") or "")
                    or str(auth.get("category") or "") != str(m.get("category") or "")):
                ok = False
                break
        if not ok:
            continue
        txt = _clean_summary(r["summary"])
        if txt:
            valid.append((str(r["day"]), txt))
    if not valid:
        return ""
    budget = _daily_token_budget(cfg, token_budget)
    lines: list[str] = []
    used = 0
    for day, txt in valid[:RECENT_DETAIL_DAYS]:
        line = "· %s：%s" % (day, txt)
        n = _token_count(line + "\n")
        if used + n > budget:
            break
        lines.append(line)
        used += n
    if not lines:
        return ""
    body = "\n".join(lines)
    cap = int(max_chars or 0) or int(MAX_CHARS or 0)
    if cap > 0 and len(body) > cap:
        body = body[:cap]
    marker = ("【共享记忆标记：已取 %d 天，截断 %d 天】"
              % (len(lines), max(0, len(valid) - len(lines))))
    out = ("【你记得的其他聊天（跨会话共同记忆，仅授权来源）】\n" + body + "\n" + marker
           + "\n（这些是你自己在别的聊天里知道的，可以自然提起，不要说成「别人告诉你」；"
             "被问到某天的事，按上面的日期对号，别编。）")
    return out



DAILY_MAX_CHARS = 60000      
DAILY_KEEP_DAYS = 400       
DEFAULT_DAILY_TOKENS = 1200  


def ensure_daily(store) -> None:
    with store._lock:
        c = store.conn
        c.execute(
            "CREATE TABLE IF NOT EXISTS chat_daily("
            " chat_id TEXT, day TEXT, count INTEGER, summary TEXT, ts INTEGER,"
            " PRIMARY KEY(chat_id, day))")
        cols = {r[1] for r in c.execute("PRAGMA table_info(chat_daily)").fetchall()}
        if "last_id" not in cols:
            c.execute("ALTER TABLE chat_daily ADD COLUMN last_id INTEGER DEFAULT 0")
        if "last_ts" not in cols:
            c.execute("ALTER TABLE chat_daily ADD COLUMN last_ts INTEGER DEFAULT 0")
        c.execute("CREATE INDEX IF NOT EXISTS idx_cd_chat ON chat_daily(chat_id, day)")
        c.execute(
            "CREATE TABLE IF NOT EXISTS chat_daily_state("
            " chat_id TEXT PRIMARY KEY, status TEXT DEFAULT '', error TEXT DEFAULT '',"
            " attempts INTEGER DEFAULT 0, watermark_id INTEGER DEFAULT 0,"
            " watermark_ts INTEGER DEFAULT 0, watermark_day TEXT DEFAULT '',"
            " started_at INTEGER DEFAULT 0, finished_at INTEGER DEFAULT 0,"
            " updated_at INTEGER DEFAULT 0)")
        c.execute(
            "CREATE TABLE IF NOT EXISTS chat_daily_view("
            " chat_id TEXT PRIMARY KEY, taken_days INTEGER DEFAULT 0,"
            " partial_days INTEGER DEFAULT 0, omitted_days INTEGER DEFAULT 0,"
            " truncated_days INTEGER DEFAULT 0, total_days INTEGER DEFAULT 0,"
            " tokens INTEGER DEFAULT 0, token_budget INTEGER DEFAULT 0,"
            " chars INTEGER DEFAULT 0, latency_ms REAL DEFAULT 0,"
            " updated_at INTEGER DEFAULT 0)")
        c.commit()


def _get_state(store, chat_id: str) -> dict:
    try:
        with store._lock:
            r = store.conn.execute(
                "SELECT * FROM chat_daily_state WHERE chat_id=?", (str(chat_id),)).fetchone()
        return dict(r) if r else {}
    except Exception:  
        return {}


def _set_state(store, chat_id: str, **kw) -> None:
    cid = str(chat_id)
    fields = {k: kw[k] for k in ("status", "error", "attempts", "watermark_id",
                                 "watermark_ts", "watermark_day", "started_at",
                                 "finished_at", "updated_at") if k in kw}
    try:
        with store._lock:
            old = store.conn.execute(
                "SELECT * FROM chat_daily_state WHERE chat_id=?", (cid,)).fetchone()
            cur = dict(old) if old else {"chat_id": cid, "status": "", "error": "",
                                         "attempts": 0, "watermark_id": 0,
                                         "watermark_ts": 0, "watermark_day": "",
                                         "started_at": 0, "finished_at": 0, "updated_at": 0}
            cur.update(fields)
            store.conn.execute(
                "INSERT OR REPLACE INTO chat_daily_state(chat_id,status,error,attempts,"
                "watermark_id,watermark_ts,watermark_day,started_at,finished_at,updated_at)"
                " VALUES(?,?,?,?,?,?,?,?,?,?)",
                (cid, str(cur.get("status") or ""), str(cur.get("error") or ""),
                 int(cur.get("attempts") or 0), int(cur.get("watermark_id") or 0),
                 int(cur.get("watermark_ts") or 0), str(cur.get("watermark_day") or ""),
                 int(cur.get("started_at") or 0), int(cur.get("finished_at") or 0),
                 int(cur.get("updated_at") or 0)))
            store.conn.commit()
    except Exception as e:  
        LOG.debug("逐日状态写入失败: %r", e)


def _water(store, chat_id: str) -> dict:
    """持久消息水位：本会话已纳入逐日摘要的最大消息 id / ts / day。"""
    try:
        with store._lock:
            r = store.conn.execute(
                "SELECT last_id, last_ts, day FROM chat_daily WHERE chat_id=?"
                " ORDER BY COALESCE(last_id,0) DESC, day DESC LIMIT 1",
                (str(chat_id),)).fetchone()
        if r:
            return {"id": int(r["last_id"] or 0), "ts": int(r["last_ts"] or 0),
                    "day": _sstr(r["day"])}
    except Exception:  
        pass
    return {"id": 0, "ts": 0, "day": ""}


def _daily_enabled(cfg=None) -> bool:
    return bool(_settings(cfg).get("daily_enabled", True))


def _build_day_result(store, chat_id: str, day: str, llm=None, *,
                      now=None, force: bool = False) -> dict:
    """构建某会话某天摘要；失败不写库、不推进水位（可续跑）。"""
    ensure_daily(store)
    cid = str(chat_id or "")
    d = str(day or "")
    now_i = int(now if now is not None else time.time())
    try:
        with store._lock:
            row = store.conn.execute(
                "SELECT summary, count, ts, COALESCE(last_id,0) AS last_id,"
                " COALESCE(last_ts,0) AS last_ts FROM chat_daily"
                " WHERE chat_id=? AND day=?", (cid, d)).fetchone()
            msgs = store.conn.execute(
                "SELECT id, content, ts FROM messages WHERE chat_id=?"
                " AND date(ts,'unixepoch','localtime')=? AND direction='in'"
                " AND dup_of IS NULL AND content NOT LIKE '<?xml%'"
                " ORDER BY ts, id", (cid, d)).fetchall()
    except Exception as e:  
        return {"ok": False, "reason": "read_error:" + type(e).__name__, "written": 0,
                "summary": "", "last_id": 0, "last_ts": 0, "count": 0}
    lines = [_sstr(r["content"]).strip()[:120] for r in msgs
             if _sstr(r["content"]).strip()]
    if not lines:
        if row and _sstr(row["summary"]).strip():
            return {"ok": True, "summary": _sstr(row["summary"]), "written": 0,
                    "skipped": True, "last_id": int(row["last_id"] or 0),
                    "last_ts": int(row["last_ts"] or 0), "count": int(row["count"] or 0)}
        return {"ok": True, "summary": "", "written": 0, "skipped": True,
                "last_id": 0, "last_ts": 0, "count": 0}
    last_id = int(msgs[-1]["id"] or 0)
    last_ts = int(msgs[-1]["ts"] or 0)
    if (row and int(row["last_id"] or 0) >= last_id and not force
            and _sstr(row["summary"]).strip()):
        
        return {"ok": True, "summary": _sstr(row["summary"]), "written": 0,
                "skipped": True, "last_id": int(row["last_id"] or 0),
                "last_ts": int(row["last_ts"] or 0), "count": int(row["count"] or 0)}
    raw = "\n".join(lines[:80])
    summary = ""
    if llm is not None:
        try:
            summary = str(llm.chat([
                {"role": "system", "content":
                 "把这一天对方说过的事压成 1–3 句（≤150 字）：只写人物、事件、约定、变化，"
                 "去掉寒暄与重复；不写编号，不写系统词，不编。"},
                {"role": "user", "content": raw},
            ], max_tokens=600, temperature=0.3) or "").strip()
        except Exception as e:  
            return {"ok": False, "reason": "llm_error:" + type(e).__name__, "written": 0,
                    "summary": "", "last_id": int(row["last_id"] or 0) if row else 0,
                    "last_ts": int(row["last_ts"] or 0) if row else 0, "count": 0}
        if not summary:
            return {"ok": False, "reason": "empty_summary", "written": 0, "summary": "",
                    "last_id": int(row["last_id"] or 0) if row else 0,
                    "last_ts": int(row["last_ts"] or 0) if row else 0, "count": 0}
    else:
        summary = "；".join(lines[:3])[:150]
    summary = summary.strip()[:400]
    try:
        with store._lock:
            store.conn.execute(
                "INSERT INTO chat_daily(chat_id,day,count,summary,ts,last_id,last_ts)"
                " VALUES(?,?,?,?,?,?,?) ON CONFLICT(chat_id,day) DO UPDATE SET"
                " count=excluded.count, summary=excluded.summary, ts=excluded.ts,"
                " last_id=excluded.last_id, last_ts=excluded.last_ts",
                (cid, d, len(lines), summary, now_i, last_id, last_ts))
            store.conn.commit()
    except Exception as e:  
        return {"ok": False, "reason": "db_error:" + type(e).__name__, "written": 0,
                "summary": "", "last_id": int(row["last_id"] or 0) if row else 0,
                "last_ts": int(row["last_ts"] or 0) if row else 0, "count": 0}
    return {"ok": True, "summary": summary, "written": 1, "skipped": False,
            "last_id": last_id, "last_ts": last_ts, "count": len(lines)}


def build_day(store, chat_id: str, day: str, llm=None) -> str:
    """把某会话某天的消息压成一条摘要（只写当天真实发生的事）。

    幂等：水位未前进时不重写；模型失败返回 "" 且不写库（由 tick 记录 failed 续跑）。
    """
    r = _build_day_result(store, chat_id, day, llm)
    return str(r.get("summary") or "") if r.get("ok") else ""


def tick_chat(store, chat_id: str, llm=None, *, cfg=None, now=None,
              days_limit: int = 7, force: bool = False) -> dict:
    """构建/续跑单个会话的逐日摘要（持久水位 + 状态）。"""
    ensure_daily(store)
    cid = str(chat_id or "")
    now_i = int(now if now is not None else time.time())
    if not cid:
        return {"ok": False, "reason": "empty_chat"}
    if not _daily_enabled(cfg):
        _set_state(store, cid, status="disabled", error="", updated_at=now_i)
        return {"ok": True, "skipped": True, "status": "disabled", "written": 0,
                "watermark": _water(store, cid)}
    prev = _get_state(store, cid)
    _set_state(store, cid, status="processing", error="", updated_at=now_i,
               started_at=now_i)
    try:
        with store._lock:
            rows = store.conn.execute(
                "SELECT date(ts,'unixepoch','localtime') d, MAX(id) mid FROM messages"
                " WHERE chat_id=? AND dup_of IS NULL AND direction='in'"
                " AND content NOT LIKE '<?xml%' GROUP BY d ORDER BY d", (cid,)).fetchall()
            have = {_sstr(r["day"]): int(r["last_id"] or 0) for r in store.conn.execute(
                "SELECT day, COALESCE(last_id,0) AS last_id FROM chat_daily"
                " WHERE chat_id=?", (cid,)).fetchall()}
        pending = [_sstr(r["d"]) for r in rows
                   if int(r["mid"] or 0) > int(have.get(_sstr(r["d"]), 0))]
        if days_limit and len(pending) > int(days_limit):
            pending = pending[:int(days_limit)]
        written = 0
        for day in pending:
            res = _build_day_result(store, cid, day, llm, now=now_i, force=force)
            if not res.get("ok"):
                wm_f = _water(store, cid)
                _set_state(store, cid, status="failed",
                           error=str(res.get("reason") or "failed"),
                           attempts=int(prev.get("attempts") or 0) + 1,
                           watermark_id=int(wm_f["id"]), watermark_ts=int(wm_f["ts"]),
                           watermark_day=str(wm_f["day"]), updated_at=now_i)
                return {"ok": False, "status": "failed", "error": res.get("reason"),
                        "written": written, "watermark": wm_f}
            written += int(res.get("written") or 0)
        wm = _water(store, cid)
        _set_state(store, cid, status="success", error="", attempts=0,
                   watermark_id=int(wm["id"]), watermark_ts=int(wm["ts"]),
                   watermark_day=str(wm["day"]), updated_at=now_i, finished_at=now_i)
        return {"ok": True, "status": "success", "written": written,
                "pending_days": len(pending), "watermark": wm}
    except Exception as e:  
        _set_state(store, cid, status="failed", error=type(e).__name__,
                   attempts=int(prev.get("attempts") or 0) + 1, updated_at=now_i)
        return {"ok": False, "status": "failed", "error": type(e).__name__,
                "written": 0, "watermark": _water(store, cid)}


def prune_daily(store, *, now=None, keep_days=None) -> dict:
    """清理过期的逐日摘要与共享汇总（默认保留 400 天）。"""
    ensure_daily(store)
    _ensure_table(store)
    now_i = int(now if now is not None else time.time())
    kd = int(keep_days if keep_days is not None
             else _settings(None).get("daily_keep_days", DAILY_KEEP_DAYS))
    cutoff = time.strftime("%Y-%m-%d", time.localtime(now_i - max(1, kd) * 86400))
    n1 = n2 = 0
    try:
        with store._lock:
            n1 = int(store.conn.execute(
                "DELETE FROM chat_daily WHERE day<?", (cutoff,)).rowcount or 0)
            n2 = int(store.conn.execute(
                "DELETE FROM shared_digest WHERE day<?", (cutoff,)).rowcount or 0)
            store.conn.commit()
    except Exception as e:  
        LOG.debug("逐日摘要过期清理失败: %r", e)
    return {"chat_daily": n1, "shared_digest": n2, "cutoff": cutoff}


def purge_chat(store, chat_id: str) -> dict:
    """删除某会话的逐日摘要/状态/视图与受其污染的共享汇总（会话删除清理）。"""
    ensure_daily(store)
    _ensure_table(store)
    cid = str(chat_id or "")
    out = {"chat_id": cid, "chat_daily": 0, "chat_daily_state": 0,
           "chat_daily_view": 0, "shared_digest": 0}
    if not cid:
        return out
    try:
        with store._lock:
            for tbl in ("chat_daily", "chat_daily_state", "chat_daily_view"):
                try:
                    cur = store.conn.execute(
                        "DELETE FROM " + tbl + " WHERE chat_id=?", (cid,))
                    out[tbl] = int(cur.rowcount or 0)
                except Exception:  
                    pass
            try:
                rows = store.conn.execute(
                    "SELECT day, chats, source_meta FROM shared_digest").fetchall()
            except Exception:  
                rows = []
            for r in rows:
                hit = False
                try:
                    if cid in [str(x) for x in json.loads(r["chats"] or "[]")]:
                        hit = True
                except Exception:  
                    pass
                try:
                    meta = json.loads(r["source_meta"] or "[]")
                    if isinstance(meta, list) and any(
                            isinstance(m, dict) and str(m.get("chat_id") or "") == cid
                            for m in meta):
                        hit = True
                except Exception:  
                    pass
                if hit:
                    store.conn.execute("DELETE FROM shared_digest WHERE day=?",
                                       (_sstr(r["day"]),))
                    out["shared_digest"] += 1
            store.conn.commit()
    except Exception as e:  
        out["error"] = repr(e)[:120]
    return out


def tick_all(store, llm=None, *, cfg=None, contacts=None, now=None,
             background: bool = False, days_limit: int = 7) -> dict:
    """调度入口：为本会话逐日摘要推进所有需要处理的普通/群聊会话。"""
    ensure_daily(store)
    now_i = int(now if now is not None else time.time())
    if not _daily_enabled(cfg):
        return {"ok": True, "status": "disabled", "chats": 0}
    root = _root_cfg(cfg)
    chats: list[str] = []
    if contacts:
        for c in contacts:
            if isinstance(c, dict):
                cid = c.get("wxid") or c.get("chat_id") or c.get("id") or ""
            else:
                cid = c
            cid = str(cid or "")
            if cid and cid not in chats:
                chats.append(cid)
    if not chats:
        try:
            with store._lock:
                rows = store.conn.execute(
                    "SELECT DISTINCT chat_id FROM messages UNION "
                    "SELECT chat_id FROM chat_daily_state").fetchall()
            chats = [_sstr(r[0]) for r in rows if _sstr(r[0])]
        except Exception as e:  
            LOG.debug("逐日摘要候选会话读取失败: %r", e)
            chats = []
    try:
        from bridge import persona_v4_store as _v4s
    except Exception:  
        _v4s = None
    cand: list[str] = []
    for cid in chats:
        try:
            sc = _v4s.resolve_scope(store, cid, root) if _v4s else "chat"
        except Exception:  
            sc = "chat"
        if sc.startswith(("rp:", "biz:")):
            continue
        cand.append(cid)
    try:
        prune_daily(store, now=now_i, keep_days=_settings(root).get("daily_keep_days"))
    except Exception:  
        pass
    if background:
        started = 0
        for cid in cand:
            try:
                threading.Thread(
                    target=lambda c=cid: tick_chat(store, c, llm, cfg=root, now=now_i),
                    daemon=True, name="daily-mem").start()
                started += 1
            except Exception as e:  
                LOG.debug("逐日摘要后台线程启动失败: %r", e)
        return {"ok": True, "status": "started", "chats": started, "candidates": len(cand)}
    results = {}
    ok_all = True
    for cid in cand:
        try:
            r = tick_chat(store, cid, llm, cfg=root, now=now_i, days_limit=days_limit)
        except Exception as e:  
            r = {"ok": False, "status": "failed", "error": type(e).__name__}
        results[cid] = r
        if not r.get("ok"):
            ok_all = False
    return {"ok": ok_all, "status": "success" if ok_all else "failed",
            "chats": results, "candidates": len(cand)}


def tick(guards, *, now=None) -> dict:
    """由现有调度器（guards._tick_reminders 维护闸）周期调用；内部节流。"""
    store = getattr(guards, "store", None)
    if store is None:
        return {}
    cfg = getattr(guards, "cfg", None) or {}
    now_f = float(now if now is not None else time.time())
    try:
        if now_f < float(getattr(guards, "_next_daily_memory", 0) or 0):
            return {"ok": True, "skipped": True, "reason": "throttled"}
        mins = _settings(cfg).get("daily_refresh_minutes", 30)
        try:
            setattr(guards, "_next_daily_memory", now_f + max(60.0, float(mins) * 60.0))
        except Exception:  
            pass
        llm = getattr(getattr(guards, "brain", None), "llm", None)
        return tick_all(store, llm, cfg=cfg, contacts=getattr(guards, "contacts", None),
                        now=now_f, background=True)
    except Exception as e:  
        LOG.debug("逐日摘要调度异常（忽略）: %r", e)
        return {"ok": False, "error": type(e).__name__}


_STATUS_LABEL = {"disabled": "未启用", "processing": "处理中", "success": "成功",
                 "failed": "失败", "idle": "未开始"}


def daily_status(store, chat_id: str = "", cfg=None, now=None) -> dict:
    """控制台可读状态：未启用 / 处理中 / 成功 / 失败 + 持久水位 + 最近注入指标。"""
    ensure_daily(store)
    enabled = _daily_enabled(cfg)
    st = _settings(cfg)
    with store._lock:
        states = {_sstr(r["chat_id"]): dict(r) for r in store.conn.execute(
            "SELECT * FROM chat_daily_state").fetchall()}
        views = {_sstr(r["chat_id"]): dict(r) for r in store.conn.execute(
            "SELECT * FROM chat_daily_view").fetchall()}
        counts = {_sstr(r["chat_id"]): int(r["n"] or 0) for r in store.conn.execute(
            "SELECT chat_id, COUNT(*) n FROM chat_daily GROUP BY chat_id").fetchall()}

    def _row(cid: str) -> dict:
        s = states.get(cid) or {}
        status = "disabled" if not enabled else str(s.get("status") or "idle")
        if status not in _STATUS_LABEL:
            status = "idle"
        v = views.get(cid) or {}
        return {
            "chat_id": cid, "enabled": enabled, "status": status,
            "label": _STATUS_LABEL.get(status, status),
            "error": str(s.get("error") or ""), "attempts": int(s.get("attempts") or 0),
            "watermark": {"id": int(s.get("watermark_id") or 0),
                          "ts": int(s.get("watermark_ts") or 0),
                          "day": str(s.get("watermark_day") or "")},
            "updated_at": int(s.get("updated_at") or 0),
            "days": int(counts.get(cid) or 0),
            "last_view": ({k: v.get(k) for k in (
                "taken_days", "partial_days", "omitted_days", "truncated_days",
                "total_days", "tokens", "token_budget", "chars", "latency_ms",
                "updated_at")} if v else {}),
        }

    shared = {"enabled": bool(st["enabled"]),
              "authorized_sources": len(st["sources"]),
              "allow_groups": bool(st["allow_groups"])}
    if chat_id:
        row = _row(str(chat_id))
        row["shared"] = shared
        return row
    out = {"enabled": enabled, "status": "disabled" if not enabled else "enabled",
           "label": "未启用" if not enabled else "已启用", "shared": shared,
           "chats": {}}
    for cid in sorted(set(states) | set(counts) | set(views)):
        out["chats"][cid] = _row(cid)
    return out



def contact_block_ex(store, chat_id: str, *, days: int = DAILY_KEEP_DAYS,
                     max_chars: int = DAILY_MAX_CHARS, token_budget=None,
                     cfg=None, now=None) -> tuple[str, dict]:
    """按模型 token 预算选日期与片段，返回 (注入文本, 可回读指标)。"""
    ensure_daily(store)
    t0 = time.perf_counter()
    now_i = int(now if now is not None else time.time())
    cid = str(chat_id or "")
    budget = _daily_token_budget(cfg, token_budget)
    meta = {"chat_id": cid, "tokens": 0, "token_budget": int(budget), "chars": 0,
            "total_days": 0, "taken_days": 0, "partial_days": 0, "omitted_days": 0,
            "truncated_days": 0, "hit_rate": 0.0, "latency_ms": 0.0, "empty": True,
            "disabled": False, "taken": [], "truncated": []}
    if not cid:
        return "", meta
    if not _daily_enabled(cfg):
        meta["disabled"] = True
        return "", meta
    try:
        with store._lock:
            rows = store.conn.execute(
                "SELECT day, summary FROM chat_daily WHERE chat_id=?"
                " ORDER BY day DESC LIMIT ?", (cid, max(1, int(days)))).fetchall()
    except Exception:  
        rows = []
    if not rows:
        meta["latency_ms"] = round((time.perf_counter() - t0) * 1000.0, 3)
        return "", meta
    total = len(rows)
    header = "【和这个人/这个群的历史（逐日）】\n"
    footer = ("\n（按日期倒序；提到某天的事可以对上号，不要编日期。）")
    marker = ("【逐日记忆标记：已取 %s 天，截断 %s 天，未取 %s 天，部分截断 %s 天；"
              "token %s/%s】" % (total, total, 0, 0, 0, int(budget)))
    reserve = _token_count(header) + _token_count(footer) + _token_count(marker)
    avail = max(1, int(budget) - reserve)
    cap = max(1, int(max_chars or DAILY_MAX_CHARS))
    lines: list[str] = []
    taken_days: list[str] = []
    truncated: list[str] = []
    used_tok = 0
    used_chars = len(header) + len(footer)
    partial_days = 0
    for r in rows:
        day = _sstr(r["day"])
        s = _sstr(r["summary"]).strip()
        line = "· %s：%s" % (day, s)
        lt = _token_count(line + "\n")
        if used_tok + lt <= avail and used_chars + len(line) + 1 <= cap:
            lines.append(line)
            taken_days.append(day)
            used_tok += lt
            used_chars += len(line) + 1
            continue
        rem = avail - used_tok
        if rem >= 16 and s:
            lo, hi, best = 0, len(s), ""
            while lo <= hi:
                mid = (lo + hi) // 2
                frag = s[:mid].rstrip()
                cand = "· %s：%s…" % (day, frag)
                if (_token_count(cand + "\n") <= rem
                        and used_chars + len(cand) + 1 <= cap):
                    best = cand
                    lo = mid + 1
                else:
                    hi = mid - 1
            if best:
                lines.append(best)
                taken_days.append(day)
                truncated.append(day)
                partial_days += 1
                used_tok += _token_count(best + "\n")
                used_chars += len(best) + 1
        break
    omitted = max(0, total - len(taken_days))

    def _compose():
        body_tok = _token_count(header + "\n".join(lines) + "\n" + footer)
        mk = ("【逐日记忆标记：已取 %d 天，截断 %d 天，未取 %d 天，部分截断 %d 天；"
              "token %d/%d】"
              % (len(taken_days), len(truncated) + omitted, omitted, partial_days,
                 body_tok, int(budget)))
        return header + "\n".join(lines) + mk + footer

    body = _compose()
    
    guard = 0
    while lines and _token_count(body) > int(budget) and guard < 1000:
        lines.pop()
        if taken_days:
            pop_day = taken_days.pop()
            if pop_day in truncated:
                truncated.remove(pop_day)
                partial_days = max(0, partial_days - 1)
        omitted = max(0, total - len(taken_days))
        body = _compose()
        guard += 1
    if _token_count(body) > int(budget):
        body = ""
    tokens = _token_count(body) if body else 0
    latency = round((time.perf_counter() - t0) * 1000.0, 3)
    meta.update({
        "tokens": tokens, "chars": len(body), "total_days": total,
        "taken_days": len(taken_days), "partial_days": partial_days,
        "omitted_days": omitted, "truncated_days": len(truncated) + omitted,
        "hit_rate": round(len(taken_days) / float(total), 4) if total else 0.0,
        "latency_ms": latency, "empty": not bool(body),
        "taken": taken_days, "truncated": truncated,
    })
    try:
        with store._lock:
            store.conn.execute(
                "INSERT OR REPLACE INTO chat_daily_view(chat_id,taken_days,partial_days,"
                "omitted_days,truncated_days,total_days,tokens,token_budget,chars,"
                "latency_ms,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (cid, meta["taken_days"], partial_days, omitted, meta["truncated_days"],
                 total, tokens, int(budget), len(body), float(latency), now_i))
            store.conn.commit()
    except Exception:  
        pass
    return body, meta


def contact_block(store, chat_id: str, *, days: int = DAILY_KEEP_DAYS,
                  max_chars: int = DAILY_MAX_CHARS, token_budget=None,
                  cfg=None, now=None) -> str:
    """该会话的逐日记忆（新→旧，token 预算内选日期/片段，带已取/截断标记）。"""
    body, _meta = contact_block_ex(store, chat_id, days=days, max_chars=max_chars,
                                   token_budget=token_budget, cfg=cfg, now=now)
    return body


def last_view(store, chat_id: str) -> dict:
    """回读最近一次逐日注入的已取/截断/token/耗时指标。"""
    ensure_daily(store)
    try:
        with store._lock:
            r = store.conn.execute(
                "SELECT * FROM chat_daily_view WHERE chat_id=?", (str(chat_id),)).fetchone()
        return dict(r) if r else {}
    except Exception:  
        return {}


def backfill(store, llm=None, *, days: int = DAILY_KEEP_DAYS,
             excludes=("rp:",)) -> dict:
    """为所有会话补齐最近 days 天的逐日摘要（已存在的跳过，失败不中断）。"""
    ensure_daily(store)
    done = skipped = failed = 0
    try:
        with store._lock:
            pairs = store.conn.execute(
                "SELECT DISTINCT chat_id, date(ts,'unixepoch','localtime') d FROM messages"
                " WHERE ts >= strftime('%s','now') - ? ORDER BY d",
                (int(days) * 86400,)).fetchall()
    except Exception as e:  
        LOG.debug("回填取会话失败: %r", e)
        return {"done": 0, "skipped": 0, "failed": 0}
    for cid, day in pairs:
        cid, day = _sstr(cid), _sstr(day)
        if any(cid.startswith(x) for x in excludes):
            continue
        with store._lock:
            hit = store.conn.execute(
                "SELECT 1 FROM chat_daily WHERE chat_id=? AND day=?", (cid, day)).fetchone()
        if hit:
            skipped += 1
            continue
        try:
            r = _build_day_result(store, cid, day, llm)
        except Exception:  
            r = {"ok": False}
        if not r.get("ok"):
            failed += 1
        elif int(r.get("written") or 0):
            done += 1
        else:
            skipped += 1
    return {"done": done, "skipped": skipped, "failed": failed}
