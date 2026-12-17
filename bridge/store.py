# -*- coding: utf-8 -*-
"""bridge.store — 持久化层（SQLite + FTS5）

表：
  messages        所有消息（L1 全量）
  messages_fts    FTS5 全文索引（L2 检索）
  cursor          去重与游标（重启不重不漏）
  tasks           微信会话 ↔ codebuddy 任务会话 映射
  proactive_log   主动消息记录（防骚扰、防重复）
  audit           审计日志
"""
from __future__ import annotations

import json
from contextlib import contextmanager, nullcontext
from contextvars import ContextVar
import os
import re
import sqlite3
import threading
import time
from typing import Any, Iterable
from uuid import uuid4

_active_origin: ContextVar[dict | None] = ContextVar("projecta_message_origin", default=None)


@contextmanager
def processing_origin(origin: dict | None):
    token = _active_origin.set(dict(origin) if origin else None)
    try:
        yield
    finally:
        _active_origin.reset(token)


def current_processing_origin(chat_id: str) -> dict | None:
    origin = _active_origin.get()
    return origin if origin and str(origin.get("chat_id") or "") == str(chat_id) else None

_CJK = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]")






OUT_DEDUP_WINDOW = 300
_RE_READBACK_KEY = re.compile(r":out:\d{10,}")



DIRECT_QUEUE_ID = 1 << 62


def send_segment_key(send_id: str, seq: int, *, single: bool = False) -> str:
    """稳定分段键：单段沿用旧键 send_id（如 <chat>:pro:<ms> / outbox msg_id），
    多段统一 send_id:seg:N，与旧全文键互不冲突。"""
    sid = str(send_id or "").strip()
    if single:
        return sid
    return f"{sid}:seg:{int(seq)}"


def cjk_seg(text: str) -> str:
    """CJK 二元切分（bigram），使 FTS5 的 unicode61 分词器能检索中文。

    "微信AI助手" -> "微信 信A AI 助手"（CJK 连续段取重叠二元；单字保留；非 CJK 原样）

    写入与查询必须用同一函数处理，否则匹配不上。
    """
    if not text:
        return ""
    out: list[str] = []
    buf: list[str] = []

    def flush() -> None:
        if not buf:
            return
        s = "".join(buf)
        if len(s) == 1:
            out.append(s)
        else:
            out.extend(s[i:i + 2] for i in range(len(s) - 1))
        buf.clear()

    for ch in text:
        if _CJK.match(ch):
            buf.append(ch)
        else:
            flush()
            out.append(ch)
    flush()
    return " ".join(t for t in out if t.strip())


SCHEMA = """
PRAGMA journal_mode=WAL;
PRAGMA synchronous=NORMAL;

CREATE TABLE IF NOT EXISTS messages (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    msg_key       TEXT UNIQUE,          -- 幂等键：server_id 或 local_id 派生
    chat_id       TEXT NOT NULL,
    sender        TEXT,
    direction     TEXT,                 -- in | out
    msg_type      TEXT,                 -- 文本 | 图片 | 文件 | ...
    content       TEXT,
    media_path    TEXT,
    ts            INTEGER,              -- 消息时间（秒）
    created_at    INTEGER               -- 入库时间
);
CREATE INDEX IF NOT EXISTS idx_messages_chat_ts ON messages(chat_id, ts);
CREATE INDEX IF NOT EXISTS idx_messages_ts ON messages(ts);

CREATE VIRTUAL TABLE IF NOT EXISTS messages_fts USING fts5(
    content, chat_id UNINDEXED, msg_key UNINDEXED, ts UNINDEXED,
    tokenize='unicode61'
);

CREATE TABLE IF NOT EXISTS cursor (
    key   TEXT PRIMARY KEY,
    value TEXT
);

CREATE TABLE IF NOT EXISTS tasks (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    chat_id         TEXT,
    title           TEXT,
    session_id      TEXT,               -- codebuddy 会话 id
    status          TEXT,               -- running | done | failed
    created_at      INTEGER,
    last_active_at  INTEGER,
    agent           TEXT DEFAULT ''      -- v6.5.4：这条任务由哪个适配器跑的
);

CREATE TABLE IF NOT EXISTS proactive_log (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    trigger     TEXT,
    content     TEXT,
    sent_at     INTEGER,
    responded   INTEGER DEFAULT 0       -- 用户后来是否回应
);

CREATE TABLE IF NOT EXISTS audit (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    action      TEXT,
    detail      TEXT,
    ts          INTEGER
);
-- ★ v4.1.0：审计按 ts 清理（180 天），没有索引会全表扫
CREATE INDEX IF NOT EXISTS idx_audit_ts ON audit(ts);
-- ★ F-029：群提醒失败次数按 action+ts 查询，复合索引避免数据增长后全表扫。
CREATE INDEX IF NOT EXISTS idx_audit_action_ts ON audit(action, ts);

-- M4 情景记忆：事件级记忆（回答"上次那件事"）
CREATE TABLE IF NOT EXISTS episodes (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    chat_id        TEXT,
    when_ts        INTEGER,          -- 事件发生时间
    topic          TEXT,
    summary        TEXT,
    people         TEXT,             -- JSON 数组
    emotion        TEXT,
    status         TEXT,             -- finished | unfinished
    follow_up      TEXT,             -- 未完事件的追问点
    base_weight    REAL DEFAULT 1.0, -- LLM 给的 0.5 / 1.0 / 2.0
    mentions       INTEGER DEFAULT 0,-- 被提及次数（M7 强化）
    last_mentioned INTEGER,
    created_at     INTEGER
);
CREATE INDEX IF NOT EXISTS idx_episodes_chat ON episodes(chat_id, when_ts);

-- M5/M6 关系状态与情绪状态（键值对，简单可靠）
CREATE TABLE IF NOT EXISTS state_kv (
    key         TEXT PRIMARY KEY,
    value       TEXT,
    updated_at  INTEGER
);

-- 发送重试队列（P0-3：发送失败不再丢消息）
CREATE TABLE IF NOT EXISTS outbox_queue (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    msg_id      TEXT UNIQUE,          -- 去重键，防重复发送
    to_name     TEXT,
    content     TEXT,
    attempts    INTEGER DEFAULT 0,
    next_try_at INTEGER,
    created_at  INTEGER,
    last_error  TEXT,
    claimed_at  INTEGER DEFAULT 0     -- ★ v4.2.1：抢占时间（防两个 flusher 重复发）
);
CREATE INDEX IF NOT EXISTS idx_outbox_next ON outbox_queue(next_try_at);

-- ★ v3 S1.5（P5=A）：长期记忆快照，**只增不改**。
--   背景：memory_digest.json 原本每次重建就整文件覆盖，旧摘要直接消失；
--   用户明确要求「更新记忆不能覆盖，要在旧的基础上增加」。
--   现在每次重建写一行快照，当前视图仍取最新（memory_digest.json 保留为兼容读口）。
-- ★ v6.5.16（2026-11-28 实录）：**助手自己答应的事**。他说「五小时后你来找我」，
--   助手答「行 我找你」，但没有任何到点回访的机制，第二天被问"昨晚怎么没找我"。
--   与 reminders 的区别：reminders 是"提醒对方"，promises 是"我自己该去做"。
CREATE TABLE IF NOT EXISTS promises (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    chat_id    TEXT NOT NULL,
    due_ts     INTEGER NOT NULL,
    what       TEXT NOT NULL,
    status     TEXT DEFAULT 'pending',   -- pending / sent / cancelled
    created_ts INTEGER NOT NULL,
    sent_ts    INTEGER
);
CREATE INDEX IF NOT EXISTS idx_promises_due ON promises(status, due_ts);
CREATE TABLE IF NOT EXISTS reminders (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    chat_id    TEXT NOT NULL,
    due_ts     INTEGER NOT NULL,
    text       TEXT NOT NULL,
    created_ts INTEGER NOT NULL,
    status     TEXT DEFAULT 'pending',   -- pending / sent / cancelled
    sent_ts    INTEGER,
    repeat_rule TEXT DEFAULT ''          -- ''=一次性；'daily'=每天同一时刻（v6.5.11）
);
CREATE INDEX IF NOT EXISTS idx_reminders_due ON reminders(status, due_ts);
CREATE TABLE IF NOT EXISTS activity_receipts(
    namespace TEXT NOT NULL, event_key TEXT NOT NULL, token TEXT PRIMARY KEY,
    status TEXT NOT NULL, ts INTEGER NOT NULL, expires INTEGER NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_activity_inflight ON activity_receipts(namespace,event_key)
    WHERE status='sending';
CREATE INDEX IF NOT EXISTS idx_activity_window ON activity_receipts(namespace,status,ts);
CREATE TABLE IF NOT EXISTS reminder_operations(
    chat_id TEXT NOT NULL, source_key TEXT NOT NULL, reminder_id INTEGER NOT NULL,
    action TEXT NOT NULL, created_at INTEGER NOT NULL, PRIMARY KEY(chat_id, source_key)
);

-- ★ 2026-11-12：群每日定时提醒（只由控制台配置，不走聊天指令）
CREATE TABLE IF NOT EXISTS group_reminders (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    chat_id       TEXT NOT NULL,
    time_hm       TEXT NOT NULL,          -- HH:MM（本地时间）
    text          TEXT NOT NULL,
    enabled       INTEGER DEFAULT 1,
    last_sent_day TEXT DEFAULT '',        -- YYYY-MM-DD，防同一分钟重复
    created_ts    INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_group_reminders_due
    ON group_reminders(enabled, time_hm);

CREATE TABLE IF NOT EXISTS topic_ledger (
    topic_id    TEXT PRIMARY KEY,
    source      TEXT,
    anchor      TEXT,
    first_seen  INTEGER,
    last_asked  INTEGER,
    asked_count INTEGER DEFAULT 0,
    status      TEXT DEFAULT 'fresh'      -- fresh / asked / answered / exhausted
);

CREATE TABLE IF NOT EXISTS months (
    month      TEXT PRIMARY KEY,      -- YYYY-MM
    msg_count  INTEGER DEFAULT 0,
    first_ts   INTEGER,
    last_ts    INTEGER,
    summary    TEXT,
    summary_ts INTEGER
);

CREATE TABLE IF NOT EXISTS memory_snapshots (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    ts            INTEGER NOT NULL,      -- 生成时间
    content_hash  TEXT NOT NULL,         -- 内容指纹（只算六个语义字段，见 store 方法）
    source_count  INTEGER DEFAULT 0,     -- 本次依据的消息条数
    source_start  INTEGER DEFAULT 0,     -- 依据消息的最早 ts（0=未知）
    source_end    INTEGER DEFAULT 0,     -- 依据消息的最晚 ts
    supersedes    INTEGER,               -- 被本快照取代的上一条 id
    reason        TEXT,                  -- rebuild / migrated / manual
    payload       TEXT NOT NULL          -- 记忆正文（JSON）
);
CREATE INDEX IF NOT EXISTS idx_memsnap_ts ON memory_snapshots(ts);
"""


_EXTRA_SCHEMA = """
ALTER TABLE outbox_queue ADD COLUMN chat_id TEXT;
"""


_EPISODE_EXTRA_SCHEMA = """
ALTER TABLE episodes ADD COLUMN dedupe_key TEXT;
"""


_MESSAGE_EXTRA_SCHEMA = """
ALTER TABLE messages ADD COLUMN batch_id TEXT;
"""




_MESSAGE_DUP_SCHEMA = """
ALTER TABLE messages ADD COLUMN dup_of TEXT;
"""
_MESSAGE_EXTRA_INDEX = """
CREATE INDEX IF NOT EXISTS idx_messages_batch ON messages(chat_id, batch_id);
CREATE INDEX IF NOT EXISTS idx_messages_live ON messages(chat_id, ts) WHERE dup_of IS NULL;
"""

_OUTBOX_EXTRA_SCHEMA = """
ALTER TABLE outbox_queue ADD COLUMN claimed_at INTEGER DEFAULT 0;
"""




_OUTBOX_BASE_ID_SCHEMA = """
ALTER TABLE outbox_queue ADD COLUMN base_msg_id INTEGER DEFAULT 0;
"""
_OUTBOX_ORIGIN_SCHEMA = "ALTER TABLE outbox_queue ADD COLUMN origin_json TEXT DEFAULT ''"
_OUTBOX_CLAIM_SCHEMA = "ALTER TABLE outbox_queue ADD COLUMN claim_token TEXT NOT NULL DEFAULT ''"
_OUTBOX_DELIVERY_SCHEMA = """
CREATE TABLE IF NOT EXISTS outbox_delivery (
    msg_id TEXT PRIMARY KEY, queue_id INTEGER NOT NULL, chat_id TEXT NOT NULL,
    state TEXT NOT NULL, message_row_id INTEGER NOT NULL DEFAULT 0,
    updated_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_outbox_delivery_chat ON outbox_delivery(chat_id,queue_id);
CREATE TABLE IF NOT EXISTS local_outbox_review (
    msg_id TEXT PRIMARY KEY, chat_id TEXT NOT NULL, content TEXT NOT NULL,
    state TEXT NOT NULL, created_at INTEGER NOT NULL
);
"""

_TASK_EXTRA_SCHEMA = """
ALTER TABLE tasks ADD COLUMN agent TEXT DEFAULT '';
"""



_REMINDER_EXTRA_SCHEMA = """
ALTER TABLE reminders ADD COLUMN repeat_rule TEXT DEFAULT '';
"""


_REMINDER_RETRY_SCHEMA = """
ALTER TABLE reminders ADD COLUMN retry_ts INTEGER DEFAULT 0;
"""
_REMINDER_FAIL_SCHEMA = """
ALTER TABLE reminders ADD COLUMN fail_count INTEGER DEFAULT 0;
"""
_REMINDER_IDENTITY_SCHEMA = "ALTER TABLE reminders ADD COLUMN identity_json TEXT DEFAULT ''"
REMINDER_CLAIM_SECONDS = 300
_PROMISE_META_SCHEMA = "ALTER TABLE promises ADD COLUMN context_json TEXT DEFAULT ''"
_PROMISE_RETRY_SCHEMA = "ALTER TABLE promises ADD COLUMN retry_ts INTEGER DEFAULT 0"
_PROMISE_ATTEMPTS_SCHEMA = "ALTER TABLE promises ADD COLUMN attempts INTEGER DEFAULT 0"
_PROMISE_CLAIM_SCHEMA = "ALTER TABLE promises ADD COLUMN claimed_ts INTEGER DEFAULT 0"
PROMISE_WINDOW_SECONDS = 900
PROMISE_CLAIM_SECONDS = 180


class Store:
    def __init__(self, db_path: str, *, readonly: bool = False):
        self.path = os.path.abspath(db_path)
        self.readonly = bool(readonly)
        
        if self.readonly:
            if not os.path.isfile(self.path):
                raise FileNotFoundError(f"只读模式：数据库不存在，拒绝创建：{self.path}")
            self._lock = threading.RLock()
            self.conn = sqlite3.connect(
                f"file:{self.path}?mode=ro", uri=True, check_same_thread=False)
            self.conn.row_factory = sqlite3.Row
            return
        os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
        self._lock = threading.RLock()
        self.conn = sqlite3.connect(db_path, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        
        
        self.conn.execute("PRAGMA busy_timeout=5000")
        with self._lock:
            self.conn.executescript(SCHEMA)
            for extra in (_EXTRA_SCHEMA, _EPISODE_EXTRA_SCHEMA, _MESSAGE_EXTRA_SCHEMA,
                          _MESSAGE_DUP_SCHEMA, _OUTBOX_EXTRA_SCHEMA,
                          _OUTBOX_BASE_ID_SCHEMA, _OUTBOX_ORIGIN_SCHEMA,
                          _OUTBOX_DELIVERY_SCHEMA, _TASK_EXTRA_SCHEMA,
                          _REMINDER_EXTRA_SCHEMA, _REMINDER_RETRY_SCHEMA, _REMINDER_FAIL_SCHEMA,
                          _REMINDER_IDENTITY_SCHEMA, _PROMISE_META_SCHEMA, _PROMISE_RETRY_SCHEMA,
                          _PROMISE_ATTEMPTS_SCHEMA, _PROMISE_CLAIM_SCHEMA):
                try:
                    self.conn.executescript(extra)   
                except sqlite3.OperationalError:
                    pass
            try:
                self.conn.executescript(_MESSAGE_EXTRA_INDEX)
            except sqlite3.OperationalError:
                pass
            
            for _col, _decl in (("reason", "TEXT DEFAULT ''"),
                                ("send_id", "TEXT DEFAULT ''"),
                                ("seq", "INTEGER DEFAULT 0"),
                                ("updated_at", "INTEGER DEFAULT 0")):
                try:
                    self.conn.execute(
                        f"ALTER TABLE local_outbox_review ADD COLUMN {_col} {_decl}")
                except sqlite3.OperationalError:
                    pass
            
            for col, decl in (
                ("topic_key", "TEXT"),
                ("status", "TEXT DEFAULT 'sent'"),
                ("answered_at", "INTEGER"),
                ("answered_msg_key", "TEXT"),
                ("asked_count", "INTEGER DEFAULT 1"),
                ("last_asked_at", "INTEGER"),
                ("expires_at", "INTEGER"),
                ("chat_id", "TEXT DEFAULT ''"),
                ("send_id", "TEXT DEFAULT ''"),
                ("created_at", "INTEGER DEFAULT 0"),
                ("confirmed_at", "INTEGER DEFAULT 0"),
                ("occurrence_day", "TEXT DEFAULT ''"),
            ):
                try:
                    self.conn.execute(f"ALTER TABLE proactive_log ADD COLUMN {col} {decl}")
                except sqlite3.OperationalError:
                    pass
            try:
                self.conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_proactive_topic ON proactive_log(topic_key, sent_at)")
                
                self.conn.execute(
                    "UPDATE proactive_log SET status='expired' "
                    "WHERE topic_key IS NULL AND (status IS NULL OR status='' OR status='sent')")
            except sqlite3.OperationalError:
                pass
            try:
                self.conn.execute(
                    "CREATE TABLE IF NOT EXISTS proactive_daily ("
                    " chat_id TEXT NOT NULL, day TEXT NOT NULL,"
                    " occurrence_id TEXT NOT NULL, state TEXT NOT NULL DEFAULT 'reserved',"
                    " send_id TEXT DEFAULT '', row_id INTEGER DEFAULT 0,"
                    " attempts INTEGER DEFAULT 0, retry_after INTEGER DEFAULT 0,"
                    " reason TEXT DEFAULT '', created_at INTEGER, updated_at INTEGER,"
                    " PRIMARY KEY (chat_id, day))")
                self.conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_proactive_daily_send ON proactive_daily(send_id)")
            except sqlite3.OperationalError:
                pass
            for _col, _decl in (
                ("claim_token", "TEXT NOT NULL DEFAULT ''"),
                ("claim_until", "INTEGER NOT NULL DEFAULT 0"),
                ("confirmed_at", "INTEGER DEFAULT 0"),
                ("content", "TEXT DEFAULT ''"),
                ("submitted_at", "INTEGER DEFAULT 0"),
                ("occurrence_day", "TEXT DEFAULT ''"),
            ):
                try:
                    self.conn.execute(f"ALTER TABLE proactive_daily ADD COLUMN {_col} {_decl}")
                except sqlite3.OperationalError:
                    pass
            self.conn.commit()
            try:
                self._ensure_claim_token_schema()
            except sqlite3.Error:
                self.conn.close()
                raise
            try:
                self._migrate_proactive_confirmation()
            except sqlite3.Error:
                pass

    def _ensure_claim_token_schema(self) -> None:
        
        with self._lock, self.conn:
            self.conn.execute("BEGIN IMMEDIATE")
            headers = {r[1] for r in self.conn.execute("PRAGMA table_info(outbox_queue)")}
            if "claim_token" not in headers:
                self.conn.execute(_OUTBOX_CLAIM_SCHEMA)
            headers = {r[1] for r in self.conn.execute("PRAGMA table_info(reminders)")}
            if "claim_token" not in headers:
                self.conn.execute("ALTER TABLE reminders ADD COLUMN claim_token TEXT NOT NULL DEFAULT ''")
                self.conn.execute("ALTER TABLE reminders ADD COLUMN claim_until INTEGER NOT NULL DEFAULT 0")

    
    def _write(self, sql: str, args: tuple = ()) -> sqlite3.Cursor:
        """带回一次重试的写操作。SQLite 的 locked 是瞬态错误，重试通常即成功。"""
        with self._lock:
            try:
                return self.conn.execute(sql, args)
            except sqlite3.OperationalError as e:
                if "locked" not in str(e).lower():
                    raise
                time.sleep(0.2)
                return self.conn.execute(sql, args)

    
    def get_cursor(self, key: str, default: str | None = None) -> str | None:
        with self._lock:
            row = self.conn.execute("SELECT value FROM cursor WHERE key=?", (key,)).fetchone()
        return row["value"] if row else default

    def set_cursor(self, key: str, value: str) -> None:
        with self._lock:
            self.conn.execute(
                "INSERT INTO cursor(key,value) VALUES(?,?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (key, str(value)),
            )
            self.conn.commit()

    
    def has_message(self, msg_key: str) -> bool:
        with self._lock:
            row = self.conn.execute("SELECT 1 FROM messages WHERE msg_key=?", (msg_key,)).fetchone()
        return row is not None

    def message_ts(self, msg_key: str) -> int | None:
        """按 msg_key 取时间戳；不存在返回 None。

        2026-11-03：用于识别 `chat:local_id` 撞车（local_id 会跨库重建复用），
        同 key 但 ts 不同即视为新消息。
        """
        with self._lock:
            row = self.conn.execute(
                "SELECT ts FROM messages WHERE msg_key=?", (msg_key,)).fetchone()
        return int(row["ts"]) if row else None

    def canonical_message_key(self, msg_key: str, ts: int) -> str:
        previous = self.message_ts(msg_key)
        return f"{msg_key}:{int(ts)}" if previous is not None and previous != int(ts) else msg_key

    def bind_message_origin(self, resolver) -> None:
        """初始化账本后绑定实时归属解析器，不在消息事务内执行 DDL。"""
        from bridge import persona_v4_store as ledger
        ledger.ensure(self)
        self._message_origin = resolver
        self._origin_schema_ready = True

    def add_message(self, *, msg_key: str, chat_id: str, sender: str, direction: str,
                    msg_type: str, content: str, media_path: str | None = None,
                    ts: int | None = None, batch_id: str | None = None,
                    origin: dict | None = None, historical: bool = False,
                    _join_transaction: bool = False) -> bool:
        """幂等写入。实时消息、全文索引、归属和 V4 账本采用同一事务。

        historical=True 表示导入或微信侧历史回填：不能按当前角色状态解释未知历史。
        没有绑定解析器的低层工具也必须显式提供可证 origin 才能赋予运行归属。
        """
        ts = int(ts or time.time())
        with self._lock:
            if self.has_message(msg_key):
                
                
                _row = self.conn.execute(
                    "SELECT ts FROM messages WHERE msg_key=?", (msg_key,)).fetchone()
                if _row is not None and int(_row["ts"]) != ts:
                    _alt = f"{msg_key}:{ts}"
                    if self.has_message(_alt):
                        return False
                    
                    
                    
                    msg_key = _alt
                else:
                    return False
            if direction == "out" and content and self._is_out_dup(msg_key, chat_id, content, ts):
                
                
                return False
            resolver = getattr(self, "_message_origin", None)
            if not historical and origin is None:
                origin = current_processing_origin(chat_id)
                if origin is None and resolver is not None:
                    origin = resolver(chat_id)
                    if not origin:
                        raise ValueError("实时消息没有可证归属")
            profile = str((origin or {}).get("profile") or "")
            scope = str((origin or {}).get("scope") or "")
            if origin is not None and (not profile or not scope or
                                       str(origin.get("chat_id") or chat_id) != chat_id):
                raise ValueError("消息归属不完整或不属于目标会话")
            if profile and not getattr(self, "_origin_schema_ready", False):
                if _join_transaction:
                    raise RuntimeError("outbox origin schema must be ready before transaction")
                from bridge import persona_v4_store as ledger
                ledger.ensure(self)
                self._origin_schema_ready = True
            if _join_transaction and not self.conn.in_transaction:
                raise RuntimeError("no active outbox archive transaction")
            now = int(time.time())
            with (nullcontext() if _join_transaction else self.conn):
                cur = self.conn.execute(
                    "INSERT INTO messages(msg_key,chat_id,sender,direction,msg_type,content,media_path,ts,created_at,batch_id)"
                    " VALUES(?,?,?,?,?,?,?,?,?,?) ON CONFLICT(msg_key) DO NOTHING",
                    (msg_key, chat_id, sender, direction, msg_type, content, media_path, ts, now, batch_id),
                )
                if not cur.rowcount:
                    return False
                if content:
                    self.conn.execute(
                        "INSERT INTO messages_fts(content,chat_id,msg_key,ts) VALUES(?,?,?,?)",
                        (cjk_seg(content), chat_id, msg_key, ts),
                    )
                if profile:
                    from bridge import persona_v4
                    self.conn.execute(
                        "INSERT INTO msg_scope(profile,chat_id,msg_key,scope,assigned_at) VALUES(?,?,?,?,?)",
                        (profile, chat_id, msg_key, scope, now))
                    self.conn.execute(
                        "INSERT INTO conversation_events(profile,chat_id,msg_key,ts,role,content,scope,sender,msg_type)"
                        " VALUES(?,?,?,?,?,?,?,?,?)",
                        (profile, chat_id, msg_key, ts, "assistant" if direction == "out" else "user",
                         persona_v4.normalize_content(content or ""), scope, sender, msg_type))
        return True

    @staticmethod
    def is_readback_key(msg_key: str) -> bool:
        """True = 本地发送记录键（<chat>:out:<ms>:<hash>）；False = 其它（含微信库回读键）。"""
        return bool(_RE_READBACK_KEY.search(msg_key or ""))

    @staticmethod
    def _is_wechat_side_key(msg_key: str, chat_id: str = "") -> bool:
        """True = 来自微信库的回读键（<chat>:<local_id> 或 <chat>:<local_id>:<ts>）。

        ★ v4.0.4：主动消息 `<chat>:pro:<ms>`、loop `<chat>:out:...` 是"自己写的"。
        ★ v4.3.3：只认**以本 chat_id 开头、后面纯数字**的键；此前
          `greet:wxid:1794303848` 也以数字结尾，被误判成微信回读，导致同一条
          接通问候留下两行。现在自定义键不会再混进回读侧。
        """
        k = msg_key or ""
        cid = str(chat_id or "")
        if cid and k.startswith(cid + ":"):
            rest = k[len(cid) + 1:]
            return bool(re.fullmatch(r"\d+(:\d+)?", rest))
        parts = k.rsplit(":", 1)
        
        return len(parts) == 2 and ":" not in parts[0] and parts[1].isdigit()

    def _is_out_dup(self, msg_key: str, chat_id: str, content: str, ts: int) -> bool:
        """一对一配对去重：同 chat、同方向、同内容、时间差≤窗口。

        ⚠️ 不能"见到同内容就删"——AI 真的可能连发两句一样的话。
        故用计数平衡：只有"微信库回读"多出来的那一条才判重复。

        ★ v4.0.4：三方分侧——本地发送（`:out:`）、主动消息（`:pro:`）都算"自己写的"，
          纯数字 local_id 键算"微信库回读"。回读多于自写 → 丢弃回读；
          自写多于回读 → 保留自写（因此 AI 连发两句相同内容不会再被误删）。
        """
        try:
            rows = self.conn.execute(
                "SELECT msg_key FROM messages"
                " WHERE chat_id=? AND direction='out' AND content=? AND dup_of IS NULL"
                " AND ts BETWEEN ? AND ?",
                (chat_id, content, ts - OUT_DEDUP_WINDOW, ts + OUT_DEDUP_WINDOW),
            ).fetchall()
        except sqlite3.Error:
            return False
        wechat = sum(1 for r in rows if self._is_wechat_side_key(r["msg_key"], chat_id))
        mine = len(rows) - wechat
        if self._is_wechat_side_key(msg_key, chat_id):
            return mine > wechat
        return wechat > mine

    def recent_messages(self, chat_id: str, limit: int = 20,
                        include_dups: bool = False) -> list[dict[str, Any]]:
        """最近消息（默认排除 dup_of 标记的冗余回读行，v2.9.13）。

        include_dups=True 时返回全部（供审计/修复工具用）。
        """
        cond = "" if include_dups else " AND dup_of IS NULL"
        with self._lock:
            rows = self.conn.execute(
                "SELECT * FROM messages WHERE chat_id=?" + cond + " ORDER BY ts DESC, id DESC LIMIT ?",
                (chat_id, limit),
            ).fetchall()
        return [dict(r) for r in reversed(rows)]

    def mark_duplicate(self, msg_key: str, dup_of: str | None) -> bool:
        """把回读行标记为 <dup_of 键> 的重复副本；dup_of=None 即还原。"""
        with self._lock:
            cur = self.conn.execute(
                "UPDATE messages SET dup_of=? WHERE msg_key=?", (dup_of, msg_key))
            self.conn.commit()
        return cur.rowcount > 0

    def search(self, query: str, limit: int = 10, chat_id: str | None = None) -> list[dict[str, Any]]:
        """FTS5 全文检索（中文经 bigram 切分，供助手回忆历史）。

        ⚠️ 已修复：FTS5 中空格分隔的多个 token 是**隐式 AND**，
        长查询会被展开成几十个 token（31 字 → 约 30 个），要求全部命中，
        于是"越长越查不到"（实测 31 字查询命中 0 条）。
        现改为**逐级降级**：
          ① 先按 AND 精确查（短查询体验不变）
          ② 无结果则按 OR 查（召回优先）
        """
        seg = cjk_seg(query)
        
        
        tokens = [t for t in seg.split() if t.strip() and not re.fullmatch(r"[\W_]+", t)]
        if not tokens:
            return []

        def _q(tok: str) -> str:
            return '"' + tok.replace('"', '""') + '"'

        def _run(match_expr: str) -> list[sqlite3.Row]:
            sql = ("SELECT m.* FROM messages_fts f JOIN messages m ON m.msg_key=f.msg_key "
                   "WHERE messages_fts MATCH ? AND m.dup_of IS NULL")
            args: list[Any] = [match_expr]
            if chat_id:
                sql += " AND f.chat_id=?"
                args.append(chat_id)
            sql += " ORDER BY m.ts DESC LIMIT ?"
            args.append(limit)
            with self._lock:
                try:
                    return self.conn.execute(sql, args).fetchall()
                except sqlite3.OperationalError:
                    return []

        
        rows = _run(" ".join(_q(t) for t in tokens))
        
        if not rows or len(tokens) > 8:
            expr = " OR ".join(_q(t) for t in tokens)
            rows = _run(expr) or rows
        return [dict(r) for r in rows]

    def reindex(self) -> int:
        """重建全文索引（切换分词策略或索引损坏时使用）。"""
        with self._lock:
            self.conn.execute("DELETE FROM messages_fts")
            rows = self.conn.execute(
                "SELECT msg_key, chat_id, content, ts FROM messages WHERE content != ''"
            ).fetchall()
            for r in rows:
                self.conn.execute(
                    "INSERT INTO messages_fts(content,chat_id,msg_key,ts) VALUES(?,?,?,?)",
                    (cjk_seg(r["content"]), r["chat_id"], r["msg_key"], r["ts"]),
                )
            self.conn.commit()
            return len(rows)

    def has_recent_media(self, chat_id: str, seconds: int = 600) -> bool:
        """最近 N 秒内是否有入站图片/表情/视频/文件（群 @ 无文字时用于判定）。"""
        since = int(time.time()) - max(1, int(seconds))
        with self._lock:
            row = self.conn.execute(
                "SELECT 1 FROM messages WHERE chat_id=? AND direction='in'"
                " AND dup_of IS NULL AND ts>=?"
                " AND (msg_type LIKE '%图片%' OR msg_type LIKE '%表情%'"
                " OR msg_type LIKE '%视频%' OR msg_type LIKE '%文件%') LIMIT 1",
                (str(chat_id), since)).fetchone()
        return bool(row)

    def last_inbound_ts(self, chat_id: str) -> int | None:
        with self._lock:
            row = self.conn.execute(
                "SELECT ts FROM messages WHERE chat_id=? AND direction='in' ORDER BY ts DESC LIMIT 1",
                (chat_id,),
            ).fetchone()
        return row["ts"] if row else None

    
    def create_task(self, chat_id: str, title: str, session_id: str,
                    agent: str = "") -> int:
        now = int(time.time())
        with self._lock:
            cur = self.conn.execute(
                "INSERT INTO tasks(chat_id,title,session_id,status,created_at,last_active_at,agent)"
                " VALUES(?,?,?,?,?,?,?)",
                (chat_id, title, session_id, "running", now, now, str(agent or "")),
            )
            self.conn.commit()
            return int(cur.lastrowid)

    def last_task(self, chat_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self.conn.execute(
                "SELECT * FROM tasks WHERE chat_id=? ORDER BY last_active_at DESC LIMIT 1",
                (chat_id,),
            ).fetchone()
        return dict(row) if row else None

    def touch_task(self, task_id: int) -> None:
        with self._lock:
            self.conn.execute("UPDATE tasks SET last_active_at=? WHERE id=?",
                              (int(time.time()), task_id))
            self.conn.commit()

    def mark_stale_tasks(self, hours: int = 24) -> int:
        """把超过 N 小时没有活动的 running 任务标 stale（不改历史结果）。"""
        cut = int(time.time()) - max(1, int(hours)) * 3600
        with self._lock:
            cur = self.conn.execute(
                "UPDATE tasks SET status='stale' WHERE status='running' AND last_active_at<?",
                (cut,))
            self.conn.commit()
            return int(cur.rowcount or 0)

    def finish_task(self, task_id: int, status: str = "done") -> None:
        """★ v6.1.1：任务收尾。原实现只有 create/touch，没有 finish，
        任务页会永远显示 running（实测 11 条从 10-17 挂到 11-23）。"""
        if not task_id:
            return
        st = str(status or "done")
        if st not in ("done", "failed", "cancelled", "stale"):
            st = "done"
        with self._lock:
            self.conn.execute("UPDATE tasks SET status=?, last_active_at=? WHERE id=?",
                              (st, int(time.time()), int(task_id)))
            self.conn.commit()

    
    def log_proactive(self, trigger: str, content: str, *,
                      topic_key: str = "", expires_at: int | None = None,
                      status: str = "sent", chat_id: str = "",
                      send_id: str = "", confirmed_at: int | None = None,
                      occurrence_day: str = "") -> int:
        """记录主动消息，并维护话题计数（v2.9.12 P0）。

        RUN-07：业务流水只写这一条全文摘要；send_id 引用同一逻辑发送，
        分段明细由 confirm_send_segment 写入 messages/outbox_delivery。
        R14（CO-R13-004）：created_at/occurrence_day/confirmed_at 分开保存；
        同一 send_id 一旦已确认（sent/answered）正文与确认时间冻结，迟到状态不覆盖。"""
        now = int(time.time())
        chat_id = chat_id or getattr(self, "default_chat_id", "") or ""
        key = (topic_key or trigger or content or "")[:160]
        sid = str(send_id or "")
        day_s = str(occurrence_day or "") or time.strftime("%Y-%m-%d", time.localtime(now))
        with self._lock:
            if sid:
                prior = self.conn.execute(
                    "SELECT id, asked_count, status, confirmed_at FROM proactive_log "
                    "WHERE send_id=? ORDER BY id DESC LIMIT 1", (sid,)).fetchone()
                if prior:
                    pst = str(prior["status"] or "")
                    if pst == "answered":
                        return int(prior["id"])
                    if pst == "sent" and int(prior["confirmed_at"] or 0) > 0 \
                            and str(status) != "answered":
                        return int(prior["id"])
                    new_conf = (int(confirmed_at) if confirmed_at else
                                int(prior["confirmed_at"] or 0))
                    self.conn.execute(
                        "UPDATE proactive_log SET trigger=?, content=?, sent_at=?, "
                        "topic_key=?, status=?, expires_at=?, chat_id=?, confirmed_at=?, "
                        "occurrence_day=COALESCE(NULLIF(occurrence_day,''), ?) WHERE id=?",
                        (trigger, content, now, key, status,
                         int(expires_at or (now + 7 * 86400)), chat_id, new_conf,
                         day_s, int(prior["id"])))
                    self.conn.commit()
                    return int(prior["id"])
            row = self.conn.execute(
                "SELECT asked_count FROM proactive_log WHERE topic_key=? AND chat_id=? "
                "ORDER BY sent_at DESC LIMIT 1", (key, chat_id)).fetchone()
            count = int((row["asked_count"] if row else 0) or 0) + 1
            conf_v = int(confirmed_at) if confirmed_at else 0
            cur = self.conn.execute(
                "INSERT INTO proactive_log(trigger,content,sent_at,responded,"
                "topic_key,status,asked_count,last_asked_at,expires_at,chat_id,send_id,"
                "created_at,confirmed_at,occurrence_day)"
                " VALUES(?,?,?,0,?,?,?,?,?,?,?,?,?,?)",
                (trigger, content, now, key, status, count, now,
                 int(expires_at or (now + 7 * 86400)), chat_id, sid,
                 now, conf_v, day_s),
            )
            self.conn.commit()
            return int(cur.lastrowid)

    def mark_proactive_answered(self, proactive_id: int, *,
                                msg_key: str = "", answered_at: int | None = None) -> bool:
        with self._lock:
            cur = self.conn.execute(
                "UPDATE proactive_log SET responded=1,status='answered',"
                "answered_at=?,answered_msg_key=? WHERE id=? AND status!='answered'",
                (int(answered_at or time.time()), msg_key or "", int(proactive_id)))
            if cur.rowcount > 0:
                try:
                    self.conn.execute(
                        "UPDATE proactive_daily SET state='answered', updated_at=?, "
                        "confirmed_at=CASE WHEN COALESCE(confirmed_at,0)>0 THEN confirmed_at ELSE ? END "
                        "WHERE send_id=(SELECT send_id FROM proactive_log WHERE id=?)",
                        (int(answered_at or time.time()), int(answered_at or time.time()),
                         int(proactive_id)))
                except sqlite3.Error:
                    pass
            self.conn.commit()
            return cur.rowcount > 0


    
    def repair_proactive_invalid(self) -> int:
        """把"创建时就已过期"的行标成 invalid。

        历史缺陷：旧版写 `proactive_log` 时没带 `expires_at`，落库为 0，
        于是消息发出后第一次 `expire_proactive()`（每 5 分钟）就把它判为过期，
        用户再回话也来不及标记 → 回应率永远是 0% → 闸门一直降温。
        这类行不是"用户不理她"，是坏数据，必须从统计里剔除。
        """
        with self._lock:
            cur = self.conn.execute(
                "UPDATE proactive_log SET status='invalid' "
                "WHERE status!='answered' AND (expires_at IS NULL OR expires_at<=sent_at)")
            self.conn.commit()
            return int(cur.rowcount)

    def expire_proactive(self) -> int:
        now = int(time.time())
        with self._lock:
            cur = self.conn.execute(
                "UPDATE proactive_log SET status='expired' "
                "WHERE status='sent' AND (expires_at IS NOT NULL AND expires_at<? "
                "OR sent_at<?)", (now, now - 7 * 86400))
            self.conn.commit()
            return int(cur.rowcount)

    def inbound_since(self, ts: int, chat_id: str | None = None) -> bool:
        with self._lock:
            if chat_id:
                row = self.conn.execute(
                    "SELECT 1 FROM messages WHERE direction='in' AND ts>? AND chat_id=? LIMIT 1",
                    (int(ts), chat_id)).fetchone()
            else:
                row = self.conn.execute(
                    "SELECT 1 FROM messages WHERE direction='in' AND ts>? LIMIT 1",
                    (int(ts),)).fetchone()
            return row is not None

    def _pro_confirmed_expr(self) -> str:
        """确认时间表达式：优先 confirmed_at（真实送达回执时间），旧行回退 sent_at。"""
        if not hasattr(self, "_pro_conf_ok"):
            try:
                cols = {r[1] for r in self.conn.execute("PRAGMA table_info(proactive_log)")}
                self._pro_conf_ok = "confirmed_at" in cols
            except sqlite3.Error:
                self._pro_conf_ok = False
        return ("CASE WHEN confirmed_at IS NOT NULL AND confirmed_at>0 THEN confirmed_at ELSE sent_at END"
                if self._pro_conf_ok else "sent_at")

    @staticmethod
    def _day_bounds(day: str) -> tuple[int, int]:
        try:
            st = int(time.mktime(time.strptime(str(day) + " 00:00:00", "%Y-%m-%d %H:%M:%S")))
            return st, st + 86400
        except Exception:
            dt = time.localtime()
            st = int(time.mktime((dt.tm_year, dt.tm_mon, dt.tm_mday, 0, 0, 0, 0, 0, -1)))
            return st, st + 86400

    def _receipt_ts_locked(self, send_id: str) -> int:
        sid = str(send_id or "").strip()
        if not sid:
            return 0
        try:
            row = self.conn.execute(
                "SELECT MAX(ts) m FROM messages WHERE direction='out' AND "
                "(msg_key=? OR msg_key LIKE ?)", (sid, sid + ":seg:%")).fetchone()
            return int(row["m"] or 0) if row else 0
        except sqlite3.Error:
            return 0

    def proactive_receipt_ts(self, send_id: str) -> int:
        """逻辑 send_id 的真实送达回执时间（messages 出站 ts 最大值；无回执返回 0）。"""
        with self._lock:
            return self._receipt_ts_locked(send_id)

    def _pro_log_mark_sent_locked(self, send_id: str, ts: int) -> int:
        sid = str(send_id or "").strip()
        if not sid:
            return 0
        changed = 0
        try:
            rows = self.conn.execute(
                "SELECT id,status,confirmed_at FROM proactive_log WHERE send_id=?", (sid,)).fetchall()
        except sqlite3.Error:
            return 0
        for r in rows:
            cur = str(r["status"] or "")
            if cur == "answered":
                continue
            if cur in ("sent", "answered") and int(r["confirmed_at"] or 0) > 0:
                continue
            self.conn.execute(
                "UPDATE proactive_log SET status='sent', confirmed_at=? WHERE id=?",
                (int(ts), int(r["id"])))
            changed += 1
        return changed

    def _pro_log_mark_answered_locked(self, send_id: str, ts: int) -> int:
        sid = str(send_id or "").strip()
        if not sid:
            return 0
        try:
            rows = self.conn.execute(
                "SELECT id,confirmed_at FROM proactive_log WHERE send_id=?", (sid,)).fetchall()
        except sqlite3.Error:
            return 0
        changed = 0
        for r in rows:
            if int(r["confirmed_at"] or 0) <= 0:
                self.conn.execute(
                    "UPDATE proactive_log SET confirmed_at=? WHERE id=?", (int(ts), int(r["id"])))
            changed += 1
        return changed

    def proactive_count_today(self, chat_id: str = "") -> int:
        """今天**已确认送达**的主动消息条数（CO-R13-004）。

        按真实确认时间（confirmed_at，旧行回退 sent_at）归属本地自然日：
        昨日排队今日确认 → 计入今日；干跑/排队/待核对/过期/取消不占额度。
        """
        day = time.strftime("%Y-%m-%d")
        start, end = self._day_bounds(day)
        expr = self._pro_confirmed_expr()
        with self._lock:
            if chat_id:
                row = self.conn.execute(
                    f"SELECT COUNT(*) c FROM proactive_log WHERE status IN ('sent','answered') "
                    f"AND {expr}>=? AND {expr}<? AND chat_id=?",
                    (start, end, str(chat_id))).fetchone()
            else:
                row = self.conn.execute(
                    f"SELECT COUNT(*) c FROM proactive_log WHERE status IN ('sent','answered') "
                    f"AND {expr}>=? AND {expr}<?", (start, end)).fetchone()
        return int(row["c"] or 0)

    def proactive_last_sent_at(self, chat_id: str = "") -> int:
        """最近一条已确认送达（sent/answered）的确认时间；未确认状态不计。"""
        expr = self._pro_confirmed_expr()
        with self._lock:
            if chat_id:
                row = self.conn.execute(
                    f"SELECT MAX({expr}) m FROM proactive_log WHERE chat_id=? "
                    f"AND status IN ('sent','answered')", (str(chat_id),)).fetchone()
            else:
                row = self.conn.execute(
                    f"SELECT MAX({expr}) m FROM proactive_log "
                    f"WHERE status IN ('sent','answered')").fetchone()
        try:
            return int(row["m"] or 0)
        except Exception:
            return 0

    
    def _reconcile_daily_locked(self, row: dict, now_i: int, lease: int = 900) -> dict:
        """在调用方已持有写事务内，把一条 proactive_daily 行对照回执来源恢复。"""
        cid, day = str(row.get("chat_id") or ""), str(row.get("day") or "")
        state = str(row.get("state") or "")
        sid = str(row.get("send_id") or "")
        tok = str(row.get("claim_token") or "")

        def _upd(new_state, **kw):
            sets = ["state=?", "updated_at=?", "claim_token=''", "claim_until=0"]
            args = [str(new_state)[:24], now_i]
            for k in ("reason", "retry_after", "confirmed_at", "content", "row_id"):
                if k in kw and kw[k] is not None:
                    sets.append(k + "=?")
                    args.append(kw[k])
            args += [cid, day]
            self.conn.execute("UPDATE proactive_daily SET " + ", ".join(sets) +
                              " WHERE chat_id=? AND day=?", args)
            r2 = self.conn.execute(
                "SELECT * FROM proactive_daily WHERE chat_id=? AND day=?", (cid, day)).fetchone()
            return dict(r2) if r2 else {}

        if state == "reserved":
            cu = int(row.get("claim_until") or 0)
            stale = ((cu > 0 and cu <= now_i and tok != "")
                     or (cu <= now_i and now_i - int(row.get("updated_at") or 0) >= int(lease)))
            if stale:
                r = _upd("retry", reason="stale_reserved", retry_after=0)
                return {"state": "retry", "reason": "stale_reserved", "row": r, "changed": True}
            return {"state": state, "reason": str(row.get("reason") or ""), "row": row, "changed": False}
        if state == "submitting":
            if int(row.get("claim_until") or 0) > now_i:
                return {"state": state, "reason": "submitting", "row": row, "changed": False}
            term = self.send_terminal_state(sid) if sid else ""
            if term == "sent":
                ts = self._receipt_ts_locked(sid) or now_i
                self._pro_log_mark_sent_locked(sid, ts)
                r = _upd("sent", reason="recovered_receipt", confirmed_at=ts)
                return {"state": "sent", "reason": "recovered_receipt", "row": r, "changed": True}
            if term in ("unknown", "draft-left", "partial"):
                r = _upd("hold", reason="submitting_receipt_unknown")
                return {"state": "hold", "reason": "submitting_receipt_unknown", "row": r, "changed": True}
            try:
                q = self.conn.execute(
                    "SELECT 1 FROM outbox_queue WHERE msg_id=? OR msg_id LIKE ? LIMIT 1",
                    (sid, sid + ":seg:%")).fetchone() if sid else None
            except sqlite3.Error:
                q = None
            if q:
                r = _upd("queued", reason="recovered_queued")
                return {"state": "queued", "reason": "recovered_queued", "row": r, "changed": True}
            r = _upd("hold", reason="submitting_unconfirmed")
            return {"state": "hold", "reason": "submitting_unconfirmed", "row": r, "changed": True}
        if state in ("queued", "deferred"):
            term = self.send_terminal_state(sid) if sid else ""
            if term == "sent":
                ts = self._receipt_ts_locked(sid) or now_i
                self._pro_log_mark_sent_locked(sid, ts)
                r = _upd("sent", reason="recovered_receipt", confirmed_at=ts)
                return {"state": "sent", "reason": "recovered_receipt", "row": r, "changed": True}
            if term in ("unknown", "draft-left", "partial"):
                r = _upd("hold", reason="queued_receipt_unknown")
                return {"state": "hold", "reason": "queued_receipt_unknown", "row": r, "changed": True}
            today = time.strftime("%Y-%m-%d", time.localtime(now_i))
            if day and day < today:
                r = _upd("expired", reason="expired_unconfirmed")
                try:
                    self.conn.execute(
                        "UPDATE proactive_log SET status='expired' WHERE send_id=? "
                        "AND status IN ('deferred','queued')", (sid,))
                except sqlite3.Error:
                    pass
                return {"state": "expired", "reason": "expired_unconfirmed", "row": r, "changed": True}
            return {"state": state, "reason": str(row.get("reason") or ""), "row": row, "changed": False}
        return {"state": state, "reason": str(row.get("reason") or ""), "row": row, "changed": False}

    def proactive_reconcile(self, chat_id: str | None = None) -> list[dict]:
        """恢复本机/跨进程遗留的未终态主动发生（reserved/submitting/queued/deferred）。"""
        now_i = int(time.time())
        out: list[dict] = []
        with self._lock, self.conn:
            self.conn.execute("BEGIN IMMEDIATE")
            if chat_id:
                rows = self.conn.execute(
                    "SELECT * FROM proactive_daily WHERE chat_id=? AND state IN "
                    "('reserved','submitting','queued','deferred')", (str(chat_id),)).fetchall()
            else:
                rows = self.conn.execute(
                    "SELECT * FROM proactive_daily WHERE state IN "
                    "('reserved','submitting','queued','deferred')").fetchall()
            for r in rows:
                d = self._reconcile_daily_locked(dict(r), now_i)
                out.append({"chat_id": str(r["chat_id"]), "day": str(r["day"]), **d})
        return out

    def proactive_acquire_daily(self, chat_id: str, day: str, occurrence_id: str, *,
                                max_total: int = 9, now: int | None = None,
                                lease: int = 900, send_id: str = "") -> dict:
        """在一个 SQLite 事务内取得 (联系人, 当日) 发生权与全局额度位（CO-R13-003）。

        · INSERT / CAS 的结果决定当前调用是否有发送权；失败者在调用模型/适配器前退出；
        · 全局上限 = 今日已确认 + 今日仍持有有效提交权的预占（reserved/submitting）；
        · 旧 reserved 无令牌行在租约过期后可重领（提交前可证）；submitting 过期先对照回执。
        """
        cid, day_s, occ = str(chat_id), str(day), str(occurrence_id)
        now_i = int(now if now is not None else time.time())
        token = uuid4().hex
        with self._lock, self.conn:
            self.conn.execute("BEGIN IMMEDIATE")
            row_f = self.conn.execute(
                "SELECT * FROM proactive_daily WHERE chat_id=? AND day=?", (cid, day_s)).fetchone()
            row = dict(row_f) if row_f else None
            if row is not None:
                state = str(row.get("state") or "")
                if state in ("reserved", "submitting", "queued", "deferred", "sent", "answered", "hold"):
                    rec = self._reconcile_daily_locked(row, now_i, lease=lease)
                    state = str(rec.get("state") or state)
                    row = rec.get("row") or row
                    if state in ("reserved", "submitting"):
                        if str(row.get("claim_token") or "") or now_i - int(row.get("updated_at") or 0) < lease:
                            return {"acquired": False, "reason": "occurrence:" + state, "row": row}
                    elif state in ("sent", "answered"):
                        return {"acquired": False, "reason": "occurrence:" + state, "row": row}
                    elif state == "hold":
                        return {"acquired": False, "reason": "occurrence:hold", "row": row,
                                "detail": str(row.get("reason") or "")}
                    elif state in ("queued", "deferred"):
                        return {"acquired": False, "reason": "occurrence:" + state, "row": row,
                                "detail": str(row.get("reason") or "")}
                    elif state == "retry":
                        ra = int(row.get("retry_after") or 0)
                        if ra and now_i < ra:
                            return {"acquired": False, "reason": "retry_wait", "row": row,
                                    "retry_after": ra}
                elif state == "retry":
                    ra = int(row.get("retry_after") or 0)
                    if ra and now_i < ra:
                        return {"acquired": False, "reason": "retry_wait", "row": row,
                                "retry_after": ra}
                
            today = time.strftime("%Y-%m-%d", time.localtime(now_i))
            d_start, d_end = self._day_bounds(today)
            expr = self._pro_confirmed_expr()
            c_row = self.conn.execute(
                f"SELECT COUNT(*) c FROM proactive_log WHERE status IN ('sent','answered') "
                f"AND {expr}>=? AND {expr}<?", (d_start, d_end)).fetchone()
            confirmed_today = int(c_row["c"] or 0)
            a_row = self.conn.execute(
                "SELECT COUNT(*) c FROM proactive_daily WHERE day=? AND ("
                " (state IN ('reserved','submitting') AND claim_until>?)"
                " OR (state='reserved' AND COALESCE(claim_token,'')='' AND updated_at>?))",
                (today, now_i, now_i - int(lease))).fetchone()
            active = int(a_row["c"] or 0)
            if confirmed_today + active >= int(max_total):
                return {"acquired": False, "reason": "global_cap", "row": row,
                        "confirmed_today": confirmed_today, "active": active}
            if row is None:
                new_sid = str(send_id or "") or f"{cid}:pro:{day_s}:{uuid4().hex[:8]}"
                try:
                    self.conn.execute(
                        "INSERT INTO proactive_daily(chat_id,day,occurrence_id,state,send_id,"
                        "attempts,created_at,updated_at,claim_token,claim_until,reason,retry_after) "
                        "VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                        (cid, day_s, occ, "reserved", new_sid, 1, now_i, now_i,
                         token, now_i + int(lease), "", 0))
                except sqlite3.IntegrityError:
                    r2 = self.conn.execute(
                        "SELECT * FROM proactive_daily WHERE chat_id=? AND day=?", (cid, day_s)).fetchone()
                    return {"acquired": False, "reason": "occurrence:reserved",
                            "row": dict(r2) if r2 else None}
                attempts = 1
            else:
                old_state = str(row.get("state") or "")
                old_tok = str(row.get("claim_token") or "")
                new_sid = str(send_id or "")
                if not new_sid and old_state == "reserved":
                    new_sid = str(row.get("send_id") or "")
                if not new_sid:
                    new_sid = f"{cid}:pro:{day_s}:{uuid4().hex[:8]}"
                attempts = int(row.get("attempts") or 0) + 1
                cur = self.conn.execute(
                    "UPDATE proactive_daily SET state='reserved', occurrence_id=?, send_id=?, "
                    "attempts=?, claim_token=?, claim_until=?, updated_at=?, reason='', retry_after=0 "
                    "WHERE chat_id=? AND day=? AND state=? AND COALESCE(claim_token,'')=?",
                    (occ, new_sid, attempts, token, now_i + int(lease), now_i,
                     cid, day_s, old_state, old_tok))
                if int(cur.rowcount or 0) != 1:
                    r2 = self.conn.execute(
                        "SELECT * FROM proactive_daily WHERE chat_id=? AND day=?", (cid, day_s)).fetchone()
                    return {"acquired": False, "reason": "occurrence:cas_lost",
                            "row": dict(r2) if r2 else None}
            r2 = self.conn.execute(
                "SELECT * FROM proactive_daily WHERE chat_id=? AND day=?", (cid, day_s)).fetchone()
        return {"acquired": True, "token": token, "send_id": new_sid,
                "occurrence_id": occ, "attempt": attempts, "day": day_s,
                "row": dict(r2) if r2 else None}

    def proactive_begin_submit(self, chat_id: str, day: str, *, token: str,
                               now: int | None = None, lease: int = 900) -> bool:
        """CAS：reserved → submitting（仅持有令牌者可进入提交边界）。"""
        now_i = int(now if now is not None else time.time())
        with self._lock, self.conn:
            cur = self.conn.execute(
                "UPDATE proactive_daily SET state='submitting', submitted_at=?, updated_at=?, "
                "claim_until=? WHERE chat_id=? AND day=? AND state='reserved' AND claim_token=?",
                (now_i, now_i, now_i + int(lease), str(chat_id), str(day), str(token)))
            return int(cur.rowcount or 0) == 1

    def proactive_transition_daily(self, chat_id: str, day: str, *, token: str,
                                   from_state: str, to_state: str,
                                   send_id: str | None = None,
                                   reason: str | None = None,
                                   retry_after: int | None = None,
                                   confirmed_at: int | None = None,
                                   content: str | None = None,
                                   row_id: int | None = None,
                                   now: int | None = None) -> bool:
        """按 (state, claim_token) 的 CAS 状态转移；释放令牌除非目标仍是 reserved/submitting。"""
        now_i = int(now if now is not None else time.time())
        sets = ["state=?", "updated_at=?"]
        args: list = [str(to_state)[:24], now_i]
        if to_state not in ("reserved", "submitting"):
            sets.append("claim_token=''")
            sets.append("claim_until=0")
        if send_id is not None:
            sets.append("send_id=?")
            args.append(str(send_id)[:120])
        if reason is not None:
            sets.append("reason=?")
            args.append(str(reason)[:160])
        if retry_after is not None:
            sets.append("retry_after=?")
            args.append(int(retry_after))
        if confirmed_at is not None:
            sets.append("confirmed_at=?")
            args.append(int(confirmed_at))
        if content is not None:
            sets.append("content=?")
            args.append(str(content)[:2000])
        if row_id is not None:
            sets.append("row_id=?")
            args.append(int(row_id))
        args += [str(chat_id), str(day), str(from_state), str(token)]
        with self._lock, self.conn:
            cur = self.conn.execute(
                "UPDATE proactive_daily SET " + ", ".join(sets) +
                " WHERE chat_id=? AND day=? AND state=? AND claim_token=?", args)
            return int(cur.rowcount or 0) == 1

    def proactive_release_daily(self, chat_id: str, day: str, token: str, *,
                                state: str = "retry", reason: str = "",
                                retry_after: int = 0, now: int | None = None) -> bool:
        """持有者（reserved/submitting）释放本次预占到 retry/hold/dry_run 等，按令牌 CAS。"""
        now_i = int(now if now is not None else time.time())
        with self._lock, self.conn:
            cur = self.conn.execute(
                "UPDATE proactive_daily SET state=?, updated_at=?, reason=?, retry_after=?, "
                "claim_token='', claim_until=0 WHERE chat_id=? AND day=? AND claim_token=? "
                "AND state IN ('reserved','submitting')",
                (str(state)[:24], now_i, str(reason)[:160], int(retry_after or 0),
                 str(chat_id), str(day), str(token)))
            return int(cur.rowcount or 0) == 1

    def _migrate_proactive_confirmation(self) -> None:
        """旧数据可追溯回填：从 messages/outbox 回执回填 confirmed_at；无回执行保留原值按兼容口径。"""
        with self._lock:
            try:
                self.conn.execute("BEGIN IMMEDIATE")
                cols = {r[1] for r in self.conn.execute("PRAGMA table_info(proactive_log)")}
                if "confirmed_at" not in cols:
                    return
                rows = self.conn.execute(
                    "SELECT id, send_id, sent_at, status, occurrence_day, created_at, confirmed_at "
                    "FROM proactive_log WHERE COALESCE(created_at,0)=0 OR COALESCE(confirmed_at,0)=0 "
                    "OR COALESCE(occurrence_day,'')=''").fetchall()
                for r in rows:
                    rid = int(r["id"])
                    sent_at = int(r["sent_at"] or 0)
                    sets, args = [], []
                    if not str(r["occurrence_day"] or "").strip() and sent_at:
                        sets.append("occurrence_day=?")
                        args.append(time.strftime("%Y-%m-%d", time.localtime(sent_at)))
                    if not int(r["created_at"] or 0) and sent_at:
                        sets.append("created_at=?")
                        args.append(sent_at)
                    if (str(r["status"] or "") in ("sent", "answered")
                            and not int(r["confirmed_at"] or 0)):
                        sid = str(r["send_id"] or "").strip()
                        ts = self._receipt_ts_locked(sid) if sid else 0
                        if ts > 0:
                            sets.append("confirmed_at=?")
                            args.append(ts)
                    if sets:
                        args.append(rid)
                        self.conn.execute(
                            "UPDATE proactive_log SET " + ", ".join(sets) + " WHERE id=?", args)
                self.conn.commit()
            except sqlite3.Error:
                try:
                    self.conn.rollback()
                except Exception:
                    pass

    
    def proactive_get_daily(self, chat_id: str, day: str) -> dict | None:
        with self._lock:
            row = self.conn.execute(
                "SELECT * FROM proactive_daily WHERE chat_id=? AND day=?",
                (str(chat_id), str(day))).fetchone()
        return dict(row) if row else None

    def proactive_reserve_daily(self, chat_id: str, day: str, occurrence_id: str,
                                send_id: str = "") -> tuple[dict, bool]:
        """原子占位 (chat_id, local day)；并发/重启只有一个创建者。"""
        now = int(time.time())
        with self._lock:
            cur = self.conn.execute(
                "INSERT OR IGNORE INTO proactive_daily(chat_id,day,occurrence_id,state,"
                "send_id,attempts,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?)",
                (str(chat_id), str(day), str(occurrence_id), "reserved",
                 str(send_id or ""), 0, now, now))
            self.conn.commit()
            created = bool(cur.rowcount == 1)
            row = self.conn.execute(
                "SELECT * FROM proactive_daily WHERE chat_id=? AND day=?",
                (str(chat_id), str(day))).fetchone()
        return (dict(row) if row else {}), created

    def proactive_set_daily(self, chat_id: str, day: str, *, state: str | None = None,
                            send_id: str | None = None, row_id: int | None = None,
                            reason: str | None = None, retry_after: int | None = None,
                            inc_attempts: bool = False) -> int:
        sets, args = ["updated_at=?"], [int(time.time())]
        if state is not None:
            sets.append("state=?")
            args.append(str(state)[:24])
        if send_id is not None:
            sets.append("send_id=?")
            args.append(str(send_id)[:120])
        if row_id is not None:
            sets.append("row_id=?")
            args.append(int(row_id))
        if reason is not None:
            sets.append("reason=?")
            args.append(str(reason)[:160])
        if retry_after is not None:
            sets.append("retry_after=?")
            args.append(int(retry_after))
        if inc_attempts:
            sets.append("attempts=attempts+1")
        args.extend([str(chat_id), str(day)])
        with self._lock:
            cur = self.conn.execute(
                "UPDATE proactive_daily SET " + ", ".join(sets) + " WHERE chat_id=? AND day=?",
                args)
            self.conn.commit()
            return int(cur.rowcount or 0)

    def recent_proactive(self, limit: int = 20, chat_id: str | None = None,
                         strict: bool = False) -> list[dict[str, Any]]:
        with self._lock:
            if chat_id and strict:
                rows = self.conn.execute(
                    "SELECT * FROM proactive_log WHERE chat_id=? ORDER BY sent_at DESC LIMIT ?",
                    (chat_id, limit)).fetchall()
            elif chat_id:
                rows = self.conn.execute(
                    "SELECT * FROM proactive_log WHERE (chat_id=? OR chat_id='' OR chat_id IS NULL) "
                    "ORDER BY sent_at DESC LIMIT ?", (chat_id, limit)).fetchall()
            else:
                rows = self.conn.execute(
                    "SELECT * FROM proactive_log ORDER BY sent_at DESC LIMIT ?", (limit,)
                ).fetchall()
        return [dict(r) for r in rows]

    
    def add_episode(self, *, chat_id: str, when_ts: int, topic: str, summary: str,
                    people: str = "[]", emotion: str = "", status: str = "finished",
                    follow_up: str = "", base_weight: float = 1.0,
                    dedupe_key: str | None = None) -> int | None:
        """写入一条情景记忆。

        ★ v2.3.1 P2-12：dedupe_key 真正参与去重（原形参存在但检查的仍是
        summary 相等，属死参数）。有 dedupe_key 时按它查重；
        未提供时回落到旧的 summary 精确比对（旧行为不变）。"""
        with self._lock:
            if dedupe_key:
                try:
                    row = self.conn.execute(
                        "SELECT id FROM episodes WHERE chat_id=? AND dedupe_key=? LIMIT 1",
                        (chat_id, dedupe_key)).fetchone()
                except sqlite3.OperationalError:
                    row = None
                if row:
                    return None
            else:
                row = self.conn.execute(
                    "SELECT id FROM episodes WHERE chat_id=? AND summary=? LIMIT 1",
                    (chat_id, summary)).fetchone()
                if row:
                    return None
            cur = self._write(
                "INSERT INTO episodes(chat_id,when_ts,topic,summary,people,emotion,"
                "status,follow_up,base_weight,mentions,last_mentioned,created_at,dedupe_key)"
                " VALUES(?,?,?,?,?,?,?,?,?,0,?,?,?)",
                (chat_id, int(when_ts), topic, summary, people, emotion, status,
                 follow_up, float(base_weight), int(time.time()), int(time.time()),
                 dedupe_key))
            self.conn.commit()
            return int(cur.lastrowid)

    def episodes(self, chat_id: str, limit: int = 200) -> list[dict[str, Any]]:
        with self._lock:
            rows = self.conn.execute(
                "SELECT * FROM episodes WHERE chat_id=? ORDER BY when_ts DESC LIMIT ?",
                (chat_id, limit)).fetchall()
        return [dict(r) for r in rows]

    def touch_episode(self, ep_id: int) -> None:
        """被提及 → 强化（M7）。"""
        with self._lock:
            self._write("UPDATE episodes SET mentions=mentions+1, last_mentioned=?"
                        " WHERE id=?", (int(time.time()), ep_id))
            self.conn.commit()

    def clear_episodes(self, chat_id: str) -> int:
        with self._lock:
            cur = self._write("DELETE FROM episodes WHERE chat_id=?", (chat_id,))
            self.conn.commit()
            return cur.rowcount

    
    def get_state(self, key: str, default: Any = None) -> Any:
        import json as _json
        with self._lock:
            row = self.conn.execute("SELECT value FROM state_kv WHERE key=?",
                                    (key,)).fetchone()
        if not row:
            return default
        try:
            return _json.loads(row["value"])
        except Exception:  
            return default

    def set_state(self, key: str, value: Any) -> None:
        import json as _json
        with self._lock:
            self._write(
                "INSERT INTO state_kv(key,value,updated_at) VALUES(?,?,?)"
                " ON CONFLICT(key) DO UPDATE SET value=excluded.value,"
                " updated_at=excluded.updated_at",
                (key, _json.dumps(value, ensure_ascii=False), int(time.time())))
            self.conn.commit()

    
    def queue_outbox(self, msg_id: str, to_name: str, content: str,
                     delay: int = 5, error: str = "", chat_id: str = "", *,
                     origin: dict | None = None, sequence: int = 0,
                     base_msg_id: int | None = None, ttl: int | None = None,
                     send_id: str = "", segment_offset: int = 0) -> bool:
        """第一次入队固定归属、轮次、条序和消息水位；重试只更新调度。"""
        with self._lock, self.conn:
            if self.conn.execute("SELECT 1 FROM outbox_delivery WHERE msg_id=?",
                                 (msg_id,)).fetchone():
                return False
            now = int(time.time())
            if self.conn.execute("SELECT 1 FROM outbox_queue WHERE msg_id=?", (msg_id,)).fetchone():
                
                
                changed = self._write(
                    "UPDATE outbox_queue SET attempts=attempts+1,"
                    " next_try_at=? + ? * (1 << MIN(COALESCE(attempts,0),4)), last_error=? "
                    "WHERE msg_id=? AND COALESCE(claimed_at,0)=0 AND claim_token=''",
                    (now, max(1, int(delay)), error[:200], msg_id))
                return changed.rowcount == 1
            resolver = getattr(self, "_message_origin", None)
            if not chat_id and resolver is not None:
                return False
            current = current_processing_origin(chat_id) if chat_id else None
            snapshot = dict(origin or current or (resolver(chat_id) if resolver and chat_id else {}) or {})
            if snapshot and str(snapshot.get("chat_id") or "") != str(chat_id):
                return False
            if resolver is not None and not snapshot:
                return False
            if base_msg_id is None:
                base_msg_id = snapshot.get("base_msg_id")
            if base_msg_id is None:
                base_msg_id = self.conn.execute(
                    "SELECT COALESCE(MAX(id),0) FROM messages WHERE chat_id=?",
                    (chat_id,)).fetchone()[0]
            snapshot["watermark_known"] = True
            snapshot["sequence"] = int(sequence)
            if send_id:
                snapshot["send_id"] = str(send_id)
            if segment_offset:
                snapshot["segment_offset"] = int(segment_offset)
            if ttl is not None:
                snapshot["ttl"] = max(1, int(ttl))
            if snapshot.get("round_id"):
                snapshot["round_id"] = str(snapshot["round_id"])
            self._write(
                "INSERT INTO outbox_queue(msg_id,to_name,content,attempts,"
                "next_try_at,created_at,last_error,chat_id,claimed_at,base_msg_id,origin_json) "
                "VALUES(?,?,?,0,?,?,?,?,0,?,?)",
                (msg_id, to_name, content, now + int(delay), now, error[:200],
                 chat_id or None, max(0, int(base_msg_id)), json.dumps(snapshot, ensure_ascii=False)))
            return True

    def queue_outbox_batch(self, items: list[tuple[str, str]], to_name: str, chat_id: str, *,
                           sequence: int, delay: int, error: str) -> bool:
        """原子入队；一个批次要么全部写入，要么完全不写。"""
        if not items or not chat_id:
            return False
        ids = [key for key, _ in items]
        if len(ids) != len(set(ids)):
            return False
        with self._lock, self.conn:
            resolver = getattr(self, "_message_origin", None)
            snapshot = dict(current_processing_origin(chat_id) or (resolver(chat_id) if resolver else {}) or {})
            if resolver is not None and snapshot.get("chat_id") != chat_id:
                return False
            tags = ",".join("?" for _ in ids)
            if self.conn.execute(f"SELECT 1 FROM outbox_delivery WHERE msg_id IN ({tags})", ids).fetchone():
                return False
            if self.conn.execute(f"SELECT 1 FROM local_outbox_review WHERE msg_id IN ({tags})", ids).fetchone():
                return False
            existing = self.conn.execute(f"SELECT msg_id,chat_id,to_name,content,origin_json FROM outbox_queue WHERE msg_id IN ({tags})", ids).fetchall()
            if existing:
                binding = ("chat_id", "profile", "scope", "alter", "generation", "alter_generation", "round_id")
                return len(existing) == len(items) and {tuple(r)[:4] for r in existing} == {
                    (key, chat_id, to_name, text) for key, text in items} and all(
                    all((origin.get(k) or "") == (snapshot.get(k) or "") for k in binding)
                    for origin in (json.loads(r["origin_json"]) for r in existing))
            base = snapshot.get("base_msg_id")
            if base is None:
                base = self.conn.execute("SELECT COALESCE(MAX(id),0) FROM messages WHERE chat_id=?", (chat_id,)).fetchone()[0]
            base = max(0, int(base))
            now = int(time.time())
            for offset, (key, text) in enumerate(items):
                origin = dict(snapshot, watermark_known=True, sequence=sequence + offset, retry_series=ids[0],
                              retry_initial_prefix=sequence > 1)
                self.conn.execute("INSERT INTO outbox_queue(msg_id,to_name,content,attempts,next_try_at,created_at,"
                                  "last_error,chat_id,claimed_at,base_msg_id,origin_json) VALUES(?,?,?,0,?,?,?,?,0,?,?)",
                                  (key, to_name, text, now + delay, now, error[:200], chat_id, base,
                                   json.dumps(origin, ensure_ascii=False)))
            return True

    def reschedule_outbox(self, msg_id: str, *, claim_token: str, delay: int, error: str) -> bool:
        """只有当前领取者确认未提交，才可原子解除尝试态并退避。"""
        if not claim_token:
            return False
        with self._lock, self.conn:
            result = self.conn.execute("UPDATE outbox_queue SET attempts=attempts+1,next_try_at=?,last_error=?,"
                                       "claimed_at=0,claim_token='' WHERE msg_id=? AND claim_token=?",
                                       (int(time.time()) + max(1, int(delay)), error[:200], msg_id, claim_token))
            if result.rowcount != 1:
                return False
            
            
            self.conn.execute("DELETE FROM outbox_delivery WHERE msg_id=? AND state='sending'", (msg_id,))
            return True

    def hold_local_parts(self, chat_id: str, parts: list[tuple[str, str]]) -> None:
        with self._lock, self.conn:
            now = int(time.time())
            self.conn.executemany(
                "INSERT OR IGNORE INTO local_outbox_review"
                "(msg_id,chat_id,content,state,created_at,reason,send_id,seq,updated_at) "
                "VALUES(?,?,?,?,?,?,?,?,?)",
                [(key, chat_id, text, "held-after-predecessor", now,
                  "held-after-predecessor", "", 0, now) for key, text in parts])

    def _hold_outbox_series(self, chat_id: str, series: str, now: int) -> None:
        """调用方持有事务；队首失败后，保留但不跳发后续。"""
        rows = self.conn.execute("SELECT * FROM outbox_queue WHERE chat_id=? AND "
                                 "CASE WHEN json_valid(origin_json) THEN json_extract(origin_json,'$.retry_series') END=?",
                                 (chat_id, series)).fetchall()
        for row in rows:
            self.conn.execute(
                "INSERT OR IGNORE INTO local_outbox_review"
                "(msg_id,chat_id,content,state,created_at,reason,send_id,seq,updated_at) "
                "VALUES(?,?,?,?,?,?,?,?,?)",
                (row["msg_id"], chat_id, row["content"], "held-after-predecessor", now,
                 "held-after-predecessor", "", 0, now))
            self.conn.execute("INSERT OR IGNORE INTO outbox_delivery VALUES(?,?,?,?,?,?)",
                              (row["msg_id"], int(row["id"]), chat_id, "held", 0, now))
            self.conn.execute("DELETE FROM outbox_queue WHERE id=?", (row["id"],))

    def note_outbox_delivery(self, row: dict, state: str, *, archive_id: int = 0) -> bool:
        """提交前持久化一次尝试；不覆盖已经存在的提交或结果。"""
        token = row.get("claim_token")
        if state != "sending" or not token:
            return False
        with self._lock, self.conn:
            result = self.conn.execute(
                "INSERT INTO outbox_delivery(msg_id,queue_id,chat_id,state,message_row_id,updated_at) "
                "SELECT msg_id,id,COALESCE(chat_id,''),?,?,? FROM outbox_queue WHERE id=? AND msg_id=? AND claim_token=? "
                "ON CONFLICT(msg_id) DO NOTHING",
                (state, int(archive_id), int(time.time()), int(row["id"]), row["msg_id"], token))
            return result.rowcount == 1

    def owns_outbox_claim(self, row: dict) -> bool:
        token = row.get("claim_token")
        if not token:
            return False
        with self._lock:
            return self.conn.execute("SELECT 1 FROM outbox_queue WHERE id=? AND msg_id=? AND claim_token=?",
                                     (int(row["id"]), row["msg_id"], token)).fetchone() is not None

    def chat_watermark(self, chat_id: str) -> int:
        with self._lock:
            row = self.conn.execute("SELECT COALESCE(MAX(id),0) FROM messages WHERE chat_id=?",
                                    (chat_id,)).fetchone()
            return int(row[0])

    def finish_outbox(self, row: dict, state: str, *, archive_id: int = 0,
                      reason: str = "", _join_transaction: bool = False) -> bool:
        """只由当前领取者落终态，并将失败后缀的留置放在同一事务。

        CO-R2-008：非 sent 终态同时把原因、send_id、段号持久化到待核对行，
        不再依赖控制台读审计最近 300 条。
        """
        now = int(time.time())
        cid = str(row.get("chat_id") or "")
        try:
            origin = json.loads(row.get("origin_json") or "{}")
        except (TypeError, ValueError):
            origin = {}
        if not isinstance(origin, dict):
            origin = {}
        series = origin.get("retry_series")
        token = row.get("claim_token")
        if not token:
            return False
        _sid = str(origin.get("send_id") or "")
        _seq = int(origin.get("segment_offset") or 0) if _sid else 0
        _reason = str(reason or row.get("last_error") or "")
        with self._lock, (nullcontext() if _join_transaction else self.conn):
            if _join_transaction and not self.conn.in_transaction:
                raise RuntimeError("no active outbox archive transaction")
            claim = self.conn.execute("DELETE FROM outbox_queue WHERE id=? AND msg_id=? AND claim_token=?",
                                      (row["id"], row["msg_id"], token))
            if claim.rowcount != 1:
                return False
            result = self.conn.execute(
                "INSERT INTO outbox_delivery(msg_id,queue_id,chat_id,state,message_row_id,updated_at) "
                "VALUES(?,?,?,?,?,?) ON CONFLICT(msg_id) DO UPDATE SET state=excluded.state,"
                "message_row_id=excluded.message_row_id,updated_at=excluded.updated_at WHERE outbox_delivery.state='sending'",
                (row["msg_id"], int(row["id"]), cid, state, int(archive_id), now))
            if result.rowcount and state != "sent":
                self.conn.execute(
                    "INSERT OR IGNORE INTO local_outbox_review"
                    "(msg_id,chat_id,content,state,created_at,reason,send_id,seq,updated_at) "
                    "VALUES(?,?,?,?,?,?,?,?,?)",
                    (row["msg_id"], cid, row["content"], state, now,
                     _reason[:200], _sid, _seq, now))
                if series:
                    self._hold_outbox_series(cid, str(series), now)
            return result.rowcount == 1

    def commit_confirmed_outbox(self, row: dict, origin: dict, text: str, *, sent_at: int | None = None) -> bool:
        """确认出站、归属与队列终态一并提交，停机重跑不重复写账。"""
        archival_origin = origin if origin.get("profile") else None
        with self._lock:
            if archival_origin and not getattr(self, "_origin_schema_ready", False):
                from bridge import persona_v4_store as ledger
                ledger.ensure(self)
                self._origin_schema_ready = True
            with self.conn:
                self.conn.execute("BEGIN IMMEDIATE")
                if not self.owns_outbox_claim(row) or self.previous_outbox_delivery(row["msg_id"]) != "sending":
                    return False
                archive_id = self.archived_outbox_message(row["msg_id"], str(row.get("chat_id") or ""), text,
                                                          batch_id=origin.get("round_id"), origin=archival_origin,
                                                          sent_at=sent_at)
                if not self.finish_outbox(row, "sent", archive_id=archive_id, _join_transaction=True):
                    raise RuntimeError("outbox terminal state was not written")
                return True

    
    _MANUAL_SEND_STATES = ("unknown", "draft-left", "blocked", "expired", "giveup",
                           "out_of_order", "scope_changed", "held")

    def _ensure_origin_for_confirm(self, chat_id: str, origin: dict | None) -> None:
        probe = origin
        if probe is None:
            probe = current_processing_origin(chat_id)
            if probe is None:
                resolver = getattr(self, "_message_origin", None)
                if resolver is not None:
                    try:
                        probe = resolver(chat_id)
                    except Exception:  
                        probe = None
        if probe and probe.get("profile") and not getattr(self, "_origin_schema_ready", False):
            from bridge import persona_v4_store as ledger
            ledger.ensure(self)
            self._origin_schema_ready = True

    def send_segment_state(self, msg_key: str) -> str:
        """分段终态：outbox_delivery 优先；旧数据只有 messages 行也视为已确认送达。"""
        key = str(msg_key or "")
        if not key:
            return ""
        with self._lock:
            try:
                row = self.conn.execute(
                    "SELECT state FROM outbox_delivery WHERE msg_id=?", (key,)).fetchone()
                if row:
                    return str(row["state"] or "")
            except sqlite3.Error:
                pass
            hit = self.conn.execute(
                "SELECT 1 FROM messages WHERE msg_key=? AND direction='out' AND dup_of IS NULL",
                (key,)).fetchone()
        return "sent" if hit else ""

    def send_terminal_state(self, send_id: str) -> str:
        """按逻辑 send_id 汇总终态（含旧键 messages 行）。只读。"""
        sid = str(send_id or "").strip()
        if not sid:
            return ""
        with self._lock:
            try:
                rows = self.conn.execute(
                    "SELECT state FROM outbox_delivery WHERE msg_id=? OR msg_id LIKE ? "
                    "ORDER BY msg_id", (sid, sid + ":seg:%")).fetchall()
            except sqlite3.Error:
                rows = []
            states = [str(r["state"] or "") for r in rows]
            if not states:
                hit = self.conn.execute(
                    "SELECT 1 FROM messages WHERE msg_key=? AND direction='out' AND dup_of IS NULL",
                    (sid,)).fetchone()
                return "sent" if hit else ""
        if any(s in ("unknown", "draft-left") for s in states):
            return "draft-left" if "draft-left" in states else "unknown"
        if states and all(s == "sent" for s in states):
            return "sent"
        if any(s == "sent" for s in states):
            return "partial"
        return states[0]

    def confirm_send_segment(self, *, send_id: str, seq: int, msg_key: str,
                             chat_id: str, content: str, ts: int | None = None,
                             batch_id: str | None = None, origin: dict | None = None,
                             queue_id: int = DIRECT_QUEUE_ID) -> dict[str, Any]:
        """同一个确认入口：已确认分段写 messages 一次，并在 outbox_delivery 落 sent 终态。

        幂等：同键已 sent / 旧数据 messages 已有同键 → 不重复写、不改写人工终态。"""
        sid = str(send_id or "").strip()
        key = str(msg_key or "").strip() or (send_segment_key(sid, seq) if not seq == 0 or sid else "")
        cid = str(chat_id or "")
        if not key or not cid:
            return {"recorded": False, "already": False, "state": "invalid", "msg_key": key}
        body = str(content or "")
        now = int(time.time())
        stamp = int(ts or now)
        try:
            self._ensure_origin_for_confirm(cid, origin)
            with self._lock:
                with self.conn:
                    self.conn.execute("BEGIN IMMEDIATE")
                    existing = self.conn.execute(
                        "SELECT state,message_row_id FROM outbox_delivery WHERE msg_id=?",
                        (key,)).fetchone()
                    if existing and existing["state"] != "sending":
                        state = str(existing["state"] or "")
                        return {"recorded": False, "already": True, "state": state,
                                "msg_key": key,
                                "message_row_id": int(existing["message_row_id"] or 0)}
                    hit = self.conn.execute(
                        "SELECT id,chat_id,direction,content FROM messages WHERE msg_key=?",
                        (key,)).fetchone()
                    if hit is not None:
                        if (hit["direction"] != "out" or str(hit["chat_id"]) != cid
                                or str(hit["content"] or "") != body):
                            raise ValueError("send confirm identity conflict")
                        row_id = int(hit["id"])
                        recorded = False
                    else:
                        self.add_message(
                            msg_key=key, chat_id=cid, sender="self", direction="out",
                            msg_type="文本", content=body, batch_id=batch_id,
                            origin=origin, ts=stamp, _join_transaction=True)
                        got = self.conn.execute(
                            "SELECT id FROM messages WHERE msg_key=?", (key,)).fetchone()
                        row_id = int(got["id"]) if got else 0
                        recorded = True
                    if existing and existing["state"] == "sending" and int(queue_id) != DIRECT_QUEUE_ID:
                        
                        self.conn.execute(
                            "UPDATE outbox_delivery SET message_row_id=? WHERE msg_id=?",
                            (row_id, key))
                        return {"recorded": recorded, "already": not recorded,
                                "state": "sending", "msg_key": key, "message_row_id": row_id}
                    marks = ",".join("?" for _ in self._MANUAL_SEND_STATES)
                    self.conn.execute(
                        "INSERT INTO outbox_delivery(msg_id,queue_id,chat_id,state,message_row_id,updated_at) "
                        "VALUES(?,?,?,'sent',?,?) ON CONFLICT(msg_id) DO UPDATE SET "
                        "state='sent',message_row_id=excluded.message_row_id,updated_at=excluded.updated_at "
                        "WHERE outbox_delivery.state NOT IN (%s)" % marks,
                        (key, int(queue_id), cid, row_id, now, *self._MANUAL_SEND_STATES))
                    return {"recorded": recorded, "already": not recorded, "state": "sent",
                            "msg_key": key, "message_row_id": row_id}
        except ValueError:
            raise
        except Exception as exc:  
            return {"recorded": False, "already": False, "state": "error",
                    "msg_key": key, "error": repr(exc)[:160]}

    def hold_send_segment(self, *, send_id: str, seq: int, msg_key: str,
                          chat_id: str, content: str, state: str = "unknown",
                          reason: str = "", queue_id: int = DIRECT_QUEUE_ID) -> bool:
        """未验证的实际提交 / 人工接管：记人工终态，不写 messages 冒充已送达。"""
        sid = str(send_id or "").strip()
        key = str(msg_key or "").strip() or (send_segment_key(sid, seq) if not seq == 0 or sid else "")
        cid = str(chat_id or "")
        st_name = "draft-left" if "draft-left" in str(reason or "") else (str(state or "unknown"))
        if not key or not cid:
            return False
        now = int(time.time())
        try:
            with self._lock:
                with self.conn:
                    self.conn.execute("BEGIN IMMEDIATE")
                    existing = self.conn.execute(
                        "SELECT state FROM outbox_delivery WHERE msg_id=?", (key,)).fetchone()
                    if existing and str(existing["state"] or "") == "sent":
                        return False
                    if existing and str(existing["state"] or "").startswith(tuple(
                            s for s in self._MANUAL_SEND_STATES if s != "unknown")):
                        return False
                    marks = ",".join("?" for _ in range(len(self._MANUAL_SEND_STATES) + 1))
                    self.conn.execute(
                        "INSERT INTO outbox_delivery(msg_id,queue_id,chat_id,state,message_row_id,updated_at) "
                        "VALUES(?,?,?,?,0,?) ON CONFLICT(msg_id) DO UPDATE SET "
                        "state=excluded.state,updated_at=excluded.updated_at "
                        "WHERE outbox_delivery.state NOT IN (%s)" % marks,
                        (key, int(queue_id), cid, st_name, now,
                         *self._MANUAL_SEND_STATES, "sent"))
                    self.conn.execute(
                        "INSERT INTO local_outbox_review"
                        "(msg_id,chat_id,content,state,created_at,reason,send_id,seq,updated_at) "
                        "VALUES(?,?,?,?,?,?,?,?,?) ON CONFLICT(msg_id) DO UPDATE SET "
                        "state=excluded.state,"
                        "reason=CASE WHEN excluded.reason<>'' THEN excluded.reason "
                        "ELSE local_outbox_review.reason END,"
                        "send_id=CASE WHEN excluded.send_id<>'' THEN excluded.send_id "
                        "ELSE local_outbox_review.send_id END,"
                        "seq=excluded.seq,updated_at=excluded.updated_at",
                        (key, cid, str(content or ""), st_name, now,
                         str(reason or "")[:200], sid, int(seq), now))
                    return True
        except Exception:  
            return False

    def commit_outbox_segments(self, row: dict, origin: dict, *, archive_id: int = 0) -> bool:
        """多段/续发 outbox 的父行终态：分段行已逐条确认，不再额外写全文消息。"""
        archival_origin = origin if origin.get("profile") else None
        with self._lock:
            if archival_origin and not getattr(self, "_origin_schema_ready", False):
                from bridge import persona_v4_store as ledger
                ledger.ensure(self)
                self._origin_schema_ready = True
            with self.conn:
                self.conn.execute("BEGIN IMMEDIATE")
                if not self.owns_outbox_claim(row) or self.previous_outbox_delivery(row["msg_id"]) != "sending":
                    return False
                if not self.finish_outbox(row, "sent", archive_id=int(archive_id or 0),
                                          _join_transaction=True):
                    raise RuntimeError("outbox terminal state was not written")
                return True

    def legacy_outbox_archive(self, msg_id: str, content: str, chat_id: str) -> int:
        """旧版 outbox 把全文归档在 msg_key=msg_id；存在即视为已送达，不重发。只读。"""
        with self._lock:
            hit = self.conn.execute(
                "SELECT id,chat_id,content,direction FROM messages WHERE msg_key=?",
                (str(msg_id or ""),)).fetchone()
        if hit and hit["direction"] == "out" and str(hit["chat_id"]) == str(chat_id or "") \
                and str(hit["content"] or "") == str(content or ""):
            return int(hit["id"])
        return 0

    def mark_proactive_send_status(self, send_id: str, status: str, *,
                                   confirmed_at: int | None = None) -> int:
        """主动业务流水引用同一 send_id；重试确认后把 deferred 更新为最终状态。

        R14（CO-R13-004）：sent/answered 写入真实确认时间（优先回执 messages.ts），
        按确认日计当日额度；重复确认幂等（不改已确认时间）；answered 行不回退。"""
        sid = str(send_id or "").strip()
        if not sid:
            return 0
        now = int(time.time())
        st = str(status or "")
        conf = int(confirmed_at) if confirmed_at else 0
        if not conf and st in ("sent", "answered"):
            conf = self._receipt_ts_locked(sid) or now
        changed = 0
        with self._lock:
            rows = self.conn.execute(
                "SELECT id, status, confirmed_at FROM proactive_log WHERE send_id=?", (sid,)).fetchall()
            for r in rows:
                cur_status = str(r["status"] or "")
                if cur_status == "answered":
                    continue
                if st in ("sent", "answered"):
                    if cur_status in ("sent", "answered") and int(r["confirmed_at"] or 0) > 0:
                        continue
                    cur = self.conn.execute(
                        "UPDATE proactive_log SET status=?, confirmed_at=? "
                        "WHERE id=? AND status!='answered'", (st, int(conf), int(r["id"])))
                else:
                    cur = self.conn.execute(
                        "UPDATE proactive_log SET status=? WHERE id=? AND status!='answered'",
                        (st, int(r["id"])))
                changed += int(cur.rowcount or 0)
            try:
                d = self.conn.execute(
                    "SELECT state, confirmed_at FROM proactive_daily WHERE send_id=?", (sid,)).fetchone()
                if d:
                    dst = str(d["state"] or "")
                    if st in ("sent", "answered"):
                        if dst != "answered":
                            self.conn.execute(
                                "UPDATE proactive_daily SET state=?, "
                                "confirmed_at=CASE WHEN COALESCE(confirmed_at,0)>0 THEN confirmed_at ELSE ? END, "
                                "updated_at=?, claim_token='', claim_until=0 WHERE send_id=?",
                                (st[:24], int(conf), now, sid))
                    elif st not in ("sent", "answered"):
                        self.conn.execute(
                            "UPDATE proactive_daily SET state=?, updated_at=? WHERE send_id=? "
                            "AND state NOT IN ('sent','answered')",
                            (st[:24], now, sid))
            except sqlite3.Error:
                pass
            self.conn.commit()
        return int(changed)

    def diagnose_send_ledger(self, chat_id: str | None = None, limit: int = 500) -> dict[str, Any]:
        """历史只读诊断：按同一目标、提交标识、分段顺序与真实回执归并读视图。

        不改任何行，不写审计。仅同正文/同秒不足以自动合并。"""
        cid = str(chat_id or "")
        args: tuple = (cid,) if cid else ()
        with self._lock:
            msgs = [dict(r) for r in self.conn.execute(
                "SELECT id,msg_key,chat_id,content,ts,created_at,batch_id,dup_of "
                "FROM messages WHERE direction='out'" + (" AND chat_id=?" if cid else "") +
                " ORDER BY id DESC LIMIT ?", (*args, int(limit))).fetchall()]
            try:
                deliveries = [dict(r) for r in self.conn.execute(
                    "SELECT msg_id,queue_id,chat_id,state,message_row_id,updated_at "
                    "FROM outbox_delivery" + (" WHERE chat_id=?" if cid else "") +
                    " ORDER BY msg_id", args).fetchall()]
            except sqlite3.Error:
                deliveries = []
            pro_cols = {r[1] for r in self.conn.execute("PRAGMA table_info(proactive_log)")}
            sid_expr = "send_id" if "send_id" in pro_cols else "'' AS send_id"
            pro_rows = [dict(r) for r in self.conn.execute(
                "SELECT id,content,sent_at,status,chat_id," + sid_expr + " FROM proactive_log"
                + (" WHERE chat_id=?" if cid else "") +
                " ORDER BY id DESC LIMIT ?", (*args, int(limit))).fetchall()]
        by_key = {str(r["msg_key"]): r for r in msgs}
        delivery_by_key = {str(r["msg_id"]): r for r in deliveries}

        def _split_key(key: str) -> tuple[str, int, str]:
            k = str(key or "")
            if ":seg:" in k:
                head, tail = k.rsplit(":seg:", 1)
                if tail.isdigit():
                    return head, int(tail), "segment"
            if k.startswith("manual-"):
                return k, 0, "legacy-manual"
            if ":pro:" in k:
                return k, 0, "legacy-proactive"
            if ":out:" in k:
                return k, 0, "legacy-out"
            return k, 0, "other"

        linked: dict[str, dict] = {}

        def _view(sid: str) -> dict:
            return linked.setdefault(sid, {
                "send_id": sid, "chat_id": "", "segments": [], "business": [],
                "receipts": [], "targets": set()})

        grouped_segments: dict[str, list[dict]] = {}
        for r in msgs:
            if r.get("dup_of"):
                continue
            sid, seq, style = _split_key(r["msg_key"])
            if style in ("other",):
                
                if str(r["msg_key"]) in delivery_by_key:
                    sid, seq, style = str(r["msg_key"]), 0, "legacy-outbox"
                else:
                    continue
            grouped_segments.setdefault(sid, []).append(
                {"id": int(r["id"]), "msg_key": r["msg_key"], "seq": seq,
                 "style": style, "content": r["content"], "ts": int(r["ts"] or 0),
                 "chat_id": r["chat_id"], "batch_id": r.get("batch_id") or ""})
        for sid, segs in grouped_segments.items():
            segs.sort(key=lambda x: (x["seq"], x["id"]))
            v = _view(sid)
            v["segments"] = segs
            v["chat_id"] = str(segs[0]["chat_id"] or "")
            v["targets"].add(v["chat_id"])
            for s in segs:
                rec = delivery_by_key.get(str(s["msg_key"]))
                if rec and int(rec.get("message_row_id") or 0) == s["id"]:
                    s["receipt_state"] = rec["state"]
                elif s["style"] == "segment":
                    s["receipt_state"] = "missing-receipt"
                else:
                    s["receipt_state"] = "legacy-assumed" if s["style"] != "segment" else "missing-receipt"
        for rec in deliveries:
            sid, _seq, _style = _split_key(rec["msg_id"])
            v = _view(sid)
            v["receipts"].append({"msg_id": rec["msg_id"], "queue_id": int(rec["queue_id"]),
                                  "state": rec["state"],
                                  "message_row_id": int(rec["message_row_id"] or 0),
                                  "updated_at": int(rec["updated_at"] or 0)})
            if not v["chat_id"]:
                v["chat_id"] = str(rec["chat_id"] or "")
            v["targets"].add(str(rec["chat_id"] or ""))
        for p in pro_rows:
            sid = str(p.get("send_id") or "").strip()
            if not sid:
                continue
            v = _view(sid)
            v["business"].append({"id": int(p["id"]), "content": p["content"],
                                  "status": p["status"], "ts": int(p["sent_at"] or 0),
                                  "chat_id": p["chat_id"]})
            if not v["chat_id"]:
                v["chat_id"] = str(p["chat_id"] or "")
            v["targets"].add(str(p["chat_id"] or ""))

        
        buckets: dict[tuple, list[dict]] = {}
        for r in msgs:
            if r.get("dup_of"):
                continue
            sig = (str(r["chat_id"] or ""), str(r["content"] or ""), int(r["ts"] or 0))
            buckets.setdefault(sig, []).append(r)
        duplicates = []
        for (c, text, ts), rows in buckets.items():
            if len(rows) < 2:
                continue
            ids = {_split_key(r["msg_key"])[0] for r in rows}
            shared_sid = len(ids) == 1
            rec_states = [delivery_by_key.get(str(r["msg_key"]), {}).get("state", "")
                          for r in rows]
            all_receipted = all(s == "sent" for s in rec_states)
            
            mergeable = bool(shared_sid and all_receipted)
            duplicates.append({
                "chat_id": c, "content_sha": __import__("hashlib").sha1(
                    text.encode("utf-8")).hexdigest()[:12], "ts": ts,
                "rows": [{"id": int(r["id"]), "msg_key": r["msg_key"]} for r in rows],
                "submit_ids": sorted(ids),
                "receipt_states": rec_states,
                "mergeable": mergeable,
                "reason": ("same-submit-and-receipt" if mergeable
                           else "same-text-or-same-second-insufficient" if not shared_sid
                           else "receipt-not-confirmed"),
            })
        out = []
        for sid, v in sorted(linked.items()):
            targets = sorted(t for t in v.pop("targets") if t)
            states = [r["state"] for r in v["receipts"]]
            v["targets"] = targets
            v["consistent_target"] = len(targets) <= 1
            v["final_state"] = ("sent" if v["segments"] and all(
                s.get("receipt_state") in ("sent", "legacy-assumed") for s in v["segments"])
                and "draft-left" not in states and "unknown" not in states
                else ("unknown" if "unknown" in states or "draft-left" in states
                      else (states[0] if states else "unlinked")))
            out.append(v)
        return {
            "read_only": True,
            "chat_id": cid,
            "views": out,
            "duplicate_candidates": duplicates,
            "mergeable_duplicates": sum(1 for d in duplicates if d["mergeable"]),
            "insufficient_identity_duplicates": sum(
                1 for d in duplicates if not d["mergeable"]),
            "orphan_segments": sum(
                1 for v in out for s in v["segments"]
                if s.get("receipt_state") == "missing-receipt"),
            "business_rows_with_send_id": sum(1 for v in out for _ in v["business"]),
        }

    def archived_outbox_message(self, msg_id: str, chat_id: str, content: str, *,
                                batch_id: str | None, origin: dict | None, sent_at: int | None = None) -> int:
        """幂等补账；重复消息键只有身份、归属、方向和全文都匹配才可复用。"""
        with self._lock:
            select = ("SELECT id,chat_id,sender,direction,msg_type,content,batch_id,dup_of "
                      "FROM messages WHERE msg_key=?")
            hit = self.conn.execute(select, (msg_id,)).fetchone()
            if hit is None:
                self.add_message(msg_key=msg_id, chat_id=chat_id, sender="self", direction="out", msg_type="文本",
                                 content=content, batch_id=batch_id, origin=origin, historical=origin is None, ts=sent_at,
                                 _join_transaction=True)
                hit = self.conn.execute(select, (msg_id,)).fetchone()
            expected = (chat_id, "self", "out", "文本", content, batch_id or "", None)
            if hit is None or (*tuple(hit)[1:6], hit["batch_id"] or "", hit["dup_of"]) != expected:
                raise ValueError("outbox archive identity conflict")
            if origin:
                from bridge import persona_v4
                target = (origin.get("profile"), origin.get("scope"))
                scope = self.conn.execute("SELECT profile,scope FROM msg_scope WHERE chat_id=? AND msg_key=?",
                                          (chat_id, msg_id)).fetchall()
                events = self.conn.execute("SELECT profile,scope,role,content FROM conversation_events "
                                           "WHERE chat_id=? AND msg_key=?", (chat_id, msg_id)).fetchall()
                if (len(scope) != 1 or tuple(scope[0]) != target or len(events) != 1
                        or tuple(events[0]) != (*target, "assistant", persona_v4.normalize_content(content))):
                    raise ValueError("outbox archive origin conflict")
            return int(hit["id"])

    def previous_outbox_delivery(self, msg_id: str) -> str:
        with self._lock:
            row = self.conn.execute("SELECT state FROM outbox_delivery WHERE msg_id=?", (msg_id,)).fetchone()
            return str(row[0]) if row else ""

    def release_outbox_attempt(self, msg_id: str, *, claim_token: str) -> None:
        """只在确认未提交且仍持有同一领取时解除尝试态。"""
        if claim_token:
            with self._lock, self.conn:
                self.conn.execute("DELETE FROM outbox_delivery WHERE msg_id=? AND state='sending' AND EXISTS "
                                  "(SELECT 1 FROM outbox_queue WHERE msg_id=? AND claim_token=?)",
                                  (msg_id, msg_id, claim_token))

    def update_task_session(self, task_id: int, session_id: str) -> None:
        """更新任务的真实 session_id（★ v2.1.2：带锁的专用方法——
        agent 线程此前绕过 Store._lock 直接 conn.execute，与主循环并发不安全）。"""
        with self._lock:
            self.conn.execute("UPDATE tasks SET session_id=? WHERE id=?",
                              (session_id, task_id))
            self.conn.commit()

    def due_outbox(self, limit: int = 5) -> list[dict[str, Any]]:
        """到期待发。

        ★ v3.1.0：只取 1 小时内的；停机两天后重启，不能把两天前的旧回复
        原样发给对方（插进新对话）。
        """
        now = int(time.time())
        with self._lock:
            rows = self.conn.execute(
                "SELECT * FROM outbox_queue WHERE next_try_at<=? AND created_at>=? "
                "ORDER BY id LIMIT ?", (now, now - 3600, limit)).fetchall()
        return [dict(r) for r in rows]

    def claim_outbox(self, limit: int = 5, ttl: int = 120) -> list[dict[str, Any]]:
        """抢占到期待发（★ v4.2.1）。返回的行已被打上 claimed_at，其他 flusher 看不到。

        `due_outbox` 只读不占；若将来出现两个 flusher（控制台手动重试 + 主循环），
        同一行可能被两边同时取出 → 重复发送。这里用一次性 UPDATE 抢占，
        `ttl` 秒后自动失效，避免进程崩溃把队列永久锁死。
        """
        now = int(time.time())
        with self._lock, self.conn:
            self.conn.execute("BEGIN IMMEDIATE")
            rows = self.conn.execute(
                "SELECT * FROM outbox_queue WHERE next_try_at<=? "
                "AND (claimed_at IS NULL OR claimed_at=0 OR claimed_at<=?) "
                "ORDER BY id LIMIT ?", (now, now - max(1, int(ttl)), max(0, limit))).fetchall()
            claimed = [dict(r, claimed_at=now, claim_token=uuid4().hex) for r in rows]
            self.conn.executemany("UPDATE outbox_queue SET claimed_at=?,claim_token=? WHERE id=?",
                                  [(now, r["claim_token"], int(r["id"])) for r in claimed])
        return claimed

    def has_earlier_outbox(self, chat_id: str, msg_id: str) -> bool:
        """同会话里是否还有**更早入队**、仍待发的行。

        ★ v6.5.17（2026-12-01 自查）：`flush_queue` 一次抢 3 条，同一会话的两条
          回复都失败入队时，第 1 条发成功后会写一条 `messages`（自增 id 变大），
          第 2 条再判"该会话其后是否已有出站"就会把**刚发的第 1 条**算成更新，
          于是把第 2 条当"过期回复"丢掉。判据应该只看队列内的先后，不看自己。
        """
        with self._lock:
            r = self.conn.execute(
                "SELECT 1 FROM outbox_queue WHERE chat_id=? AND id < "
                " (SELECT id FROM outbox_queue WHERE msg_id=?) LIMIT 1",
                (str(chat_id), str(msg_id))).fetchone()
        return bool(r)

    def release_outbox(self, msg_id: str, *, claim_token: str | None = None) -> bool:
        """解除本次领取；不会释放其他进程已经重新领取的条目。

        ★ v6.5.23 兼容：`claim_token` 缺省时只清"无令牌"的旧行（升级瞬间仍可能
          有旧格式行），有令牌的行一律不释放——宁可留一条待重试行，也不让第三方
          把别人正在投递的行抢走。新代码应始终传令牌。
        """
        with self._lock, self.conn:
            if claim_token:
                result = self._write("UPDATE outbox_queue SET claimed_at=0,claim_token='' "
                                     "WHERE msg_id=? AND claim_token=?", (msg_id, claim_token))
                return result.rowcount == 1
            result = self._write("UPDATE outbox_queue SET claimed_at=0 "
                                 "WHERE msg_id=? AND COALESCE(claim_token,'')=''", (msg_id,))
            return result.rowcount == 1

    def purge_outbox(self, max_age: int = 86400) -> int:
        """清掉超过 max_age 的待发（默认 24h），返回条数。"""
        cutoff = int(time.time()) - max_age
        with self._lock:
            cur = self.conn.execute("DELETE FROM outbox_queue WHERE created_at<?", (cutoff,))
            self.conn.commit()
            return int(cur.rowcount or 0)

    def drop_outbox(self, msg_id: str) -> None:
        with self._lock:
            self._write("DELETE FROM outbox_queue WHERE msg_id=?", (msg_id,))
            self.conn.commit()

    def outbox_stats(self) -> dict[str, Any]:
        with self._lock:
            row = self.conn.execute("SELECT COUNT(*) c FROM outbox_queue").fetchone()
        return {"pending": int(row["c"])}

    
    
    MEMORY_FIELDS = ("user_profile", "preferences", "ongoing_threads",
                     "recurring_topics", "important_dates", "open_questions")

    @classmethod
    def memory_hash(cls, d: dict) -> str:
        """只对六个语义字段取指纹。

        `updated_at` / `source_messages` 每次都变，混进去会让"同内容"被判成新版本，
        快照表会被无意义地刷满。
        """
        import hashlib as _hashlib
        core = {k: (d.get(k) or []) for k in cls.MEMORY_FIELDS}
        blob = json.dumps(core, ensure_ascii=False, sort_keys=True)
        return _hashlib.sha256(blob.encode("utf-8")).hexdigest()[:16]

    def add_memory_snapshot(self, d: dict, *, reason: str = "rebuild",
                            source_count: int = 0, source_start: int = 0,
                            source_end: int = 0) -> dict:
        """写一条记忆快照。内容与最新一条相同则不重复写（幂等）。"""
        h = self.memory_hash(d)
        payload = json.dumps(d, ensure_ascii=False, sort_keys=True)
        with self._lock:
            row = self.conn.execute(
                "SELECT id, content_hash FROM memory_snapshots ORDER BY id DESC LIMIT 1"
            ).fetchone()
            if row and row["content_hash"] == h:
                return {"id": int(row["id"]), "created": False, "reason": "same-content", "hash": h}
            prev = int(row["id"]) if row else None
            cur = self.conn.execute(
                "INSERT INTO memory_snapshots(ts,content_hash,source_count,source_start,"
                "source_end,supersedes,reason,payload) VALUES(?,?,?,?,?,?,?,?)",
                (int(time.time()), h, int(source_count or 0), int(source_start or 0),
                 int(source_end or 0), prev, reason, payload))
            self.conn.commit()
            return {"id": int(cur.lastrowid), "created": True, "supersedes": prev, "hash": h}

    def list_memory_snapshots(self, limit: int = 20) -> list[dict]:
        """最新在前；只回摘要，不回整段 payload。"""
        with self._lock:
            rows = self.conn.execute(
                "SELECT id, ts, content_hash, source_count, supersedes, reason, payload"
                " FROM memory_snapshots ORDER BY id DESC LIMIT ?", (max(1, int(limit)),)
            ).fetchall()
        out = []
        for r in rows:
            try:
                p = json.loads(r["payload"])
            except Exception:  
                p = {}
            out.append({"id": r["id"], "ts": r["ts"], "hash": r["content_hash"],
                        "source_count": r["source_count"], "supersedes": r["supersedes"],
                        "reason": r["reason"],
                        "counts": {k: len(p.get(k) or []) for k in self.MEMORY_FIELDS}})
        return out

    def get_memory_snapshot(self, snap_id: int) -> dict | None:
        with self._lock:
            r = self.conn.execute("SELECT * FROM memory_snapshots WHERE id=?",
                                  (int(snap_id),)).fetchone()
        if not r:
            return None
        try:
            p = json.loads(r["payload"])
        except Exception:  
            p = {}
        return {"id": r["id"], "ts": r["ts"], "hash": r["content_hash"],
                "source_count": r["source_count"], "supersedes": r["supersedes"],
                "reason": r["reason"], "payload": p}

    def count_memory_snapshots(self) -> int:
        with self._lock:
            return int(self.conn.execute(
                "SELECT COUNT(*) FROM memory_snapshots").fetchone()[0])

    def audit(self, action: str, detail: str) -> None:
        
        if action in ("msg_out_dedup", "msg_key_collision"):
            return
        with self._lock:
            self.conn.execute("INSERT INTO audit(action,detail,ts) VALUES(?,?,?)",
                              (action, detail, int(time.time())))
            self.conn.commit()

    def reserve_activity(self, namespace: str, key: str, now: int, *, cooldown: int,
                         limit: int, bypass_cooldown: bool = False, counted: bool = True) -> tuple[str, str]:
        """Atomically reserve one key and one slot in the rolling activity budget."""
        token = uuid4().hex
        with self._lock, self.conn:
            self.conn.execute("BEGIN IMMEDIATE")
            self.conn.execute("UPDATE activity_receipts SET status='unknown',ts=expires,expires=expires+?"
                              " WHERE namespace=? AND status='sending' AND expires<=?",
                              (max(3600, cooldown), namespace, now))
            self.conn.execute("DELETE FROM activity_receipts WHERE namespace=? AND status!='sending'"
                              " AND expires<=? AND ts<=?", (namespace, now, now - 3600))
            if self.conn.execute(
                    "SELECT 1 FROM activity_receipts WHERE namespace=? AND event_key=? AND"
                    " (status='sending' OR (status='unknown' AND expires>?) OR (?=0 AND expires>?)) LIMIT 1",
                    (namespace, key, now, int(bypass_cooldown), now)).fetchone():
                return "", "deduped"
            if counted and self.conn.execute(
                    "SELECT count(*) FROM activity_receipts WHERE namespace=? AND"
                    " (status='sending' OR (status IN ('confirmed','unknown') AND ts>?))",
                    (namespace, now - 3600)).fetchone()[0] >= limit:
                return "", "budget"
            self.conn.execute("INSERT INTO activity_receipts VALUES(?,?,?,'sending',?,?)",
                              (namespace, key, token, now, now + 300))
            return token, ""

    def settle_activity(self, token: str, now: int, *, outcome: str, cooldown: int,
                        audit: tuple[str, str] | None = None, report_id: int = 0) -> bool:
        if outcome not in ("confirmed", "failed", "unknown", "quiet"):
            raise ValueError("Invalid activity outcome")
        with self._lock, self.conn:
            if outcome == "failed":
                cur = self.conn.execute("DELETE FROM activity_receipts WHERE token=? AND status='sending'",
                                        (token,))
            else:
                cur = self.conn.execute("UPDATE activity_receipts SET status=?,ts=?,expires=?"
                                        " WHERE token=? AND status='sending'",
                                        (outcome, now, now + cooldown, token))
            if not cur.rowcount:
                return False
            if report_id and outcome == "confirmed":
                self.conn.execute("UPDATE owner_reports SET notified=1 WHERE id=?", (report_id,))
            if audit:
                self.conn.execute("INSERT INTO audit(action,detail,ts) VALUES(?,?,?)", (*audit, now))
            return True

    def compact_audit(self, keep_days: int = 30, max_rows: int = 20000) -> int:
        """清理审计噪声，防 6 万行回填日志拖慢控制台/备份。"""
        now = int(time.time())
        removed = 0
        with self._lock:
            cur = self.conn.execute(
                "DELETE FROM audit WHERE action IN ('msg_out_dedup','msg_key_collision')"
                " AND ts<?", (now - 86400,))
            removed += int(cur.rowcount or 0)
            cur = self.conn.execute("DELETE FROM audit WHERE ts<?",
                                    (now - max(1, keep_days) * 86400,))
            removed += int(cur.rowcount or 0)
            n = self.conn.execute("SELECT COUNT(*) c FROM audit").fetchone()["c"]
            if n > max_rows:
                cur = self.conn.execute(
                    "DELETE FROM audit WHERE id IN (SELECT id FROM audit ORDER BY id LIMIT ?)",
                    (int(n - max_rows),))
                removed += int(cur.rowcount or 0)
            self.conn.commit()
        return removed

    def append_content(self, msg_key: str, extra: str, *, fts: bool = True) -> bool:
        """把转写文本追加到消息正文，并同步全文索引（2026-12-09）。

        非文字内容（图片/文件/链接）入库时只存 XML，召回与摘要都读不到内容；
        这里把转写结果追加进 content，历史/检索/摘要即可复用，原文件丢失也不影响。
        """
        key = str(msg_key or "").strip()
        add = str(extra or "").strip()
        if not key or not add:
            return False
        with self._lock:
            row = self.conn.execute(
                "SELECT chat_id, ts, content FROM messages WHERE msg_key=? LIMIT 1",
                (key,)).fetchone()
            if not row:
                return False
            cid, ts, content = row[0], int(row[1] or 0), str(row[2] or "")
            if add in content:
                return False
            new = (content + ("\n" if content else "") + add)[:20000]
            
            
            try:
                self.conn.execute("UPDATE messages SET content=? WHERE msg_key=?", (new, key))
                if fts:
                    self.conn.execute("DELETE FROM messages_fts WHERE msg_key=?", (key,))
                    self.conn.execute(
                        "INSERT INTO messages_fts(content,chat_id,msg_key,ts) VALUES(?,?,?,?)",
                        (new, cid, key, ts))
                self.conn.commit()
            except Exception:  
                self.conn.rollback()
                return False
        return True

    def set_media_path(self, msg_key: str, path: str) -> bool:
        """把媒体文件路径回写到消息行（★ v3.0.3 媒体落盘）。

        为什么需要：媒体下载发生在"轮处理"阶段，而消息行在更早的入库阶段就写好了，
        当时还没有文件路径 —— 结果库里 media_path 一直是空，换机/清缓存后媒体等于丢了。
        """
        if not msg_key or not path:
            return False
        with self._lock:
            
            
            
            row = self.conn.execute(
                "SELECT media_path FROM messages WHERE msg_key=?", (str(msg_key),)).fetchone()
            if row is None:
                return False
            old = str(row[0] or "")
            new = str(path)
            
            
            try:
                import os as _os
                if not _os.path.exists(new):
                    return False
            except Exception:  
                return False
            if old and old != new:
                try:
                    import os as _os
                    if _os.path.exists(old) and _os.path.exists(new) \
                            and _os.path.getsize(new) <= _os.path.getsize(old):
                        return False
                except Exception:  
                    pass
            cur = self.conn.execute(
                "UPDATE messages SET media_path=? WHERE msg_key=?", (new, str(msg_key)))
            self.conn.commit()
            return cur.rowcount > 0

    
    def ledger_all(self) -> list[dict]:
        with self._lock:
            rows = self.conn.execute(
                "SELECT topic_id,source,anchor,first_seen,last_asked,asked_count,status "
                "FROM topic_ledger").fetchall()
        return [{"topic_id": r[0], "source": r[1], "anchor": r[2], "first_seen": r[3],
                 "last_asked": r[4], "asked_count": r[5], "status": r[6]} for r in rows]

    def ledger_mark(self, topic_id: str, source: str, anchor: str = "") -> None:
        now = int(time.time())
        with self._lock:
            self.conn.execute(
                "INSERT INTO topic_ledger(topic_id,source,anchor,first_seen,last_asked,"
                "asked_count,status) VALUES(?,?,?,?,?,1,'asked') "
                "ON CONFLICT(topic_id) DO UPDATE SET last_asked=excluded.last_asked,"
                "asked_count=topic_ledger.asked_count+1,status='asked'",
                (str(topic_id), str(source), str(anchor)[:300], now, now))
            self.conn.commit()

    def ledger_answered(self, topic_id: str) -> None:
        with self._lock:
            self.conn.execute(
                "UPDATE topic_ledger SET status='answered', last_asked=? WHERE topic_id=?",
                (int(time.time()), str(topic_id)))
            self.conn.commit()

    def ledger_recent(self, n: int = 5) -> list[dict]:
        with self._lock:
            rows = self.conn.execute(
                "SELECT topic_id,source,anchor,last_asked FROM topic_ledger "
                "WHERE last_asked IS NOT NULL ORDER BY last_asked DESC LIMIT ?",
                (int(n),)).fetchall()
        return [{"topic_id": r[0], "source": r[1], "anchor": r[2], "last_asked": r[3]}
                for r in rows]

    
    def rollup_months(self) -> list[dict]:
        """按月统计消息量（只统计未重复的消息），写入/更新 months 表。

        为什么要有这一层：全量原文留在 messages + FTS，月度表只是**索引**——
        查"去年三月聊了什么"不用扫全表；摘要可后续补，不覆盖已有摘要。
        """
        with self._lock:
            rows = self.conn.execute(
                "SELECT substr(strftime('%Y-%m', ts, 'unixepoch', 'localtime'),1,7) AS m,"
                "       count(*), min(ts), max(ts) "
                "FROM messages WHERE dup_of IS NULL GROUP BY m ORDER BY m").fetchall()
            out = []
            for m, n, f, l in rows:
                if not m:
                    continue
                self.conn.execute(
                    "INSERT INTO months(month,msg_count,first_ts,last_ts) VALUES(?,?,?,?) "
                    "ON CONFLICT(month) DO UPDATE SET msg_count=excluded.msg_count,"
                    "first_ts=excluded.first_ts,last_ts=excluded.last_ts",
                    (m, int(n), int(f), int(l)))
                out.append({"month": m, "count": int(n), "first": int(f), "last": int(l)})
            self.conn.commit()
        return out

    def list_months(self) -> list[dict]:
        with self._lock:
            rows = self.conn.execute(
                "SELECT month,msg_count,first_ts,last_ts,summary FROM months "
                "ORDER BY month DESC").fetchall()
        return [{"month": r[0], "count": r[1], "first": r[2], "last": r[3],
                 "summary": r[4]} for r in rows]

    def set_month_summary(self, month: str, summary: str) -> None:
        with self._lock:
            self.conn.execute(
                "INSERT INTO months(month,summary,summary_ts) VALUES(?,?,?) "
                "ON CONFLICT(month) DO UPDATE SET summary=excluded.summary,"
                "summary_ts=excluded.summary_ts",
                (month, str(summary)[:2000], int(time.time())))
            self.conn.commit()

    
    def add_reminder(self, chat_id: str, due_ts: int, text: str,
                     repeat_rule: str = "") -> int:
        """建一条提醒。repeat_rule='daily' 表示每天同一时刻重复（v6.5.11）。"""
        with self._lock:
            cur = self.conn.execute(
                "INSERT INTO reminders(chat_id,due_ts,text,created_ts,status,repeat_rule) "
                "VALUES(?,?,?,?,'pending',?)",
                (str(chat_id), int(due_ts), str(text)[:200], int(time.time()),
                 str(repeat_rule or "")[:20]))
            self.conn.commit()
            return int(cur.lastrowid)

    @staticmethod
    def _read_context(value) -> dict:
        try:
            decoded = json.loads(value or "{}")
            return decoded if isinstance(decoded, dict) else {}
        except (ValueError, TypeError):
            return {}

    def reminder_candidates(self, chat_id: str) -> list[dict]:
        with self._lock:
            rows = self.conn.execute(
                "SELECT id,text,due_ts,repeat_rule,identity_json FROM reminders "
                "WHERE chat_id=? AND status='pending' ORDER BY due_ts,id", (chat_id,)).fetchall()
        return [{**dict(row), "identity": self._read_context(row["identity_json"])} for row in rows]

    def update_reminder_request(self, chat_id: str, source_key: str, action: str, *,
                                target_id: int | None = None, due_ts: int | None = None,
                                text: str = "", repeat_rule: str = "", identity=None) -> tuple[int, str]:
        """按已核实的 ID 修改；事件幂等键与实际写入在同一事务。"""
        if action not in ("add", "modify", "cancel"):
            return 0, "invalid_action"
        if not chat_id or not source_key or (action != "cancel" and (not due_ts or due_ts <= int(time.time()))):
            return 0, "invalid_fields"
        with self._lock, self.conn:
            self.conn.execute("BEGIN IMMEDIATE")
            old = self.conn.execute("SELECT reminder_id FROM reminder_operations WHERE chat_id=? AND source_key=?",
                                    (chat_id, source_key)).fetchone()
            if old:
                return int(old[0]), "replayed"
            if action == "add":
                cur = self.conn.execute(
                    "INSERT INTO reminders(chat_id,due_ts,text,created_ts,status,repeat_rule,identity_json)"
                    " VALUES(?,?,?,?,'pending',?,?)",
                    (chat_id, int(due_ts), str(text)[:200], int(time.time()), repeat_rule,
                     json.dumps(identity or {}, ensure_ascii=False)))
                target = int(cur.lastrowid)
            else:
                if type(target_id) is not int or target_id <= 0:
                    return 0, "not_unique"
                target = target_id
                values = (target, chat_id)
                if action == "cancel":
                    cur = self.conn.execute(
                        "UPDATE reminders SET status='cancelled' WHERE id=? AND chat_id=? AND status='pending'", values)
                else:
                    cur = self.conn.execute(
                        "UPDATE reminders SET due_ts=?,retry_ts=0,fail_count=0,claim_token='',claim_until=0 "
                        "WHERE id=? AND chat_id=? AND status='pending'", (int(due_ts), *values))
                if not cur.rowcount:
                    return 0, "not_pending"
            self.conn.execute("INSERT INTO reminder_operations(chat_id,source_key,reminder_id,action,created_at) "
                              "VALUES(?,?,?,?,?)", (chat_id, source_key, target, action, int(time.time())))
        return target, action

    def normalize_reminder_states(self) -> int:
        """把非调度器认可的状态归一。

        2026-12-07 实测：手工把 daily 提醒改成 status='active' 后，调度器只查
        status='pending'，该提醒连续两天不触发（12-06/12-07 都没收到早间新闻）。
        这里把 active 收编为 pending，幂等。
        """
        with self._lock, self.conn:
            cur = self.conn.execute("UPDATE reminders SET status='pending' WHERE status='active'")
            return cur.rowcount


    def update_reminder_chat(self, rid: int, chat_id: str) -> None:
        """把一条提醒改投到另一个会话（2026-12-09 修正错挂归属用）。"""
        with self._lock:
            self.conn.execute("UPDATE reminders SET chat_id=? WHERE id=?",
                              (str(chat_id), int(rid)))
            self.conn.commit()

    def due_reminders(self, now_ts: int, limit: int = 10) -> list[dict]:
        """到点且不在退避期内的提醒。

        ★ v6.5.14（P1-02）：`retry_ts` 是失败退避的下次尝试时间；不设它，
          每次轮询都会把同一条失败提醒再试一遍（实测两轮连试）。
        """
        with self._lock:
            rows = self.conn.execute(
                "SELECT id,chat_id,due_ts,text,repeat_rule,fail_count,identity_json FROM reminders "
                "WHERE status='pending' AND due_ts<=? "
                " AND COALESCE(retry_ts,0)<=? AND claim_until BETWEEN 0 AND ? "
                "ORDER BY due_ts,id LIMIT ?",
                (int(now_ts), int(now_ts), int(now_ts), int(limit))).fetchall()
        return [{"id": r[0], "chat_id": r[1], "due_ts": r[2], "text": r[3],
                 "repeat_rule": (r[4] or ""), "fail_count": int(r[5] or 0),
                 "identity": self._read_context(r[6])} for r in rows]

    def claim_reminder(self, rid: int, *, due_ts: int, now_ts: int) -> str:
        token = uuid4().hex
        with self._lock, self.conn:
            cur = self.conn.execute(
                "UPDATE reminders SET claim_token=?,claim_until=? WHERE id=? AND status='pending'"
                " AND due_ts=? AND due_ts<=? AND COALESCE(retry_ts,0)<=? AND claim_until BETWEEN 0 AND ?",
                (token, now_ts + REMINDER_CLAIM_SECONDS, rid, due_ts, now_ts, now_ts, now_ts))
            return token if cur.rowcount else ""

    def begin_reminder_submission(self, rid: int, *, due_ts: int, token: str, now_ts: int) -> bool:
        with self._lock, self.conn:
            cur = self.conn.execute(
                "UPDATE reminders SET claim_until=? WHERE id=? AND status='pending'"
                " AND due_ts=? AND claim_token=? AND claim_until>?",
                (-(now_ts + REMINDER_CLAIM_SECONDS), rid, due_ts, token, now_ts))
            return bool(cur.rowcount)

    def defer_reminder(self, rid: int, *, due_ts: int, token: str, now_ts: int, reason: str) -> int:
        """持久推进一次退避并写入同一事务的审计，返回延时或 0（领取已失效）。"""
        with self._lock, self.conn:
            self.conn.execute("BEGIN IMMEDIATE")
            row = self.conn.execute(
                "SELECT COALESCE(fail_count,0) FROM reminders WHERE id=? AND status='pending'"
                " AND due_ts=? AND claim_token=? AND (claim_until>? OR claim_until<0)",
                (rid, due_ts, token, now_ts)).fetchone()
            if not row:
                return 0
            failures = max(0, row[0])
            _rs = str(reason or "")
            _transient = _rs.startswith(("defer:", "window")) or "window-hidden" in _rs
            if _transient:
                # R17：用户忙碌/窗口临时隐藏是可瞬时可恢复态——5 秒后重试，不计失败次数
                delay = 5
                self.conn.execute(
                    "UPDATE reminders SET retry_ts=?,claim_token='',claim_until=0 WHERE id=?",
                    (now_ts + delay, rid))
                self.conn.execute("INSERT INTO audit(action,detail,ts) VALUES('reminder_deferred',?,?)",
                                  (f"id={rid} next+{delay}s reason={_rs[:60]}", now_ts))
                return delay
            delay = min(21600, 60 * 2 ** min(9, failures))
            self.conn.execute(
                "UPDATE reminders SET retry_ts=?,fail_count=?,claim_token='',claim_until=0 WHERE id=?",
                (now_ts + delay, failures + 1, rid))
            self.conn.execute("INSERT INTO audit(action,detail,ts) VALUES('reminder_retry',?,?)",
                              (f"id={rid} fail={failures + 1} next+{delay}s reason={reason[:60]}", now_ts))
            return delay

    @staticmethod
    def _next_reminder_due(due_ts: int, now_ts: int, rule: str) -> int:
        from datetime import datetime, timedelta

        base, now = datetime.fromtimestamp(due_ts), datetime.fromtimestamp(now_ts)
        nxt = base + timedelta(days=max(0, (now.date() - base.date()).days))
        if nxt <= now:
            nxt += timedelta(days=1)
        while rule == "weekdays" and nxt.weekday() >= 5:
            nxt += timedelta(days=1)
        return int(nxt.timestamp())

    def settle_reminder(self, rid: int, *, due_ts: int, token: str, now_ts: int,
                        outcome: str, expired: bool = False) -> bool:
        actions = {"confirmed": "reminder_sent", "unknown": "reminder_delivery_unknown",
                   "dry_run": "reminder_dryrun", "cancelled": "reminder_cancelled",
                   "disabled": "reminder_disabled"}
        action = actions[outcome]
        with self._lock, self.conn:
            self.conn.execute("BEGIN IMMEDIATE")
            row = self.conn.execute(
                "SELECT repeat_rule,claim_until FROM reminders WHERE id=? AND status='pending'"
                " AND due_ts=? AND claim_token=?", (rid, due_ts, token)).fetchone()
            if not row:
                return False
            rule, claim_until = row
            if expired and not -now_ts <= claim_until < 0:
                return False
            if outcome in ("confirmed", "unknown", "dry_run") and claim_until >= 0:
                return False
            status = "pending"
            next_ts = due_ts
            if outcome in ("confirmed", "unknown"):
                if rule in ("daily", "weekdays"):
                    next_ts = self._next_reminder_due(due_ts, now_ts, rule)
                else:
                    status = "sent" if outcome == "confirmed" else "unknown"
                self.conn.execute("UPDATE reminders SET retry_ts=0,fail_count=0 WHERE id=?", (rid,))
            elif outcome == "cancelled":
                status = "cancelled"
            self.conn.execute(
                "UPDATE reminders SET status=?,due_ts=?,claim_token='',claim_until=0,"
                " sent_ts=COALESCE(?,sent_ts) WHERE id=?",
                (status, next_ts, now_ts if outcome == "confirmed" else None, rid))
            self.conn.execute("INSERT INTO audit(action,detail,ts) VALUES(?,?,?)",
                              (action, f"id={rid} due={due_ts} next={next_ts}", now_ts))
            return True

    def expire_reminder_submissions(self, now_ts: int) -> None:
        with self._lock:
            rows = self.conn.execute(
                "SELECT id,due_ts,claim_token FROM reminders WHERE status='pending'"
                " AND claim_until>=? AND claim_until<0", (-now_ts,)).fetchall()
        for rid, due_ts, token in rows:
            self.settle_reminder(rid, due_ts=due_ts, token=token, now_ts=now_ts,
                                 outcome="unknown", expired=True)

    def bump_reminder_retry(self, rid: int, next_try_ts: int) -> int:
        """提醒发送失败：记一次失败并退避到 `next_try_ts`，返回累计失败次数。

        只改 `retry_ts`/`fail_count`，**不动 due_ts** —— due_ts 是这条提醒的
        语义时刻（每天 8:00），退避不能让它漂移。
        """
        with self._lock:
            self.conn.execute(
                "UPDATE reminders SET retry_ts=?, fail_count=COALESCE(fail_count,0)+1 "
                "WHERE id=?", (int(next_try_ts), int(rid)))
            self.conn.commit()
            r = self.conn.execute(
                "SELECT COALESCE(fail_count,0) FROM reminders WHERE id=?",
                (int(rid),)).fetchone()
        return int(r[0] or 0) if r else 0

    def clear_reminder_retry(self, rid: int) -> None:
        with self._lock:
            self.conn.execute(
                "UPDATE reminders SET retry_ts=0, fail_count=0 WHERE id=?", (int(rid),))
            self.conn.commit()

    def advance_reminder(self, rid: int, next_ts: int) -> None:
        """周期提醒发出去之后，把它推到下一次（保持 pending）。

        ★ v6.5.11：不能走 mark_reminder_sent——那会把 status 改成 sent，
          第二天再也不会响。这里只改 due_ts，并记 sent_ts 供审计。
        """
        with self._lock:
            self.conn.execute(
                "UPDATE reminders SET due_ts=?, sent_ts=?, retry_ts=0, fail_count=0"
                " WHERE id=? AND status='pending'",
                (int(next_ts), int(time.time()), int(rid)))
            self.conn.commit()

    def mark_reminder_sent(self, rid: int) -> None:
        with self._lock:
            self.conn.execute(
                "UPDATE reminders SET status='sent', sent_ts=? WHERE id=? AND status='pending'",
                (int(time.time()), int(rid)))
            self.conn.commit()

    def add_promise(self, chat_id: str, due_ts: int, what: str, *,
                    source_key: str = "", origin: dict | None = None) -> int:
        resolver = getattr(self, "_message_origin", None)
        snapshot = origin or current_processing_origin(chat_id) or (resolver(chat_id) if resolver else {})
        context = {"source": source_key, "origin": snapshot}
        with self._lock, self.conn:
            self.conn.execute("BEGIN IMMEDIATE")
            if source_key:
                rows = self.conn.execute("SELECT id,context_json FROM promises WHERE chat_id=?", (chat_id,))
                for row in rows:
                    if self._read_context(row[1]).get("source") == source_key:
                        return int(row[0])
            cur = self.conn.execute(
                "INSERT INTO promises(chat_id,due_ts,what,status,created_ts,context_json)"
                " VALUES(?,?,?,'pending',?,?)",
                (chat_id, int(due_ts), str(what)[:160], int(time.time()), json.dumps(context, ensure_ascii=False)))
            return int(cur.lastrowid)

    def due_promises(self, now_ts: int, limit: int = 5) -> list[dict]:
        with self._lock:
            rows = self.conn.execute(
                "SELECT id,chat_id,due_ts,what,attempts,context_json FROM promises"
                " WHERE status='pending' AND due_ts<=? AND COALESCE(retry_ts,0)<=? ORDER BY due_ts,id LIMIT ?",
                (int(now_ts), int(now_ts), int(limit))).fetchall()
        return [{**dict(row), "context": self._read_context(row["context_json"])} for row in rows]

    def expire_promises(self, now_ts: int) -> tuple[int, int]:
        with self._lock, self.conn:
            interrupted = self.conn.execute("UPDATE promises SET status='unknown' WHERE status='sending' AND claimed_ts<=?",
                                            (int(now_ts) - PROMISE_CLAIM_SECONDS,)).rowcount
            expired = self.conn.execute("UPDATE promises SET status='expired' WHERE status='pending' AND due_ts<?",
                                        (int(now_ts) - PROMISE_WINDOW_SECONDS,)).rowcount
        return int(expired), int(interrupted)

    def claim_promise(self, pid: int, now_ts: int) -> bool:
        with self._lock, self.conn:
            result = self.conn.execute(
                "UPDATE promises SET status='sending',claimed_ts=? WHERE id=? AND status='pending'"
                " AND due_ts BETWEEN ? AND ? AND COALESCE(retry_ts,0)<=?",
                (int(now_ts), int(pid), int(now_ts) - PROMISE_WINDOW_SECONDS, int(now_ts), int(now_ts)))
            return bool(result.rowcount)

    def finish_promise(self, pid: int, outcome: str, *, delay: int = 0) -> bool:
        if outcome not in ("sent", "pending", "unknown", "cancelled"):
            raise ValueError("承诺结果非法")
        now = int(time.time())
        with self._lock, self.conn:
            result = self.conn.execute(
                "UPDATE promises SET status=?,sent_ts=?,retry_ts=?,claimed_ts=0,"
                "attempts=COALESCE(attempts,0)+? WHERE id=? AND status='sending'",
                (outcome, now if outcome == "sent" else None, now + int(delay) if outcome == "pending" else 0,
                 int(bool(delay)), int(pid)))
            return bool(result.rowcount)

    def mark_promise_sent(self, pid: int) -> None:
        self.finish_promise(pid, "sent")

    def hold_unconfirmed_reminder(self, rid: int) -> None:
        """本次提交结果未知时，单次不重试；周期只推进下一次，不记成功回执。"""
        from datetime import datetime, timedelta

        with self._lock, self.conn:
            row = self.conn.execute("SELECT due_ts,repeat_rule FROM reminders WHERE id=? AND status='pending'",
                                    (int(rid),)).fetchone()
            if not row:
                return
            if row[1] == "daily":
                base, now = datetime.fromtimestamp(row[0]), datetime.now()
                nxt = base + timedelta(days=max(0, (now.date() - base.date()).days))
                if nxt <= now:
                    nxt += timedelta(days=1)
                self.conn.execute("UPDATE reminders SET due_ts=?,retry_ts=0,fail_count=0 WHERE id=?",
                                  (int(nxt.timestamp()), int(rid)))
            else:
                self.conn.execute("UPDATE reminders SET status='unknown' WHERE id=?", (int(rid),))

    def cancel_reminder(self, rid: int, reason: str = "") -> bool:
        """取消一条待发提醒（只改 status，不删行）。返回是否真的改了。

        ★ v6.5.16（2026-11-30 实录）：用户说「天气预报改到 6 点」，系统新建了 6 点那条，
          却没取消原来的 8 点 —— 从第二天起他每天收两遍天气。改时间＝替换，不是追加。
        """
        with self._lock:
            cur = self.conn.execute(
                "UPDATE reminders SET status='cancelled' WHERE id=? AND status='pending'",
                (int(rid),))
            self.conn.commit()
            n = int(cur.rowcount or 0)
        if n:
            self.audit("reminder_cancelled", f"id={rid} {reason[:60]}")
        return bool(n)

    def pending_daily_reminders(self, chat_id: str) -> list[dict]:
        with self._lock:
            rows = self.conn.execute(
                "SELECT id,text,due_ts FROM reminders WHERE chat_id=? AND status='pending'"
                " AND repeat_rule='daily'", (str(chat_id),)).fetchall()
        return [{"id": r[0], "text": r[1], "due_ts": r[2]} for r in rows]

    def list_reminders(self, chat_id: str = "", limit: int = 20) -> list[dict]:
        q = ("SELECT id,chat_id,due_ts,text,status FROM reminders "
             + ("WHERE chat_id=? " if chat_id else "")
             + "ORDER BY due_ts DESC LIMIT ?")
        args = ((str(chat_id), int(limit)) if chat_id else (int(limit),))
        with self._lock:
            rows = self.conn.execute(q, args).fetchall()
        return [{"id": r[0], "chat_id": r[1], "due_ts": r[2], "text": r[3],
                 "status": r[4]} for r in rows]

    
    def add_group_reminder(self, chat_id: str, time_hm: str, text: str) -> int:
        with self._lock:
            cur = self.conn.execute(
                "INSERT INTO group_reminders(chat_id,time_hm,text,enabled,last_sent_day,created_ts)"
                " VALUES(?,?,?,1,'',?)",
                (str(chat_id), str(time_hm), str(text)[:200], int(time.time())))
            self.conn.commit()
            return int(cur.lastrowid)

    def list_group_reminders(self, chat_id: str = "", limit: int = 50) -> list[dict]:
        q = ("SELECT id,chat_id,time_hm,text,enabled,last_sent_day,created_ts"
             " FROM group_reminders "
             + ("WHERE chat_id=? " if chat_id else "")
             + "ORDER BY time_hm,id LIMIT ?")
        args = ((str(chat_id), int(limit)) if chat_id else (int(limit),))
        with self._lock:
            rows = self.conn.execute(q, args).fetchall()
        return [{"id": r["id"], "chat_id": r["chat_id"], "time_hm": r["time_hm"],
                 "text": r["text"], "enabled": bool(r["enabled"]),
                 "last_sent_day": r["last_sent_day"], "created_ts": r["created_ts"]}
                for r in rows]

    def due_group_reminders(self, time_hm: str, day: str) -> list[dict]:
        with self._lock:
            rows = self.conn.execute(
                "SELECT id,chat_id,time_hm,text FROM group_reminders"
                " WHERE enabled=1 AND time_hm=? AND (last_sent_day IS NULL OR last_sent_day<>?)"
                " ORDER BY id", (str(time_hm), str(day))).fetchall()
        return [{"id": r["id"], "chat_id": r["chat_id"], "time_hm": r["time_hm"],
                 "text": r["text"]} for r in rows]

    def due_group_reminders_window(self, now_ts: float | None = None,
                                   grace_minutes: int = 360) -> list[dict]:
        """到点且仍在补发窗口内的群提醒（v6.5.7）。

        为什么需要：原实现按"当前分钟精确匹配 HH:MM"，服务只要在 21:00 那一分钟
        没跑（重启/停机/守护等待），当天就永远不发。实测：2026-11-24 服务从 19:30
        停到次日 00:40，某客户群 21:00 的提醒直接丢失。

        现在：到点后 `grace_minutes` 内都算"待发"，恢复后会补；跨天也算
        （00:30 仍能补昨晚 21:00 的）。`last_sent_day` 保证一天只发一次。
        """
        now = float(now_ts if now_ts is not None else time.time())
        grace = max(0, int(grace_minutes)) * 60
        with self._lock:
            rows = self.conn.execute(
                "SELECT id,chat_id,time_hm,text,last_sent_day FROM group_reminders"
                " WHERE enabled=1 ORDER BY id").fetchall()
        out: list[dict] = []
        for r in rows:
            hm = str(r["time_hm"] or "")
            if len(hm) != 5 or ":" not in hm:
                continue
            try:
                hh, mm = [int(x) for x in hm.split(":")]
            except Exception:  
                continue
            for off in (0, 1):      
                lt = time.localtime(now - 86400 * off)
                day = time.strftime("%Y-%m-%d", lt)
                try:
                    sched = time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday,
                                         hh, mm, 0, 0, 0, -1))
                except Exception:  
                    continue
                delta = now - sched
                if 0 <= delta <= grace and str(r["last_sent_day"] or "") != day:
                    out.append({"id": r["id"], "chat_id": r["chat_id"],
                                "time_hm": hm, "text": r["text"],
                                "due_day": day, "late_minutes": int(delta // 60)})
                    break
        return out

    def mark_group_reminder_sent(self, rid: int, day: str, *,
                                 time_hm: str = "") -> bool:
        """原子预占当天名额：仅当尚未按当天发出才抢到，返回 True 表示本 worker 独占。

        ★ F-001（2026-12-11）：原实现无条件 UPDATE 且无返回值，进程内 RLock 挡不住
        跨进程并发——两 tick 都读到 due、都 mark、都发（12-10 夜间连发 20 次）。
        这里用 DB 行级条件 UPDATE 做唯一 claim：WHERE 排除已占用的当天，rowcount
        决定归属，无需跨进程锁。调用方必须检查返回值，未抢到则不发。
        CO-R7-004：同一条原子 UPDATE 追加 enabled=1（读取后停用不得再发）与可选
        计划版本 time_hm（读取后改点不得按旧文本误发）。
        """
        with self._lock:
            hm = str(time_hm or "").strip()
            if hm:
                cur = self.conn.execute(
                    "UPDATE group_reminders SET last_sent_day=? "
                    "WHERE id=? AND COALESCE(last_sent_day,'') != ? "
                    "AND enabled=1 AND time_hm=?",
                    (str(day), int(rid), str(day), hm))
            else:
                cur = self.conn.execute(
                    "UPDATE group_reminders SET last_sent_day=? "
                    "WHERE id=? AND COALESCE(last_sent_day,'') != ? AND enabled=1",
                    (str(day), int(rid), str(day)))
            self.conn.commit()
            return bool(cur.rowcount > 0)

    def unmark_group_reminder_sent(self, rid: int, day: str = "") -> bool:
        """回滚**自己那一日**的预占（★ F-001/F-207）。

        F-207：必须带 claim 的 day。旧 worker 在跨日后延迟回滚时，若不带 day
        会把新 worker 刚抢到的 day 清空，导致同一提醒再次发出。
        只在"确信没有提交出去"时调用；unknown 绝不调用。
        """
        with self._lock:
            if day:
                cur = self.conn.execute(
                    "UPDATE group_reminders SET last_sent_day='' "
                    "WHERE id=? AND last_sent_day=?", (int(rid), str(day)))
            else:
                
                cur = self.conn.execute(
                    "UPDATE group_reminders SET last_sent_day='' "
                    "WHERE id=? AND COALESCE(last_sent_day,'')=''", (int(rid),))
            self.conn.commit()
            return bool(cur.rowcount > 0)

    def delete_group_reminder(self, rid: int) -> bool:
        with self._lock:
            cur = self.conn.execute("DELETE FROM group_reminders WHERE id=?", (int(rid),))
            self.conn.commit()
            return bool(cur.rowcount)

    def toggle_group_reminder(self, rid: int, enabled: bool) -> bool:
        with self._lock:
            cur = self.conn.execute("UPDATE group_reminders SET enabled=? WHERE id=?",
                                    (1 if enabled else 0, int(rid)))
            self.conn.commit()
            return bool(cur.rowcount)

    def prune_audit(self, keep_days: int = 180, dry_run: bool = False) -> int:
        """★ v2.3.1 P2-8：审计日志按保留期清理（年化 8 万+行，原无轮转）。

        messages 永久保留原则不变；仅清理 audit。返回删除行数。
        ★ v4.1.0：默认 90→180 天（所有者要求"留半年"）；dry_run 只数不删。
        """
        cutoff = int(time.time()) - int(keep_days) * 86400
        with self._lock:
            try:
                if dry_run:
                    row = self.conn.execute(
                        "SELECT COUNT(*) c FROM audit WHERE ts < ?", (cutoff,)).fetchone()
                    return int(row["c"] if row else 0)
                cur = self._write("DELETE FROM audit WHERE ts < ?", (cutoff,))
                self.conn.commit()
                return int(cur.rowcount or 0)
            except sqlite3.OperationalError:
                return 0

    def stats(self) -> dict[str, Any]:
        with self._lock:
            m = self.conn.execute("SELECT COUNT(*) c FROM messages").fetchone()["c"]
            t = self.conn.execute("SELECT COUNT(*) c FROM tasks").fetchone()["c"]
            p = self.conn.execute("SELECT COUNT(*) c FROM proactive_log").fetchone()["c"]
        return {"messages": m, "tasks": t, "proactive": p}

    def close(self) -> None:
        with self._lock:
            self.conn.close()
