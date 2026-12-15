# -*- coding: utf-8 -*-
"""bridge.state_engine — 关系状态与情绪状态（M5 / M6）· 按联系人隔离

这是"像真人"的地基：**在乎必须表现为有状态、会变化**。

★★ 关键设计：状态是**按联系人分别保存**的。

    同一个人格，面对不同的人，应当有不同的关系与说话方式：
      · 面对「好朋友」→ 一开口就随意、会开玩笑、不用客气
      · 面对「刚认识的人」→ 客气、简短、有距离
      · 面对「恋人」→ 亲昵、直接表达想念

    绝不能说"这是我好朋友"，开口却像陌生人。

存储：state_kv 表，键为 `relationship:<chat_id>` / `emotion:<chat_id>`。

双向保证：
  · **关系下限**：不会跌破这段关系的**起点**（好朋友不会变回陌生人）
  · **情绪上下限**：不会恨你，也不会无限膨胀

全部演化规则为**确定性纯函数**，不依赖模型推断，可单测、可复现。
"""
from __future__ import annotations

import functools
import logging
import threading
import time

LOG = logging.getLogger("state")


STAGES = [
    (0, "陌生"),
    (15, "认识"),
    (35, "熟悉"),
    (60, "亲近"),
    (85, "亲密"),
]


def stage_of(intimacy: float, stages: list | None = None) -> str:
    """intimacy → 阶段名（纯函数）。stages 可被 relation.params.stages 覆盖。"""
    rows = stages or STAGES
    name = rows[0][1]
    for lo, nm in rows:
        if intimacy >= lo:
            name = nm
    return name


def stage_index(intimacy: float, stages: list | None = None) -> int:
    """intimacy → 阶段序号（0 起）。"""
    idx = 0
    for i, (lo, _) in enumerate(stages or STAGES):
        if intimacy >= lo:
            idx = i
    return idx


def stage_name_index(name: str) -> int:
    """阶段名 → 序号（纯函数）。未知名称按最低阶段处理。"""
    for i, (_, nm) in enumerate(STAGES):
        if nm == name:
            return i
    return 0


def regress(value: float, baseline: float, halflife_hours: float,
            elapsed_seconds: float) -> float:
    """指数回归：把 value 向 baseline 拉近（纯函数，可单测）。

    每经过 halflife_hours，与基线的偏离量减半。
    """
    if halflife_hours <= 0:
        return baseline
    k = 0.5 ** (elapsed_seconds / 3600.0 / halflife_hours)
    return baseline + (value - baseline) * k



_INTIMACY_HINTS = [
    ("陌生", 5), ("刚加", 8), ("认识", 20), ("熟", 45),
    ("亲近", 70), ("亲密", 90), ("无话不谈", 90),
]


def safe_intimacy(value, default: float = 10.0) -> float:
    """把任意形态的 intimacy 转成 0–100 的数值（纯函数，不抛异常）。"""
    try:
        return max(0.0, min(100.0, float(value)))
    except (TypeError, ValueError):
        pass
    s = str(value or "")
    for kw, v in _INTIMACY_HINTS:
        if kw in s:
            return float(v)
    return float(default)







RELATION_PRESETS: dict[str, dict] = {
    "stranger": {
        "label": "陌生人",
        "stage": "陌生", "intimacy": 5,
        "tone": "客气、简短、有距离，不主动多问，不用昵称",
        "address": {"i_call_you": "你"},
        "emotion_bias": {"valence": 0.0, "arousal": 0.25},
    },
    "acquaintance": {
        "label": "刚认识",
        "stage": "认识", "intimacy": 18,
        "tone": "礼貌但放松，有点好奇，不过度热情也不冷淡",
        "address": {"i_call_you": "你"},
        "emotion_bias": {"valence": 0.1, "arousal": 0.3},
    },
    "colleague": {
        "label": "同事/同学",
        "stage": "熟悉", "intimacy": 38,
        "tone": "随和、就事论事，会吐槽工作，但保持分寸",
        "address": {"i_call_you": "你"},
        "emotion_bias": {"valence": 0.15, "arousal": 0.35},
    },
    "friend": {
        "label": "朋友",
        "stage": "熟悉", "intimacy": 45,
        "tone": "随意、直接，会开玩笑也会互损，不用客套",
        "address": {"i_call_you": "你"},
        "emotion_bias": {"valence": 0.25, "arousal": 0.4},
    },
    "close_friend": {
        "label": "好朋友",
        "stage": "亲近", "intimacy": 68,
        "tone": "很随便，不用客气，可以直接吐槽、直接要东西，"
                "会主动关心对方近况",
        "address": {"i_call_you": "你"},
        "emotion_bias": {"valence": 0.35, "arousal": 0.45},
    },
    "best_friend": {
        "label": "挚友",
        "stage": "亲密", "intimacy": 84,
        "tone": "无所不谈，不用铺垫，可以突然说一句心里话，"
                "也会毫不留情地拆穿对方",
        "address": {"i_call_you": "你"},
        "emotion_bias": {"valence": 0.4, "arousal": 0.45},
    },
    "lover": {
        "label": "恋人",
        "stage": "亲密", "intimacy": 86,
        "tone": "亲昵、黏人，会撒娇、会直接表达想念和在意，"
                "小事也想跟对方说，偶尔吃醋",
        "address": {"i_call_you": "你"},
        "emotion_bias": {"valence": 0.45, "arousal": 0.5},
    },
    "family": {
        "label": "家人",
        "stage": "亲密", "intimacy": 92,
        "tone": "家人式关心，会唠叨、会问吃没吃饭睡没睡好，"
                "说话不用客气，也不绕弯",
        "address": {"i_call_you": "你"},
        "emotion_bias": {"valence": 0.35, "arousal": 0.4},
    },
    "idol": {
        "label": "崇拜的人",
        "stage": "认识", "intimacy": 25,
        "tone": "有点拘谨又高兴，会认真回应，但不自来熟",
        "address": {"i_call_you": "你"},
        "emotion_bias": {"valence": 0.3, "arousal": 0.55},
    },
}

DEFAULT_RELATION = "acquaintance"


def _locked(fn):
    """串行化状态读改写（v5.2.0）。

    评估器在后台线程、主循环在轮末线程，两边都会做
    "读 state_kv → 改数值 → 写回"，没有锁会丢更新（表现为情绪偶尔不涨/跳变）。
    RLock 允许 on_turn 内部再调 on_event。
    """
    @functools.wraps(fn)
    def _wrap(self, *a, **k):
        with self._mu:
            return fn(self, *a, **k)
    return _wrap


class StateEngine:
    """关系与情绪状态引擎。**所有状态按 chat_id 分别保存。**"""

    def __init__(self, cfg: dict, store, persona: dict | None = None):
        self.stages = None
        try:
            _st = ((cfg.get("relation") or {}).get("params") or {}).get("stages")
            if isinstance(_st, list) and len(_st) >= 2:
                self.stages = [(float(a), str(b)) for a, b in _st]
        except Exception:  
            self.stages = None
        self.cfg = cfg
        self.store = store
        self.persona = persona or {}
        self._mu = threading.RLock()   
        r = (persona or {}).get("relationship") or {}
        e = (persona or {}).get("emotion") or {}
        self.rel_cfg = (r.get("evolution") or {})
        self.emo_cfg = (e.get("evolution") or {})
        
        
        _ov = (persona or {}).get("evolution") or {}
        if _ov.get("relationship"):
            self.rel_cfg = {**self.rel_cfg, **(_ov["relationship"] or {})}
        if _ov.get("emotion"):
            self.emo_cfg = {**self.emo_cfg, **(_ov["emotion"] or {})}
        
        
        
        _bl = e.get("baseline")
        if not isinstance(_bl, dict):
            _bl = {}
        self.emo_baseline = _bl
        self.emo_triggers = (e.get("triggers") or {})
        self.emo_influence = (e.get("influence") or {})
        self.rel_init = r
        self.emo_init = e

        
        self.presets = {k: dict(v) for k, v in RELATION_PRESETS.items()}
        for k, v in ((persona or {}).get("relation_presets") or {}).items():
            self.presets.setdefault(k, {})
            self.presets[k].update(v or {})

        
        ef = (e.get("floor") or {})
        self.min_valence = float(ef.get("min_valence", -0.35))
        self.max_valence = float(ef.get("max_valence", 0.95))
        self.min_arousal = float(ef.get("min_arousal", 0.10))
        self.max_arousal = float(ef.get("max_arousal", 0.95))

        self._contacts: dict[str, str] = {}
        self._default_relation = str(r.get("default_relation") or DEFAULT_RELATION)

    
    def set_contact(self, chat_id: str, relation: str = "") -> None:
        """注册某个联系人的初始关系。relation 见 RELATION_PRESETS。"""
        rel = (relation or "").strip() or self._default_relation
        if rel not in self.presets:
            LOG.warning("未知的关系类型 %r，回落为 %s", rel, DEFAULT_RELATION)
            rel = DEFAULT_RELATION
        self._contacts[chat_id] = rel
        LOG.info("联系人 %s 初始关系：%s（%s）", chat_id, rel,
                 self.presets[rel].get("label", rel))

    def relation_of(self, chat_id: str) -> str:
        if chat_id not in self._contacts:
            for c in ((self.cfg.get("wechat") or {}).get("contacts") or []):
                if c.get("wxid") == chat_id:
                    self.set_contact(chat_id, c.get("relation") or "")
                    break
            else:
                self._contacts[chat_id] = self._default_relation
        return self._contacts[chat_id]

    def preset(self, chat_id: str) -> dict:
        """该联系人的关系预设（label/stage/intimacy/tone/emotion_bias）。"""
        rel = self.relation_of(chat_id)
        p = dict(self.presets.get(rel) or {})
        p.setdefault("label", rel)
        p.setdefault("stage", "认识")
        p.setdefault("intimacy", 18)
        p.setdefault("tone", "")
        return p

    
    @staticmethod
    def _rkey(chat_id: str) -> str:
        return f"relationship:{chat_id}"

    @staticmethod
    def _ekey(chat_id: str) -> str:
        return f"emotion:{chat_id}"

    def _emotion_baseline_for(self, chat_id: str) -> tuple[float, float]:
        """该联系人的情绪基线（人设基线 + 关系偏置）。"""
        bias = self.preset(chat_id).get("emotion_bias") or {}
        bv = float(self.emo_baseline.get("valence", 0.1)) + float(bias.get("valence", 0))
        ba = float(self.emo_baseline.get("arousal", 0.3)) + float(bias.get("arousal", 0))
        return (max(-1.0, min(1.0, bv)), max(0.0, min(1.0, ba)))

    
    def relationship(self, chat_id: str = "") -> dict:
        chat_id = chat_id or self._fallback_id()
        key = self._rkey(chat_id)
        p = self.preset(chat_id)
        st = self.store.get_state(key)
        if st is None:
            st = {
                "relation": self.relation_of(chat_id),
                "stage": p.get("stage"),
                "intimacy": safe_intimacy(p.get("intimacy"), 18.0),
                "total_turns": 0,
                "shared_events": 0,
                "address": dict(p.get("address") or
                                (self.rel_init.get("address") or {})),
                "agreements": list(self.rel_init.get("agreements") or []),
                "inside_jokes": list(self.rel_init.get("inside_jokes") or []),
                "last_turn_at": int(time.time()),
                "last_decay_at": int(time.time()),
            }
            self.store.set_state(key, st)
        st["intimacy"] = safe_intimacy(st.get("intimacy"), 18.0)
        
        
        floored = self._apply_intimacy_floor(chat_id, st["intimacy"])
        if abs(floored - st["intimacy"]) > 1e-6:
            LOG.info("[%s] 亲密度 %s 低于该关系下限，已托底为 %.1f",
                     chat_id, st["intimacy"], floored)
            st["intimacy"] = floored
            st["stage"] = self._stage_with_floor(chat_id, floored)
            self.store.set_state(key, st)
        
        if st.get("relation") != self.relation_of(chat_id):
            LOG.info("联系人 %s 的关系类型已变更：%s → %s，按新关系重置起点",
                     chat_id, st.get("relation"), self.relation_of(chat_id))
            st["relation"] = self.relation_of(chat_id)
            st["stage"] = p.get("stage")
            st["intimacy"] = safe_intimacy(p.get("intimacy"), 18.0)
            self.store.set_state(key, st)
        return st

    def _floor_for(self, chat_id: str) -> tuple[float, str]:
        """该联系人的关系下限 = **它的初始关系起点本身**。

        含义（用户明确要求）：
          · 好朋友 → 起点「亲近」，永远不会被冷落成陌生人
          · 恋人   → 起点「亲密」，永远不会退回普通朋友
          · 刚认识 → 起点「认识」，也不会掉到「陌生」

        即：**关系类型决定了它的地板**。
        人设里的 `relationship.floor` 仅作为**未配置关系时的兜底**，
        不会把已知关系的下限往下拉（否则"好朋友"会退化，与要求相悖）。
        """
        rel_known = chat_id in self._contacts or self._config_relation(chat_id)
        if rel_known:
            p = self.preset(chat_id)
            return (float(p.get("intimacy", 18)), str(p.get("stage", "认识")))
        fl = (self.rel_init.get("floor") or {})
        return (float(fl.get("min_intimacy", 55)),
                str(fl.get("min_stage", "熟悉")))

    def _config_relation(self, chat_id: str) -> str:
        for c in ((self.cfg.get("wechat") or {}).get("contacts") or []):
            if c.get("wxid") == chat_id:
                return c.get("relation") or ""
        return ""

    def _address_for_stage(self, chat_id: str, stage: str) -> dict:
        p = self.preset(chat_id)
        base = dict(p.get("address") or
                    (self.rel_init.get("address") or {"i_call_you": "你"}))
        base.update((self.rel_init.get("address_by_stage") or {}).get(stage) or {})
        return base

    @_locked
    def on_turn(self, chat_id: str = "", *, conflict: bool = False) -> dict:
        """每完成一轮对话调用一次。返回更新后的关系状态。"""
        chat_id = chat_id or self._fallback_id()
        st = self.relationship(chat_id)
        self._decay_relationship(chat_id, st)
        gain = float(self.rel_cfg.get("per_turn_gain", 0.1))
        st["intimacy"] = min(100.0, float(st["intimacy"]) + gain)
        st["total_turns"] = int(st.get("total_turns", 0)) + 1
        if conflict:
            st["intimacy"] = float(st["intimacy"]) - \
                float(self.rel_cfg.get("conflict_penalty", 3.0))
        
        st["intimacy"] = self._apply_intimacy_floor(chat_id, st["intimacy"])
        st["last_turn_at"] = int(time.time())

        new_stage = self._stage_with_floor(chat_id, st["intimacy"])
        if new_stage != st.get("stage"):
            LOG.info("[%s] 关系阶段变化：%s → %s（亲密度 %.1f）",
                     chat_id, st.get("stage"), new_stage, st["intimacy"])
            st["stage"] = new_stage
            st["address"] = self._address_for_stage(chat_id, new_stage)
            self.store.audit("relationship_stage",
                             f"{chat_id} {new_stage} intimacy={st['intimacy']:.1f}")
        self.store.set_state(self._rkey(chat_id), st)
        return st

    def _apply_intimacy_floor(self, chat_id: str, v: float) -> float:
        """亲密度下限：不低于该关系的起点。"""
        mi, _ = self._floor_for(chat_id)
        return max(mi, min(100.0, float(v)))

    def _stage_with_floor(self, chat_id: str, intimacy: float) -> str:
        """阶段下限：不会退回比该关系起点更疏远的阶段。"""
        _, ms = self._floor_for(chat_id)
        cur = stage_of(intimacy, getattr(self, "stages", None))
        if stage_name_index(cur) < stage_name_index(ms):
            return ms
        return cur

    def _decay_relationship(self, chat_id: str, st: dict) -> None:
        """按天衰减（关系会冷，但**不会冷到离你而去**）。"""
        last = int(st.get("last_decay_at") or time.time())
        days = int((time.time() - last) // 86400)
        if days <= 0:
            return
        rate = float(self.rel_cfg.get("idle_decay_per_day", 1.0))
        idle_days = int((time.time() - int(st.get("last_turn_at") or time.time())) // 86400)
        if idle_days >= 3:
            st["intimacy"] = self._apply_intimacy_floor(
                chat_id, float(st["intimacy"]) - rate * days)
        st["last_decay_at"] = int(time.time())

    @_locked
    def add_agreement(self, chat_id: str, text: str) -> None:
        st = self.relationship(chat_id)
        text = (text or "").strip()
        if text and text not in st["agreements"]:
            st["agreements"].append(text)
            st["agreements"] = st["agreements"][-30:]
            self.store.set_state(self._rkey(chat_id), st)

    @_locked   
    def add_inside_joke(self, chat_id: str, text: str) -> None:
        st = self.relationship(chat_id)
        text = (text or "").strip()
        if text and text not in st["inside_jokes"]:
            st["inside_jokes"].append(text)
            st["inside_jokes"] = st["inside_jokes"][-30:]
            self.store.set_state(self._rkey(chat_id), st)

    @_locked   
    def bump_shared_events(self, chat_id: str, n: int = 1) -> None:
        st = self.relationship(chat_id)
        st["shared_events"] = int(st.get("shared_events", 0)) + n
        self.store.set_state(self._rkey(chat_id), st)

    
    @_locked
    def emotion(self, chat_id: str = "") -> dict:
        chat_id = chat_id or self._fallback_id()
        key = self._ekey(chat_id)
        st = self.store.get_state(key)
        now = time.time()
        if st is None:
            bv, ba = self._emotion_baseline_for(chat_id)
            st = {"mood": self.mood_label(bv, ba), "valence": bv, "arousal": ba,
                  "cause": "", "updated": int(now)}
            self.store.set_state(key, st)
        else:
            self._regress_emotion(chat_id, st, now)
        return st

    def _regress_emotion(self, chat_id: str, st: dict, now: float) -> None:
        """先按时间决定是否衰减；标签始终由生效的数值决定。"""
        updated = st.get("updated")
        elapsed = max(0.0, now - float(now if updated is None else updated))
        decay = elapsed >= 60
        if decay:
            hl = float(self.emo_cfg.get("halflife_hours", 6))
            bv, ba = self._emotion_baseline_for(chat_id)
            st["valence"] = regress(float(st["valence"]), bv, hl, elapsed)
            st["arousal"] = regress(float(st["arousal"]), ba, hl, elapsed)
            self._clamp_emotion(st)
            st["updated"] = int(now)
        mood = self.mood_label(float(st["valence"]), float(st["arousal"]))
        if decay or mood != st.get("mood"):
            st["mood"] = mood
            self.store.set_state(self._ekey(chat_id), st)

    @_locked
    def on_event(self, chat_id: str, kind: str, cause: str = "") -> dict:
        """触发情绪变化。kind 见 persona.emotion.triggers。

        ★ 情绪有下限：它会烦、会不高兴，但**不会恨你、不会离你而去**。

        ★ v3.0.1（F-27）：**无因变更一律拒绝**——cause 为空时不写入、不改状态，
        记审计 `state_write_rejected` 并打 WARNING（拒绝必须可见，不能静默）。
        这样任何一次情绪变化都能追溯到原因（对话事件 / 评估器 / 测试）。
        """
        chat_id = chat_id or self._fallback_id()
        cause = (cause or "").strip()
        if not cause:
            try:
                self.store.audit("state_write_rejected",
                                 f"on_event 缺 cause: chat={chat_id} kind={kind}")
            except Exception as _e:  
                LOG.debug("state_engine.py 静默分支留痕: %r", _e)
            LOG.warning("状态写入被拒（缺 cause）：chat=%s kind=%s", chat_id, kind)
            return {}
        st = self.emotion(chat_id)
        delta = self.emo_triggers.get(kind) or {}
        st["valence"] = float(st["valence"]) + float(delta.get("valence", 0))
        st["arousal"] = float(st["arousal"]) + float(delta.get("arousal", 0))
        self._clamp_emotion(st)
        st["cause"] = cause[:60]
        st["mood"] = self.mood_label(st["valence"], st["arousal"])
        st["updated"] = int(time.time())
        self.store.set_state(self._ekey(chat_id), st)
        return st

    def _clamp_emotion(self, st: dict) -> None:
        """把情绪夹在下限与上限之间。"""
        st["valence"] = round(max(self.min_valence,
                                  min(self.max_valence, float(st["valence"]))), 4)
        st["arousal"] = round(max(self.min_arousal,
                                  min(self.max_arousal, float(st["arousal"]))), 4)

    @staticmethod
    def mood_label(valence: float, arousal: float) -> str:
        """情绪标签（确定性映射）。先看愉悦度方向，再看活跃度。"""
        if valence <= -0.35:
            return "烦躁" if arousal >= 0.5 else "低落"
        if valence <= -0.12:
            return "烦躁" if arousal >= 0.65 else "有点不快"
        if valence >= 0.4:
            return "开心" if arousal >= 0.5 else "满足"
        if arousal >= 0.6:
            return "兴致高"
        return "平静"

    
    def context_block(self, chat_id: str = "") -> str:
        """生成注入 system prompt 的一段状态描述。

        这段直接决定"开口像不像这种关系"——是本模块最重要的产出。
        """
        chat_id = chat_id or self._fallback_id()
        r = self.relationship(chat_id)
        e = self.emotion(chat_id)
        p = self.preset(chat_id)
        addr = r.get("address") or {}
        mi, ms = self._floor_for(chat_id)
        lines = [
            "- 【你和这个人的关系·这直接决定你怎么开口】",
            f"    · 关系：{p.get('label')}（阶段 {r.get('stage')}，"
            f"亲密度 {float(r.get('intimacy', 0)):.0f}/100）",
        ]
        if p.get("tone"):
            lines.append(f"    · 对这个人应该怎么说话：{p['tone']}")
        lines += [
            f"    · 累计对话 {r.get('total_turns', 0)} 轮，"
            f"共同经历 {r.get('shared_events', 0)} 件",
            f"    · 你叫对方「{addr.get('i_call_you', '你')}」",
            f"    · 你现在的情绪：{e.get('mood')}"
            f"（愉悦 {float(e.get('valence', 0)):+.2f} / "
            f"活跃 {float(e.get('arousal', 0)):.2f}）",
        ]
        if e.get("cause"):
            lines.append(f"    · 情绪起因：{e['cause']}")
        
        
        try:
            _h = self.style_hint(chat_id)
            _lf = float(_h.get("length_factor") or 1.0)
            _ef = float(_h.get("emoji_factor") or 1.0)
            _tips = []
            if _lf >= 1.15:
                _tips.append("话比平时多一点，愿意多解释一句")
            elif _lf <= 0.9:
                _tips.append("话更少、句子更短，别硬撑热情")
            if _ef >= 1.15:
                _tips.append("愿意带个表情")
            elif _ef <= 0.9:
                _tips.append("不想用表情")
            lines.append("    · 这种心情下你：" + ("，".join(_tips) if _tips else "和平常差不多"))
        except Exception as _e:  
            LOG.debug("state_engine.py 静默分支留痕: %r", _e)
        if r.get("agreements"):
            lines.append("    · 你们之间的约定：" + "；".join(r["agreements"][-3:]))
        if r.get("inside_jokes"):
            lines.append("    · 只有你们懂的梗：" + "；".join(r["inside_jokes"][-3:]))
        lines.append(
            "    · ⚠️ 开口就要符合这个关系的距离——"
            "是好朋友就不要客气，是刚认识就不要自来熟。")
        lines.append(
            f"    · 【重要】你们的关系有下限：即使很久没聊、或刚闹过别扭，"
            f"亲密度也不会低于 {mi:.0f}（阶段不低于「{ms}」）；"
            f"情绪再差也不会低于 {self.min_valence:+.2f}。"
            f"你**不会离开对方**，也**不会真的记恨**——"
            f"可以有情绪、可以话少、可以闹别扭，但底色是在意的。")
        return "\n".join(lines)

    def style_hint(self, chat_id: str = "") -> dict:
        """给生成层的量化提示（供 style_guard 使用）。"""
        chat_id = chat_id or self._fallback_id()
        e = self.emotion(chat_id)
        v = float(e.get("valence", 0))
        a = float(e.get("arousal", 0))
        w_len = float(self.emo_influence.get("length", 0.5))
        w_emo = float(self.emo_influence.get("emoji", 0.4))
        return {
            "length_factor": 1.0 + w_len * (v * 0.5 + a * 0.5),
            "emoji_factor": 1.0 + w_emo * (v * 0.7 + a * 0.3),
            "mood": e.get("mood"),
            "relation": self.relation_of(chat_id),
        }

    
    def _fallback_id(self) -> str:
        if self._contacts:
            return next(iter(self._contacts))
        cs = ((self.cfg.get("wechat") or {}).get("contacts") or [])
        if cs:
            cid = cs[0].get("wxid") or ""
            self.set_contact(cid, cs[0].get("relation") or "")
            return cid
        return "default"

    def summary(self, chat_id: str = "") -> str:
        chat_id = chat_id or self._fallback_id()
        r, e = self.relationship(chat_id), self.emotion(chat_id)
        p, mi = self.preset(chat_id), self._floor_for(chat_id)[0]
        return (f"[{p.get('label')}] {r.get('stage')}"
                f"（{float(r.get('intimacy', 0)):.0f}/100，下限 {mi:.0f}）"
                f" | 情绪 {e.get('mood')}（{float(e.get('valence', 0)):+.2f}）")

    def all_summaries(self) -> str:
        ids = list(self._contacts) or [self._fallback_id()]
        return "\n".join(f"  {cid}: {self.summary(cid)}" for cid in ids)


if __name__ == "__main__":
    import os
    import sys
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    from bridge.persona import load_persona
    from bridge.reader import load_config
    from bridge.store import Store

    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    cfg = load_config(os.path.join(root, "config.yaml"))
    store = Store(os.path.join(root, cfg["storage"]["db_path"]))
    p = load_persona(os.path.join(root, "persona/persona.yaml"))
    eng = StateEngine(cfg, store, p)

    print("=== 纯函数 ===")
    print("  stage_of(10) =", stage_of(10), "| stage_of(70) =", stage_of(70))
    print("  回归 6 小时偏离减半 ->", round(regress(1.0, 0.0, 6, 6 * 3600), 4))
    print()
    print("=== 不同关系 → 不同起点与语气 ===")
    for rel in ("stranger", "acquaintance", "friend", "close_friend", "lover", "family"):
        cid = f"demo_{rel}"
        eng.set_contact(cid, rel)
        print(f"  {rel:13s} {eng.summary(cid)}")
    print()
    print("=== 「好朋友」注入块（前 5 行）===")
    eng.set_contact("demo_close_friend", "close_friend")
    print("\n".join(eng.context_block("demo_close_friend").splitlines()[:5]))
    store.close()
