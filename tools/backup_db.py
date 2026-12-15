# -*- coding: utf-8 -*-
"""tools/backup_db.py — 每日数据库快照（2026-11-03）

背景：换机后微信本地只剩 5 条，`data/bridge.db` 成了聊天记录与记忆的**唯一副本**。
本脚本用 SQLite 在线备份 API 做一致性快照（可与运行中的服务并发，不锁死写入），
写完后立刻校验 `quick_check` 与消息条数，并按份数保留。

用法：
    .venv\\Scripts\\python.exe tools/backup_db.py            # 备份 + 清理旧份
    .venv\\Scripts\\python.exe tools/backup_db.py --keep 14
    .venv\\Scripts\\python.exe tools/backup_db.py --dry-run  # 只报告将删哪些
"""
from __future__ import annotations

import argparse
import os
import re
import shutil
import sqlite3
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if sys.stdout is not None:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

NAME_RE = re.compile(r"^db_(\d{8})_(\d{4,6})$")


def _log(msg: str) -> None:
    line = time.strftime("%Y-%m-%d %H:%M:%S") + " " + msg
    print(line)
    try:
        os.makedirs(os.path.join(ROOT, "logs"), exist_ok=True)
        with open(os.path.join(ROOT, "logs", "backup.log"), "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except OSError:
        pass


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--keep", type=int, default=14, help="保留最近 N 份（默认 14）")
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()

    src = os.path.join(ROOT, "data", "bridge.db")
    bdir = os.path.join(ROOT, "backup")
    if not os.path.exists(src):
        _log(f"❌ 源库不存在：{src}")
        return 1

    stamp = time.strftime("%Y%m%d_%H%M%S")   
    out_dir = os.path.join(bdir, f"db_{stamp}")
    out = os.path.join(out_dir, "bridge.db")

    if a.dry_run:
        _log("[dry-run] 将备份到 " + os.path.relpath(out_dir, ROOT))
    else:
        os.makedirs(out_dir, exist_ok=True)
        t0 = time.time()
        with sqlite3.connect(src) as s, sqlite3.connect(out) as d:
            s.backup(d)                      
        size = os.path.getsize(out) / 2**20
        c = sqlite3.connect(out)
        ok = c.execute("pragma quick_check").fetchone()[0]
        n = c.execute("select count(*) from messages").fetchone()[0]
        c.close()
        if ok != "ok":
            _log(f"❌ 备份校验失败 quick_check={ok} → {out}")
            return 2
        _log(f"✅ 备份完成 {os.path.relpath(out, ROOT)}｜{size:.1f} MB｜{n} 条消息｜"
             f"quick_check=ok｜{time.time() - t0:.1f}s")

    
    items: list[tuple[str, str]] = []
    for name in os.listdir(bdir):
        m = NAME_RE.match(name)
        if m and os.path.isdir(os.path.join(bdir, name)):
            items.append((m.group(1) + m.group(2), name))
    items.sort(reverse=True)
    old = items[a.keep:]
    for _, name in old:
        p = os.path.join(bdir, name)
        if a.dry_run:
            _log(f"[dry-run] 将删除旧备份 {name}")
        else:
            shutil.rmtree(p, ignore_errors=True)
            _log(f"已删除旧备份 {name}（超出 {a.keep} 份）")

    _log(f"当前保留 {min(len(items), a.keep)} 份快照")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception:  
        import traceback
        os.makedirs(os.path.join(ROOT, "logs"), exist_ok=True)
        with open(os.path.join(ROOT, "logs", "backup_error.log"), "a", encoding="utf-8") as f:
            f.write(time.strftime("%Y-%m-%d %H:%M:%S") + "\n")
            traceback.print_exc(file=f)
            f.write("\n")
        sys.exit(1)
