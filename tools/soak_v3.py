# -*- coding: utf-8 -*-
"""tools/soak_v3.py — 浸泡测试（S7 稳定性）

按"每条消息的真实路径"循环驱动，观察**内存 / 线程 / 错误**是否随时间漂移：

    每次 tick：装配 system prompt（含检索 + 状态块）→ 角色引擎走一轮

用法：
    python tools/soak_v3.py --minutes 3          # 快速浸泡（开发期）
    python tools/soak_v3.py --hours 24           # 24h 稳定性（S7 正式验收）
"""
from __future__ import annotations

import argparse
import json
import math
import os
import sys
import threading
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.stdout.reconfigure(encoding="utf-8", errors="replace")


def _positive(value: str) -> float:
    number = float(value)
    if not math.isfinite(number) or number <= 0:
        raise argparse.ArgumentTypeError("必须是有限正数")
    return number


def _parse_args(argv=None):
    ap = argparse.ArgumentParser()
    duration = ap.add_mutually_exclusive_group()
    duration.add_argument("--minutes", type=_positive)
    duration.add_argument("--hours", type=_positive)
    ap.add_argument("--interval", type=_positive, default=1.0)
    ap.add_argument("--live-db", action="store_true",
                    help="直接用线上库（默认用副本，避免与运行中的服务抢锁）")
    a = ap.parse_args(argv)
    total = a.hours * 3600 if a.hours is not None else (a.minutes or 3.0) * 60
    if not math.isfinite(total):
        ap.error("换算为秒的时长必须有限")
    return a, total


def main() -> int:
    a, total = _parse_args()

    import psutil
    from bridge.reader import load_config
    from bridge.store import Store
    from bridge import persona_core as pc
    from bridge.state_engine import StateEngine
    from bridge.persona_core.relation import RoleplayEngine
    import yaml

    cfg = load_config(os.path.join(ROOT, "config.yaml"))
    
    db_path = cfg["storage"]["db_path"]
    if not a.live_db:
        import sqlite3
        soak_dir = os.path.join(ROOT, "data", "eval", "_soak")
        os.makedirs(soak_dir, exist_ok=True)
        copy = os.path.join(soak_dir, "bridge.db")
        if os.path.exists(copy):
            os.remove(copy)
        try:
            with sqlite3.connect(db_path) as src, sqlite3.connect(copy) as dst:
                src.backup(dst)
            db_path = copy
            print(f"用库副本：{os.path.relpath(copy, ROOT)}（线上库不受影响）")
        except Exception as e:  
            
            
            print(f"❌ 数据库备份失败，拒绝改用线上库：{e!r}\n"
                  f"   如确需直接访问活动库，请显式加 --live-db。")
            return 2
    if a.live_db:
        print(f"⚠ 直接访问活动数据库：{db_path}")
    st = Store(db_path)
    per = yaml.safe_load(open(os.path.join(ROOT, "persona", "persona.yaml"), encoding="utf-8"))
    se = StateEngine(cfg, st, per)
    rp = RoleplayEngine(st, cfg=cfg)
    aud = cfg["wechat"]["target_wxid"]
    proc = psutil.Process()
    th0 = threading.active_count()
    mem0 = proc.memory_info().rss
    errs: list[str] = []
    ticks = 0
    t0 = time.time()
    PLAIN = {"ok": True, "affects": [], "strength": "mild", "insight": "no"}

    print(f"浸泡开始：{total/60:.1f} 分钟｜间隔 {a.interval}s｜对象 {aud}")
    while time.time() - t0 < total:
        ticks += 1
        try:
            txt = pc.system_prompt(aud, rules_persona=per, context_blocks=["- 测试上下文"])
            if not txt:
                errs.append("system_prompt 为空")
            se.relationship(aud)
            se.emotion(aud)
            if ticks % 5 == 0:
                rp.on_turn(aud, PLAIN, now=time.time())
            pc.retrieve("今天下雨了", k=3, audience_id=aud, store=st, chat_id=aud)
        except Exception as e:  
            errs.append(repr(e)[:120])
        if ticks % 60 == 0:
            rss = proc.memory_info().rss
            print(f"  {ticks} tick｜{(time.time()-t0)/60:.1f} min｜"
                  f"内存 +{(rss-mem0)/1024/1024:.1f}MB｜线程 {threading.active_count()}")
        time.sleep(a.interval)

    rss = proc.memory_info().rss
    th1 = threading.active_count()
    rep = {"minutes": round((time.time() - t0) / 60, 2), "ticks": ticks,
           "errors": len(errs), "error_samples": errs[:5],
           "mem_growth_mb": round((rss - mem0) / 1024 / 1024, 2),
           "threads": [th0, th1]}
    out = os.path.join(ROOT, "data", "eval", f"soak_{time.strftime('%Y%m%d_%H%M')}.json")
    with open(out, "w", encoding="utf-8") as f:
        json.dump(rep, f, ensure_ascii=False, indent=2)
    st.close()

    ok = rep["errors"] == 0 and rep["mem_growth_mb"] < 50 and th1 <= th0
    print("=" * 60)
    print(f"tick {ticks}｜错误 {rep['errors']}｜内存 +{rep['mem_growth_mb']}MB｜线程 {th0}→{th1}")
    print(("✅ 浸泡通过" if ok else "❌ 浸泡未通过") + f"｜报告 {os.path.relpath(out, ROOT)}")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
