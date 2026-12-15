# -*- coding: utf-8 -*-
"""bridge.persona_v4_store — V4 角色核心 / 双账本 / 场景状态（v6.4.1）

只新增表，不改 v3 表；所有写入可回滚。核心只读快照，模型不写。
"""
from __future__ import annotations

import hashlib
import json
import logging
import yaml
import os
import time

from bridge import paths
from bridge import persona_core as pc


def _conn(store):
    return store.conn


def ensure(store) -> None:
    with store._lock:
        c = store.conn
        if getattr(store, "_v4_schema_ready", False):
            return
        c.executescript("""
        CREATE TABLE IF NOT EXISTS character_core(
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          profile TEXT NOT NULL,
          version INTEGER NOT NULL,
          core_hash TEXT NOT NULL,
          core_json TEXT NOT NULL,
          created_at INTEGER NOT NULL,
          UNIQUE(profile, version)
        );
        CREATE TABLE IF NOT EXISTS character_events(
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          profile TEXT NOT NULL,
          seq INTEGER NOT NULL,
          ts INTEGER NOT NULL,
          kind TEXT NOT NULL,
          title TEXT DEFAULT '',
          content TEXT NOT NULL,
          source TEXT DEFAULT '',
          hash TEXT DEFAULT '',
          chat_id TEXT DEFAULT '',
          UNIQUE(profile, source, hash)
        );
        CREATE TABLE IF NOT EXISTS conversation_events(
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          profile TEXT NOT NULL,
          chat_id TEXT NOT NULL,
          msg_key TEXT NOT NULL,
          ts INTEGER NOT NULL,
          role TEXT NOT NULL,
          content TEXT NOT NULL,
          scope TEXT DEFAULT 'chat',
          UNIQUE(profile, msg_key)
        );
        CREATE INDEX IF NOT EXISTS idx_ce_profile ON character_events(profile, id);
        CREATE INDEX IF NOT EXISTS idx_cv_chat ON conversation_events(profile, chat_id, ts);
        """)
        
        try:
            row = c.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='conversation_events'").fetchone()
            _sql = str(row[0] if row else "")
            if _sql and "UNIQUE(profile, scope, msg_key)" not in _sql:
                _legacy = "conversation_events_legacy_v4"
                c.execute(f"ALTER TABLE conversation_events RENAME TO {_legacy}")
                c.executescript("""
                CREATE TABLE conversation_events(
                  id INTEGER PRIMARY KEY AUTOINCREMENT,
                  profile TEXT NOT NULL,
                  chat_id TEXT NOT NULL,
                  msg_key TEXT NOT NULL,
                  ts INTEGER NOT NULL,
                  role TEXT NOT NULL,
                  content TEXT NOT NULL,
                  scope TEXT DEFAULT 'chat',
                  sender TEXT DEFAULT '',
                  msg_type TEXT DEFAULT '',
                  UNIQUE(profile, scope, msg_key)
                );
                """)
                
                
                
                try:
                    _cols = [r[1] for r in c.execute(f"PRAGMA table_info({_legacy})")]
                    _scope_expr = ("COALESCE(NULLIF(scope,''),'chat')"
                                   if "scope" in _cols else "'chat'")
                    _sender_expr = "COALESCE(sender,'')" if "sender" in _cols else "''"
                    _mt_expr = "COALESCE(msg_type,'')" if "msg_type" in _cols else "''"
                    c.execute(
                        "INSERT OR IGNORE INTO conversation_events"
                        "(profile,chat_id,msg_key,ts,role,content,scope,sender,msg_type)"
                        f" SELECT profile,chat_id,msg_key,ts,role,content,"
                        f"{_scope_expr},{_sender_expr},{_mt_expr} FROM {_legacy}")
                except Exception as e:  
                    logging.getLogger("v4store").error(
                        "旧账本迁移失败，保留 %s 供恢复：%r", _legacy, e)
                
                
                try:
                    c.execute("CREATE INDEX IF NOT EXISTS idx_cv_prof_chat_scope_ts"
                              " ON conversation_events(profile, chat_id, scope, ts)")
                except Exception:  
                    pass
                c.commit()
        except Exception:  
            pass
        
        try:
            cols = [r[1] for r in c.execute("PRAGMA table_info(conversation_events)")]
            if "sender" not in cols:
                c.execute("ALTER TABLE conversation_events ADD COLUMN sender TEXT DEFAULT ''")
            if "msg_type" not in cols:
                c.execute("ALTER TABLE conversation_events ADD COLUMN msg_type TEXT DEFAULT ''")
        except Exception:  
            pass
        
        
        
        c.executescript("""
        CREATE TABLE IF NOT EXISTS character_state(
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          profile TEXT NOT NULL,
          chat_id TEXT NOT NULL DEFAULT 'chat',
          scope TEXT NOT NULL DEFAULT 'chat',
          key TEXT NOT NULL,
          value TEXT NOT NULL DEFAULT '',
          updated_at INTEGER NOT NULL DEFAULT 0,
          UNIQUE(profile, chat_id, scope, key)
        );
        CREATE INDEX IF NOT EXISTS idx_cs_scope ON character_state(profile, chat_id, scope);
        CREATE TABLE IF NOT EXISTS memory_index(
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          profile TEXT NOT NULL,
          chat_id TEXT NOT NULL,
          scope TEXT NOT NULL DEFAULT 'chat',
          msg_key TEXT NOT NULL,
          kind TEXT NOT NULL DEFAULT 'msg',
          ts INTEGER NOT NULL DEFAULT 0,
          tokens INTEGER NOT NULL DEFAULT 0,
          terms TEXT NOT NULL DEFAULT '',
          hash TEXT NOT NULL DEFAULT '',
          UNIQUE(profile, scope, msg_key)
        );
        CREATE INDEX IF NOT EXISTS idx_mi_scope_ts ON memory_index(profile, scope, ts);
        -- ★ v6.5.2（P0-01）：消息 → scope 的**一次性归属表**。
        --   问题：messages 表没有「这条消息产生时是什么模式」的记录，于是每次
        --   sync_chat 都按"当前模式"重新解释整批历史，切换模式就把旧原文搬到
        --   新 scope（好友资料进角色分支、分支 A 进分支 B）。
        --   做法：一条消息只归属一次，之后无论当前是什么模式都不再改写。
        CREATE TABLE IF NOT EXISTS msg_scope(
          profile TEXT NOT NULL,
          chat_id TEXT NOT NULL,
          msg_key TEXT NOT NULL,
          scope TEXT NOT NULL,
          assigned_at INTEGER NOT NULL DEFAULT 0,
          PRIMARY KEY(profile, chat_id, msg_key)
        );
        CREATE INDEX IF NOT EXISTS idx_ms_chat ON msg_scope(profile, chat_id, scope);
        """)
        
        
        try:
            _cols = [r[1] for r in c.execute("PRAGMA table_info(character_events)")]
            if "status" not in _cols:
                c.execute("ALTER TABLE character_events ADD COLUMN status TEXT DEFAULT 'active'")
            if "superseded_by" not in _cols:
                c.execute("ALTER TABLE character_events ADD COLUMN superseded_by INTEGER DEFAULT 0")
            
            
            if "chat_id" not in _cols:
                c.execute("ALTER TABLE character_events ADD COLUMN chat_id TEXT DEFAULT ''")
                
                c.execute("UPDATE character_events SET chat_id=COALESCE(title,'')"
                          " WHERE kind='correction' AND COALESCE(chat_id,'')=''")
            if "scope" not in _cols:
                c.execute("ALTER TABLE character_events ADD COLUMN scope TEXT DEFAULT ''")
            c.execute("CREATE INDEX IF NOT EXISTS idx_ce_profile_chat"
                      " ON character_events(profile, chat_id, kind, id)")
        except Exception:  
            pass
        c.commit()
        store._v4_schema_ready = True


def _sha(text: str) -> str:
    return hashlib.sha256((text or "").encode("utf-8")).hexdigest()


def core(store, profile: str = "") -> dict:
    ensure(store)
    profile = profile or str((pc._pcfg().get("default_profile") or ""))
    
    cj = os.path.join(pc.build_dir(profile), "character.json")
    fp = os.path.join(pc.input_dir(profile), "persona.yaml")
    try:
        if os.path.isfile(cj):
            _d = json.load(open(cj, encoding="utf-8")) or {}
            if isinstance(_d.get("core"), dict):
                data = _d["core"]
                raw = json.dumps(data, ensure_ascii=False, sort_keys=True)
            else:
                raw = open(cj, encoding="utf-8").read()
                data = _d
        else:
            raw = open(fp, encoding="utf-8", errors="replace").read()
            data = yaml.safe_load(raw) or {}
    except Exception:  
        raw, data = "", {}
    h = _sha(raw)
    with store._lock:
        _act = store.get_state("v4:core:active:" + profile) or {}
        _av = int(_act.get("version") or 0) if isinstance(_act, dict) else 0
        if _av:
            r = store.conn.execute(
                "SELECT * FROM character_core WHERE profile=? AND version=?",
                (profile, _av)).fetchone()
        else:
            r = store.conn.execute(
                "SELECT * FROM character_core WHERE profile=? ORDER BY version DESC LIMIT 1",
                (profile,)).fetchone()
    if r and (_av or str(r["core_hash"]) == h):
        return {"profile": profile, "version": int(r["version"]),
                "hash": str(r["core_hash"]), "changed": False,
                "data": json.loads(r["core_json"] or "{}")}
    ver = int(r["version"]) + 1 if r else 1
    js = json.dumps(data, ensure_ascii=False, default=str)
    with store._lock:
        store.conn.execute(
            "INSERT OR REPLACE INTO character_core(profile,version,core_hash,core_json,created_at)"
            " VALUES(?,?,?,?,?)", (profile, ver, h, js, int(time.time())))
        store.conn.commit()
    return {"profile": profile, "version": ver, "hash": h, "changed": True, "data": data}


def versions(store, profile: str = "") -> list[dict]:
    ensure(store)
    with store._lock:
        rows = store.conn.execute(
            "SELECT version,core_hash,created_at FROM character_core WHERE profile=? ORDER BY version",
            (profile,)).fetchall()
    return [{"version": int(r["version"]), "hash": str(r["core_hash"]),
             "time": int(r["created_at"])} for r in rows]


def activate_core(store, profile: str, version: int) -> dict:
    ensure(store)
    with store._lock:
        r = store.conn.execute(
            "SELECT version FROM character_core WHERE profile=? AND version=?",
            (profile, int(version))).fetchone()
    if not r:
        raise ValueError(f"核心版本不存在：{version}")
    store.set_state("v4:core:active:" + profile, {"version": int(version)})
    return {"ok": True, "version": int(version)}


def seed_docs(store, profile: str = "", until: str = "") -> int:
    """把角色历史原文写入 character_events；重复内容幂等。

    ★ v6.4.1：只用 `v4.allowed_doc_names()`——原始档案（含真名/真地址）默认不入账本，
    否则账本会把它再注入回提示词，绕过注入侧的过滤。
    """
    from bridge import persona_v4 as v4
    ensure(store)
    n = 0
    docs = v4.read_docs(profile, until=until)
    allow = set(v4.allowed_doc_names())
    with store._lock:
        for i, (name, text) in enumerate(docs):
            if name not in allow:
                continue
            h = _sha(text)
            cur = store.conn.execute(
                "INSERT OR IGNORE INTO character_events(profile,seq,ts,kind,title,content,source,hash)"
                " VALUES(?,?,?,?,?,?,?,?)",
                (profile, i, int(time.time()), "doc", name, text, name, h))
            n += int(cur.rowcount or 0)
        store.conn.commit()
    return n


def redact_private_docs(store, profile: str = "") -> dict:
    """把账本里已存在的原始档案事件标为 superseded（不删除，可追溯）。

    v6.4.1 修复用：早期 seed_docs 把 memory_archive.md 写进了账本，
    仅改注入侧不够——ledger_docs 还会把它读回来。这里打状态，`ledger_docs`
    只返回 active，于是既止血又留档。
    """
    from bridge import persona_v4 as v4
    ensure(store)
    bad = v4._PRIVATE_ARCHIVE
    with store._lock:
        rows = store.conn.execute(
            "SELECT id,title FROM character_events"
            " WHERE profile=? AND kind='doc' AND (title=? OR source=?)"
            " AND COALESCE(status,'active')='active'",
            (profile, bad, bad)).fetchall()
        ids = [int(r["id"]) for r in rows]
        for i in ids:
            store.conn.execute(
                "UPDATE character_events SET status='superseded', superseded_by=0"
                " WHERE profile=? AND id=?", (profile, i))
        store.conn.commit()
    return {"profile": profile, "redacted": len(ids), "ids": ids}


def message_origin(store, chat_id: str, cfg: dict | None = None, *,
                   profile: str = "", persona: dict | None = None) -> dict:
    """一次取得按档案、分期、支线和副格定义的运行身份。

    F-096/RUN-04：档案必须是通过 allowed_chats / 作用域核定的有效档案；
    显式传入的 profile 与权威解析不一致时标记未授权，不生成可用 origin。
    """
    from bridge.persona_core import alter, story

    cid = str(chat_id or "")
    if not cid:
        return {}
    with store._lock:
        scope = resolve_scope(store, cid, cfg)
        eff = _profile_of(cid, cfg, scope=scope)
        want = str(profile or "").strip()
        prof = eff
        authorized, reason = True, ""
        if want:
            why = pc.binding_issue(cid, want, cfg=cfg, scope=scope)
            if why:
                authorized, reason = False, "profile_requested_" + why
            elif eff and want != eff:
                authorized, reason = False, "profile_mismatch"
            else:
                prof = want
        if not prof:
            authorized, reason = False, reason or "no_authorized_profile"
        if not scope.startswith("rp:"):
            return {"chat_id": cid, "profile": prof if authorized else "", "scope": scope,
                    "period": "", "run": "main", "alter": "", "visibility": "all",
                    "authorized": authorized, "reason": reason}
        state = story.get_context(store, cid)
        stamp = alter.current_state(store, cid)
        aid = str(stamp.get("id") or "")
        if aid:
            record = alter.get(persona if persona is not None else alter._persona_of(cid), aid)
            if not record:
                authorized, reason = False, reason or "alter_unknown"
            visibility = (record or {}).get("memory_visibility", "none")
            base = "rp:%s:%s" % (state.get("period") or "", state.get("run") or "main")
            scope = base if visibility == "all" else base + ":" + aid
        else:
            visibility = "all"
        mode_state = store.get_state(story.ctx_key(cid)) or {}
        return {"chat_id": cid, "profile": prof if authorized else "", "scope": scope,
                "period": state.get("period") or "", "run": state.get("run") or "main",
                "alter": aid, "visibility": visibility,
                "switch_id": stamp.get("message_id"), "switch_ts": int(stamp.get("ts") or 0),
                "generation": int(mode_state.get("generation") or 0),
                "alter_generation": int(stamp.get("generation") or 0),
                "authorized": authorized, "reason": reason}


def _unauthorized_view(reason: str) -> dict:
    """最低受权输出：不带任何档案数据或文本。"""
    return {"authorized": False, "reason": str(reason or "unauthorized"),
            "chat_id": "", "profile": "", "scope": "", "alter": "",
            "visibility": "none", "period": "", "run": "", "mode": "friend"}


def authorized_view(store, chat_id: str, cfg: dict | None = None, *,
                    profile: str = "", period: str = "", mode: str = "",
                    alter: str = "", scope: str = "", origin: dict | None = None,
                    persona: dict | None = None) -> dict:
    """RUN-04 唯一授权视图解析：主回复/短话/裁判/assessor/场景共用。

    以 message_origin（或调用方持有的当轮 origin 快照）为权威，核定有效档案、
    作用域、副格与记忆可见性；任何一环失效返回 authorized=False（最低受权输出）。
    """
    cid = str(chat_id or "")
    if not cid:
        return _unauthorized_view("no_chat")
    try:
        o = origin if isinstance(origin, dict) and origin else message_origin(
            store, cid, cfg, profile=profile, persona=persona)
    except Exception as exc:  
        return _unauthorized_view("origin_unavailable:" + type(exc).__name__)
    if not isinstance(o, dict) or not o:
        return _unauthorized_view("origin_empty")
    if str(o.get("chat_id") or "") != cid:
        return _unauthorized_view("chat_mismatch")
    if o.get("authorized") is False:
        return _unauthorized_view(str(o.get("reason") or "origin_unauthorized"))
    prof = str(o.get("profile") or "")
    sc = str(o.get("scope") or "")
    if not prof:
        return _unauthorized_view("no_profile")
    why = pc.binding_issue(cid, prof, cfg=cfg, scope=sc)
    if why:
        return _unauthorized_view("profile_" + why)
    if sc.startswith("rp:"):
        ok_scope = True
    else:
        ok_scope = sc in ("chat", "group:" + cid, "biz:" + cid)
    if not ok_scope:
        return _unauthorized_view("scope_invalid")
    if str(profile or "").strip() and str(profile).strip() != prof:
        return _unauthorized_view("profile_mismatch")
    rp = sc.startswith("rp:")
    eff_alter = str(o.get("alter") or "") if rp else ""
    if rp and str(alter or "").strip() and str(alter).strip() != eff_alter:
        return _unauthorized_view("alter_mismatch")
    vis = str(o.get("visibility") or ("all" if not rp else "none"))
    view = {"authorized": True, "reason": "", "chat_id": cid, "profile": prof,
            "scope": sc, "alter": eff_alter,
            "visibility": vis if rp else "all",
            "period": str(o.get("period") or "") if rp else "",
            "run": str(o.get("run") or "main") if rp else "main",
            "mode": "roleplay" if rp else "friend", "origin": o}
    return view


def same_origin(left: dict, right: dict) -> bool:
    if not left or not right:
        return False
    keys = ("chat_id", "profile", "scope", "alter", "generation", "alter_generation")
    return all((left.get(k) or "") == (right.get(k) or "") for k in keys)


def visible_origin_rows(rows: list[dict], origin: dict, *, excluded=()) -> list[dict]:
    """只剔除已标定的副格边界与本轮消息，不按文本判重复。"""
    if not origin or origin.get("visibility") not in ("all", "since_switch"):
        return []
    recent_only = origin["visibility"] == "since_switch"
    switch_id = origin.get("switch_id")
    switch_ts = int(origin.get("switch_ts") or 0)
    omitted = set(excluded)
    return [r for r in rows if r.get("msg_key") not in omitted and (not recent_only or
            (int(r.get("message_id") or r.get("id") or 0) > int(switch_id)
             if switch_id is not None else switch_ts > 0 and int(r.get("ts") or 0) > switch_ts))]


def authorized_history(store, origin: dict, *, limit: int = 200, excluded=()) -> list[dict]:
    if not origin or origin.get("visibility") == "none":
        return []
    rows = history(store, origin["profile"], origin["chat_id"], origin["scope"], limit=limit)
    if not rows:
        rows = recent_messages_scoped(store, origin["profile"], origin["chat_id"],
                                      origin["scope"], limit=limit)
    return visible_origin_rows(rows, origin, excluded=excluded)


def recent_messages_scoped(store, profile: str, chat_id: str, scope: str,
                           limit: int = 200) -> list[dict]:
    """按 `msg_scope` 归属取该会话在**指定 scope** 下的消息（跨分支不串）。

    ★ v6.5.4（P0-02）：账本为空时的回退原来直接读 `messages`（只按 chat_id），
      于是**新建的空故事分支**能读到好友原文和其它分支的原话（Codex 二次审核实测）。
      现在只返回归属本 scope 的消息；没有归属就是空历史，从安全空态开始。
    """
    ensure(store)
    with store._lock:
        rows = store.conn.execute(
            "SELECT m.* FROM messages m"
            " JOIN msg_scope s ON s.chat_id=m.chat_id AND s.msg_key=m.msg_key"
            " WHERE m.chat_id=? AND m.dup_of IS NULL"
            "   AND s.profile=? AND s.scope=?"
            " ORDER BY m.ts DESC, m.id DESC LIMIT ?",
            (chat_id, profile, str(scope or "chat"), max(1, int(limit)))).fetchall()
    return [dict(r) for r in reversed(rows)]


def sync_chat(store, profile: str, chat_id: str, limit: int = 20000, scope: str = "chat",
              assign_unknown: bool = False) -> int:
    """把该会话的消息同步进账本；返回本次新归属并写入的条数（幂等）。

    ★ v6.5.2（P0-01）：改为「一次性归属」，**不再按当前模式改写历史**。
      问题：messages 表没有「这条消息产生时是什么模式」的记录，旧实现每次 sync
      都按当前 scope 重新解释整批历史，切换模式就把旧原文搬过去——实测好友的
      标记进了角色提示、角色分支 A 的原文进了分支 B。
      做法：`msg_scope` 记下每条消息**第一次同步时**的 scope，之后无论当前是
      什么模式都不再改写；只有从未归属过的新消息才落到当前 scope。存量数据
      第一次跑时继承 `conversation_events` 里已有的归属，保证不丢也不重复。

    ★ v6.5.19（四次审核 P1-01 收口）：`assign_unknown` 是**显式声明**——
      切换模式/分期前的"落账"、控制台「同步对话账本」、导入迁移，调用方
      明确知道这批未归属消息属于哪个 scope 时才置 True。运行期
      `ensure_ready()` 必须保持 False，否则又把老消息算进当前分支。
    """
    ensure(store)
    try:
        rows = store.recent_messages(chat_id, limit=max(20, int(limit)))
    except Exception:  
        rows = []
    if not rows:
        return 0
    n = 0
    with store._lock:
        owned = {str(r["msg_key"]): str(r["scope"]) for r in store.conn.execute(
            "SELECT msg_key, scope FROM msg_scope WHERE profile=? AND chat_id=?",
            (profile, chat_id)).fetchall()}
        
        legacy = {str(r["msg_key"]): str(r["scope"]) for r in store.conn.execute(
            "SELECT msg_key, MIN(scope) AS scope FROM conversation_events AS e"
            " WHERE profile=? AND chat_id=? AND NOT EXISTS ("
            " SELECT 1 FROM msg_scope AS s WHERE s.chat_id=e.chat_id AND s.msg_key=e.msg_key"
            " AND (s.profile<>e.profile OR s.scope<>e.scope))"
            " GROUP BY msg_key HAVING COUNT(DISTINCT scope)=1",
            (profile, chat_id)).fetchall()}
        have = {(str(r[0]), str(r[1])) for r in store.conn.execute(
            "SELECT msg_key, scope FROM conversation_events"
            " WHERE profile=? AND chat_id=?", (profile, chat_id)).fetchall()}
        for r in rows:
            mk = str(r.get("msg_key") or "")
            if not mk:
                continue
            
            
            
            target = owned.get(mk) or legacy.get(mk)
            if not target:
                if not assign_unknown:
                    continue                  
                target = str(scope or "chat")  
            if (mk, target) in have:
                if mk not in owned:
                    store.conn.execute(
                        "INSERT OR IGNORE INTO msg_scope(profile,chat_id,msg_key,scope,assigned_at)"
                        " VALUES(?,?,?,?,?)", (profile, chat_id, mk, target, int(time.time())))
                continue
            role = "assistant" if str(r.get("direction")) == "out" else "user"
            try:
                from bridge import persona_v4 as _v4n
                _c = _v4n.normalize_content(str(r.get("content") or ""))
            except Exception:  
                _c = str(r.get("content") or "")
            cur = store.conn.execute(
                "INSERT OR IGNORE INTO conversation_events"
                "(profile,chat_id,msg_key,ts,role,content,scope,sender,msg_type)"
                " VALUES(?,?,?,?,?,?,?,?,?)",
                (profile, chat_id, mk, int(r.get("ts") or 0), role, _c, target,
                 str(r.get("sender") or ""), str(r.get("msg_type") or "")))
            added = int(cur.rowcount or 0)
            store.conn.execute(
                "INSERT OR IGNORE INTO msg_scope(profile,chat_id,msg_key,scope,assigned_at)"
                " VALUES(?,?,?,?,?)",
                (profile, chat_id, mk, target, int(time.time())))
            n += added
        store.conn.commit()
    return n


CONTACT_MODES = ("chat", "roleplay", "business")


def is_business_chat(chat_id: str, cfg: dict | None = None) -> bool:
    """**唯一判定入口**：该会话是否是商家会话。

    ★ v6.5.2（P0-04）：此前多处各自判 mode_type，条件写法不一致，导致明确
      标了 `mode_type=chat` 的好友也被注入店员身份、建业务绑定、走转人工。
      凡涉及商家能力的代码路径，一律先问这个函数。
    """
    cid = str(chat_id or "")
    if not cid:
        return False
    if cfg is None:
        try:
            from bridge.reader import load_config
            from bridge import paths
            cfg = load_config(os.path.join(str(paths.ROOT), "config.yaml")) or {}
        except Exception:  
            return False
    if cid.endswith("@chatroom"):
        
        
        for g in (((cfg.get("wechat") or {}).get("groups") or {}).get("allow") or []):
            if str(g.get("chatroom") or "") == cid:
                return str(g.get("kind") or "chat").strip().lower() == "business"
        return False
    for x in ((cfg.get("wechat") or {}).get("contacts") or []):
        if str(x.get("wxid") or "") == cid:
            return str(x.get("mode_type") or "").strip().lower() == "business"
    return False


def group_business_scope(chat_id: str, cfg: dict | None = None) -> str:
    """商家群的知识范围（`business_scope`）；没配返回空串，由调用方回落 default_scope。"""
    cid = str(chat_id or "")
    if cfg is None:
        try:
            from bridge.reader import load_config
            from bridge import paths
            cfg = load_config(os.path.join(str(paths.ROOT), "config.yaml")) or {}
        except Exception:  
            return ""
    for g in (((cfg.get("wechat") or {}).get("groups") or {}).get("allow") or []):
        if str(g.get("chatroom") or "") == cid:
            return str(g.get("business_scope") or "")
    return ""


def resolve_scope(store, chat_id: str, cfg: dict | None = None) -> str:
    """按**当前配置**解析该会话应有的 V4 scope，与 brain 的判定同源。

    返回 `chat` / `group:<id>` / `biz:<id>` / `rp:<period>:<run>`。
    控制台与迁移工具用它，避免各自硬编码 "chat" 把角色会话的账本读错。
    """
    cid = str(chat_id or "")
    if not cid:
        return "chat"
    if cfg is None:
        try:
            from bridge.reader import load_config
            from bridge import paths
            cfg = load_config(os.path.join(str(paths.ROOT), "config.yaml")) or {}
        except Exception:  
            cfg = {}
    
    if is_business_chat(cid, cfg):
        return "biz:" + cid
    mt = ""
    for x in ((cfg.get("wechat") or {}).get("contacts") or []):
        if str(x.get("wxid") or "") == cid:
            mt = str(x.get("mode_type") or "").strip().lower()
            break
    if mt not in CONTACT_MODES:
        
        mt = "roleplay" if str((cfg.get("relation") or {}).get("mode") or "") == "roleplay" else "chat"
    if mt == "business":
        return "biz:" + cid
    if cid.endswith("@chatroom"):
        return "group:" + cid
    if mt == "roleplay":
        per, run = "", "main"
        try:
            from bridge.persona_core import story as _story
            _ctx = _story.get_context(store, cid) or {}
            per = str(_ctx.get("period") or "")
            run = str(_ctx.get("run") or "main")
        except Exception:  
            pass
        
        
        _alt = ""
        try:
            from bridge.persona_core import alter as _al
            
            _alt = str(_al.scope_alter_id(store, cid) or "")
        except Exception:  
            _alt = ""
        base = "rp:%s:%s" % (per, run or "main")
        return (base + ":" + _alt) if _alt else base
    return "chat"


def recorded_origin_matches(store, origin: dict, keys: list[str]) -> bool:
    """不让正在排队的旧分支入站被新分支处理；同一秒也按消息行序比较。"""
    if not keys:
        return True
    with store._lock:
        for key in keys:
            rows = store.conn.execute(
                "SELECT s.profile,s.scope,m.id AS message_id,m.ts FROM msg_scope s"
                " JOIN messages m ON m.msg_key=s.msg_key AND m.chat_id=s.chat_id"
                " WHERE s.chat_id=? AND s.msg_key=?",
                (origin["chat_id"], key)).fetchall()
            if not rows:
                if str(origin["scope"]).startswith("rp:"):
                    return False
                continue
            if len(rows) != 1 or (rows[0]["profile"], rows[0]["scope"]) != (
                    origin["profile"], origin["scope"]):
                return False
            if origin.get("alter") and origin.get("visibility") == "since_switch":
                switch = origin.get("switch_id")
                if (switch is not None and int(rows[0]["message_id"]) <= int(switch)) or (
                        switch is None and int(rows[0]["ts"]) <= int(origin.get("switch_ts") or 0)):
                    return False
    return True


def assign_scope_now(store, chat_id: str, msg_key: str, cfg: dict | None = None,
                     profile: str = "") -> str:
    """消息**入库当时**就把 scope 钉下来；返回钉住的 scope。

    ★ v6.5.14（三次审核 P0-03）：原来 scope 只在 `sync_chat`（处理阶段的首次同步）
      才写。实测：消息入库后、被处理前切了模式，这条消息会被随后第一次同步
      落到**新故事**里去——"切换模式之前已入库但未分配的消息被首次同步到新故事"。
      入库即归属，之后无论怎么切模式都不再搬动它（与 v6.5.2 的"一次性归属"同源）。
    """
    if not msg_key:
        return ""
    try:
        scope = resolve_scope(store, chat_id, cfg)
        prof = profile or _profile_of(chat_id, cfg, scope=scope)
        if not prof:
            return ""
        ensure(store)
        with store._lock:
            store.conn.execute(
                "INSERT OR IGNORE INTO msg_scope(profile,chat_id,msg_key,scope,assigned_at)"
                " VALUES(?,?,?,?,?)",
                (prof, str(chat_id), str(msg_key), str(scope), int(time.time())))
            store.conn.commit()
        return scope
    except Exception:  
        return ""


def _profile_of(chat_id: str, cfg: dict | None = None, *, scope: str = "") -> str:
    """该会话用哪个档案（与 brain.profile_for 同源，统一走 F-096 有效档案解析）。"""
    try:
        from bridge import persona_core as _pc
        return _pc.effective_profile(str(chat_id or ""), cfg=cfg, scope=scope)
    except Exception:  
        return ""


def ensure_ready(store, profile: str, chat_id: str, scope: str = "chat") -> dict:
    """首次自动建核心/角色账本，并增量镜像对话 + 索引；失败不阻塞回复。"""
    try:
        core(store, profile)
        n = counts(store, profile, chat_id)
        if int(n.get("character_events") or 0) == 0:
            seed_docs(store, profile)
        sync_chat(store, profile, chat_id, 2000, scope=scope)
        
        try:
            index_events(store, profile, chat_id, scope, limit=2000)
        except Exception:  
            pass
        
        try:
            ensure_default_scene_templates(store)
        except Exception:  
            pass
        return counts(store, profile, chat_id)
    except Exception:  
        return {}


def import_canon(store, profile: str, path: str) -> dict:
    """人工确认后把 canon_draft.yaml 写入 character_events（kind=canon）。"""
    ensure(store)
    if not path or not os.path.isfile(path):
        raise ValueError("canon 草稿不存在")
    d = yaml.safe_load(open(path, encoding="utf-8", errors="replace")) or {}
    events = d.get("events") if isinstance(d, dict) else None
    if not isinstance(events, list):
        raise ValueError("canon 草稿缺少 events 列表")
    n = 0
    with store._lock:
        for i, e in enumerate(events):
            if not isinstance(e, dict):
                continue
            content = json.dumps(e, ensure_ascii=False)
            h = _sha(content)
            title = str(e.get("id") or e.get("title") or f"canon-{i+1}")
            cur = store.conn.execute(
                "INSERT OR IGNORE INTO character_events(profile,seq,ts,kind,title,content,source,hash)"
                " VALUES(?,?,?,?,?,?,?,?)",
                (profile, 100000 + i, int(time.time()), "canon", title, content, path, h))
            n += int(cur.rowcount or 0)
        store.conn.commit()
    return {"ok": True, "imported": n, "total": len(events)}


def ledger_docs(store, profile: str, include_superseded: bool = False) -> list[tuple[str, str]]:
    """角色历史原文（kind=doc）。默认排除已被更正取代的条目。"""
    ensure(store)
    cond = "" if include_superseded else " AND COALESCE(status,'active')='active'"
    with store._lock:
        rows = store.conn.execute(
            "SELECT title,content FROM character_events WHERE profile=? AND kind='doc'"
            + cond + " ORDER BY seq",
            (profile,)).fetchall()
    return [(str(r["title"]), str(r["content"])) for r in rows]


def history(store, profile: str, chat_id: str, scope: str = "chat",
            limit: int = 20000) -> list[dict]:
    ensure(store)
    with store._lock:
        
        
        
        
        rows = store.conn.execute(
            "SELECT e.msg_key,e.chat_id,e.ts,e.role,COALESCE(m.content,e.content) AS content,"
            "e.scope,e.sender,e.msg_type,m.id AS message_id"
            " FROM conversation_events e LEFT JOIN messages m ON m.chat_id=e.chat_id AND m.msg_key=e.msg_key"
            " WHERE e.profile=? AND e.chat_id=? AND e.scope=? AND (m.id IS NULL OR m.dup_of IS NULL)"
            " AND NOT EXISTS (SELECT 1 FROM msg_scope s WHERE s.chat_id=e.chat_id AND s.msg_key=e.msg_key"
            " AND (s.profile<>e.profile OR s.scope<>e.scope))"
            " ORDER BY e.ts DESC, COALESCE(m.id,e.id) DESC LIMIT ?",
            (profile, chat_id, scope, max(20, int(limit)))).fetchall()
    out = [{"msg_key": r["msg_key"], "chat_id": r["chat_id"], "ts": r["ts"],
            "direction": "out" if r["role"] == "assistant" else "in",
            "content": r["content"], "scope": r["scope"], "message_id": r["message_id"],
            "sender": r["sender"], "msg_type": r["msg_type"]} for r in rows]
    out.reverse()
    return out


def recent_events(store, profile: str, chat_id: str = "chat", scope: str = "chat",
                  limit: int = 20) -> list[dict]:
    ensure(store)
    with store._lock:
        if chat_id == "chat":
            rows = store.conn.execute(
                "SELECT id,ts,kind,title,source FROM character_events WHERE profile=? ORDER BY id DESC LIMIT ?",
                (profile, max(1, int(limit)))).fetchall()
        else:
            rows = store.conn.execute(
                "SELECT id,ts,role AS kind,scope AS title,msg_key AS source FROM conversation_events"
                " WHERE profile=? AND chat_id=? AND scope=? ORDER BY ts DESC LIMIT ?",
                (profile, chat_id, scope, max(1, int(limit)))).fetchall()
    return [dict(r) for r in rows]


def add_scene_event(store, profile: str, chat_id: str, summary: str) -> int:
    ensure(store)
    if not summary:
        return 0
    h = _sha(str(summary))
    with store._lock:
        cur = store.conn.execute(
            "INSERT OR IGNORE INTO character_events(profile,seq,ts,kind,title,content,source,hash)"
            " VALUES(?,?,?,?,?,?,?,?)",
            (profile, 200000, int(time.time()), "scene_summary", chat_id,
             str(summary)[:4000], "scene:" + str(chat_id), h))
        store.conn.commit()
    return int(cur.rowcount or 0)


def core_diff(store, profile: str, v1: int, v2: int) -> str:
    import difflib
    ensure(store)
    with store._lock:
        a = store.conn.execute("SELECT core_json FROM character_core WHERE profile=? AND version=?",
                               (profile, int(v1))).fetchone()
        b = store.conn.execute("SELECT core_json FROM character_core WHERE profile=? AND version=?",
                               (profile, int(v2))).fetchone()
    if not a or not b:
        raise ValueError("版本不存在")
    aa = json.dumps(json.loads(a["core_json"] or "{}"), ensure_ascii=False, indent=1, sort_keys=True).splitlines()
    bb = json.dumps(json.loads(b["core_json"] or "{}"), ensure_ascii=False, indent=1, sort_keys=True).splitlines()
    return "\n".join(difflib.unified_diff(aa, bb, fromfile=f"v{v1}", tofile=f"v{v2}", lineterm=""))


def import_messages(store, profile: str, chat_id: str, scope: str = "chat") -> dict:
    """把 v3 `messages` **全量**镜像进 v4 账本（迁移用）。

    与 sync_chat 的区别：sync_chat 只取最近 N 条（运行期增量同步），本函数取
    该会话全部历史（按 ts 升序），并返回统计供迁移校验。**只读 v3 表**，不删不改。

    ★ v6.5.2（P0-01）：一条消息只归属一个 scope，归属写进 `msg_scope` 后永不改写。
    """
    ensure(store)
    with store._lock:
        rows = store.conn.execute(
            "SELECT msg_key,ts,sender,direction,msg_type,content FROM messages"
            " WHERE chat_id=? AND dup_of IS NULL ORDER BY ts ASC, id ASC",
            (chat_id,)).fetchall()
    st = {"chat_id": chat_id, "scope": scope, "read": len(rows),
          "inserted": 0, "existed": 0, "skipped": 0, "cross_scope": 0}
    with store._lock:
        owned = {str(r["msg_key"]): str(r["scope"]) for r in store.conn.execute(
            "SELECT msg_key, scope FROM msg_scope WHERE profile=? AND chat_id=?",
            (profile, chat_id)).fetchall()}
        legacy = {str(r["msg_key"]): str(r["scope"]) for r in store.conn.execute(
            "SELECT msg_key, MIN(scope) AS scope FROM conversation_events"
            " WHERE profile=? AND chat_id=? GROUP BY msg_key",
            (profile, chat_id)).fetchall()}
        for r in rows:
            mk = str(r["msg_key"] or "")
            if not mk:
                st["skipped"] += 1
                continue
            if mk in owned:
                st["cross_scope"] += 1
                continue
            target = legacy.get(mk) or scope
            role = "assistant" if str(r["direction"]) == "out" else "user"
            try:
                from bridge import persona_v4 as _v4n
                _c = _v4n.normalize_content(str(r["content"] or ""))
            except Exception:  
                _c = str(r["content"] or "")
            cur = store.conn.execute(
                "INSERT OR IGNORE INTO conversation_events"
                "(profile,chat_id,msg_key,ts,role,content,scope,sender,msg_type)"
                " VALUES(?,?,?,?,?,?,?,?,?)",
                (profile, chat_id, mk, int(r["ts"] or 0), role, _c, target,
                 str(r["sender"] or ""), str(r["msg_type"] or "")))
            if int(cur.rowcount or 0):
                st["inserted"] += 1
            else:
                st["existed"] += 1
                target = str(store.conn.execute(
                    "SELECT scope FROM conversation_events WHERE profile=? AND chat_id=?"
                    " AND msg_key=? LIMIT 1", (profile, chat_id, mk)).fetchone()["scope"] or target)
            store.conn.execute(
                "INSERT OR IGNORE INTO msg_scope(profile,chat_id,msg_key,scope,assigned_at)"
                " VALUES(?,?,?,?,?)",
                (profile, chat_id, mk, target, int(time.time())))
        store.conn.commit()
    return st


def profiles_for_chat(store, chat_id: str) -> list[str]:
    """该会话历史上出现过的所有人格档案（v6.5.4 / P0-03）。

    删会话时必须按**全部历史绑定**清 V4，否则一个会话先后绑过 public_a / public_b 时，
    另一个档案的账本、状态、索引、归属、更正会残留（Codex 二次审核实测）。
    """
    ensure(store)
    out: list[str] = []
    with store._lock:
        for sql, args in (
            ("SELECT DISTINCT profile FROM msg_scope WHERE chat_id=?", (chat_id,)),
            ("SELECT DISTINCT profile FROM conversation_events WHERE chat_id=?", (chat_id,)),
            
            ("SELECT DISTINCT profile FROM character_events"
             " WHERE COALESCE(chat_id,'')=? OR (kind='correction' AND title=?)",
             (chat_id, chat_id)),
        ):
            try:
                rows = store.conn.execute(sql, args).fetchall()
            except Exception:  
                continue
            for r in rows:
                p = str(r["profile"] or "")
                if p and p not in out:
                    out.append(p)
    return out


def purge_chat(store, profile: str, chat_id: str) -> dict:
    """彻底清除某会话在 V4 各表的记录（单事务）。

    ★ v6.5.2（P0-03）：控制台「删除会话」原来只删 messages 与联系人，V4 的
      对话账本、自有状态、检索索引、消息归属、私有更正全部残留——换个对象
      重新绑定同一 wxid 仍能读到旧记忆。这里按 chat_id 一次清干净。
      共享的人物设定（`character_events` 里的 doc/canon）**不删**，只删与该会话
      绑定的更正记录，并把被它取代的旧事实恢复为 active。
    """
    ensure(store)
    cid = str(chat_id or "")
    out = {"chat_id": cid}
    if not cid:
        return {"chat_id": "", "error": "empty_chat_id"}
    with store._lock:
        
        try:
            ids = [int(r["superseded_by"]) for r in store.conn.execute(
                "SELECT superseded_by FROM character_events"
                " WHERE profile=? AND kind='correction' AND title=? AND superseded_by IS NOT NULL",
                (profile, cid)).fetchall()]
            for cid_ in ids:
                store.conn.execute(
                    "UPDATE character_events SET status='active', superseded_by=NULL"
                    " WHERE profile=? AND superseded_by=?", (profile, cid_))
        except Exception:  
            pass
        for tbl in ("conversation_events", "character_state", "memory_index", "msg_scope"):
            try:
                cur = store.conn.execute(
                    "DELETE FROM " + tbl + " WHERE profile=? AND chat_id=?", (profile, cid))
                out[tbl] = int(cur.rowcount or 0)
            except Exception as e:  
                out[tbl] = -1
                out.setdefault("errors", []).append(f"{tbl}: {e!r}"[:120])
        try:
            cur = store.conn.execute(
                "DELETE FROM character_events"
                " WHERE profile=? AND kind='correction' AND title=?", (profile, cid))
            out["character_events_correction"] = int(cur.rowcount or 0)
        except Exception as e:  
            out["character_events_correction"] = -1
            out.setdefault("errors", []).append(f"character_events: {e!r}"[:120])
        store.conn.commit()
    
    try:
        from bridge import persona_v4 as _v4
        _v4.drop_chat_cache(cid)
    except Exception:  
        pass
    
    try:
        from bridge import shared_memory as _sm
        out["shared_memory"] = _sm.purge_chat(store, cid)
    except Exception as e:  
        out["shared_memory"] = {"error": repr(e)[:120]}
    return out


def reconcile_chat(store, profile: str, chat_id: str) -> dict:
    """只读对账：messages 与 V4 账本按会话比条数与缺漏（P1-09）。

    返回 {"v3": n, "v4": n, "missing": k, "missing_samples": [...], "scopes": {...}}。
    **不写库**，供控制台/迁移工具显示差异。
    """
    ensure(store)
    with store._lock:
        v3 = int(store.conn.execute(
            "SELECT COUNT(*) c FROM messages WHERE chat_id=? AND dup_of IS NULL",
            (chat_id,)).fetchone()["c"] or 0)
        rows = store.conn.execute(
            "SELECT scope, COUNT(*) n FROM conversation_events"
            " WHERE profile=? AND chat_id=? GROUP BY scope", (profile, chat_id)).fetchall()
        scopes = {str(r["scope"]): int(r["n"]) for r in rows}
        v4 = sum(scopes.values())
        miss = store.conn.execute(
            "SELECT m.msg_key, m.ts FROM messages m"
            " WHERE m.chat_id=? AND m.dup_of IS NULL AND NOT EXISTS ("
            "   SELECT 1 FROM conversation_events e"
            "    WHERE e.profile=? AND e.chat_id=? AND e.msg_key=m.msg_key)"
            " ORDER BY m.ts DESC LIMIT 20", (chat_id, profile, chat_id)).fetchall()
        miss_n = int(store.conn.execute(
            "SELECT COUNT(*) c FROM messages m"
            " WHERE m.chat_id=? AND m.dup_of IS NULL AND NOT EXISTS ("
            "   SELECT 1 FROM conversation_events e"
            "    WHERE e.profile=? AND e.chat_id=? AND e.msg_key=m.msg_key)",
            (chat_id, profile, chat_id)).fetchone()["c"] or 0)
    return {"chat_id": chat_id, "profile": profile, "v3": v3, "v4": v4,
            "scopes": scopes, "missing": miss_n,
            "missing_samples": [{"msg_key": str(x["msg_key"]), "ts": int(x["ts"] or 0)}
                                for x in miss],
            "converged": miss_n == 0}

def scope_for_chat(chat_id: str, mode_type: str = "") -> str:
    """迁移时的 scope 推断（与运行期一致）。

    群：`group:<id>`；商家会话：`biz:<id>`；其余：`chat`。
    角色扮演的 `rp:<period>:<run>` 是运行期状态，迁移阶段一律先落到 `chat`，
    由 story 指针在运行时决定分期。
    """
    cid = str(chat_id or "")
    if cid.endswith("@chatroom"):
        return "group:" + cid
    if str(mode_type or "").strip().lower() == "business":
        return "biz:" + cid
    return "chat"


def verify_migration(store, profile: str, sample: int = 5) -> dict:
    """迁移/导入后校验：条数、哈希、抽样原文三对照。

    返回 {"ok": bool, "rows": [...], "problems": [...]}。
    """
    import hashlib
    ensure(store)
    problems: list[str] = []
    rows: list[dict] = []
    
    
    
    try:
        from bridge.reader import load_config
        from bridge import paths as _paths
        _cfg = load_config(str(_paths.ROOT / "config.yaml")) or {}
    except Exception:  
        _cfg = {}
    _bind = ((_cfg.get("persona") or {}).get("bindings") or {})
    _default = str((_cfg.get("persona") or {}).get("default_profile") or "")

    def _owner(cid: str) -> str:
        cid = str(cid or "")
        if cid in _bind:
            return str(_bind[cid])
        bare = cid.split("@")[0]
        if bare and bare in _bind:
            return str(_bind[bare])
        return _default

    with store._lock:
        chats = [r["chat_id"] for r in store.conn.execute(
            "SELECT DISTINCT chat_id FROM messages ORDER BY chat_id").fetchall()]
    if _bind or _default:
        chats = [c for c in chats if _owner(c) == str(profile)]
    for cid in chats:
        with store._lock:
            scopes = [r["scope"] for r in store.conn.execute(
                "SELECT DISTINCT scope FROM conversation_events"
                " WHERE profile=? AND chat_id=?", (profile, cid)).fetchall()]
            v3n = int(store.conn.execute(
                "SELECT COUNT(*) c FROM messages WHERE chat_id=? AND dup_of IS NULL",
                (cid,)).fetchone()["c"] or 0)
            if not scopes:
                rows.append({"chat_id": cid, "v3": v3n, "v4": 0, "scopes": [],
                             "status": "未迁移"})
                problems.append(f"{cid}: v3 有 {v3n} 条，v4 账本无任何 scope")
                continue
            total = 0
            for sc in scopes:
                total += int(store.conn.execute(
                    "SELECT COUNT(*) c FROM conversation_events"
                    " WHERE profile=? AND chat_id=? AND scope=?",
                    (profile, cid, sc)).fetchone()["c"] or 0)
            status = "OK"
            if total < v3n:
                status = "缺条"
                problems.append(f"{cid}: v3 {v3n} 条 > v4 {total} 条")
            
            with store._lock:
                picks = store.conn.execute(
                    "SELECT msg_key,content,ts FROM messages"
                    " WHERE chat_id=? AND dup_of IS NULL ORDER BY ts ASC, id ASC",
                    (cid,)).fetchall()
            mismatched = 0
            squashed = 0
            checked = 0
            if picks:
                step = max(1, len(picks) // max(1, sample))
                for i in range(0, len(picks), step):
                    if checked >= sample:
                        break
                    p = picks[i]
                    mk = str(p["msg_key"] or "")
                    if not mk:
                        continue
                    with store._lock:
                        got = store.conn.execute(
                            "SELECT content FROM conversation_events"
                            " WHERE profile=? AND chat_id=? AND msg_key=?",
                            (profile, cid, mk)).fetchone()
                    checked += 1
                    if got is None:
                        mismatched += 1
                        continue
                    
                    
                    
                    
                    
                    from bridge import persona_v4 as _v4v
                    _want = _v4v.normalize_content(str(p["content"] or ""))
                    _got = str(got["content"] or "")
                    if _want == _got:
                        pass
                    elif (_got.endswith("已概括）\n") or "已概括）" in _got) \
                            and _want.startswith(_got.split("…（该附件原文")[0]):
                        squashed += 1
                    else:
                        mismatched += 1
            if mismatched:
                status = "哈希不符"
                problems.append(f"{cid}: 抽样 {checked} 条中 {mismatched} 条内容不一致"
                                f"（另有 {squashed} 条为附件概括，属预期）")
            elif squashed:
                status = "OK（含附件概括）"
            rows.append({"chat_id": cid, "v3": v3n, "v4": total,
                         "scopes": scopes, "sampled": checked,
                         "mismatched": mismatched, "squashed": squashed,
                         "status": status})
    return {"ok": not problems, "profile": profile,
            "rows": rows, "problems": problems}



def add_correction(store, profile: str, chat_id: str, text: str,
                   target_ids: list[int] | None = None,
                   source: str = "", *, scope: str = "chat") -> dict:
    """记录一条用户更正，并把同一授权范围的旧事件标成 superseded。

    验收 7.1 要求「用户更正后，后续必须使用更正版本」。做法是**不删除**旧事件
    （账本只追加），而是打状态：装配与检索默认只用 active，旧事实保留可追溯。
    """
    ensure(store)
    text = str(text or "").strip()
    if not text:
        return {"ok": False, "reason": "empty"}
    src = source or ("correction:" + str(chat_id or "chat") + ":" + scope)
    h = _sha(text)
    with store._lock:
        cur = store.conn.execute(
            "INSERT OR IGNORE INTO character_events"
            "(profile,seq,ts,kind,title,content,source,hash,status,chat_id,scope)"
            " VALUES(?,?,?,?,?,?,?,?, 'active',?,?)",
            (profile, 300000, int(time.time()), "correction",
             str(chat_id or ""), text[:4000], src, h, str(chat_id or ""), scope))
        new_id = int(cur.lastrowid or 0)
        if not int(cur.rowcount or 0):
            row = store.conn.execute(
                "SELECT id FROM character_events WHERE profile=? AND source=? AND hash=?",
                (profile, src, h)).fetchone()
            new_id = int(row["id"]) if row else 0
        marked = 0
        for tid in (target_ids or []):
            r = store.conn.execute(
                "UPDATE character_events SET status='superseded', superseded_by=?"
                " WHERE profile=? AND id=? AND id<>? AND COALESCE(status,'active')='active'"
                
                
                
                
                " AND (COALESCE(chat_id,'')='' OR chat_id=?)"
                " AND (COALESCE(scope,'')='' OR scope=?)",
                (new_id, profile, int(tid), new_id, chat_id, scope))
            marked += int(r.rowcount or 0)
        store.conn.commit()
    return {"ok": True, "event_id": new_id, "superseded": marked}


def active_events(store, profile: str, limit: int = 200,
                  chat_id: str | None = None, *, scope: str | None = None,
                  include_global: bool = True) -> list[dict]:
    """未被更正取代的账本事件（装配/检索用）。

    ★ v6.5.4（P0-01）：`chat_id` 不为 None 时，只返回**该会话的更正** + **全局事实**
    （chat_id='' 的 canon/人设）。旧实现只按 profile 取，导致同人格下甲说的更正
    出现在乙的请求里（Codex 二次审核 P0-01 实测）。
    """
    ensure(store)
    sql = ("SELECT id,ts,kind,title,content,source,COALESCE(chat_id,'') chat_id"
           " FROM character_events"
           " WHERE profile=? AND COALESCE(status,'active')='active'")
    args: list = [profile]
    if chat_id is not None:
        if scope is None:
            sql += " AND (COALESCE(chat_id,'')='' OR chat_id=?)" if include_global else " AND chat_id=?"
            args.append(str(chat_id or ""))
        else:
            allowed = "(chat_id=? AND scope=?)"
            sql += " AND (" + allowed + " OR COALESCE(chat_id,'')='')" if include_global else " AND " + allowed
            args.extend((str(chat_id or ""), scope))
    sql += " ORDER BY id DESC LIMIT ?"
    args.append(max(1, int(limit)))
    with store._lock:
        rows = store.conn.execute(sql, tuple(args)).fetchall()
    return [dict(r) for r in rows]


def superseded_events(store, profile: str, limit: int = 100) -> list[dict]:
    ensure(store)
    with store._lock:
        rows = store.conn.execute(
            "SELECT id,ts,kind,title,content,source,superseded_by FROM character_events"
            " WHERE profile=? AND status='superseded' ORDER BY id DESC LIMIT ?",
            (profile, max(1, int(limit)))).fetchall()
    return [dict(r) for r in rows]



def state_set(store, profile: str, chat_id: str, scope: str, key: str, value) -> None:
    """写 v4 状态（与 v3 的 state_kv 隔离，灰度期互不污染）。"""
    ensure(store)
    v = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
    with store._lock:
        store.conn.execute(
            "INSERT OR REPLACE INTO character_state"
            "(profile,chat_id,scope,key,value,updated_at) VALUES(?,?,?,?,?,?)",
            (profile, str(chat_id or "chat"), str(scope or "chat"),
             str(key), str(v), int(time.time())))
        store.conn.commit()


def state_get(store, profile: str, chat_id: str, scope: str, key: str, default=None):
    ensure(store)
    with store._lock:
        r = store.conn.execute(
            "SELECT value FROM character_state"
            " WHERE profile=? AND chat_id=? AND scope=? AND key=?",
            (profile, str(chat_id or "chat"), str(scope or "chat"), str(key))).fetchone()
    if r is None:
        return default
    raw = str(r["value"] or "")
    try:
        return json.loads(raw)
    except Exception:  
        return raw


def state_all(store, profile: str, chat_id: str = "", scope: str = "") -> dict:
    ensure(store)
    sql = "SELECT chat_id,scope,key,value,updated_at FROM character_state WHERE profile=?"
    args: list = [profile]
    if chat_id:
        sql += " AND chat_id=?"
        args.append(chat_id)
    if scope:
        sql += " AND scope=?"
        args.append(scope)
    with store._lock:
        rows = store.conn.execute(sql + " ORDER BY updated_at DESC", args).fetchall()
    out = {}
    for r in rows:
        k = "%s|%s|%s" % (r["chat_id"], r["scope"], r["key"])
        raw = str(r["value"] or "")
        try:
            out[k] = json.loads(raw)
        except Exception:  
            out[k] = raw
    return out



def _terms(text: str, cap: int = 60) -> str:
    """轻量索引词：中文 2-gram + 英文/数字词（不做分词器依赖）。"""
    s = str(text or "")
    toks: list[str] = []
    buf: list[str] = []
    for ch in s:
        if "\u4e00" <= ch <= "\u9fff":
            buf.append(ch)
        else:
            if len(buf) >= 2:
                toks.extend("".join(buf[i:i + 2]) for i in range(len(buf) - 1))
            buf = []
    if len(buf) >= 2:
        toks.extend("".join(buf[i:i + 2]) for i in range(len(buf) - 1))
    for w in "".join(ch if (ch.isascii() and (ch.isalnum() or ch in "-_")) else " "
                     for ch in s).split():
        if len(w) >= 2:
            toks.append(w.lower())
    seen: list[str] = []
    for t in toks:
        if t not in seen:
            seen.append(t)
        if len(seen) >= cap:
            break
    return " ".join(seen)


def index_events(store, profile: str, chat_id: str = "", scope: str = "",
                 limit: int = 100000, only_missing: bool = True) -> dict:
    """把账本事件写入 memory_index（幂等）；chat_id/scope 空 = 全部。

    only_missing=True 时只处理尚未入索引的事件（增量，每轮可安全调用）。
    """
    ensure(store)
    sql = ("SELECT e.chat_id,e.scope,e.msg_key,e.ts,e.content"
           " FROM conversation_events e")
    args: list = []
    if only_missing:
        sql += (" LEFT JOIN memory_index m ON m.profile=e.profile"
                " AND m.scope=e.scope AND m.msg_key=e.msg_key")
    sql += " WHERE e.profile=?"
    args.append(profile)
    if only_missing:
        sql += " AND m.id IS NULL"
    if chat_id:
        sql += " AND e.chat_id=?"
        args.append(chat_id)
    if scope:
        sql += " AND e.scope=?"
        args.append(scope)
    with store._lock:
        rows = store.conn.execute(sql + " ORDER BY e.ts ASC LIMIT ?",
                                  args + [max(1, int(limit))]).fetchall()
    n = 0
    with store._lock:
        for r in rows:
            content = str(r["content"] or "")
            cur = store.conn.execute(
                "INSERT OR IGNORE INTO memory_index"
                "(profile,chat_id,scope,msg_key,kind,ts,tokens,terms,hash)"
                " VALUES(?,?,?,?,?,?,?,?,?)",
                (profile, r["chat_id"], r["scope"] or "chat", r["msg_key"], "msg",
                 int(r["ts"] or 0), len(content), _terms(content), _sha(content)))
            n += int(cur.rowcount or 0)
        store.conn.commit()
    return {"read": len(rows), "indexed": n}


def search_index(store, profile: str, scope: str, terms: str,
                 limit: int = 50) -> list[dict]:
    """按索引词召回：OR 召回 + 命中词数排序（时间近的优先作为次级序）。

    AND 语义在长消息上几乎必然空手（前 60 个 bigram 未必覆盖全部查询词），
    因此这里先 OR 放宽召回，再在 Python 侧按「命中几个词」重排。
    """
    ensure(store)
    words = [w for w in str(terms or "").split() if w][:12]
    if not words:
        return []
    like = " OR ".join(["terms LIKE ?" for _ in words])
    args = [profile, str(scope or "chat")] + ["%" + w + "%" for w in words]
    cap = max(1, int(limit))
    with store._lock:
        rows = store.conn.execute(
            "SELECT chat_id,msg_key,ts,terms FROM memory_index"
            " WHERE profile=? AND scope=? AND (" + like + ")"
            " ORDER BY ts DESC LIMIT ?", args + [cap * 6]).fetchall()
    scored = []
    for r in rows:
        t = str(r["terms"] or "")
        hit = sum(1 for w in words if w in t)
        scored.append((hit, int(r["ts"] or 0), r))
    scored.sort(key=lambda x: (-x[0], -x[1]))
    return [dict(r) for _, _, r in scored[:cap]]


def refresh_ledger_docs(store, profile: str = "") -> dict:
    """按**当前**注入规则重算账本里的 doc 事件（清洗后的内容 + 排除名单）。

    ★ v6.4.1：修完注入侧还不够——账本里存的是旧版本（未清洗的 timeline、
    含真名的原始档案）。这一步把账本对齐到当前规则：
      · 不在允许名单里的（如 memory_archive）→ 标 superseded；
      · 在名单里的 → 用清洗后的文本覆盖（hash 同步），幂等。
    """
    from bridge import persona_v4 as v4
    ensure(store)
    allow = set(v4.allowed_doc_names())
    fresh = {n: t for n, t in v4.read_docs(profile)}
    updated = redacted = 0
    with store._lock:
        rows = store.conn.execute(
            "SELECT id,title,COALESCE(status,'active') st FROM character_events"
            " WHERE profile=? AND kind='doc'", (profile,)).fetchall()
        for r in rows:
            title = str(r["title"] or "")
            if title not in allow:
                if r["st"] == "active":
                    store.conn.execute(
                        "UPDATE character_events SET status='superseded' WHERE id=?",
                        (int(r["id"]),))
                    redacted += 1
                continue
            new = fresh.get(title)
            if new is None:
                continue
            store.conn.execute(
                "UPDATE character_events SET content=?, hash=?, status='active' WHERE id=?",
                (new, _sha(new), int(r["id"])))
            updated += 1
        store.conn.commit()
    return {"profile": profile, "updated": updated, "redacted": redacted,
            "docs": {k: len(v) for k, v in fresh.items()}}


def normalize_ledger(store, profile: str = "") -> dict:
    """把账本里已入库的原始 XML 改写成可读文本（可逆：原文仍在 messages 表）。

    ★ v6.4.1：修复前入库的历史数据不会自动变干净，需要跑一次。幂等。
    """
    from bridge import persona_v4 as v4
    ensure(store)
    with store._lock:
        rows = store.conn.execute(
            
            
            
            "SELECT id,content FROM conversation_events WHERE profile=?",
            (profile,)).fetchall()
        changed = 0
        saved = 0
        for r in rows:
            old = str(r["content"] or "")
            new = v4.normalize_content(old)
            if new != old:
                store.conn.execute(
                    "UPDATE conversation_events SET content=? WHERE id=?",
                    (new, int(r["id"])))
                changed += 1
                saved += max(0, len(old) - len(new))
        store.conn.commit()
    return {"profile": profile, "scanned": len(rows), "changed": changed,
            "chars_saved": saved}


def normalize_content_scan(store, profile: str = "") -> dict:
    """只统计不修改（跑 normalize_ledger 前先看影响面）。"""
    from bridge import persona_v4 as v4
    ensure(store)
    with store._lock:
        rows = store.conn.execute(
            
            
            
            "SELECT id,content FROM conversation_events WHERE profile=?",
            (profile,)).fetchall()
    would = 0
    old_chars = new_chars = 0
    for r in rows:
        old = str(r["content"] or "")
        new = v4.normalize_content(old)
        if new != old:
            would += 1
            old_chars += len(old)
            new_chars += len(new)
    return {"profile": profile, "matched": len(rows), "would_change": would,
            "chars_before": old_chars, "chars_after": new_chars,
            "chars_saved": old_chars - new_chars}


def counts_all(store, profile: str = "") -> dict:
    """该档案的**全量**条数（跨所有 chat_id/scope）。
    与 counts() 的区别：counts() 只数指定 chat_id，适合单会话展示；
    导入/导出/迁移要对账，必须看全量，否则会误报「导入条数对不上」。
    """
    ensure(store)
    with store._lock:
        a = store.conn.execute(
            "SELECT COUNT(*) c FROM character_events WHERE profile=?",
            (profile,)).fetchone()["c"]
        b = store.conn.execute(
            "SELECT COUNT(*) c FROM conversation_events WHERE profile=?",
            (profile,)).fetchone()["c"]
        cores = store.conn.execute(
            "SELECT COUNT(*) c FROM character_core WHERE profile=?",
            (profile,)).fetchone()["c"]
        chats = store.conn.execute(
            "SELECT COUNT(DISTINCT chat_id) c FROM conversation_events WHERE profile=?",
            (profile,)).fetchone()["c"]
    return {"core_versions": int(cores or 0), "character_events": int(a or 0),
            "conversation_events": int(b or 0), "chat_count": int(chats or 0)}


def counts(store, profile: str = "", chat_id: str = "") -> dict:
    ensure(store)
    with store._lock:
        a = store.conn.execute("SELECT COUNT(*) c FROM character_events WHERE profile=?",
                               (profile,)).fetchone()["c"]
        b = store.conn.execute("SELECT COUNT(*) c FROM conversation_events WHERE profile=? AND chat_id=?",
                               (profile, chat_id)).fetchone()["c"]
        cores = store.conn.execute("SELECT COUNT(*) c FROM character_core WHERE profile=?",
                                   (profile,)).fetchone()["c"]
    return {"core_versions": int(cores or 0), "character_events": int(a or 0),
            "conversation_events": int(b or 0)}


_SCENE_KEY = "v4:scene:"


def _scene_key(chat_id: str, scope: str = "") -> str:
    """场景状态键：同一会话的不同故事分支必须各自一份（v6.5.4 / P0-02）。

    旧实现只用 chat_id，切到故事乙时仍读到好友/故事甲的「地点/正在发生/节拍」，
    Codex 二次审核实测过。scope 为空时保持旧的单键行为（命令行工具兼容）。
    """
    s = str(scope or "").strip()
    return _SCENE_KEY + str(chat_id) + (("|" + s) if s else "")


def effective_scene_scope(store, chat_id: str, scope: str = "", cfg: dict | None = None) -> str:
    """RUN-04：场景/场景模板读写与主回复共用同一授权 scope 解析。

    调用方显式给了 scope（brain 已解析的当轮 scope）就沿用；否则按当前配置/
    故事线/副格解析 resolve_scope，不再落到跨分支共享的无 scope 单键。
    """
    s = str(scope or "").strip()
    if s:
        return s
    try:
        return resolve_scope(store, str(chat_id or ""), cfg)
    except Exception:  
        return ""


def get_scene(store, chat_id: str, scope: str = "", cfg: dict | None = None) -> dict:
    sc = effective_scene_scope(store, chat_id, scope, cfg)
    try:
        d = store.get_state(_scene_key(chat_id, sc)) or {}
        if not d and sc in ("chat", "group:" + str(chat_id), "biz:" + str(chat_id)):
            
            d = store.get_state(_scene_key(chat_id)) or {}
        return d if isinstance(d, dict) else {}
    except Exception:  
        return {}


def set_scene(store, chat_id: str, data: dict, scope: str = "",
              cfg: dict | None = None) -> dict:
    clean = {}
    for k in ("location", "time", "participants", "situation", "goal", "tension",
              "allowed", "forbidden", "beats", "beat_index", "turns", "summary"):
        v = data.get(k)
        if v is None:
            continue
        if isinstance(v, list):
            clean[k] = [str(x)[:300] for x in v[:24] if str(x).strip()]
        elif isinstance(v, (int, float)) and k in ("beat_index", "turns"):
            clean[k] = int(v)
        else:
            clean[k] = str(v)[:1200]
    sc = effective_scene_scope(store, chat_id, scope, cfg)
    store.set_state(_scene_key(chat_id, sc), clean)
    return clean





_TPL_KEY = "v4:scene_tpl"
_TPL_FIELDS = ("location", "time", "participants", "situation", "goal", "tension",
               "allowed", "forbidden", "beats")


def _tpl_clean(data: dict) -> dict:
    clean: dict = {}
    for k in _TPL_FIELDS:
        v = (data or {}).get(k)
        if v is None:
            continue
        if isinstance(v, list):
            clean[k] = [str(x)[:300] for x in v[:24] if str(x).strip()]
        elif str(v).strip():
            clean[k] = str(v)[:1200]
    return clean


def _tpl_all(store) -> dict:
    try:
        d = store.get_state(_TPL_KEY) or {}
        return d if isinstance(d, dict) else {}
    except Exception:  
        return {}




_DEFAULT_SCENE_TEMPLATES = {
    "日常相处": {
        "situation": "普通的一天，没有特别的事",
        "goal": "自然接话，不硬找话题",
        "tension": "无",
        "beats": ["随口打个招呼", "接住对方说的那件事", "该收就收，不硬聊"],
    },
    "初次见面": {
        "situation": "第一次聊天，彼此还不熟",
        "goal": "别过分热情，也别冷淡",
        "tension": "陌生感",
        "beats": ["礼貌回应", "找个轻的话题", "不追问隐私"],
    },
    "冲突后缓和": {
        "situation": "刚有过不愉快，气氛还没完全恢复",
        "goal": "不翻旧账，给对方台阶",
        "tension": "还在别扭",
        "beats": ["先正常说话", "不主动提那件事", "对方松口再接住"],
    },
}


def ensure_default_scene_templates(store) -> int:
    """模板库为空时写入几条通用结构模板；已有内容则不动（返回新增条数）。"""
    try:
        if _tpl_all(store):
            return 0
    except Exception:  
        return 0
    n = 0
    for name, tpl in _DEFAULT_SCENE_TEMPLATES.items():
        try:
            save_scene_template(store, name, tpl)
            n += 1
        except Exception:  
            continue
    return n


def list_scene_templates(store) -> list[dict]:
    out = []
    for name, t in sorted(_tpl_all(store).items()):
        if isinstance(t, dict):
            row = {"name": str(name)}
            row.update(t)
            out.append(row)
    return out


def get_scene_template(store, name: str) -> dict:
    t = _tpl_all(store).get(str(name or "").strip())
    if not isinstance(t, dict):
        return {}
    row = {"name": str(name).strip()}
    row.update(t)
    return row


def save_scene_template(store, name: str, data: dict) -> dict:
    """新建/覆盖一个模板。同名字段整条替换，不与非模板键混存。"""
    nm = str(name or "").strip()[:60]
    if not nm:
        raise ValueError("模板名不能为空")
    clean = _tpl_clean(data)
    if not clean:
        raise ValueError("模板没有有效字段（location/time/situation/goal/beats 等）")
    allt = dict(_tpl_all(store))
    allt[nm] = clean
    store.set_state(_TPL_KEY, allt)
    row = {"name": nm}
    row.update(clean)
    return row


def delete_scene_template(store, name: str) -> bool:
    nm = str(name or "").strip()
    allt = dict(_tpl_all(store))
    if nm not in allt:
        return False
    allt.pop(nm, None)
    store.set_state(_TPL_KEY, allt)
    return True


def export_scene_template(store, name: str) -> dict:
    """导出成可直接贴进场景 JSON 的结构（不含运行时状态）。"""
    t = get_scene_template(store, name)
    if not t:
        return {}
    t.pop("name", None)
    return t


def apply_scene_template(store, chat_id: str, name: str = "",
                         data: dict | None = None, *, reset: bool = True,
                         scope: str = "", cfg: dict | None = None) -> dict:
    """把模板套到某会话场景。reset=True 时清掉旧的节拍进度/轮次/摘要。
    ★ F-155：scope 必须贯穿读/写（原来 reset=False 读写都用默认分支键，串档）。
    """
    tpl = _tpl_clean(data or {}) if data else export_scene_template(store, name)
    if not tpl:
        raise ValueError("模板不存在或为空：%s" % (name or "(inline)"))
    sc = effective_scene_scope(store, chat_id, scope, cfg)
    cur = {} if reset else dict(get_scene(store, chat_id, scope=sc, cfg=cfg) or {})
    cur.update(tpl)
    if reset:
        cur["beat_index"] = 0
        cur["turns"] = 0
        cur.pop("summary", None)
    return set_scene(store, chat_id, cur, scope=sc, cfg=cfg)


def advance_scene(store, chat_id: str, every: int = 3, scope: str = "",
                  cfg: dict | None = None) -> dict:
    """轻量场景导演：每 N 轮推进一个 beat；不改人格历史。"""
    sc = effective_scene_scope(store, chat_id, scope, cfg)
    s = get_scene(store, chat_id, sc, cfg)
    if not s:
        return {}
    try:
        s = dict(s)
        s["turns"] = int(s.get("turns") or 0) + 1
        beats = s.get("beats") or []
        if beats and int(s.get("turns") or 0) % max(1, int(every)) == 0:
            s["beat_index"] = min(len(beats) - 1, int(s.get("beat_index") or 0) + 1)
        store.set_state(_scene_key(chat_id, sc), s)
        return s
    except Exception:  
        return {}


def scene_block(store, chat_id: str, scope: str = "", cfg: dict | None = None) -> str:
    s = get_scene(store, chat_id, scope, cfg)
    if not s:
        return ""
    try:
        beats = s.get("beats") or []
        idx = int(s.get("beat_index") or 0)
        if beats and 0 <= idx < len(beats):
            s = dict(s)
            s["beat"] = str(beats[idx])
    except Exception:  
        pass
    parts = []
    for k, label in (("time", "时间"), ("location", "地点"), ("participants", "在场人"),
                     ("situation", "正在发生"), ("goal", "你的目标"), ("tension", "张力"),
                     ("beat", "当前剧情节拍"), ("allowed", "可以提"),
                     ("forbidden", "不能知道/不能提")):
        v = s.get(k)
        if isinstance(v, list) and v:
            v = "、".join(v)
        if v:
            parts.append(f"- {label}：{v}")
    return "【V4 当前场景】\n" + "\n".join(parts) if parts else ""
