# -*- coding: utf-8 -*-
"""bridge.delivery_kit.migrations — 配置/DB 版本化迁移（C6）。

原则：
  · 只补“缺省的键”，不覆盖用户已写的合法值；写 override，不直接改 config.yaml；
  · 迁移按 config.yaml + secret + override 的有效合并配置判断缺项，避免把
    config.yaml 显式旧值误改成默认值（CO-R10-003）；
  · 旧版/缺失隐私确认只补“待确认占位”，不代记用户确认；
  · DB 只建版本表，不重建业务表（业务表由 Store.ensure 幂等创建）；
  · 每次迁移前备份 override，失败可回滚。
"""
from __future__ import annotations

import os
import time

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
OV = os.path.join(ROOT, "config.override.yaml")
SCHEMA_VERSION = 1


def config_defaults() -> dict:
    """v6.1 需要存在、但老配置可能没有的键（只补缺）。"""
    return {
        "update": {"enabled": False, "manifest_url": "", "public_key": "",
                   "channel": "stable", "check_on_start": False,
                   "check_interval_hours": 24, "rollout_percent": 0},
        "business": {"compliance_guard": True},
        "alerts": {"webhook_url": ""},
        "wechat": {"send_channel": "keymouse"},
        "privacy": {"doc_version": "2026-12-16", "consent_version": "", "consent_at": 0},
    }


def _deep_fill(cur: dict, defaults: dict) -> tuple[dict, list[str]]:
    added = []
    for k, v in defaults.items():
        if k not in cur:
            cur[k] = v
            added.append(k)
        elif isinstance(v, dict) and isinstance(cur.get(k), dict):
            _, sub = _deep_fill(cur[k], v)
            added += [f"{k}.{x}" for x in sub]
    return cur, added


def _yaml_load(path: str) -> dict:
    import yaml
    try:
        if os.path.exists(path):
            data = yaml.safe_load(open(path, encoding="utf-8")) or {}
            return data if isinstance(data, dict) else {}
    except Exception:
        return {}
    return {}


def _deep_merge(base: dict, extra: dict) -> dict:
    out = dict(base or {})
    for k, v in (extra or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge(out[k], v)
        else:
            out[k] = v
    return out


def _missing_only(effective: dict, defaults: dict) -> dict:
    """只挑出有效合并配置里仍然缺失的键（保留用户已有合法值）。"""
    missing = {}
    for k, v in defaults.items():
        if isinstance(v, dict):
            sub = effective.get(k) if isinstance(effective.get(k), dict) else {}
            deeper = _missing_only(sub, v)
            if deeper:
                missing[k] = deeper
        elif k not in effective:
            missing[k] = v
    return missing


def _privacy_current(effective: dict) -> bool:
    try:
        from bridge import privacy as _p
        return bool(_p.consent_ok(effective))
    except Exception:
        return False


def ensure_config() -> dict:
    import yaml
    base = os.path.dirname(os.path.abspath(OV))
    cfg = _yaml_load(os.path.join(base, "config.yaml"))
    cfg = _deep_merge(cfg, _yaml_load(os.path.join(base, "config.secret.yaml")))
    raw_override = _yaml_load(OV)
    effective = _deep_merge(cfg, raw_override)
    cur = _yaml_load(OV)
    before = yaml.safe_dump(cur, allow_unicode=True, sort_keys=True)
    defaults = config_defaults()
    added: list[str] = []

    plain = {k: v for k, v in defaults.items() if k not in ("wechat", "privacy")}
    missing = _missing_only(effective, plain)
    if missing:
        cur, got = _deep_fill(cur, missing)
        added += got

    from bridge import send_policy as _sp
    w_eff = effective.get("wechat") if isinstance(effective.get("wechat"), dict) else {}
    raw_ch = w_eff.get("send_channel")
    valid_ch = isinstance(raw_ch, str) and raw_ch.strip().lower() in _sp.VALID_CHANNELS
    if not valid_ch:
        wcur = cur.get("wechat") if isinstance(cur.get("wechat"), dict) else {}
        if wcur.get("send_channel") != "keymouse":
            wcur = dict(wcur)
            wcur["send_channel"] = "keymouse"
            cur["wechat"] = wcur
            added.append("wechat.send_channel")

    if not _privacy_current(effective):
        placeholder = dict(defaults["privacy"])
        pcur = cur.get("privacy") if isinstance(cur.get("privacy"), dict) else {}
        merged_p = dict(pcur)
        merged_p.update(placeholder)
        if merged_p != pcur:
            cur["privacy"] = merged_p
            added.append("privacy")

    after = yaml.safe_dump(cur, allow_unicode=True, sort_keys=True)
    if added and before != after:
        try:
            from bridge.delivery_kit import config_history
            config_history.snapshot("migrate")
        except Exception:
            pass
        tmp = OV + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            yaml.safe_dump(cur, f, allow_unicode=True, sort_keys=False)
        os.replace(tmp, OV)
    return {"ok": True, "added": added, "version": SCHEMA_VERSION}


def ensure_db(db_path: str) -> dict:
    import sqlite3
    con = sqlite3.connect(db_path, timeout=5)
    try:
        con.execute("CREATE TABLE IF NOT EXISTS schema_meta("
                    "key TEXT PRIMARY KEY, value TEXT)")
        row = con.execute("SELECT value FROM schema_meta WHERE key='schema_version'").fetchone()
        old = int(row[0]) if row else 0
        if old < SCHEMA_VERSION:
            con.execute("INSERT OR REPLACE INTO schema_meta(key,value) VALUES('schema_version',?)",
                        (str(SCHEMA_VERSION),))
            con.commit()
        return {"ok": True, "from": old, "to": SCHEMA_VERSION}
    finally:
        con.close()


def run_all() -> dict:
    from bridge.reader import load_config
    cfg = load_config(os.path.join(ROOT, "config.yaml")) or {}
    db = str(((cfg.get("storage") or {}).get("db_path")) or "data/bridge.db")
    p = db if os.path.isabs(db) else os.path.join(ROOT, db)
    c = ensure_config()
    d = ensure_db(p) if os.path.exists(p) else {"ok": True, "skipped": True,
                                                "reason": "db 尚未创建（首次启动会建）"}
    return {"ok": c.get("ok") and d.get("ok"), "config": c, "db": d,
            "ts": int(time.time())}
