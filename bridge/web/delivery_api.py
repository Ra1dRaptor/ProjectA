# -*- coding: utf-8 -*-
"""bridge.web.delivery_api — 控制台/CLI 共用的交付化接口。

所有写操作都要求 confirm 或先 dry-run；路径参数只允许项目内相对路径。
"""
from __future__ import annotations

import os
import subprocess
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def _inside(p: str) -> str:
    fp = os.path.abspath(p if os.path.isabs(p) else os.path.join(ROOT, p))
    if not (fp == os.path.abspath(ROOT) or fp.startswith(os.path.abspath(ROOT) + os.sep)):
        raise ValueError("路径不在项目目录内")
    return fp



def doctor(network: bool = False) -> dict:
    from bridge.delivery_kit import doctor as d
    return d.run(network=network)


def diag_bundle() -> dict:
    from bridge.delivery_kit import diag
    return diag.build()


def diag_preview() -> dict:
    from bridge.delivery_kit import diag
    return diag.preview()


def logs_tail(lines: int = 200) -> dict:
    d = os.path.join(ROOT, "logs")
    fs = sorted([f for f in os.listdir(d) if f.endswith(".log")]) if os.path.isdir(d) else []
    if not fs:
        return {"ok": True, "text": ""}
    p = os.path.join(d, fs[-1])
    try:
        rows = open(p, encoding="utf-8", errors="replace").read().splitlines()
        return {"ok": True, "file": fs[-1], "text": "\n".join(rows[-max(1, int(lines)):])}
    except Exception as e:  
        return {"ok": False, "error": repr(e)}



def system_stats() -> dict:
    from bridge.delivery_kit import system
    return system.stats()


def selfheal_diagnose() -> dict:
    from bridge.delivery_kit import selfheal
    return selfheal.diagnose()


def selfheal_repair(action: str) -> dict:
    from bridge.delivery_kit import selfheal
    return selfheal.repair(action)


def db_check() -> dict:
    from bridge.delivery_kit import db_repair
    return db_repair.check()


def db_backup() -> dict:
    from bridge.delivery_kit import db_repair
    return db_repair.backup()


def db_vacuum() -> dict:
    from bridge.delivery_kit import db_repair
    return db_repair.vacuum_to()



def backup_now() -> dict:
    r = subprocess.run([sys.executable, os.path.join(ROOT, "tools", "backup_db.py"), "--keep", "14"],
                       cwd=ROOT, capture_output=True, text=True,
                       encoding="utf-8", errors="replace", timeout=120)
    return {"ok": r.returncode == 0,
            "output": ((r.stdout or "") + (r.stderr or ""))[-3000:]}


def export_messages(chat_id: str = "", days: int = 30, fmt: str = "md") -> dict:
    from bridge.delivery_kit import export
    return export.messages(chat_id=chat_id, days=days, fmt=fmt)


def capacity() -> dict:
    from bridge.delivery_kit import capacity as c
    return c.report()


def retention_plan(days: int = 90) -> dict:
    from bridge.delivery_kit import retention
    return retention.plan(days)


def retention_apply(days: int = 90, confirm: str = "") -> dict:
    if str(confirm or "").strip() != "CLEAN":
        raise ValueError("确认词不对（需要 CLEAN）")
    from bridge.delivery_kit import retention
    return retention.apply(days, dry_run=False)



def config_versions() -> list[dict]:
    from bridge.delivery_kit import config_history
    return config_history.list_versions()


def config_diff(name: str) -> dict:
    from bridge.delivery_kit import config_history
    return {"ok": True, "diff": config_history.diff(name)}


def config_restore(name: str, confirm: str = "") -> dict:
    if str(confirm or "").strip() != "RESTORE":
        raise ValueError("确认词不对（需要 RESTORE）")
    from bridge.delivery_kit import config_history
    return config_history.restore(name)



def update_status() -> dict:
    import yaml
    cfg = yaml.safe_load(open(os.path.join(ROOT, "config.yaml"), encoding="utf-8")) or {}
    u = cfg.get("update") or {}
    from bridge.delivery_kit import updater
    return {"ok": True, "enabled": bool(u.get("enabled")),
            "manifest_url": str(u.get("manifest_url") or ""),
            "has_key": bool(u.get("public_key")),
            "current": updater._local_version()}


def update_check() -> dict:
    from bridge.delivery_kit import updater
    return updater.check()


def update_download() -> dict:
    from bridge.delivery_kit import updater
    return updater.check_and_download()


def update_apply(file: str, confirm: str = "") -> dict:
    fp = _inside(os.path.join("dist", os.path.basename(str(file or ""))))
    if not os.path.exists(fp):
        raise ValueError("升级包不存在")
    from bridge.delivery_kit import updater
    return updater.apply(fp, confirm)



def persona_export(profile: str) -> dict:
    from bridge.delivery_kit import persona_pack
    return persona_pack.export(profile)


def persona_validate(path: str) -> dict:
    from bridge.delivery_kit import persona_pack
    return persona_pack.validate(_inside(path))


def persona_import(path: str, force: bool = False, build: bool = True) -> dict:
    from bridge.delivery_kit import persona_pack
    return persona_pack.import_pack(_inside(path), force=bool(force), build=bool(build))


def public_rebuild() -> dict:
    from bridge.delivery_kit import persona_pack
    return persona_pack.rebuild_public()



def industry_list() -> list[dict]:
    from bridge.delivery_kit import industry
    return industry.list_templates()


def industry_preview(tid: str) -> dict:
    from bridge.delivery_kit import industry
    return industry.preview(tid)


def industry_apply(tid: str, confirm: str = "") -> dict:
    if str(confirm or "").strip() not in ("APPLY", "应用"):
        raise ValueError("确认词不对（需要 APPLY）")
    from bridge.delivery_kit import industry
    return industry.apply(tid)


def kb_import(path: str, scope: str = "") -> dict:
    from bridge.delivery_kit import industry
    return industry.import_kb(_inside(path), scope=scope)
