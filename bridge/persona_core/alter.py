# -*- coding: utf-8 -*-
"""bridge/persona_core/alter.py — 人格实例（S4d）

方案 §6.19：≤2 个 alter（含主格），只覆盖四项（名字 / 口吻 / 记忆可见性 / 语言），
**关系四维不随切换重置**——因为四维存在 `rp:<aud>:<period>:<run>`，与 alter 无关。

指针键：`rp:alter:<audience>` → {"id": "<alter id>"}；缺省 = 主格（用基础产物）。
"""
from __future__ import annotations


VISIBILITY = ("all", "since_switch", "none")


def load(persona: dict) -> list[dict]:
    """解析并校验 alters（方案 §6.19.2）；非法项直接丢弃，不阻塞启动。

    每个副格只覆盖四项：`language` / `personality` / `boundaries` / `memory_visibility`，
    外加 `contested`（能否被夺回）与 `residue`（原主残留口癖）。
    """
    out = []
    for a in ((persona or {}).get("alters") or []):
        if not isinstance(a, dict) or not str(a.get("id") or "").strip():
            continue
        lang = a.get("language") or {}
        bnd = a.get("boundaries") or {}
        res = a.get("residue") or {}
        mv = str(a.get("memory_visibility") or "none").strip()
        out.append({
            "id": str(a["id"]).strip(),
            "name": str(a.get("name") or a.get("label") or a["id"]).strip(),
            "label": str(a.get("label") or a.get("name") or a["id"]).strip(),
            "voice": str(a.get("voice") or "").strip(),
            "primary": bool(a.get("primary")),
            "memory_visibility": mv if mv in VISIBILITY else "none",
            "contested": bool(a.get("contested")),
            "catchphrases": [str(x) for x in (lang.get("catchphrases") or []) if str(x).strip()],
            "sentence_length": str(lang.get("sentence_length") or "").strip(),
            "address_habit": str(lang.get("address_habit") or "").strip(),
            "never_do": [str(x) for x in (bnd.get("never_do") or []) if str(x).strip()],
            "residue_language": [str(x) for x in (res.get("language") or []) if str(x).strip()],
            "residue_rate": float(res.get("rate") or 0.0),
        })
    return out[:2]


def get(persona: dict, alter_id: str) -> dict | None:
    for a in load(persona):
        if a["id"] == alter_id:
            return a
    return None


def _persona_of(audience: str) -> dict:
    """按会话解析它的 persona.yaml（失败返回空 dict）。"""
    try:
        from bridge import persona_core as pc
        import os
        import yaml
        prof = pc.resolve_profile(audience)
        p = os.path.join(pc.input_dir(prof), "persona.yaml")
        if os.path.isfile(p):
            return yaml.safe_load(open(p, encoding="utf-8")) or {}
    except Exception:  
        pass
    return {}


def scope_alter_id(store, audience: str, persona: dict | None = None) -> str:
    """V4 账本要不要给副格单独一个柜子。

    ★ v6.5.14：只有**有记忆边界**的副格才分柜（none / since_switch）。
      `memory_visibility=all` 的副格按设计是"共用经历"，分柜会让它凭空失忆——
      那是把"串记忆"修成"没记忆"，同样是错。
    """
    aid = str(current(store, audience) or "")
    if not aid:
        return ""
    a = get(persona if persona is not None else _persona_of(audience), aid) or {}
    vis = str(a.get("memory_visibility") or "all")
    return "" if vis == "all" else aid


def _key(audience: str) -> str:
    return f"rp:alter:{audience}"


def current_state(store, audience: str) -> dict:
    """当前副格状态：{id, ts, contested}；空表示主格。"""
    if not store:
        return {}
    st = store.get_state(_key(audience)) or {}
    return st if isinstance(st, dict) else {}


def current(store, audience: str) -> str:
    """当前 alter id；空串表示主格（用基础产物）。"""
    if not store:
        return ""
    st = store.get_state(_key(audience))
    return str((st or {}).get("id") or "") if isinstance(st, dict) else ""


def set_current(store, audience: str, alter_id: str, persona: dict, *,
                contested: bool = False) -> dict:
    """切换人格实例。alter_id 为空 = 回主格。

    `contested=True` 表示"原主夺回"：只有当当前副格标了 `contested: true` 才允许。
    """
    alts = {a["id"]: a for a in load(persona)}
    if alter_id and alter_id not in alts:
        return {"ok": False, "reason": f"没有这个人格实例：{alter_id}"}
    cur = current(store, audience)
    if contested and cur:
        holder = alts.get(cur)
        if holder and not holder["contested"]:
            return {"ok": False, "reason": "当前人格不允许被夺回（contested=false）"}
    if store:
        import time as _t
        with store._lock:
            previous = current_state(store, audience)
            row = store.conn.execute(
                "SELECT COALESCE(MAX(id),0) FROM messages WHERE chat_id=?",
                (str(audience),)).fetchone()
            store.set_state(_key(audience), {"id": alter_id or "",
                                             "contested": bool(contested),
                                             "ts": int(_t.time()),
                                             "message_id": int(row[0]),
                                             "generation": int(previous.get("generation") or 0) + 1})
    return {"ok": True, "id": alter_id or "", "primary": not alter_id,
            "contested": bool(contested)}


def _tick_key(audience: str) -> str:
    return f"rp:residue:{audience}"


def residue_due(store, audience: str, rate: float) -> bool:
    """原主残留：**确定性**每 N 轮触发一次（N = round(1/rate)），不用随机数。

    为什么不随机：方案 §16 要求"不许随机数"；且确定性才能回放与测试。
    rate=0.1 → 每 10 轮一次。
    """
    if not store or rate <= 0:
        return False
    n = max(1, int(round(1.0 / rate)))
    st = store.get_state(_tick_key(audience)) or {}
    tick = int((st or {}).get("tick") or 0) + 1
    store.set_state(_tick_key(audience), {"tick": tick})
    return tick % n == 0


def residue_line(alter: dict) -> str:
    """残留口癖的注入提示（只给一个词，不教它整句怎么说）。"""
    words = alter.get("residue_language") or []
    if not words:
        return ""
    w = words[0]
    return f"- 这一刻你没忍住，说了句「{w}」——这是你（原主）的旧口癖，不是现在这个人格的语言。"


def reset_residue(store, audience: str) -> None:
    if store:
        store.set_state(_tick_key(audience), {"tick": 0})


def list_all(store, audience: str, persona: dict) -> list[dict]:
    cur = current(store, audience)
    out = [{"id": "", "name": "主格", "voice": "", "active": cur == ""}]
    for a in load(persona):
        out.append({**a, "active": cur == a["id"]})
    return out
