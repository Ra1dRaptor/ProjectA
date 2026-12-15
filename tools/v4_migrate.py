# -*- coding: utf-8 -*-
"""V4 数据迁移 / 导出 / 导入 / 校验。

export:  python tools/v4_migrate.py export --out D:/v4_backup.json
import:  python tools/v4_migrate.py import --in D:/v4_backup.json --confirm IMPORT
migrate: python tools/v4_migrate.py migrate --profile <档案名> --confirm MIGRATE
verify:  python tools/v4_migrate.py verify --profile <档案名>

设计（对应方案阶段 1/2）：
  · 迁移**只读** v3 的 messages / persona 材料，不删不改；
  · 角色历史全量入 character_events（原文，不摘要）；
  · 对话按会话推 scope（chat / group:<id> / biz:<id>）全量入账本；
  · 迁移后必须 verify：条数 / 哈希 / 抽样原文 三对照。
"""
from __future__ import annotations

import argparse
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from bridge.store import Store
from bridge import paths


def _rows(store, sql, args=()):
    return [dict(r) for r in store.conn.execute(sql, args).fetchall()]


_V4_TABLES = {
    "character_core": (("profile", "version"), {}),
    "character_events": (("profile", "source", "hash"),
                         {"title": "", "source": "", "hash": "", "status": "active"}),
    "conversation_events": (("profile", "scope", "msg_key"),
                            {"scope": "chat", "sender": "", "msg_type": ""}),
    "msg_scope": (("profile", "chat_id", "msg_key"), {"scope": "chat", "assigned_at": 0}),
    "character_state": (("profile", "chat_id", "scope", "key"), {"scope": "chat", "updated_at": 0}),
    "memory_index": (("profile", "scope", "msg_key"),
                     {"scope": "chat", "kind": "msg", "tokens": 0, "terms": "", "hash": ""}),
}
_V4_STATE = {
    "scene": "key LIKE 'v4:scene:%'",
    "scene_tpl": "key='v4:scene_tpl'",
    "active_core": "key LIKE 'v4:core:active:%'",
    "rp_ctx": "key LIKE 'rp:ctx:%'",
    "rp_state": "key LIKE 'rp:%' AND key NOT LIKE 'rp:ctx:%'",
}


def export(path: str) -> str:
    s = Store(str(paths.DATA_DIR / "bridge.db"))
    try:
        with s._lock, s.conn:
            s.conn.execute("BEGIN")
            d = {"version": 4}
            for table in _V4_TABLES:
                d[table] = _rows(s, f"SELECT * FROM {table}")
            for section, where in _V4_STATE.items():
                d[section] = _rows(s, f"SELECT * FROM state_kv WHERE {where}")
    finally:
        s.close()
    with open(path, "w", encoding="utf-8") as f:
        json.dump(d, f, ensure_ascii=False, indent=1)
    return path


def _backup_sections(d: dict) -> dict:
    if not isinstance(d, dict) or d.get("version", 4) != 4:
        raise ValueError("不是 V4 格式的备份")
    if "core" in d:
        if "character_core" in d and d["character_core"] != d["core"]:
            raise ValueError("备份的 core 与 character_core 不一致")
        d.setdefault("character_core", d["core"])
    for name in (*_V4_TABLES, *_V4_STATE):
        if name in d and (not isinstance(d[name], list)
                          or any(not isinstance(r, dict) for r in d[name])):
            raise ValueError(f"备份区段 {name} 必须是记录列表")
    return d


def _restore_v4_rows(conn, d: dict) -> dict:
    verified = {}
    
    for table, (keys, defaults) in {**_V4_TABLES, "state_kv": (("key",), {"updated_at": 0})}.items():
        grouped = {table: d.get(table, [])} if table != "state_kv" else {
            name: d.get(name, []) for name in _V4_STATE}
        columns = [r[1] for r in conn.execute(f"PRAGMA table_info({table})") if r[1] != "id"]
        where = " AND ".join(f"{key} IS ?" for key in keys)
        replace = table in {"character_core", "character_state", "state_kv"}
        seen = set()
        event_ids = {}
        to_check = []
        for section, rows in grouped.items():
            for i, row in enumerate(rows, 1):
                label = f"{section} 第 {i} 条"
                values = {**defaults, **row}
                if table == "character_events":
                    values.setdefault("chat_id", (row.get("title") or "") if row["kind"] == "correction" else "")
                    values.setdefault("superseded_by", 0)
                if set(values) - set(columns) - {"id"}:
                    raise ValueError(f"{label} 包含无法恢复的字段")
                expected = {col: values[col] for col in columns if col in values}
                identity = tuple(expected[key] for key in keys)
                if identity in seen:
                    raise ValueError(f"{label} 的逻辑键重复")
                seen.add(identity)
                names = ",".join(expected)
                params = tuple(expected.values())
                args = ",".join("?" for _ in params)
                action = ("DO UPDATE SET " + ",".join(f"{col}=excluded.{col}" for col in expected if col not in keys)
                          if replace else "DO NOTHING")
                cursor = conn.execute(f"INSERT INTO {table}({names}) VALUES({args}) "
                                      f"ON CONFLICT({','.join(keys)}) {action}", params)
                if table == "character_events" and row.get("id") is not None:
                    old_id = row["id"]
                    if old_id in event_ids:
                        raise ValueError(f"{label} 的源事件编号重复")
                    local = conn.execute(f"SELECT id FROM {table} WHERE {where}", identity).fetchone()
                    if local is None:
                        raise ValueError(f"{label} 未写入，取消导入")
                    event_ids[old_id] = (expected["profile"], local["id"])
                to_check.append((section, label, identity, expected, cursor.rowcount == 1))
            verified[section] = len(rows)

        for section, label, identity, expected, written in to_check:
            if table == "character_events" and expected["superseded_by"]:
                target = event_ids.get(expected["superseded_by"])
                if target is None or target[0] != expected["profile"]:
                    raise ValueError(f"{label} 的更正指针未指向备份内同档案事件")
                expected["superseded_by"] = target[1]
                if written:
                    conn.execute(f"UPDATE {table} SET superseded_by=? WHERE {where}", (target[1], *identity))
            restored = conn.execute(f"SELECT * FROM {table} WHERE {where}", identity).fetchone()
            if restored is None or any(restored[col] != value for col, value in expected.items()):
                raise ValueError(f"{label} 回读不一致，取消导入")
            if section in _V4_STATE and conn.execute(
                f"SELECT 1 FROM state_kv WHERE key=? AND ({_V4_STATE[section]})", identity
            ).fetchone() is None:
                raise ValueError(f"{label} 不属于该状态区段")

    core_keys = {(r["profile"], r["version"]) for r in d.get("character_core", [])}
    for i, row in enumerate(d.get("active_core", []), 1):
        profile = row["key"][len("v4:core:active:"):]
        pointer = json.loads(row["value"])
        version = pointer.get("version") if isinstance(pointer, dict) else None
        if type(version) is not int or (profile, version) not in core_keys:
            raise ValueError(f"active_core 第 {i} 条的激活版本不在备份中")
    return verified


def do_import(path: str) -> dict:
    from bridge import persona_v4_store as v4s

    with open(path, encoding="utf-8") as f:
        d = _backup_sections(json.load(f))
    s = Store(str(paths.DATA_DIR / "bridge.db"))
    try:
        v4s.ensure(s)
        with s._lock, s.conn:
            s.conn.execute("BEGIN IMMEDIATE")
            verified = _restore_v4_rows(s.conn, d)
    finally:
        s.close()
    missing = [k for k in (*_V4_TABLES, *_V4_STATE) if k not in d]
    return {"ok": True,
            "imported": sum(verified[k] for k in ("character_events", "conversation_events", "msg_scope")),
            "verified": verified,
            "warnings": [f"旧格式包缺少：{'、'.join(missing)}（未恢复这些区段）"] if missing else []}


def profile_for_chat(cid: str, cfg: dict) -> str:
    """该会话该归哪个档案：persona.bindings 优先，否则 default_profile。

    ★ v6.5.0：原 do_migrate 把**所有** messages 的 chat 都归到命令行传入的
    那个 profile，导致绑到 <档案名> 的 `<会话A>` / `<群B>`
    被搬进了 <档案名> 的账本——串档案。这里按 bindings 精确分配。
    """
    p = (cfg or {}).get("persona") or {}
    b = p.get("bindings") or {}
    cid = str(cid or "")
    if cid in b:
        return str(b[cid])
    bare = cid.split("@")[0]
    if bare and bare in b:
        return str(b[bare])
    return str(p.get("default_profile") or "<档案名>")


def do_reassign(apply: bool = False) -> dict:
    """把归错档案的账本记录改回正确档案。只改归属字段，不改内容。

    `apply=False` 时只出计划（默认），确认后才落库。
    """
    from bridge import persona_v4_store as v4s
    from bridge.reader import load_config
    s = Store(str(paths.DATA_DIR / "bridge.db"))
    v4s.ensure(s)
    cfg = load_config(str(paths.ROOT / "config.yaml")) or {}
    plan = []
    with s._lock:
        rows = s.conn.execute(
            "SELECT profile, chat_id, scope, COUNT(*) n FROM conversation_events"
            " GROUP BY profile, chat_id, scope").fetchall()
        for r in rows:
            want = profile_for_chat(r["chat_id"], cfg)
            if want == str(r["profile"]):
                continue
            plan.append({"chat_id": r["chat_id"], "scope": r["scope"],
                         "from": r["profile"], "to": want, "rows": int(r["n"])})
        if apply:
            for x in plan:
                s.conn.execute(
                    "UPDATE conversation_events SET profile=? WHERE profile=? AND chat_id=?",
                    (x["to"], x["from"], x["chat_id"]))
                try:
                    s.conn.execute(
                        "UPDATE memory_index SET profile=? WHERE profile=? AND chat_id=?",
                        (x["to"], x["from"], x["chat_id"]))
                except Exception:  
                    pass
            s.conn.commit()
    s.close()
    return {"ok": True, "applied": bool(apply), "plan": plan,
            "moved_rows": sum(x["rows"] for x in plan)}


def do_migrate(profile: str) -> dict:
    """把 v3 数据全量搬进 v4 表（只读 v3）。可重复执行（幂等）。

    `profile=""` = 按 bindings 给每个会话分配档案（推荐）；
    指定 profile = 全部归到该档案（保留旧行为，仅供单档案调试）。
    """
    from bridge import persona_v4_store as v4s
    from bridge.reader import load_config
    s = Store(str(paths.DATA_DIR / "bridge.db"))
    v4s.ensure(s)
    cfg = load_config(str(paths.ROOT / "config.yaml")) or {}
    mt = {str(c.get("wxid") or ""): str(c.get("mode_type") or "chat")
          for c in ((cfg.get("wechat") or {}).get("contacts") or [])}

    
    profs: list[str] = []
    if profile:
        profs = [profile]
    else:
        chats0 = _rows(s, "SELECT DISTINCT chat_id FROM messages ORDER BY chat_id")
        seen = {profile_for_chat(str(r["chat_id"] or ""), cfg) for r in chats0}
        seen.add(profile_for_chat("", cfg))
        profs = sorted(x for x in seen if x)

    cores = {}
    for prof in profs:
        core = {}
        try:
            core = v4s.core(s, prof) or {}
            if not core:
                core = v4s.activate_core(s, prof) or {}
        except Exception:  
            try:
                core = v4s.activate_core(s, prof) or {}
            except Exception:  
                core = {}
        seeded = 0
        try:
            seeded = v4s.seed_docs(s, prof)
        except Exception:  
            seeded = 0
        cores[prof] = {"profile": prof,
                       "core_version": int((core or {}).get("version") or 0),
                       "core_hash": str((core or {}).get("hash") or ""),
                       "seeded_docs": seeded}

    
    chats = _rows(s, "SELECT DISTINCT chat_id FROM messages ORDER BY chat_id")
    per = []
    for r in chats:
        cid = str(r["chat_id"] or "")
        if not cid:
            continue
        target = profile or profile_for_chat(cid, cfg)
        scope = v4s.scope_for_chat(cid, mt.get(cid, ""))
        try:
            st = v4s.import_messages(s, target, cid, scope=scope)
        except Exception as e:  
            st = {"chat_id": cid, "scope": scope, "error": repr(e)[:200]}
        st["profile"] = target
        per.append(st)
    tot = {"read": sum(x.get("read", 0) for x in per),
           "inserted": sum(x.get("inserted", 0) for x in per),
           "existed": sum(x.get("existed", 0) for x in per)}
    counts = {p: v4s.counts_all(s, p) for p in profs}
    s.close()
    return {"ok": True, "profile": profile or "(bindings)",
            "profiles": cores, "chats": per, "total": tot, "counts": counts}


def do_verify(profile: str, sample: int = 5) -> dict:
    from bridge import persona_v4_store as v4s
    s = Store(str(paths.DATA_DIR / "bridge.db"))
    try:
        out = v4s.verify_migration(s, profile, sample=int(sample or 5))
        out["ledger"] = v4s.counts_all(s, profile)
    finally:
        s.close()
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    e = sub.add_parser("export"); e.add_argument("--out", required=True)
    i = sub.add_parser("import")
    i.add_argument("--in", dest="inp", required=True)
    i.add_argument("--confirm", required=True)
    m = sub.add_parser("migrate")
    m.add_argument("--profile", default="",
                   help="留空=按 persona.bindings 分配档案（推荐）；指定=全归该档案")
    m.add_argument("--all", action="store_true", help="同 --profile 留空")
    m.add_argument("--confirm", required=True)
    v = sub.add_parser("verify")
    v.add_argument("--profile", required=True)
    v.add_argument("--sample", type=int, default=5)
    ra = sub.add_parser("reassign", help="把归错档案的账本记录改回正确档案")
    ra.add_argument("--apply", action="store_true", help="真正落库（默认只出计划）")
    ra.add_argument("--confirm", default="", help="落库需要 --confirm REASSIGN")
    a = ap.parse_args()
    if a.cmd == "export":
        print(export(a.out)); return 0
    if a.cmd == "import":
        if a.confirm != "IMPORT":
            raise SystemExit("需要 --confirm IMPORT")
        print(json.dumps(do_import(a.inp), ensure_ascii=False)); return 0
    if a.cmd == "migrate":
        if a.confirm != "MIGRATE":
            raise SystemExit("需要 --confirm MIGRATE（只读 v3，可重复执行）")
        r = do_migrate("" if a.all else a.profile)
        print(json.dumps(r, ensure_ascii=False)); return 0 if r.get("ok") else 1
    if a.cmd == "reassign":
        if a.apply and a.confirm != "REASSIGN":
            raise SystemExit("落库需要 --confirm REASSIGN")
        r = do_reassign(apply=bool(a.apply))
        print(json.dumps(r, ensure_ascii=False)); return 0 if r.get("ok") else 1
    if a.cmd == "verify":
        r = do_verify(a.profile, a.sample)
        print(json.dumps(r, ensure_ascii=False))
        return 0 if r.get("ok") else 1
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
