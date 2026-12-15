# -*- coding: utf-8 -*-
"""bridge.delivery_kit.db_repair — 数据库检查/备份/整理/恢复（D8）。

检查、在线备份、整理到新文件，以及经停服验证后的明确恢复操作。
"""
from __future__ import annotations

from contextlib import closing
import logging
import os
import shutil
import sqlite3
import time
from uuid import uuid4

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
LOG = logging.getLogger("db_repair")


def _db(db_root: str | None = None) -> str:
    from bridge.reader import load_config
    root = db_root or ROOT
    cfg = load_config(os.path.join(root, "config.yaml")) or {}
    rel = str(((cfg.get("storage") or {}).get("db_path")) or "data/bridge.db")
    return rel if os.path.isabs(rel) else os.path.join(root, rel)


def _quick_check(path: str) -> str:
    with closing(sqlite3.connect("file:%s?mode=ro" % path.replace("\\", "/"), uri=True,
                                 timeout=5)) as con:
        return str(con.execute("pragma quick_check").fetchone()[0])


def check() -> dict:
    p = _db()
    if not os.path.exists(p):
        return {"ok": False, "error": "数据库不存在", "path": p}
    try:
        con = sqlite3.connect("file:%s?mode=ro" % p.replace("\\", "/"), uri=True, timeout=5)
        qc = con.execute("pragma quick_check").fetchone()[0]
        ic = con.execute("pragma integrity_check").fetchone()[0]
        pc = con.execute("pragma page_count").fetchone()[0]
        fl = con.execute("pragma freelist_count").fetchone()[0]
        con.close()
        return {"ok": qc == "ok" and ic == "ok", "quick_check": qc, "integrity": ic,
                "pages": pc, "freelist": fl, "bytes": os.path.getsize(p)}
    except Exception as e:  
        return {"ok": False, "error": repr(e)}


def backup() -> dict:
    try:
        return _backup()
    except Exception as e:  
        return {"ok": False, "error": repr(e)}


def _backup() -> dict:
    p = _db()
    out_dir = os.path.join(ROOT, "backup")
    os.makedirs(out_dir, exist_ok=True)
    dst = os.path.join(out_dir, "db_repair_" + time.strftime("%Y%m%d_%H%M%S") + ".db")
    src = sqlite3.connect(p, timeout=5)
    try:
        d = sqlite3.connect(dst)
        try:
            src.backup(d)
        finally:
            d.close()
    finally:
        src.close()
    return {"ok": True, "path": dst, "bytes": os.path.getsize(dst)}


def vacuum_to() -> dict:
    try:
        return _vacuum()
    except Exception as e:  
        return {"ok": False, "error": repr(e)}


def _vacuum() -> dict:
    p = _db()
    out_dir = os.path.join(ROOT, "backup")
    os.makedirs(out_dir, exist_ok=True)
    dst = os.path.join(out_dir, "db_vacuum_" + time.strftime("%Y%m%d_%H%M%S") + ".db")
    con = sqlite3.connect(p, timeout=10)
    try:
        con.execute("VACUUM INTO ?", (dst,))
    finally:
        con.close()
    qc = _quick_check(dst)
    return {"ok": qc == "ok", "path": dst, "bytes": os.path.getsize(dst), "quick_check": qc}



def _safety_backup(src: str, dst: str) -> None:
    """恢复前安全副本：SQLite 在线备份 API（含已提交 WAL）。"""
    with closing(sqlite3.connect(src, timeout=5)) as s, closing(sqlite3.connect(dst)) as d:
        s.backup(d)


def _apply_db(db_path: str, src: str) -> None:
    """替换数据库的叶子动作：清旧 WAL/SHM 后原子换入暂存副本。只在确认停服后调用。"""
    d = os.path.dirname(db_path) or "."
    os.makedirs(d, exist_ok=True)
    staged = os.path.join(d, ".db_replace_" + uuid4().hex + ".tmp")
    shutil.copy2(src, staged)
    try:
        for suf in ("-wal", "-shm"):
            try:
                os.remove(db_path + suf)
            except FileNotFoundError:
                pass
        os.replace(staged, db_path)
    finally:
        if os.path.exists(staged):
            try:
                os.remove(staged)
            except OSError:
                pass


def replace(candidate: str, confirm: str = "") -> dict:
    """用 backup/ 下的候选库替换当前库（★ F-076）。

    只消费 service_ctl.stop_service 的确定停止结果：state=stopped 且停服成功才
    进入叶子动作；检测未知、停服失败或仍有存活进程时直接返回失败且不改动任何
    数据库/备份文件。启动退出码与就绪心跳分开记录，失败自动回滚安全副本。
    """
    if str(confirm or "").strip() != "REPLACE":
        raise ValueError("确认词不对（需要 REPLACE）")
    from bridge.web import service_ctl
    backup_root = os.path.realpath(os.path.join(ROOT, "backup"))
    cand = os.path.realpath(os.path.abspath(str(candidate or "")))
    if not (cand.startswith(backup_root + os.sep) and os.path.isfile(cand)):
        raise ValueError("待替换数据库必须是项目 backup/ 下的文件")
    try:
        qc = _quick_check(cand)
    except Exception as exc:  
        raise ValueError("候选数据库不可读：%r" % (exc,)) from None
    if qc != "ok":
        raise ValueError("候选数据库完整性检查未通过：quick_check=%s" % qc)
    db_path = _db()
    stopped = service_ctl.stop_service(ROOT, timeout=10.0)
    if not (stopped.get("ok") and stopped.get("state") == service_ctl.STOPPED):
        LOG.warning("db replace aborted: state=%s stop_exit_code=%s detail=%s",
                    stopped.get("state"), stopped.get("stop_exit_code"), stopped.get("detail"))
        return {"ok": False, "replaced": False, "state": stopped.get("state"),
                "stop": stopped, "start_exit_code": None, "ready": False,
                "readiness": "not_checked",
                "error": "服务未确认停止，未替换数据库"}
    safety = ""
    try:
        if os.path.exists(db_path):
            os.makedirs(os.path.join(ROOT, "backup"), exist_ok=True)
            safety = os.path.join(
                ROOT, "backup",
                "db_before_replace_" + time.strftime("%Y%m%d_%H%M%S") + "_" + uuid4().hex[:8] + ".db")
            _safety_backup(db_path, safety)
        _apply_db(db_path, cand)
        qc = _quick_check(db_path)
        if qc != "ok":
            raise RuntimeError("替换后 quick_check=%s" % qc)
    except Exception as exc:  
        restored = False
        if safety and os.path.isfile(safety):
            try:
                _apply_db(db_path, safety)
                restored = True
            except Exception:  
                restored = False
        LOG.error("db replace failed: %r restored=%s", exc, restored)
        started = service_ctl.start_service(ROOT, timeout=30.0)
        return {"ok": False, "replaced": False, "error": repr(exc), "safety": safety,
                "restored": restored, "stop": stopped, "start": started,
                "start_exit_code": started.get("start_exit_code"),
                "ready": bool(started.get("ready")),
                "readiness": started.get("readiness")}
    started = service_ctl.start_service(ROOT, timeout=30.0)
    ok = bool(started.get("ok"))
    detail = "；".join(part for part in (
        "数据库已替换", "启动退出码=%s" % started.get("start_exit_code"),
        "就绪=%s" % started.get("readiness"), str(started.get("detail") or "")) if part)
    LOG.log(logging.INFO if ok else logging.WARNING,
            "db replace replaced=true start_exit_code=%s readiness=%s detail=%s",
            started.get("start_exit_code"), started.get("readiness"), detail)
    return {"ok": ok, "replaced": True, "path": db_path, "safety": safety,
            "stop": stopped, "start": started,
            "start_exit_code": started.get("start_exit_code"),
            "ready": bool(started.get("ready")), "readiness": started.get("readiness"),
            "detail": detail[:500]}
