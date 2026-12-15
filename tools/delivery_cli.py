# -*- coding: utf-8 -*-
"""tools/delivery_cli.py — 交付化能力命令行（控制台之外的兜底）。

用法：
    python tools\\delivery_cli.py doctor [--network]
    python tools\\delivery_cli.py diag
    python tools\\delivery_cli.py backup
    python tools\\delivery_cli.py export --days 30 --fmt md --chat ""
    python tools\\delivery_cli.py capacity
    python tools\\delivery_cli.py retention --days 90 [--apply CLEAN]
    python tools\\delivery_cli.py update-status
    python tools\\delivery_cli.py persona-export public_a
    python tools\\delivery_cli.py persona-import dist\\personas\\x.persona.zip [--force]
    python tools\\delivery_cli.py persona-rebuild
    python tools\\delivery_cli.py industry-list
    python tools\\delivery_cli.py industry-apply dental --confirm APPLY
    python tools\\delivery_cli.py kb-import data\\faq.csv --scope dental
"""
from __future__ import annotations

import argparse
import json
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)


def _print(obj):
    print(json.dumps(obj, ensure_ascii=False, indent=2))


def main() -> int:
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("doctor"); p.add_argument("--network", action="store_true")
    sub.add_parser("diag")
    sub.add_parser("backup")
    p = sub.add_parser("export")
    p.add_argument("--days", type=int, default=30)
    p.add_argument("--fmt", default="md", choices=["md", "json"])
    p.add_argument("--chat", default="")
    sub.add_parser("capacity")
    p = sub.add_parser("retention")
    p.add_argument("--days", type=int, default=90)
    p.add_argument("--apply", default="")
    sub.add_parser("update-status")
    sub.add_parser("update-check")
    sub.add_parser("update-download")
    p = sub.add_parser("update-apply"); p.add_argument("file"); p.add_argument("--confirm", default="")
    p = sub.add_parser("persona-export"); p.add_argument("profile")
    p = sub.add_parser("persona-validate"); p.add_argument("path")
    p = sub.add_parser("persona-import")
    p.add_argument("path"); p.add_argument("--force", action="store_true")
    sub.add_parser("persona-rebuild")
    sub.add_parser("industry-list")
    p = sub.add_parser("industry-preview"); p.add_argument("id")
    p = sub.add_parser("industry-apply"); p.add_argument("id"); p.add_argument("--confirm", default="")
    p = sub.add_parser("kb-import"); p.add_argument("path"); p.add_argument("--scope", default="")
    p = sub.add_parser("config-history"); p.add_argument("--diff", default="")

    a = ap.parse_args()
    from bridge.web import delivery_api as da
    try:
        if a.cmd == "doctor":
            r = da.doctor(network=a.network)
            for x in r["items"]:
                print(f"[{x['status'].upper():4}] {x['name']}: {x['detail']}" +
                      (f"  → {x['hint']}" if x["hint"] else ""))
            print("OK" if r["ok"] else f"FAIL {r['fails']}")
            return 0 if r["ok"] else 1
        if a.cmd == "diag":
            _print(da.diag_bundle())
        elif a.cmd == "backup":
            _print(da.backup_now())
        elif a.cmd == "export":
            _print(da.export_messages(a.chat, a.days, a.fmt))
        elif a.cmd == "capacity":
            _print(da.capacity())
        elif a.cmd == "retention":
            _print(da.retention_apply(a.days, a.apply) if a.apply else da.retention_plan(a.days))
        elif a.cmd == "update-status":
            _print(da.update_status())
        elif a.cmd == "update-check":
            _print(da.update_check())
        elif a.cmd == "update-download":
            _print(da.update_download())
        elif a.cmd == "update-apply":
            _print(da.update_apply(a.file, a.confirm))
        elif a.cmd == "persona-export":
            _print(da.persona_export(a.profile))
        elif a.cmd == "persona-validate":
            _print(da.persona_validate(a.path))
        elif a.cmd == "persona-import":
            _print(da.persona_import(a.path, force=a.force))
        elif a.cmd == "persona-rebuild":
            _print(da.public_rebuild())
        elif a.cmd == "industry-list":
            for x in da.industry_list():
                print(f"{x['id']:14} {x['name']}  字段{x['fields']} 知识{x['kb']} 跟进{x['followups']}")
        elif a.cmd == "industry-preview":
            _print(da.industry_preview(a.id))
        elif a.cmd == "industry-apply":
            _print(da.industry_apply(a.id, a.confirm))
        elif a.cmd == "kb-import":
            _print(da.kb_import(a.path, a.scope))
        elif a.cmd == "config-history":
            _print({"items": da.config_versions(), "diff": da.config_diff(a.diff) if a.diff else ""})
        return 0
    except Exception as e:  
        print(f"ERROR: {e}")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
