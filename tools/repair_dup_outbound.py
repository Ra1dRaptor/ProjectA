# -*- coding: utf-8 -*-
"""repair_dup_outbound.py — v2.9.13 一次性修复：处理外发消息"同一条存两份"的历史数据。

背景
    外发消息存在两套键空间：
      ① 本地发送记录  <chat_id>:<local_id>                （权威来源）
      ② wxcli 回读    <chat_id>:out:<ms 时间戳>:<hash>     （派生记录，与①重复）
    v2.9.13 起 store.add_message() 已在写入侧做一对一配对去重，
    但历史数据（2026-10-17 起）仍留有冗余行，本脚本处理历史部分。

处理方式（★ 不删数据）
    给冗余回读行写 messages.dup_of = <对应本地键>，
    读取侧（recent_messages / search）默认过滤 dup_of IS NULL，
    因此 recap / episode / 记忆摘要 / 回忆检索 不再看到双份；
    原行仍在库里，随时可用 --undo 还原为未标记。符合"聊天记录永久保留"原则。

配对规则（一对一，非"见同内容就删"）
    同 chat、同方向 out、同 content、|Δt| ≤ window（默认 300s），按时间最近贪心配对；
    只有"多出来的"回读行才标记。AI 真连发两句相同内容时不会被误判。

用法
    python tools/repair_dup_outbound.py                  # 预演
    python tools/repair_dup_outbound.py --apply          # 标记
    python tools/repair_dup_outbound.py --undo           # 全部撤销标记
    python tools/repair_dup_outbound.py --apply --window 600
"""
from __future__ import annotations

import argparse
import os
import re
import shutil
import sqlite3
import sys
import time
from collections import defaultdict

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_RE_READBACK = re.compile(r":out:\d{10,}")


def is_readback(key: str) -> bool:
    return bool(_RE_READBACK.search(key or ""))


def has_dup_col(db: sqlite3.Connection) -> bool:
    return any(r[1] == "dup_of" for r in db.execute("PRAGMA table_info(messages)"))


def find_pairs(db: sqlite3.Connection, window: int) -> list[tuple]:
    """返回 [(readback_key, local_key, dt_seconds), ...]，即需要标记为重复的回读行。"""
    cols = "id, msg_key, chat_id, content, ts" + (", dup_of" if has_dup_col(db) else ", NULL")
    rows = db.execute(
        "SELECT " + cols + " FROM messages"
        " WHERE direction='out' AND content IS NOT NULL AND content<>''"
        " ORDER BY chat_id, content, ts"
    ).fetchall()
    groups: dict[tuple, list] = defaultdict(list)
    for r in rows:
        if r[5]:          
            continue
        groups[(r[2], r[3])].append(r)

    pairs: list[tuple] = []
    for (_chat, _content), items in groups.items():
        local = [x for x in items if not is_readback(x[1])]
        read = [x for x in items if is_readback(x[1])]
        if not local or not read:
            continue
        used: set[int] = set()
        for rk in read:
            best, best_dt = None, window + 1
            for i, lk in enumerate(local):
                if i in used:
                    continue
                dt = abs(int(rk[4]) - int(lk[4]))
                if dt <= window and dt < best_dt:
                    best, best_dt = i, dt
            if best is not None:
                used.add(best)
                pairs.append((rk[1], local[best][1], best_dt))
    return pairs


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default=os.path.join(ROOT, "data", "bridge.db"))
    ap.add_argument("--window", type=int, default=300, help="配对时间窗（秒），默认 300")
    ap.add_argument("--apply", action="store_true", help="写入 dup_of 标记（默认只预演）")
    ap.add_argument("--undo", action="store_true", help="撤销全部 dup_of 标记")
    a = ap.parse_args()

    if not os.path.exists(a.db):
        print(f"[FAIL] 数据库不存在: {a.db}")
        return 2

    db = sqlite3.connect(a.db)
    db.execute("PRAGMA busy_timeout=8000")

    if a.undo:
        if not has_dup_col(db):
            print("本库无 dup_of 列，无需撤销。")
            return 0
        with db:
            cur = db.execute("UPDATE messages SET dup_of=NULL WHERE dup_of IS NOT NULL")
            db.execute("INSERT INTO audit(action,detail,ts) VALUES(?,?,?)",
                       ("dup_outbound_undo", f"restored={cur.rowcount}", int(time.time())))
        print(f"已撤销标记: {cur.rowcount} 条（数据本来就未被删除）")
        return 0

    total = db.execute("SELECT COUNT(*) FROM messages").fetchone()[0]
    readback = db.execute("SELECT COUNT(*) FROM messages WHERE msg_key LIKE '%:out:%'").fetchone()[0]
    marked = db.execute("SELECT COUNT(*) FROM messages WHERE dup_of IS NOT NULL").fetchone()[0] \
        if has_dup_col(db) else 0
    pairs = find_pairs(db, a.window)

    print(f"库: {a.db}")
    print(f"窗口: {a.window}s")
    print(f"修复前: 消息 {total} 条 / 回读键 {readback} 条 / 已标记重复 {marked} 条")
    print(f"本次可标记: {len(pairs)} 条")
    if pairs:
        dt_all = [p[2] for p in pairs]
        print(f"配对时间差: min={min(dt_all)}s  max={max(dt_all)}s")
        print("样例（最多 5 条）:")
        for rkey, lkey, dt in pairs[:5]:
            print(f"  - {rkey}  ⇄  {lkey}   Δt={dt}s")

    if not a.apply:
        print("\n[DRY-RUN] 未修改数据库。确认后加 --apply。")
        return 0

    
    stamp = time.strftime("%Y%m%d_%H%M%S")
    bdir = os.path.join(ROOT, "backup", f"dup_repair_{stamp}")
    os.makedirs(bdir, exist_ok=True)
    bpath = os.path.join(bdir, "bridge.db")
    shutil.copy2(a.db, bpath)
    log_path = os.path.join(bdir, "marked_pairs.txt")
    with open(log_path, "w", encoding="utf-8") as f:
        for rkey, lkey, dt in pairs:
            f.write(f"{rkey}\t{lkey}\t{dt}\n")
    print(f"\n已备份 → {bpath}")
    print(f"已记录配对清单 → {log_path}")

    if not has_dup_col(db):
        db.execute("ALTER TABLE messages ADD COLUMN dup_of TEXT")
        db.commit()
        print("已补 dup_of 列")

    done = 0
    with db:
        for rkey, lkey, _dt in pairs:
            cur = db.execute("UPDATE messages SET dup_of=? WHERE msg_key=?", (lkey, rkey))
            done += cur.rowcount
        db.execute("INSERT INTO audit(action,detail,ts) VALUES(?,?,?)",
                   ("dup_outbound_repaired",
                    f"marked={done} window={a.window}s backup={os.path.basename(bdir)}",
                    int(time.time())))

    live = db.execute("SELECT COUNT(*) FROM messages WHERE dup_of IS NULL").fetchone()[0]
    print(f"\n标记完成: {done} 条")
    print(f"有效消息: {live} 条（总行数仍为 {total}，未删除任何数据）")
    print(f"还原: python tools/repair_dup_outbound.py --undo")
    return 0


if __name__ == "__main__":
    sys.exit(main())
