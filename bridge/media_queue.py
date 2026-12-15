# -*- coding: utf-8 -*-
"""bridge/media_queue.py — 转写任务的持久状态（F-042）

复用现有 SQLite Store 的连接与锁，只增加一张任务表 enrich_tasks：
  · 唯一键 (chat_id, msg_key, asset_version)：同键并发只落一项；
  · 状态 pending / running / done / empty / error / rejected / cancelled；
  · 待处理上限 64，超限的请求以 rejected 落库（可回读、可人工重试）；
  · 领用与结算都是短事务 + 条件更新，多个 worker 不会领到同一项；
  · 重启回收：running → pending，由仍活着的 worker 继续处理。
任务表只记转写任务状态，不承载聊天历史；正文与 FTS 仍由 Store 写。
"""
from __future__ import annotations

import logging
import sqlite3
import time

LOG = logging.getLogger("media_queue")

MAX_PENDING = 64
_SCHEMA = """
CREATE TABLE IF NOT EXISTS enrich_tasks (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    chat_id       TEXT NOT NULL DEFAULT '',
    msg_key       TEXT NOT NULL,
    asset_version TEXT NOT NULL DEFAULT '',
    msg_row_id    INTEGER NOT NULL DEFAULT 0,
    kind          TEXT NOT NULL DEFAULT '',
    path          TEXT NOT NULL DEFAULT '',
    url           TEXT NOT NULL DEFAULT '',
    summary       TEXT NOT NULL DEFAULT '',
    status        TEXT NOT NULL DEFAULT 'pending',
    attempts      INTEGER NOT NULL DEFAULT 0,
    owner         TEXT NOT NULL DEFAULT '',
    result        TEXT NOT NULL DEFAULT '',
    error         TEXT NOT NULL DEFAULT '',
    created_at    INTEGER NOT NULL,
    updated_at    INTEGER NOT NULL,
    UNIQUE(chat_id, msg_key, asset_version)
);
CREATE INDEX IF NOT EXISTS idx_enrich_tasks_status ON enrich_tasks(status, id);
CREATE INDEX IF NOT EXISTS idx_enrich_tasks_msg ON enrich_tasks(chat_id, msg_key);
"""


def ensure_schema(store) -> bool:
    """在现有 Store 库里幂等建任务表；只读库不动。"""
    if store is None or getattr(store, "readonly", False):
        return False
    if getattr(store, "_enrich_tasks_ready", False):
        return True
    with store._lock:
        try:
            store.conn.executescript(_SCHEMA)
            store.conn.commit()
            store._enrich_tasks_ready = True
            return True
        except sqlite3.Error as e:  
            LOG.warning("转写任务表初始化失败: %r", e)
            return False


def _row(r) -> dict:
    return dict(r) if r is not None else {}


def pending_count(store, *, chat_id: str | None = None) -> int:
    if not ensure_schema(store):
        return 0
    sql = "SELECT COUNT(*) AS c FROM enrich_tasks WHERE status='pending'"
    args: tuple = ()
    if chat_id is not None:
        sql += " AND chat_id=?"
        args = (str(chat_id),)
    with store._lock:
        r = store.conn.execute(sql, args).fetchone()
    return int((r["c"] if r is not None else 0) or 0)


def get_task(store, *, task_id: int | None = None, chat_id: str | None = None,
             msg_key: str | None = None, asset_version: str | None = None) -> dict:
    if not ensure_schema(store):
        return {}
    sql = "SELECT * FROM enrich_tasks WHERE 1=1"
    args: list = []
    if task_id is not None:
        sql += " AND id=?"
        args.append(int(task_id))
    if chat_id is not None:
        sql += " AND chat_id=?"
        args.append(str(chat_id))
    if msg_key is not None:
        sql += " AND msg_key=?"
        args.append(str(msg_key))
    if asset_version is not None:
        sql += " AND asset_version=?"
        args.append(str(asset_version))
    sql += " ORDER BY id DESC LIMIT 1"
    with store._lock:
        r = store.conn.execute(sql, tuple(args)).fetchone()
    return _row(r)


def list_tasks(store, *, chat_id: str | None = None, msg_key: str | None = None,
               status: str | None = None) -> list[dict]:
    if not ensure_schema(store):
        return []
    sql = "SELECT * FROM enrich_tasks WHERE 1=1"
    args: list = []
    if chat_id is not None:
        sql += " AND chat_id=?"
        args.append(str(chat_id))
    if msg_key is not None:
        sql += " AND msg_key=?"
        args.append(str(msg_key))
    if status is not None:
        sql += " AND status=?"
        args.append(str(status))
    sql += " ORDER BY id ASC"
    with store._lock:
        rows = store.conn.execute(sql, tuple(args)).fetchall()
    return [_row(r) for r in rows]


def enqueue_task(store, *, chat_id: str, msg_key: str, asset_version: str,
                 msg_row_id: int = 0, kind: str = "", path: str = "", url: str = "",
                 summary: str = "", max_pending: int = MAX_PENDING) -> dict:
    """持久登记一个转写任务。返回 {id,status,duplicate,error}。

    同 (chat_id,msg_key,asset_version) 已存在时不再新增（duplicate=True）：
    pending/running/done 直接复用；rejected/error/empty 保留原状态等待人工重试。
    """
    if store is None or not msg_key:
        return {"id": 0, "status": "invalid", "duplicate": False, "error": "empty_key"}
    if not ensure_schema(store):
        return {"id": 0, "status": "error", "duplicate": False, "error": "schema_unavailable"}
    now = int(time.time())
    cid, mk, av = str(chat_id or ""), str(msg_key), str(asset_version or "")
    with store._lock:
        try:
            row = store.conn.execute(
                "SELECT id, status FROM enrich_tasks"
                " WHERE chat_id=? AND msg_key=? AND asset_version=?",
                (cid, mk, av)).fetchone()
            if row is not None:
                return {"id": int(row["id"]), "status": str(row["status"]),
                        "duplicate": True, "error": ""}
            n = store.conn.execute(
                "SELECT COUNT(*) AS c FROM enrich_tasks WHERE status='pending'").fetchone()["c"]
            if int(n) >= int(max_pending):
                status, err = "rejected", "queue_full"
            else:
                status, err = "pending", ""
            cur = store.conn.execute(
                "INSERT INTO enrich_tasks(chat_id,msg_key,asset_version,msg_row_id,kind,path,"
                "url,summary,status,attempts,owner,result,error,created_at,updated_at)"
                " VALUES(?,?,?,?,?,?,?,?,?,0,'','',?,?,?)",
                (cid, mk, av, int(msg_row_id or 0), str(kind or ""), str(path or ""),
                 str(url or ""), str(summary or ""), status, err, now, now))
            tid = int(cur.lastrowid or 0)
            store.conn.commit()
            return {"id": tid, "status": status, "duplicate": False, "error": err}
        except sqlite3.Error as e:  
            try:
                store.conn.rollback()
            except sqlite3.Error:
                pass
            LOG.warning("转写任务登记失败: %r", e)
            return {"id": 0, "status": "error", "duplicate": False, "error": repr(e)[:120]}


def claim_next(store, owner: str) -> dict:
    """短事务领用最早的一条 pending；没有返回空 dict。"""
    if not ensure_schema(store):
        return {}
    now = int(time.time())
    with store._lock:
        try:
            row = store.conn.execute(
                "SELECT id FROM enrich_tasks WHERE status='pending' ORDER BY id ASC LIMIT 1"
            ).fetchone()
            if row is None:
                return {}
            tid = int(row["id"])
            cur = store.conn.execute(
                "UPDATE enrich_tasks SET status='running', owner=?, attempts=attempts+1,"
                " updated_at=? WHERE id=? AND status='pending'",
                (str(owner), now, tid))
            store.conn.commit()
            if cur.rowcount != 1:
                return {}
            got = store.conn.execute("SELECT * FROM enrich_tasks WHERE id=?", (tid,)).fetchone()
            return _row(got)
        except sqlite3.Error as e:  
            try:
                store.conn.rollback()
            except sqlite3.Error:
                pass
            LOG.debug("转写任务领用失败: %r", e)
            return {}


def owned(store, task_id: int, owner: str) -> bool:
    """当前 worker 是否仍持有该 running 任务（删除/回收后为 False）。"""
    if store is None or not task_id:
        return False
    with store._lock:
        r = store.conn.execute(
            "SELECT 1 FROM enrich_tasks WHERE id=? AND status='running' AND owner=?",
            (int(task_id), str(owner))).fetchone()
    return r is not None


def finish_task(store, task_id: int, owner: str, status: str,
                result: str = "", error: str = "") -> bool:
    if store is None or not task_id:
        return False
    now = int(time.time())
    with store._lock:
        try:
            cur = store.conn.execute(
                "UPDATE enrich_tasks SET status=?, result=?, error=?, owner='', updated_at=?"
                " WHERE id=? AND status='running' AND owner=?",
                (str(status), str(result or "")[:4000], str(error or "")[:400],
                 now, int(task_id), str(owner)))
            store.conn.commit()
            return cur.rowcount == 1
        except sqlite3.Error as e:  
            try:
                store.conn.rollback()
            except sqlite3.Error:
                pass
            LOG.debug("转写任务结算失败: %r", e)
            return False


def recover(store) -> int:
    """重启回收：把上次进程遗留的 running 任务放回 pending。"""
    if not ensure_schema(store):
        return 0
    now = int(time.time())
    with store._lock:
        try:
            cur = store.conn.execute(
                "UPDATE enrich_tasks SET status='pending', owner='', error='recovered',"
                " updated_at=? WHERE status='running'", (now,))
            store.conn.commit()
            return int(cur.rowcount or 0)
        except sqlite3.Error as e:  
            try:
                store.conn.rollback()
            except sqlite3.Error:
                pass
            LOG.warning("转写任务回收失败: %r", e)
            return 0


def retry_task(store, *, task_id: int | None = None, chat_id: str | None = None,
               msg_key: str | None = None, max_pending: int = MAX_PENDING) -> dict:
    """人工重试：把 rejected/error/empty/cancelled 任务重排为 pending。

    仍受 64 待处理上限约束：满了就保持 rejected 并返回 queue_full。
    """
    if not ensure_schema(store):
        return {"ok": False, "status": "error", "error": "schema_unavailable"}
    task = get_task(store, task_id=task_id, chat_id=chat_id, msg_key=msg_key)
    if not task:
        return {"ok": False, "status": "missing", "error": "not_found"}
    if task["status"] in ("pending", "running", "done"):
        return {"ok": False, "status": task["status"], "error": "not_retryable"}
    now = int(time.time())
    with store._lock:
        try:
            n = store.conn.execute(
                "SELECT COUNT(*) AS c FROM enrich_tasks WHERE status='pending'").fetchone()["c"]
            if int(n) >= int(max_pending):
                store.conn.execute(
                    "UPDATE enrich_tasks SET status='rejected', error='queue_full',"
                    " updated_at=? WHERE id=?", (now, int(task["id"])))
                store.conn.commit()
                return {"ok": False, "status": "rejected", "id": int(task["id"]),
                        "error": "queue_full"}
            cur = store.conn.execute(
                "UPDATE enrich_tasks SET status='pending', owner='', error='manual_retry',"
                " updated_at=? WHERE id=? AND status=?", (now, int(task["id"]), task["status"]))
            store.conn.commit()
            if cur.rowcount != 1:
                return {"ok": False, "status": task["status"], "error": "state_changed"}
            return {"ok": True, "status": "pending", "id": int(task["id"]), "error": ""}
        except sqlite3.Error as e:  
            try:
                store.conn.rollback()
            except sqlite3.Error:
                pass
            return {"ok": False, "status": "error", "error": repr(e)[:120]}
