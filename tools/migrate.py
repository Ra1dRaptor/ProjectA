# -*- coding: utf-8 -*-
"""tools/migrate.py — 换机迁移（A5）。

导出（运行中也可，DB 用 sqlite backup API 取一致快照）：
    python tools/migrate.py export --out D://ProjectA_backup.zip
查看：
    python tools/migrate.py inspect D://ProjectA_backup.zip
导入到空目录（不会自动启服）：
    python tools/migrate.py import D://ProjectA_backup.zip --into D://ProjectA --confirm IMPORT
"""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
import tempfile
import time
import zipfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
INCLUDE_DIRS = ("private",)


def _db() -> str:
    try:
        from bridge.reader import load_config
        cfg = load_config(os.path.join(ROOT, "config.yaml")) or {}
        rel = str(((cfg.get("storage") or {}).get("db_path")) or "data/bridge.db")
        return rel if os.path.isabs(rel) else os.path.join(ROOT, rel)
    except Exception:  
        return os.path.join(ROOT, "data", "bridge.db")


def export(out: str) -> dict:
    out = os.path.abspath(out)
    tmpd = tempfile.mkdtemp(prefix="pa_mig_")
    dbsnap = os.path.join(tmpd, "bridge.db")
    db = _db()
    if os.path.exists(db):
        s = sqlite3.connect(db, timeout=5)
        d = sqlite3.connect(dbsnap)
        try:
            s.backup(d)
        finally:
            d.close()
            s.close()
    files = []
    for f in ("config.yaml", "config.override.yaml", "config.secret.yaml", "VERSION.txt"):
        p = os.path.join(ROOT, f)
        if os.path.exists(p):
            files.append((p, f))
    if os.path.exists(dbsnap):
        files.append((dbsnap, "data/bridge.db"))
    for d in INCLUDE_DIRS:
        base = os.path.join(ROOT, d)
        for dp, dn, fn in os.walk(base):
            for f in fn:
                p = os.path.join(dp, f)
                rel = os.path.relpath(p, ROOT).replace("\\", "/")
                files.append((p, rel))
    man = {"format": 1, "created_at": time.strftime("%Y-%m-%d %H:%M"),
           "version": open(os.path.join(ROOT, "VERSION.txt"), encoding="utf-8").read()
           .split("version = ")[-1].splitlines()[0].strip() if os.path.exists(os.path.join(ROOT, "VERSION.txt")) else "?",
           "files": [r for _, r in files]}
    os.makedirs(os.path.dirname(out) or ".", exist_ok=True)
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("manifest.json", json.dumps(man, ensure_ascii=False, indent=2))
        for p, rel in files:
            z.write(p, rel)
    return {"ok": True, "path": out, "bytes": os.path.getsize(out),
            "files": len(files), "manifest": man}


def inspect(zp: str) -> dict:
    with zipfile.ZipFile(zp) as z:
        if "manifest.json" not in z.namelist():
            return {"ok": False, "error": "缺 manifest.json"}
        man = json.loads(z.read("manifest.json").decode("utf-8"))
        return {"ok": True, "manifest": man, "bytes": os.path.getsize(zp),
                "members": len(z.namelist())}


def import_zip(zp: str, into: str, confirm: str, force: bool = False) -> dict:
    if confirm != "IMPORT":
        raise ValueError("确认词不对（需要 IMPORT）")
    r = inspect(zp)
    if not r.get("ok"):
        return r
    into = os.path.abspath(into)
    if os.path.exists(into) and os.listdir(into) and not force:
        return {"ok": False, "error": "目标目录非空（需 --force）"}
    os.makedirs(into, exist_ok=True)
    with zipfile.ZipFile(zp) as z:
        for n in z.namelist():
            if n == "manifest.json":
                continue
            dst = os.path.join(into, n.replace("/", os.sep))
            if not os.path.abspath(dst).startswith(into + os.sep):
                return {"ok": False, "error": f"zip-slip: {n}"}
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            with open(dst, "wb") as f:
                f.write(z.read(n))
    return {"ok": True, "into": into, "files": r["members"] - 1,
            "note": "未启动服务；确认 config/私钥/DB 后运行 install.py 或 启动控制台.bat"}


def main() -> int:
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("export"); p.add_argument("--out", required=True)
    p = sub.add_parser("inspect"); p.add_argument("zip")
    p = sub.add_parser("import"); p.add_argument("zip"); p.add_argument("--into", required=True)
    p.add_argument("--confirm", default=""); p.add_argument("--force", action="store_true")
    a = ap.parse_args()
    try:
        if a.cmd == "export":
            print(json.dumps(export(a.out), ensure_ascii=False, indent=2))
        elif a.cmd == "inspect":
            print(json.dumps(inspect(a.zip), ensure_ascii=False, indent=2))
        else:
            print(json.dumps(import_zip(a.zip, a.into, a.confirm, a.force), ensure_ascii=False, indent=2))
        return 0
    except Exception as e:  
        print("ERROR:", e)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
