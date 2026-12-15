# -*- coding: utf-8 -*-
"""tools/export_archive.py — 聊天记录归档导出（人类可读）

需求对应：需求 2（完整保存并记忆所有聊天记录）。

三层记忆中的第三层：
  L1 原始全量  SQLite messages        —— 已在跑
  L2 全文检索  SQLite FTS5            —— 已在跑
  L3 可读归档  HTML / Markdown 导出    —— 本工具

用途：
  · 灾难恢复（即使服务全崩，聊天记录也能直接查阅）
  · 离线检索与备份

用法：
    python tools/export_archive.py                 # 导出全部会话
    python tools/export_archive.py --chat wxid_placeholder  # 只导某个会话
    python tools/export_archive.py --format md     # 只出 Markdown
    python tools/export_archive.py --since 2026-10-01
"""
from __future__ import annotations

import argparse
import html
import os
import re
import sys
import tempfile
import time
from contextlib import closing
from datetime import datetime

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from bridge.delivery_kit.export import export_slot, iter_rows, read_snapshot
from bridge.reader import load_config

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

HTML_HEAD = """<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8">
<title>聊天记录归档 · {title}</title>
<style>
 body{{font-family:-apple-system,"Segoe UI","Microsoft YaHei",sans-serif;
      background:#f5f5f5;margin:0;padding:24px;color:#222}}
 .wrap{{max-width:760px;margin:0 auto}}
 h1{{font-size:20px;margin:0 0 6px}}
 .meta{{color:#888;font-size:13px;margin-bottom:20px}}
 .row{{margin:10px 0;display:flex}}
 .row.out{{justify-content:flex-end}}
 .bubble{{max-width:72%;padding:9px 13px;border-radius:12px;
         background:#fff;box-shadow:0 1px 2px rgba(0,0,0,.08);
         white-space:pre-wrap;word-break:break-word;font-size:14px;line-height:1.55}}
 .row.out .bubble{{background:#95ec69}}
 .t{{font-size:11px;color:#999;margin:0 6px 4px}}
 .ty{{font-size:11px;color:#bbb;margin-left:6px}}
</style></head><body><div class="wrap">
<h1>{title}</h1>
<div class="meta">共 {count} 条 · 导出时间 {now} · 范围 {rng}</div>
"""


def ts2s(ts: int) -> str:
    try:
        return datetime.fromtimestamp(int(ts)).strftime("%Y-%m-%d %H:%M:%S")
    except Exception:  
        return "?"


def export_html(f, rows, title, count, first_ts, last_ts):
    rng = f"{ts2s(first_ts)} ~ {ts2s(last_ts)}" if count else "无数据"
    f.write(HTML_HEAD.format(title=html.escape(title), count=count,
                             now=time.strftime("%Y-%m-%d %H:%M"), rng=rng))
    last_day = None
    for r in rows:
        stamp = ts2s(r["ts"])
        day = stamp[:10]
        if day != last_day:
            f.write(f'\n<div class="t" style="text-align:center;margin:18px 0 8px">{day}</div>')
            last_day = day
        cls = "out" if r["direction"] == "out" else "in"
        who = "我" if cls == "out" else "对方"
        body = html.escape((r["content"] or "").strip() or f"[{r['msg_type']}]")
        f.write(
            f'\n<div class="row {cls}"><div class="bubble">'
            f'<div class="t">{who} · {stamp[11:16]}'
            f'<span class="ty">{html.escape(str(r["msg_type"] or ""))}</span></div>'
            f'{body}</div></div>')
    f.write("\n</div></body></html>")


def export_md(f, rows, title, count, first_ts, last_ts):
    f.write(f"# 聊天记录归档 · {title}\n\n- 条数：{count}\n"
            f"- 导出时间：{time.strftime('%Y-%m-%d %H:%M')}\n")
    last_day = None
    for r in rows:
        stamp = ts2s(r["ts"])
        day = stamp[:10]
        if day != last_day:
            f.write(f"\n\n## {day}\n")
            last_day = day
        who = "我" if r["direction"] == "out" else "对方"
        body = (r["content"] or "").strip() or f"[{r['msg_type']}]"
        f.write(f"\n- **{stamp[11:16]} {who}**（{r['msg_type']}）：{body}")


def _archive(con, args, since, staging):
    chats = iter_rows(con, "SELECT DISTINCT chat_id FROM messages ORDER BY chat_id")
    where = "FROM messages WHERE chat_id=? AND ts>=?"
    total = 0
    stamp = time.strftime("%Y%m%d_%H%M")
    formats = [(ext, writer) for ext, writer in (("html", export_html), ("md", export_md))
               if args.format in (ext, "both")]
    with closing(chats):
        for (chat,) in [(args.chat,)] if args.chat else chats:
            params = (chat, since)
            count, first_ts, last_ts = con.execute(
                "SELECT count(*), min(ts), max(ts) " + where, params).fetchone()
            if not count:
                print(f"  {chat}: 无消息，跳过")
                continue
            safe = re.sub(r"[^A-Za-z0-9_-]", "_", str(chat))[:80] or "chat"
            stem = f"{safe}_{stamp}"
            candidate = stem
            suffix = 1
            while os.path.exists(os.path.join(staging, f"{candidate}.{formats[0][0]}")):
                suffix += 1
                candidate = f"{stem}_{suffix}"
            for ext, writer in formats:
                p = os.path.join(staging, f"{candidate}.{ext}")
                sql = "SELECT ts, direction, msg_type, content " + where + " ORDER BY ts, id"
                with open(p, "x", encoding="utf-8") as f, closing(iter_rows(con, sql, params)) as rows:
                    writer(f, rows, str(chat), count, first_ts, last_ts)
            total += count
    return total


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--chat", default=None, help="只导这个会话（chat_id）；缺省为全部")
    ap.add_argument("--format", choices=["html", "md", "both"], default="both")
    ap.add_argument("--since", default=None, help="起始日期 YYYY-MM-DD")
    ap.add_argument("--out", default=None, help="输出目录（默认 archive/）")
    ap.add_argument("--db", default=None,
                    help="★ F-035：显式指定导出源库（周归档传本轮快照），缺省才用活动库")
    args = ap.parse_args()

    since = 0
    if args.since:
        try:
            since = int(datetime.strptime(args.since, "%Y-%m-%d").timestamp())
        except (ValueError, OverflowError, OSError):
            ap.error("--since 格式应为 YYYY-MM-DD")

    db_path = args.db
    if db_path is None:
        cfg = load_config(os.path.join(ROOT, "config.yaml"))
        db_path = os.path.join(ROOT, cfg["storage"]["db_path"])
    out_dir = args.out or os.path.join(ROOT, "archive")
    try:
        with export_slot():
            os.makedirs(out_dir, exist_ok=True)
            with tempfile.TemporaryDirectory(prefix=".export-", dir=out_dir) as staging:
                
                with read_snapshot(db_path) as con:
                    total = _archive(con, args, since, staging)
                with os.scandir(staging) as files:
                    for entry in files:
                        p = os.path.join(out_dir, entry.name)
                        os.replace(entry.path, p)
                        print(f"  ✅ {entry.name.rsplit('.', 1)[1].upper()} -> {p}")
    except KeyboardInterrupt:
        print("导出已中断", file=sys.stderr)
        return 130
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 1

    print(f"\n共导出 {total} 条消息到 {out_dir}")
    return 0


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.exit(main())
