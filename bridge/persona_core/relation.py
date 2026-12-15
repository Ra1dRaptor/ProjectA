# -*- coding: utf-8 -*-
"""bridge.persona_core.relation — 关系引擎协议与工厂（S0）

设计要点（方案 §4.1）：
    · 两套引擎实现**同一个协议**，brain 只依赖协议，不认具体实现；
    · friend 引擎 = 现有 `state_engine.StateEngine`（**一行不改**），此处只做适配；
    · roleplay 引擎见 `RoleplayEngine`（S4a/b 已交付；缺 store 时显式报错，不静默托底），
      不会静默退化成 friend（防止"角色模式偷偷托底"，那是方案 R6 明令禁止的）。
"""
from __future__ import annotations

import logging
import os

from typing import Protocol, runtime_checkable

LOG = logging.getLogger("relation")


def event_cause(ev: dict) -> str:
    """事件的溯源标识（v3.0.1 / F-27）。

    角色事件的状态写入必须能溯源：优先用事件自带的 `cause`，
    否则用 `event:<id>`；两者都没有 → 返回空串，调用方必须拒绝写入。
    """
    cause = str((ev or {}).get("cause") or "").strip()
    if cause:
        return cause[:60]
    ev_id = str((ev or {}).get("id") or "").strip()
    return f"event:{ev_id}"[:60] if ev_id else ""


@runtime_checkable
class RelationEngine(Protocol):
    """关系/情绪引擎统一协议。"""

    def context_block(self, chat_id: str) -> str:
        """注入用的关系/情绪文本块。"""

    def on_turn(self, chat_id: str, *, conflict: bool = False,
                signals: dict | None = None) -> dict:
        """一轮结束后推进状态；返回本轮变化摘要。"""

    def snapshot(self, chat_id: str) -> dict:
        """当前状态快照（只读，供评估器与自检使用）。"""


class FriendEngineAdapter:
    """把现有 `StateEngine` 适配到协议。

    ⚠️ 只转发，不改写：好友模式的 8 条硬要求（下限 55/熟悉、情绪 −0.35~+0.95、
    不会离开、按联系人隔离）全部由 StateEngine 原实现保证。
    """

    mode = "friend"

    def __init__(self, state_engine):
        self._se = state_engine

    def context_block(self, chat_id: str = "") -> str:
        return self._se.context_block(chat_id)

    def on_turn(self, chat_id: str = "", *, conflict: bool = False,
                signals: dict | None = None) -> dict:
        
        return self._se.on_turn(chat_id, conflict=conflict)

    def snapshot(self, chat_id: str = "") -> dict:
        rel = self._se.relationship(chat_id) or {}
        emo = self._se.emotion(chat_id) or {}
        return {"mode": "friend", "relationship": rel, "emotion": emo}


class RoleplayEngine:
    """角色扮演引擎（S4a）：四维 + 五态 + 情绪三维 + 惯性 + 最小关系记忆。

    与好友引擎**完全隔离**（用户 2026-11-02 批准）：
      · 存储键 `rp:<audience>:<period>:<run>`，不共用 friendship/emotion 键；
      · 无 floor（决策 C9：亲密度允许降到 30 以下）；
      · 幅度表用方案 §6.16.5 的 impact_steps，而非 emo_triggers。

    失败语义：`assess` 为 None 或 ok=False → **不应用任何事件增量**（只走日衰减与基础互动）。
    """

    mode = "roleplay"

    
    FRESH = {"intimacy": 20.0, "passion": 10.0, "trust": 30.0, "resentment": 0.0}
    BASE_TURN = {"intimacy": 0.6, "trust": 0.2}      
    DAILY = {"intimacy": -1.2, "passion": -0.8, "resentment": -0.6}
    IMPACT = {
        ("intimacy", "up"): 1.0, ("intimacy", "down"): -3.0,
        ("passion", "up"): 2.0, ("passion", "down"): -1.5,
        ("trust", "up"): 0.4, ("trust", "down"): -3.0,
        ("resentment", "up"): 6.0, ("resentment", "down"): -8.0,
        ("warmth", "up"): 0.10, ("warmth", "down"): -0.15,
        ("trust_moment", "up"): 0.10, ("trust_moment", "down"): -0.20,
        ("aggression", "up"): 0.25, ("aggression", "down"): -0.25,
        
        ("alignment", "up"): 4.0, ("alignment", "down"): -4.0,
    }
    MULT = {"mild": 0.5, "moderate": 1.0, "severe": 2.0}
    MAX_TOTAL = 8.0                 
    AFFECT_HALFLIFE_H = 4.0
    AFFECT_CAP = 0.25               
    AFFECT_CAP_SEVERE = 0.45        
    APOLOGY_R = -8.0                
    TRUST_RECOVER = 0.8             
    QUIET_NEEDED = 3
    SEPARATE_DAYS = 14              
    
    PHASES = ("hostile", "wary", "neutral", "sympathetic", "allied")
    PHASE_LABEL = {"hostile": "敌对", "wary": "戒备", "neutral": "中立",
                   "sympathetic": "认同", "allied": "同盟"}
    
    PHASE_GATES = {
        "wary": {"align": -60, "trust": 20, "rounds": 3, "insight": 0},
        "neutral": {"align": -20, "trust": 40, "rounds": 6, "insight": 1},
        "sympathetic": {"align": 20, "trust": 60, "rounds": 10, "insight": 1},
        "allied": {"align": 60, "trust": 75, "rounds": 15, "insight": 3},
    }

    STATUS_LABEL = {"active": "正常", "cooling": "冷战", "broken": "分手",
                    "severed": "断联", "rekindling": "复合试探"}
    STATUS_HINT = {
        "active": "正常说话即可。",
        "cooling": "你还在生气：句子变短，不主动找话题，也不哄他。",
        "broken": "你们已经结束了：可以明确说结束，也可以拒聊。",
        "severed": "你不主动联系他；他若点名，你极简回应。",
        "rekindling": "你在试探：客气、有距离，信任还没回来。",
    }
    
    
    
    
    PHASE_BEHAVIOR = {
        "hostile": "敌对：句子短、带刺，能不答就不答；不配合、不解释自己，也不给他台阶。",
        "wary": "戒备：句子更短，反问多，不主动给信息；问到私事就岔开或只答一半。",
        "neutral": "中立：客气但不热络，问一句答一句，不主动展开自己的事。",
        "sympathetic": "认同：愿意多说两句，会接他的话头，偶尔主动问一句。",
        "allied": "同盟：放松，会主动分享、开玩笑，也会直接说自己的难处。",
    }

    def __init__(self, store, cfg: dict | None = None, persona: dict | None = None):
        self.store = store
        self.cfg = cfg or {}
        self.persona = persona or {}
        self.audience = str((self.cfg.get("wechat") or {}).get("target_wxid") or "")
        
        try:
            self.max_total = float((self.cfg.get("assessor") or {})
                                   .get("max_total_abs_delta_per_turn") or self.MAX_TOTAL)
        except Exception:  
            self.max_total = self.MAX_TOTAL
        
        _p = (self.cfg.get("relation") or {}).get("params") or {}
        for _name in ("MULT", "DAILY", "PHASE_GATES", "STATUS_HINT", "STATUS_LABEL",
                      "PHASE_BEHAVIOR"):
            _v = _p.get(_name)
            if isinstance(_v, dict):
                _base = dict(getattr(self, _name))
                
                
                
                if _name == "PHASE_GATES":
                    for _phase, _patch in _v.items():
                        if isinstance(_patch, dict) and isinstance(_base.get(_phase), dict):
                            _merged = dict(_base[_phase])
                            _merged.update(_patch)
                            _base[_phase] = _merged
                        else:
                            _base[_phase] = _patch
                else:
                    _base.update(_v)
                setattr(self, _name, _base)
        if isinstance(_p.get("IMPACT"), dict):
            _base = dict(self.IMPACT)
            for _k, _v in _p["IMPACT"].items():
                _kk = tuple(str(_k).split(":", 1)) if isinstance(_k, str) and ":" in _k else _k
                try:
                    _base[_kk] = float(_v)
                except Exception:  
                    continue
            self.IMPACT = _base
        for _k in ("AFFECT_HALFLIFE_H", "AFFECT_CAP", "AFFECT_CAP_SEVERE",
                   "APOLOGY_R", "SEPARATE_DAYS", "QUIET_NEEDED"):
            if _k in _p:
                try:
                    setattr(self, _k, float(_p[_k]))
                except Exception:  
                    pass

    
    def _key(self, chat_id: str, period: str | None = None,
             run: str | None = None) -> str:
        """状态键：`rp:<audience>:<period>:<run>`。

        period/run 未显式给出时，读当前指针 `rp:ctx:<audience>`（S4c 时间切片）；
        没有指针时回落到空 period + main —— 与接入切片前完全一致。
        """
        aud = chat_id or self.audience
        if period is None or run is None:
            try:
                from bridge.persona_core import story
                ctx = story.get_context(self.store, aud)
            except Exception:  
                ctx = {"period": "", "run": "main"}
            period = ctx["period"] if period is None else period
            run = ctx["run"] if run is None else run
        return f"rp:{aud}:{period or ''}:{run or 'main'}"

    def _load(self, chat_id: str) -> dict:
        st = self.store.get_state(self._key(chat_id)) if self.store else None
        if not st or not isinstance(st, dict):
            st = self._fresh()
        return st

    @classmethod
    def _fresh(cls) -> dict:
        return {
            "relation": dict(cls.FRESH), "status": "active",
            "affect": {"warmth": 0.0, "trust_moment": 0.0, "aggression": 0.0},
            "stance": {"alignment": 0.0, "ideology": "", "phase": "neutral",
                       "insight_count": 0, "rounds_in_phase": 0},
            "vital": {"status": "alive", "awareness": "aware", "mode": "normal"},
            "flags": {},
            "meta": {"last_turn_ts": 0, "last_talk_ts": 0, "conflict_streak": 0,
                     "quiet_streak": 0, "agreements": [], "inside_jokes": [],
                     "open_threads": []},
            "period": "", "run": "main",
        }

    
    def _events(self) -> list[dict]:
        if not hasattr(self, "_evs"):
            try:
                from bridge.persona_core import pack_root
                from bridge.persona_core import events as ev_mod
                self._evs = ev_mod.load(os.path.join(pack_root(), "events.yaml"))
            except Exception:  
                self._evs = []
        return self._evs

    
    def _apply_stance(self, st: dict, affects: list[dict], mult: float,
                      insight: bool) -> list[str]:
        stt = st.setdefault("stance", {"alignment": 0.0, "ideology": "",
                                       "phase": "neutral", "insight_count": 0,
                                       "rounds_in_phase": 0})
        changed: list[str] = []
        for a in affects:
            if a["dim"] != "alignment":
                continue
            dv = (4.0 if a["dir"] == "up" else -4.0) * mult
            stt["alignment"] = max(-100.0, min(100.0, stt["alignment"] + dv))
            changed.append(f"alignment{a['dir'][:2]}{dv:+.1f}")
        if insight:
            stt["insight_count"] = int(stt.get("insight_count", 0)) + 1
            changed.append("insight+1")
        stt["rounds_in_phase"] = int(stt.get("rounds_in_phase", 0)) + 1
        changed.append(self._advance_phase(st, stt))
        return [c for c in changed if c]

    def _advance_phase(self, st: dict, stt: dict) -> str:
        """一档一档走：单轮最多升/降一阶（方案"单次跌幅上限一阶"）。"""
        cur = stt.get("phase", "neutral")
        idx = self.PHASES.index(cur) if cur in self.PHASES else 2
        align = float(stt.get("alignment", 0.0))
        trust = float(st["relation"].get("trust", 0.0))
        rounds = int(stt.get("rounds_in_phase", 0))
        ins = int(stt.get("insight_count", 0))

        
        if idx + 1 < len(self.PHASES):
            nxt = self.PHASES[idx + 1]
            g = self.PHASE_GATES[nxt]
            if align >= g["align"] and trust >= g["trust"] \
                    and rounds >= g["rounds"] and ins >= g["insight"]:
                stt["phase"] = nxt
                stt["rounds_in_phase"] = 0
                return f"phase:{cur}->{nxt}"

        
        lower = {"wary": -100, "neutral": -60, "sympathetic": -20, "allied": 20}
        if cur in lower and align < lower[cur] and idx > 0:
            prv = self.PHASES[idx - 1]
            stt["phase"] = prv
            stt["rounds_in_phase"] = 0
            return f"phase:{cur}->{prv}"
        return ""

    def stance_block(self, chat_id: str = "") -> str:
        st = self._load(chat_id)
        stt = st.get("stance") or {}
        ph = stt.get("phase", "neutral")
        ide = str(stt.get("ideology") or "").strip()
        line = (f"- 立场：{self.PHASE_LABEL.get(ph, ph)}"
                f"（{stt.get('alignment', 0):+.0f}/100），"
                f"被理解 {stt.get('insight_count', 0)} 次")
        if ide:
            line += f"；你坚持的东西：{ide}"
        return line

    def _save(self, chat_id: str, st: dict) -> None:
        if self.store:
            self.store.set_state(self._key(chat_id), st)

    def _audit(self, action: str, detail: str) -> None:
        """审计留痕（拒绝写入等必须可查；store 缺失时静默跳过）。"""
        if not self.store:
            return
        try:
            self.store.audit(action, detail)
        except Exception:  
            pass

    
    @staticmethod
    def _clamp(v: float, lo: float, hi: float) -> float:
        return max(lo, min(hi, v))

    def _apply_daily(self, st: dict, now: float) -> None:
        """跨天衰减：按整天数算，不满一天不算。"""
        last = float(st["meta"].get("last_turn_ts") or 0)
        if not last:
            return
        days = int((now - last) // 86400)
        if days <= 0:
            return
        for k, d in self.DAILY.items():
            st["relation"][k] = self._clamp(st["relation"][k] + d * days, 0.0, 100.0)

    def _decay_affect(self, st: dict, now: float) -> None:
        last = float(st["meta"].get("last_turn_ts") or 0)
        if not last:
            return
        hours = max(0.0, (now - last) / 3600.0)
        factor = 0.5 ** (hours / self.AFFECT_HALFLIFE_H)
        for k in st["affect"]:
            st["affect"][k] = self._clamp(st["affect"][k] * factor, -1.0, 1.0)

    def _status_of(self, st: dict, now: float) -> str:
        r = st["relation"]
        cur = st.get("status", "active")
        last_talk = float(st["meta"].get("last_talk_ts") or st["meta"].get("last_turn_ts") or 0)
        
        
        if cur in ("broken", "severed") and last_talk \
                and (now - last_talk) >= self.SEPARATE_DAYS * 86400:
            return "severed"
        if r["resentment"] > 85:
            return "broken"
        if cur in ("broken", "severed", "rekindling"):
            if cur == "rekindling" and r["trust"] > 60 and st["meta"].get("quiet_streak", 0) >= 3:
                return "active"
            return cur
        if r["resentment"] > 60:
            return "cooling"
        if cur == "cooling" and r["resentment"] <= 45:
            return "active"
        return cur if cur in self.STATUS_LABEL else "active"

    
    def on_turn(self, chat_id: str = "", assess: dict | None = None,
                *, now: float | None = None, reconcile: bool = False,
                text: str = "") -> dict:
        """推进一轮。assess = 评估器输出（{ok, affects[], strength}）；失败时传 None。"""
        import time as _t
        now = float(now if now is not None else _t.time())
        st = self._load(chat_id)
        self._apply_daily(st, now)
        self._decay_affect(st, now)

        
        
        evaluated = bool(assess and assess.get("ok"))
        if not evaluated:
            st["status"] = self._status_of(st, now)
            
            st["meta"]["last_turn_ts"] = now
            self._save(chat_id, st)
            return {"mode": "roleplay", "frozen": True, "status": st["status"],
                    "relation": dict(st["relation"]), "affect": dict(st["affect"]),
                    "applied": []}

        affects = []
        strength = "mild"
        ok = bool(assess.get("affects"))
        if ok:
            affects = [a for a in assess.get("affects") or []
                       if (a.get("dim"), a.get("dir")) in self.IMPACT]
            strength = str(assess.get("strength") or "mild")
        mult = self.MULT.get(strength, 1.0)

        is_conflict = any(a["dim"] in ("resentment", "aggression") and a["dir"] == "up"
                          for a in affects)
        is_apology = any(a["dim"] == "resentment" and a["dir"] == "down" for a in affects)

        
        if not is_conflict:
            for k, v in self.BASE_TURN.items():
                st["relation"][k] = st["relation"][k] + v

        
        delta = {k: 0.0 for k in self.FRESH}
        for a in affects:
            d, dr = a["dim"], a["dir"]
            if d == "alignment":        
                continue
            inc = self.IMPACT[(d, dr)] * mult
            if d in delta:
                delta[d] += inc
            else:                                   
                cap = self.AFFECT_CAP_SEVERE if strength == "severe" else self.AFFECT_CAP
                old = st["affect"].get(d, 0.0)
                new = self._clamp(old + self._clamp(inc, -cap, cap), -1.0, 1.0)
                st["affect"][d] = new

        
        if is_apology:
            delta["resentment"] = self.APOLOGY_R
            delta["trust"] = 0.0
            st["meta"]["quiet_streak"] = 0
        elif is_conflict:
            st["meta"]["conflict_streak"] = int(st["meta"].get("conflict_streak", 0)) + 1
            st["meta"]["quiet_streak"] = 0
        else:
            st["meta"]["quiet_streak"] = int(st["meta"].get("quiet_streak", 0)) + 1
            if st["meta"]["quiet_streak"] >= self.QUIET_NEEDED and st["relation"]["resentment"] > 0:
                delta["trust"] += self.TRUST_RECOVER

        
        total = sum(abs(v) for v in delta.values())
        if total > self.max_total:
            k = self.max_total / total
            delta = {kk: vv * k for kk, vv in delta.items()}
        for kk, vv in delta.items():
            st["relation"][kk] = self._clamp(st["relation"][kk] + vv, 0.0, 100.0)

        
        stance_changes = self._apply_stance(
            st, affects, mult, insight=bool(assess.get("insight") == "yes"))

        
        ev_changes = []
        for ev in self._events():
            try:
                from bridge.persona_core import events as ev_mod
                if ev in ev_mod.match([ev], st, text):
                    cause = event_cause(ev)
                    if not cause:
                        
                        self._audit("state_write_rejected",
                                    f"roleplay event 无可溯源标识: {str(ev)[:80]}")
                        LOG.warning("角色事件被拒（缺 id/cause，无法溯源）")
                        continue
                    rec = ev_mod.apply(st, ev)
                    rec["cause"] = cause
                    ev_changes.append(rec)
            except Exception:  
                continue

        if reconcile and st["status"] in ("severed", "broken"):
            st["status"] = "rekindling"
        st["status"] = self._status_of(st, now)
        st["meta"]["last_turn_ts"] = now
        st["meta"]["last_talk_ts"] = now
        self._save(chat_id, st)
        return {"mode": "roleplay", "status": st["status"],
                "phase": (st.get("stance") or {}).get("phase"),
                "relation": dict(st["relation"]), "affect": dict(st["affect"]),
                "applied": [f"{a['dim']}:{a['dir']}" for a in affects],
                "stance": [c for c in stance_changes if c],
                "events": ev_changes}

    
    def context_block(self, chat_id: str = "", *, now: float | None = None) -> str:
        import time as _t
        now = float(now if now is not None else _t.time())
        st = self._load(chat_id)
        r, a = st["relation"], st["affect"]
        status = st.get("status", "active")
        label = self.STATUS_LABEL.get(status, status)
        line1 = (f"- 你们：{label}（亲密 {r['intimacy']:.0f}/100），激情 {r['passion']:.0f}，"
                 f"信任 {r['trust']:.0f}，怨气 {r['resentment']:.0f}")
        line2 = (f"- 你此刻：暖度 {a['warmth']:+.1f} / 信任 {a['trust_moment']:+.1f} / "
                 f"攻击性 {a['aggression']:+.1f}")
        hint = self.STATUS_HINT.get(status, "")
        
        try:
            _phase = str(((st.get("stance") or {}).get("phase")) or "neutral")
        except Exception:  
            _phase = "neutral"
        behavior = self.PHASE_BEHAVIOR.get(_phase, self.PHASE_BEHAVIOR["neutral"])
        behavior_line = f"- 你现在的行为倾向：{behavior}"
        return "\n".join(x for x in (line1, line2, f"- {hint}" if hint else "",
                                     behavior_line) if x)

    def snapshot(self, chat_id: str = "") -> dict:
        return {"mode": "roleplay", **self._load(chat_id)}

    def reset(self, chat_id: str = "", *, period: str = "", run: str = "main") -> None:
        st = self._fresh()
        st["period"], st["run"] = period, run
        if self.store:
            self.store.set_state(self._key(chat_id, period, run), st)


def get_engine(mode: str | None = None, *, state_engine=None,
               store=None, persona: dict | None = None) -> RelationEngine:
    """按模式取引擎。

    mode: friend | roleplay；None 时读 config.yaml 的 `relation.mode`。
    friend 必须传入现有的 StateEngine 实例（S0 由调用方提供，S2 再由 loop 注入）。
    """
    from . import _load_cfg  

    m = (mode or ((_load_cfg().get("relation") or {}).get("mode")) or "friend").strip().lower()
    if m == "friend":
        if state_engine is None:
            raise RuntimeError("friend 引擎需要现有 StateEngine 实例（state_engine 参数）")
        return FriendEngineAdapter(state_engine)
    if m == "roleplay":
        if store is None:
            raise RuntimeError("roleplay 引擎需要 store（state_kv 存储）")
        return RoleplayEngine(store, cfg=_load_cfg(), persona=persona)
    raise ValueError(f"未知 relation.mode：{mode!r}（只允许 friend / roleplay）")
