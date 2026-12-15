# -*- coding: utf-8 -*-
"""tools/memory_admin.py — 长期记忆分层管理（v3.0.3 / 批次 3 第 8 项）

A 方案的可执行部分：**不删旧记录、不把全部记忆塞进 prompt**，只做"分层索引 + 可选摘要"。

    --rollup            按月统计消息量，写入 months 表（幂等，可反复跑）
    --list              列出各月条数与已有摘要
    --search 关键词      全量原文检索（FTS5）
    --summary 2026-11   用 LLM 给某个月生成一段摘要（写库，不覆盖原文）
    --size              看数据库体积，超过阈值给提示（--warn-mb 500）

设计边界（重要）：
    · 原文永远留在 messages（append-only）+ FTS；本工具只加索引与摘要；
    · `--summary` 会调模型，**不自动跑**——花钱的动作必须由人触发；
    · 摘要失败绝不编造：报错退出，不写半成品。
"""
from __future__ import annotations

import argparse
import os
import sys
import time
from datetime import datetime

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.stdout.reconfigure(encoding="utf-8", errors="replace")


def _fmt(ts: int | None) -> str:
    if not ts:
        return "-"
    return datetime.fromtimestamp(int(ts)).strftime("%Y-%m-%d %H:%M")


def cmd_rollup(st) -> int:
    rows = st.rollup_months()
    print(f"已汇总 {len(rows)} 个月")
    for r in rows[-6:]:
        print(f"  {r['month']}  {r['count']:>6} 条  {_fmt(r['first'])} → {_fmt(r['last'])}")
    return 0


def cmd_list(st) -> int:
    ms = st.list_months()
    if not ms:
        print("还没有月度索引，先跑 --rollup")
        return 0
    print(f"{'月份':<9}{'条数':>7}  {'摘要'}")
    for m in ms:
        s = (m.get("summary") or "").replace("\n", " ")[:40]
        print(f"{m['month']:<9}{m['count']:>7}  {s or '（无）'}")
    return 0


def cmd_search(st, q: str, limit: int = 10) -> int:
    hits = st.search(q, limit=limit) or []
    print(f"命中 {len(hits)} 条")
    for h in hits:
        d = h.get("direction")
        who = "她" if d == "out" else "你"
        print(f"  [{_fmt(h.get('ts'))}] {who}: {str(h.get('content'))[:80]}")
    return 0


def cmd_size(st, db_path: str, warn_mb: float) -> int:
    size = os.path.getsize(db_path) if os.path.exists(db_path) else 0
    mb = size / (1024 * 1024)
    n = st.conn.execute("SELECT count(*) FROM messages").fetchone()[0]
    print(f"数据库 {mb:.1f} MB / 消息 {n} 条")
    if mb >= warn_mb:
        print(f"⚠️ 已超过提示阈值 {warn_mb:.0f} MB —— 建议跑一次 weekly_archive，"
              f"并考虑把老月份导出成只读归档（原文不会删）")
        st.audit("db_size_warn", f"size_mb={mb:.1f} messages={n}")
        return 3
    print("✅ 体积正常")
    return 0


def cmd_summary(st, month: str, limit: int = 400) -> int:
    from bridge.reader import load_config
    from bridge.llm import LLMClient

    rows = st.conn.execute(
        "SELECT direction,content,ts FROM messages WHERE dup_of IS NULL "
        "AND substr(strftime('%Y-%m', ts, 'unixepoch', 'localtime'),1,7)=? "
        "ORDER BY ts LIMIT ?", (month, limit)).fetchall()
    if not rows:
        print(f"{month} 没有消息，无法生成摘要")
        return 1
    lines = []
    for d, c, ts in rows:
        who = "她" if d == "out" else "对方"
        lines.append(f"{who}: {str(c)[:80]}")
    cfg = load_config(os.path.join(ROOT, "config.yaml"))
    llm = LLMClient(cfg["llm"])
    prompt = ("下面是一个月和某人的微信聊天片段。请用 3–5 句话总结这个月发生了什么、"
              "关系有什么变化、有没有没说完的事。只输出总结本身，不要评价。\n\n"
              + "\n".join(lines))
    try:
        txt = (llm.chat([{"role": "user", "content": prompt}],
                        max_tokens=500, thinking="disabled") or "").strip()
    except Exception as e:  
        print(f"❌ 生成失败（不写半成品）：{e!r}")
        return 2
    if not txt:
        print("❌ 模型返回空，未写入")
        return 2
    st.set_month_summary(month, txt)
    st.audit("month_summary", f"{month} len={len(txt)}")
    print(f"✅ {month} 摘要已写入（{len(txt)} 字）：\n{txt}")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--rollup", action="store_true")
    ap.add_argument("--list", action="store_true")
    ap.add_argument("--search", default="")
    ap.add_argument("--summary", default="")
    ap.add_argument("--size", action="store_true")
    ap.add_argument("--warn-mb", type=float, default=500)
    ap.add_argument("--limit", type=int, default=10)
    a = ap.parse_args()

    from bridge.reader import load_config
    from bridge.store import Store
    cfg = load_config(os.path.join(ROOT, "config.yaml"))
    db_path = os.path.join(ROOT, cfg["storage"]["db_path"])
    st = Store(db_path)
    try:
        if a.rollup:
            return cmd_rollup(st)
        if a.list:
            return cmd_list(st)
        if a.search:
            return cmd_search(st, a.search, a.limit)
        if a.summary:
            return cmd_summary(st, a.summary)
        if a.size:
            return cmd_size(st, db_path, a.warn_mb)
        ap.print_help()
        return 0
    finally:
        st.close()


if __name__ == "__main__":
    sys.exit(main())
