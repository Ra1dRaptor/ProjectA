# -*- coding: utf-8 -*-
"""tools/reset_memory.py — 一键重置：清空记忆 + 恢复人格初始状态

用途：开始测试前要一个干净的起点。

⚠️ 这是**破坏性操作**。执行前会自动完整备份，可随时还原。

用法：
    python tools\\reset_memory.py              预览（不执行，只列出将清除的内容）
    python tools\\reset_memory.py --apply      执行（先自动备份）
    python tools\\reset_memory.py --apply --keep-audit   保留审计日志

清除内容：
    消息正文与全文索引 / 情景记忆 / 关系与情绪状态 /
    主动消息记录 / 任务记录 / 发送重试队列 / 长期记忆画像 /
    收到的媒体文件 / 导出的聊天归档 / 人格构建器草稿与语料产物

保留内容（刻意不清）：
    · cursor 游标 —— 清了会导致服务重读旧消息并重复回复
    · 配置与人设本体 —— 人设恢复为初始状态，但设定内容保留
    · logs/ —— 运行日志，与"记忆"无关
"""
from __future__ import annotations

import os
import shutil
import sqlite3
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)






TABLES = [
    ("messages", "消息正文"),
    ("messages_fts", "全文索引"),
    ("episodes", "情景记忆（M4）"),
    ("state_kv", "关系与情绪状态（M5/M6）"),
    ("proactive_log", "主动消息记录"),
    ("tasks", "任务记录"),
    ("outbox_queue", "发送重试队列"),
    ("audit", "审计日志"),
    ("chat_digest", "按会话长期记忆"),
    ("memory_snapshots", "记忆快照"),
    ("memory_events", "记忆事件账本"),
    ("memory_months", "月度记忆"),
    ("group_digest", "群聊日摘要"),
    ("group_reminders", "群定时提醒"),
    ("reminders", "一次性提醒"),
    ("bindings", "商家客户绑定"),
    ("owner_reports", "老板汇报记录"),
    ("goals", "成长目标"),
    ("checkins", "目标打卡"),
    ("reviews", "每周复盘"),
    ("topic_ledger", "主动话题账本"),
]


DATA_FILES = [
    ("data/memory_digest.json", "长期记忆画像（M3）"),
]


CLEAR_DIRS = [
    ("inbox", "收到的媒体文件"),
    ("outbox", "发出的媒体文件"),
    ("archive", "导出的聊天归档"),
]


PERSONA_ARTIFACTS = [
    ("persona/draft.json", "人格构建器草稿（问卷/自述累积）"),
    ("persona/style_profile.yaml", "语料导入的风格画像"),
    ("persona/examples_auto.yaml", "语料导入的真实示例"),
    ("persona/corpus_import_report.md", "语料导入分析报告"),
]


def human(n: int) -> str:
    for u in ("B", "KB", "MB", "GB"):
        if n < 1024:
            return f"{n:.0f} {u}"
        n /= 1024.0
    return f"{n:.1f} TB"


def dir_size(p: str) -> tuple[int, int]:
    total = 0
    cnt = 0
    for dp, _dn, fs in os.walk(p):
        for f in fs:
            try:
                total += os.path.getsize(os.path.join(dp, f))
                cnt += 1
            except OSError:
                pass
    return total, cnt


def preview() -> dict:
    from bridge.reader import load_config

    cfg = load_config(os.path.join(ROOT, "config.yaml"))
    db = os.path.join(ROOT, cfg["storage"]["db_path"])

    print("=" * 68)
    print(" 将清除的内容（预览，尚未执行）")
    print("=" * 68)

    counts: dict[str, int] = {}
    if os.path.exists(db):
        try:
            conn = sqlite3.connect(db)
            for t, label in TABLES:
                try:
                    n = conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
                except sqlite3.Error:
                    n = -1            
                counts[t] = n
                shown = "（无此表）" if n < 0 else f"{n} 条"
                print(f"  · {label:<26} {shown}")
            cur = conn.execute("SELECT COUNT(*) FROM cursor").fetchone()[0]
            print(f"  · {'游标 cursor（保留）':<26} {cur} 条 ← 刻意不清")
            conn.close()
        except sqlite3.Error as e:
            print(f"  ⚠️ 读取数据库失败：{e!r}")
    else:
        print("  （数据库不存在）")

    print()
    for rel, label in DATA_FILES:
        p = os.path.join(ROOT, rel)
        if os.path.exists(p):
            print(f"  · {label:<26} {human(os.path.getsize(p))}  （{rel}）")

    for rel, label in CLEAR_DIRS:
        p = os.path.join(ROOT, rel)
        if os.path.isdir(p):
            sz, cnt = dir_size(p)
            print(f"  · {label:<26} {cnt} 个文件 / {human(sz)}  （{rel}/）")

    print()
    print(" 人格侧（不清人设本体，只清产物）：")
    for rel, label in PERSONA_ARTIFACTS:
        p = os.path.join(ROOT, rel)
        mark = "存在" if os.path.exists(p) else "（无）"
        print(f"  · {label:<26} {mark}")

    print()
    print(" 保留：persona/persona.yaml（人设本体）、config*.yaml、logs/、dist/")
    return {"counts": counts}


def backup() -> str:
    stamp = time.strftime("%Y%m%d_%H%M%S")
    dst = os.path.join(ROOT, "backup", f"reset_{stamp}")
    os.makedirs(dst, exist_ok=True)

    from bridge.reader import load_config
    cfg = load_config(os.path.join(ROOT, "config.yaml"))
    db = os.path.join(ROOT, cfg["storage"]["db_path"])

    n = 0
    
    if os.path.exists(db):
        os.makedirs(os.path.join(dst, "data"), exist_ok=True)
        try:
            src = sqlite3.connect(db)
            out = sqlite3.connect(os.path.join(dst, "data", "bridge.db"))
            src.backup(out)          
            out.close()
            src.close()
            n += 1
        except sqlite3.Error as exc:
            
            raise RuntimeError("安全备份失败，已中止重置：%r" % (exc,)) from exc
    
    for rel, _ in DATA_FILES:
        p = os.path.join(ROOT, rel)
        if os.path.exists(p):
            d = os.path.join(dst, os.path.dirname(rel))
            os.makedirs(d, exist_ok=True)
            shutil.copy2(p, os.path.join(dst, rel))
            n += 1
    
    for rel, _ in PERSONA_ARTIFACTS:
        p = os.path.join(ROOT, rel)
        if os.path.exists(p):
            d = os.path.join(dst, os.path.dirname(rel))
            os.makedirs(d, exist_ok=True)
            shutil.copy2(p, os.path.join(dst, rel))
            n += 1
    
    pp = os.path.join(ROOT, "persona", "persona.yaml")
    if os.path.exists(pp):
        os.makedirs(os.path.join(dst, "persona"), exist_ok=True)
        shutil.copy2(pp, os.path.join(dst, "persona", "persona.yaml"))
        n += 1
    
    for rel, _ in CLEAR_DIRS:
        p = os.path.join(ROOT, rel)
        if os.path.isdir(p) and os.listdir(p):
            shutil.copytree(p, os.path.join(dst, rel), dirs_exist_ok=True)
            n += 1
    return dst


def apply(keep_audit: bool = False) -> None:
    bak = backup()
    print(f"  ✅ 已完整备份 → {os.path.relpath(bak, ROOT)}")
    print()

    from bridge.reader import load_config
    cfg = load_config(os.path.join(ROOT, "config.yaml"))
    db = os.path.join(ROOT, cfg["storage"]["db_path"])

    cleared = 0
    failed_tables: list[str] = []
    if os.path.exists(db):
        conn = sqlite3.connect(db)
        conn.execute("PRAGMA busy_timeout=8000")
        for t, label in TABLES:
            if keep_audit and t == "audit":
                print(f"  · 跳过 {label}（--keep-audit）")
                continue
            try:
                conn.execute(f"DELETE FROM {t}")
                cleared += 1
            except sqlite3.Error as e:
                failed_tables.append(t)
                print(f"  ⚠️ 清空 {t} 失败：{e!r}")
        conn.commit()
        try:
            conn.execute("VACUUM")
        except sqlite3.Error:
            pass
        conn.close()
        print(f"  ✅ 已清空 {cleared} 张表（游标保留）")

    for rel, label in DATA_FILES:
        p = os.path.join(ROOT, rel)
        if os.path.exists(p):
            os.remove(p)
            print(f"  ✅ 已删除 {label}")

    for rel, label in CLEAR_DIRS:
        p = os.path.join(ROOT, rel)
        if os.path.isdir(p):
            cnt = len(os.listdir(p))
            if cnt:
                for f in os.listdir(p):
                    fp = os.path.join(p, f)
                    try:
                        os.remove(fp) if os.path.isfile(fp) else shutil.rmtree(fp)
                    except OSError:
                        pass
                print(f"  ✅ 已清空 {label}（{cnt} 项）")

    for rel, label in PERSONA_ARTIFACTS:
        p = os.path.join(ROOT, rel)
        if os.path.exists(p):
            os.remove(p)
            print(f"  ✅ 已删除 {label}")

    print()
    print("=" * 68)
    
    if failed_tables:
        print(" ⚠️ 部分数据未能清空（partial）：" + ", ".join(failed_tables))
        print("    可从备份还原后重试：", os.path.relpath(bak, ROOT))
    else:
        print(" 重置完成")
    print("=" * 68)
    print(" 人设本体（persona/persona.yaml）保持初始状态，未改动。")
    print(" 关系与情绪状态已清零，重启后按 config.yaml 的 relation 重新建立：")
    try:
        for c in ((cfg.get("wechat") or {}).get("contacts") or []):
            print(f"   · {c.get('name')}（{c.get('wxid')}）→ "
                  f"{c.get('relation') or '（默认）'}")
    except Exception:  
        pass
    print()
    print(" ⚠️ 请重启服务使重置生效：")
    print("    1) 结束 python.exe 进程")
    print("    2) 双击 run_bridge.bat")
    print()
    print(f" 备份位置：{os.path.relpath(bak, ROOT)}")
    print(" 如需还原：把该目录里的文件复制回原位即可。")


def main() -> None:
    args = sys.argv[1:]
    doit = "--apply" in args
    keep_audit = "--keep-audit" in args
    preview()
    if not doit:
        print()
        print(" 以上仅为预览。确认无误后执行：")
        print("    python tools\\reset_memory.py --apply")
        return
    print()
    print(" 开始执行（已自动备份）…")
    print()
    apply(keep_audit=keep_audit)


if __name__ == "__main__":
    main()
