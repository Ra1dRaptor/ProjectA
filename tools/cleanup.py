# -*- coding: utf-8 -*-
"""tools/cleanup.py — 手工执行一次清理（与 supervisor 每 24h 的自动清理同一套逻辑）

用法：
    python tools/cleanup.py --dry-run     # 只算将删多少，不动任何文件
    python tools/cleanup.py               # 真删
    python tools/cleanup.py --no-db       # 不动数据库（只清日志/媒体/备份）

策略（config.yaml）：
    logging.keep_days               = 30   日志保留天数
    storage.media_retention_days    = 90   inbox/outbox 媒体保留天数
    storage.audit_retention_days    = 180  audit 表保留天数
    storage.backup_weekly_keep      = 8    周备份保留份数
    storage.backup_monthly_keep     = 6    月备份保留份数

安全边界：
  · 聊天正文（messages）**永不清理**；
  · `backup/migrate_*`、`reset_*`、`versions/` 不动（历史件不删不改）；
  · `--dry-run` 不写任何文件、不改任何行。
"""
from __future__ import annotations

import argparse
import json
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)


def main() -> int:
    ap = argparse.ArgumentParser(description="ProjectA 清理（日志/媒体/审计/备份/月报封存）")
    ap.add_argument("--dry-run", action="store_true", help="只统计，不真删")
    ap.add_argument("--no-db", action="store_true", help="不处理数据库（审计/月报）")
    args = ap.parse_args()

    from tools.supervisor import run_cleanup, _cfg

    cfg = _cfg()
    rep = run_cleanup(cfg, dry_run=args.dry_run, with_db=not args.no_db)
    print(json.dumps(rep, ensure_ascii=False, indent=1))
    if args.dry_run:
        print("\n[dry-run] 以上为预计删除量，未改动任何文件或数据。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
