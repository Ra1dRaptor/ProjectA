# -*- coding: utf-8 -*-
"""bridge.delivery_kit.export — 数据导出（I2）。

只读：把消息导成 Markdown/JSON；默认最近 30 天，可按会话过滤。
不含 api_key/config.secret；导出文件在 output/exports/。
"""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import tempfile
import time
from contextlib import closing, contextmanager
from pathlib import Path

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
PAGE_ROWS = 16


@contextmanager
def export_slot():
    """所有导出入口共用一个项目级名额，含独立 CLI 进程。"""
    project = os.path.normcase(os.path.realpath(ROOT))
    key = hashlib.sha256(os.fsencode(project)).hexdigest()
    
    lock_path = os.path.join(tempfile.gettempdir(), f"projecta-export-{key}.lock")
    with open(lock_path, "a+b") as lock:
        try:
            if os.name == "nt":
                from msvcrt import LK_NBLCK, locking
                lock.seek(0)
                locking(lock.fileno(), LK_NBLCK, 1)
            else:
                from fcntl import LOCK_EX, LOCK_NB, flock
                flock(lock.fileno(), LOCK_EX | LOCK_NB)
        except OSError as exc:
            raise ValueError("已有导出正在运行，请稍后重试") from exc
        yield


@contextmanager
def read_snapshot(db_path):
    uri = Path(db_path).absolute().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True, timeout=5)) as con:
        con.row_factory = sqlite3.Row
        con.execute("PRAGMA temp_store=FILE")
        con.execute("BEGIN")
        con.execute("SELECT name FROM sqlite_master LIMIT 1").fetchone()
        yield con


def iter_rows(con, sql, params=()):
    with closing(con.execute(sql, params)) as cursor:
        while page := cursor.fetchmany(PAGE_ROWS):
            yield from page


@contextmanager
def _atomic_text(path):
    tmp = tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", delete=False,
                                      dir=os.path.dirname(path) or ".",
                                      prefix=".export-", suffix=".tmp")
    try:
        with tmp:
            yield tmp
        os.replace(tmp.name, path)
    finally:
        Path(tmp.name).unlink(missing_ok=True)


def _write_json(f, rows):
    encoder = json.JSONEncoder(ensure_ascii=False, indent=2)
    count = 0
    f.write("[")
    for r in rows:
        f.write(",\n  " if count else "\n  ")
        for chunk in encoder.iterencode(dict(r)):
            f.write(chunk.replace("\n", "\n  "))
        count += 1
    f.write("\n]" if count else "]")
    return count


def _write_md(f, rows, days):
    f.write(f"# 聊天导出（{days} 天）\n\n")
    cur = None
    count = 0
    for r in rows:
        if r["chat_id"] != cur:
            cur = r["chat_id"]
            f.write(f"\n## {cur}\n\n")
        who = "我" if r["direction"] == "out" else (r["sender"] or "对方")
        t = time.strftime("%Y-%m-%d %H:%M", time.localtime(int(r["ts"])))
        body = str(r["content"] or "").replace("\n", "  \n")
        f.write(f"- **{t} {who}**：{body}\n")
        count += 1
    return count


def _db(cfg: dict) -> str:
    rel = str(((cfg.get("storage") or {}).get("db_path")) or "data/bridge.db")
    return rel if os.path.isabs(rel) else os.path.join(ROOT, rel)


MAX_DAYS = 3650


def validate_days(value, *, maximum: int = MAX_DAYS) -> int:
    """★ F-203：导出天数只接受有限正整数；拒绝 bool/空值/小数/字符串/越界。

    客户端校验不能替代服务端校验，所有导出入口都必须先过这里。
    """
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"导出天数必须是 1 至 {maximum} 的整数")
    if value < 1 or value > maximum:
        raise ValueError(f"导出天数必须是 1 至 {maximum} 的整数")
    return value


def messages(*, chat_id: str = "", days: int = 30, fmt: str = "md",
             out_dir: str = "") -> dict:
    days = validate_days(days)
    from bridge.reader import load_config
    cfg = load_config(os.path.join(ROOT, "config.yaml")) or {}
    since = int(time.time()) - days * 86400
    q = ("SELECT ts,chat_id,sender,direction,content,msg_type FROM messages "
         "WHERE ts>=? AND dup_of IS NULL")
    args = [since]
    if chat_id:
        q += " AND chat_id=?"
        args.append(chat_id)
    q += " ORDER BY ts, id"
    
    base_dir = out_dir or os.path.join(ROOT, "output", "exports")
    ext = "json" if fmt == "json" else "md"
    with export_slot(), read_snapshot(_db(cfg)) as con:
        os.makedirs(base_dir, exist_ok=True)
        ts = time.strftime("%Y%m%d_%H%M")
        tag = (chat_id or "all")[:20].replace("@", "_").replace("/", "_").replace("\\", "_")
        path = os.path.join(base_dir, f"messages_{tag}_{ts}.{ext}")
        with _atomic_text(path) as f, closing(iter_rows(con, q, args)) as rows:
            count = _write_json(f, rows) if ext == "json" else _write_md(f, rows, days)
        return {"ok": True, "path": path, "bytes": os.path.getsize(path), "count": count}
