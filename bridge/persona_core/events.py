# -*- coding: utf-8 -*-
"""bridge/persona_core/events.py — 事件驱动转移（S4b，方案 §6.8.5）

事件是**配置驱动**的，不是代码里的 if：`events.yaml` 写条件与效果，
引擎只负责匹配与幂等应用。

```yaml
events:
  - id: reveal_death
    condition:
      all:
        - vital.awareness == "unaware"
        - message_matches: ["你死了", "你已经不在了", "你不是活人", "你是鬼"]
    effects:
      vital.awareness: "aware"
      vital.mode: "memorial"
      affect: { trust_moment: -0.40, aggression: +0.30, warmth: -0.20 }
```

约束：
  · **幂等**：同一事件只触发一次（`state.flags["fired:<id>"]`）；
  · **只改配置里写明的字段**，不做任何推断；
  · 条件里没有的键不参与匹配（宽松匹配），但 `all` 里任一条为假即不触发。
"""
from __future__ import annotations

import os
from typing import Any


def load(path: str) -> list[dict]:
    """读 events.yaml；文件缺失或格式错 → 空列表（不抛，不猜）。"""
    try:
        import yaml
        if not path or not os.path.exists(path):
            return []
        with open(path, encoding="utf-8") as f:
            d = yaml.safe_load(f) or {}
        evs = d.get("events") or []
        return [e for e in evs if isinstance(e, dict) and e.get("id")]
    except Exception:  
        return []


def _get(state: dict, dotted: str) -> Any:
    cur: Any = state
    for part in dotted.split("."):
        if not isinstance(cur, dict):
            return None
        cur = cur.get(part)
    return cur


def _cond_ok(cond: dict, state: dict, text: str) -> bool:
    """支持三种写法：
        "vital.awareness == \"unaware\""      字段比较
        {"message_matches": [...]}            文本包含任一
        {"flag": "x"} / {"not_flag": "x"}     标记
    """
    if isinstance(cond, str):
        if "==" in cond:
            left, right = cond.split("==", 1)
            left, right = left.strip(), right.strip().strip('"').strip("'")
            return str(_get(state, left)) == right
        return False
    if isinstance(cond, dict):
        if "message_matches" in cond:
            keys = [str(k) for k in cond["message_matches"] or []]
            return any(k and k in (text or "") for k in keys)
        if "flag" in cond:
            return bool((state.get("flags") or {}).get(str(cond["flag"])))
        if "not_flag" in cond:
            return not bool((state.get("flags") or {}).get(str(cond["not_flag"])))
    return False


def match(events: list[dict], state: dict, text: str) -> list[dict]:
    """返回本轮应触发的事件（已按幂等过滤）。"""
    fired = state.get("flags") or {}
    out: list[dict] = []
    for ev in events:
        eid = str(ev.get("id"))
        if fired.get(f"fired:{eid}"):
            continue
        cond = (ev.get("condition") or {}).get("all") or []
        if cond and all(_cond_ok(c, state, text) for c in cond):
            out.append(ev)
    return out


def apply(state: dict, ev: dict) -> dict:
    """把事件效果写进状态，返回变更摘要。只改 effects 里出现的字段。"""
    eff = ev.get("effects") or {}
    changes: dict[str, Any] = {}
    for key, val in eff.items():
        if key in ("vital", "stance") and isinstance(val, dict):
            
            for k2, v2 in val.items():
                if key not in state:
                    state[key] = {}
                state[key][k2] = v2
                changes[f"{key}.{k2}"] = v2
        elif key == "affect" and isinstance(val, dict):
            state.setdefault("affect", {})
            for dim, dv in val.items():
                old = float(state["affect"].get(dim, 0.0))
                new = max(-1.0, min(1.0, old + float(dv)))
                state["affect"][dim] = new
                changes[f"affect.{dim}"] = round(new - old, 3)
        elif key == "flags" and isinstance(val, dict):
            state.setdefault("flags", {}).update(val)
            changes["flags"] = list(val)
        else:
            
            if "." in key:
                head, tail = key.split(".", 1)
                state.setdefault(head, {})
                if isinstance(state[head], dict):
                    state[head][tail] = val
                    changes[key] = val
                    continue
            state[key] = val
            changes[key] = val
    state.setdefault("flags", {})[f"fired:{ev.get('id')}"] = True
    return {"event": ev.get("id"), "changes": changes}
