# -*- coding: utf-8 -*-
"""bridge/persona_core/story.py — 时间切片与平行 run（S4c，方案 §6.8.9 / §6.8.6）

三件事：
  1. **分期目录**：从编译产物 `report.json` 读 periods（id / 区间 / 事件数）；
  2. **按时间点定位分期**：`resolve_at("2020-04")` → 命中该月的 period；
  3. **run 隔离**：当前 (period, run) 存一个指针键 `rp:ctx:<audience>`，
     状态键 `rp:<audience>:<period>:<run>` 由引擎按其拼装 —— 两个 run 完全不共享。

约束：
  · 只读产物、不改产物；
  · 分区不存在时**报错而不是猜**（`resolve_at` 返回空，调用方决定）；
  · 指针键只存 period/run，不含任何状态数值。
"""
from __future__ import annotations

import os
import re
from typing import Any

_YM = re.compile(r"(\d{4})-(\d{2})")


def _report(pack_root: str) -> dict:
    
    for rel in ("build/report.json", "report.json"):
        p = os.path.join(pack_root, rel)
        if os.path.exists(p):
            break
    else:
        return {}
    try:
        import json
        with open(p, encoding="utf-8") as f:
            return json.load(f) or {}
    except Exception:  
        return {}


def periods(pack_root: str) -> list[dict]:
    """返回 [{id, label, start, end, events}]，start/end 从 label 解析。"""
    out: list[dict] = []
    for p in (_report(pack_root).get("periods") or []):
        if not isinstance(p, dict) or not p.get("id"):
            continue
        label = str(p.get("label") or "")
        ym = _YM.findall(label)
        out.append({
            "id": str(p["id"]),
            "label": label,
            "start": f"{ym[0][0]}-{ym[0][1]}" if ym else "",
            "end": f"{ym[1][0]}-{ym[1][1]}" if len(ym) > 1 else (f"{ym[0][0]}-{ym[0][1]}" if ym else ""),
            "events": int(p.get("events") or 0),
        })
    return out


def period_info(pack_root: str, period_id: str) -> dict:
    """按 id 取分期元数据；不存在返回 {}。供注入故事时间用。"""
    for p in periods(pack_root):
        if p["id"] == str(period_id or ""):
            return p
    return {}


def resolve_at(pack_root: str, at: str) -> dict | None:
    """按 "YYYY-MM" 定位分期；命中多个时取**最早**的（保守）。"""
    ym = _YM.search(str(at or ""))
    if not ym:
        return None
    key = f"{ym.group(1)}-{ym.group(2)}"
    hits = [p for p in periods(pack_root)
            if p["start"] and p["end"] and p["start"] <= key <= p["end"]]
    return hits[0] if hits else None


def ctx_key(audience: str) -> str:
    return f"rp:ctx:{audience}"


def get_context(store, audience: str) -> dict:
    """当前 (period, run)；没有指针时返回空 period + main。"""
    st = store.get_state(ctx_key(audience)) if store else None
    if isinstance(st, dict):
        return {"period": str(st.get("period") or ""), "run": str(st.get("run") or "main")}
    return {"period": "", "run": "main"}


def set_context(store, audience: str, *, period: str = "", run: str = "main") -> dict:
    if store:
        store.set_state(ctx_key(audience), {"period": period, "run": run})
    return {"period": period, "run": run}


def start(store, audience: str, *, period: str = "", at: str = "",
          pack_root: str = "", run: str = "main") -> dict:
    """开启一段故事：给了 `at` 就先解析分期；解析不到 → 明确报错。"""
    if at and not period:
        p = resolve_at(pack_root, at)
        if not p:
            return {"ok": False, "reason": f"没有覆盖 {at} 的分期"}
        period = p["id"]
    if period:
        ids = {x["id"] for x in periods(pack_root)}
        if ids and period not in ids:
            return {"ok": False, "reason": f"分期不存在：{period}"}
    set_context(store, audience, period=period, run=run)
    return {"ok": True, "period": period, "run": run}


def runs(store, audience: str) -> list[dict]:
    """列出该对象的 (period, run) 组合（按状态键反解）。"""
    if not store:
        return []
    rows = store.conn.execute(
        "SELECT key FROM state_kv WHERE key LIKE ?", (f"rp:{audience}:%",)).fetchall()
    out = []
    for r in rows:
        parts = str(r["key"]).split(":")
        
        
        
        if len(parts) >= 4 and parts[2] != "ctx":
            out.append({"period": parts[2], "run": parts[3]})
    return out


def reset_run(store, audience: str, *, period: str = "", run: str = "main") -> bool:
    """删除某个 run 的状态（只删键，不动指针）。"""
    if not store:
        return False
    key = f"rp:{audience}:{period}:{run}"
    with store._lock:
        cur = store.conn.execute("DELETE FROM state_kv WHERE key=?", (key,))
        store.conn.commit()
        return cur.rowcount > 0
