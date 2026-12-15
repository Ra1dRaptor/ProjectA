# -*- coding: utf-8 -*-
"""bridge.style_guard — 风格护栏（L4）

作用：**保证人设不跑偏**。
生成回复后用**确定性规则**打分（不靠模型自评），低于阈值即重写。

设计原则：
  · 所有指标都是纯函数、可单测、结果可复现
  · 权重显式写在代码里，便于按需调整
  · 不达标时把"扣分项"转成明确指令回传模型，而不是笼统说"再像一点"

评分维度（权重合计 1.0）：
    句长匹配        0.25
    口头禅命中      0.20
    标点习惯        0.15
    emoji 使用率    0.15
    禁用词未出现    0.15
    结尾句式        0.10
"""
from __future__ import annotations

import logging
import re

LOG = logging.getLogger("style")


DEFAULT_FORBIDDEN = (
    "作为ai", "作为人工智能", "语言模型", "我是助手", "我是ai",
    "很高兴为您服务", "请问还有什么可以帮", "希望以上回答对您有帮助",
    "感谢您的提问", "总结一下", "综上所述",
)


FORBIDDEN_PATTERNS = (
    re.compile(r"作为(?:一个|一名|一个ai|ai)?\s*(?:ai|人工智能|语言模型|智能助手)"),
    re.compile(r"我是(?:一个|一名)?\s*(?:ai|人工智能|语言模型|智能助手)"),
    re.compile(r"很(?:高兴|荣幸)(?:为您|为你)服务"),
)

EMOJI_RE = re.compile(
    "[\U0001F300-\U0001FAFF\U00002600-\U000027BF\U0001F1E6-\U0001F1FF\u2b00-\u2bff]")


def split_sentences(text: str) -> list[str]:
    """按中文标点/换行切句（纯函数）。"""
    parts = re.split(r"[。！？!?\n~～]+", text or "")
    return [p.strip() for p in parts if p.strip()]


def emoji_count(text: str) -> int:
    return len(EMOJI_RE.findall(text or ""))


class StyleGuard:
    def __init__(self, cfg: dict, persona: dict | None = None):
        self.cfg = cfg
        self.persona = persona or {}
        sg = ((persona or {}).get("style_profile") or {})
        self.enabled = bool((sg.get("enabled")
                             or ((persona or {}).get("technical", {}) or {})
                             .get("style_guard", {}).get("enabled", False)))
        g = ((persona or {}).get("technical", {}) or {}).get("style_guard", {}) or {}
        self.pass_score = float(g.get("pass_score", 0.75))
        self.retry_score = float(g.get("retry_score", 0.50))
        self.max_rewrites = int(g.get("max_rewrites", 1))

        
        lang = (persona or {}).get("language") or {}
        self.catchphrases = [c for c in (lang.get("catchphrases") or []) if c]
        self.forbidden = list(DEFAULT_FORBIDDEN) + [
            str(x).lower() for x in (lang.get("avoid") or []) if x
        ]
        self.avg_len = float(sg.get("avg_length") or 0) or None
        self.emoji_rate = sg.get("emoji_rate")
        self.question_end_rate = sg.get("question_end")
        self.punctuation = sg.get("punctuation") or {}

    
    def _score_length(self, text: str) -> tuple[float, str]:
        sents = split_sentences(text)
        if not sents:
            return 0.0, "空回复"
        avg = sum(len(s) for s in sents) / len(sents)
        target = self.avg_len or 9.0
        
        if target * 0.5 <= avg <= target * 2.0:
            return 1.0, f"句长 {avg:.0f} 字，合适"
        dev = abs(avg - target) / target
        sc = max(0.0, 1.0 - (dev - 1.0))
        return sc, f"句长 {avg:.0f} 字，偏离目标 {target:.0f}"

    def _score_catchphrase(self, text: str) -> tuple[float, str]:
        if not self.catchphrases:
            return 1.0, "未配置口头禅"
        hit = [c for c in self.catchphrases if c in text]
        if hit:
            return 1.0, f"命中口头禅：{'、'.join(hit[:3])}"
        
        return 0.5, "未命中口头禅"

    def _score_punctuation(self, text: str) -> tuple[float, str]:
        if not self.punctuation:
            return 1.0, "未配置标点习惯"
        ep = float(self.punctuation.get("end_with_period", 0.2))
        sents = split_sentences(text)
        if not sents:
            return 0.0, "无句子"
        
        raw = text or ""
        ending = len(re.findall(r"[。]", raw))
        actual = ending / max(len(sents), 1)
        dev = abs(actual - ep)
        sc = max(0.0, 1.0 - dev * 2)
        return sc, f"句号率 {actual:.0%}（目标 {ep:.0%}）"

    def _score_emoji(self, text: str) -> tuple[float, str]:
        if self.emoji_rate is None:
            return 1.0, "未配置 emoji 习惯"
        n = emoji_count(text)
        sents = max(len(split_sentences(text)), 1)
        actual = min(1.0, n / sents)
        target = float(self.emoji_rate)
        dev = abs(actual - target)
        sc = max(0.0, 1.0 - dev * 1.5)
        return sc, f"emoji 率 {actual:.0%}（目标 {target:.0%}）"

    def _score_forbidden(self, text: str) -> tuple[float, str]:
        low = (text or "").lower()
        hits = [w for w in self.forbidden if w and w in low]
        
        
        for pat in FORBIDDEN_PATTERNS:
            m = pat.search(low)
            if m:
                hits.append(m.group(0))
        if hits:
            return 0.0, f"出现禁用表述：{'、'.join(dict.fromkeys(hits))}"
        return 1.0, "无禁用表述"

    def _score_ending(self, text: str) -> tuple[float, str]:
        if self.question_end_rate is None:
            return 1.0, "未配置结尾句式"
        ends_q = bool(re.search(r"[?？]\s*$", (text or "").strip()))
        want_q = float(self.question_end_rate) >= 0.5
        return (1.0 if ends_q == want_q else 0.6), \
               f"结尾{'是' if ends_q else '非'}疑问句"

    
    def score(self, text: str) -> dict:
        """返回 {score, grade, items:[(名称, 分值, 权重, 说明)], advice}"""
        items = [
            ("句长匹配", *self._score_length(text), 0.25),
            ("口头禅", *self._score_catchphrase(text), 0.20),
            ("标点习惯", *self._score_punctuation(text), 0.15),
            ("emoji 使用", *self._score_emoji(text), 0.15),
            ("禁用词", *self._score_forbidden(text), 0.15),
            ("结尾句式", *self._score_ending(text), 0.10),
        ]
        total = sum(sc * w for _, sc, _d, w in items)
        low = [(n, d) for n, sc, d, w in items if sc < 0.7]
        advice = ""
        if low:
            advice = ("上一版有这些地方不像你，请调整：" +
                      "；".join(f"{n}（{d}）" for n, d in low))
        if total >= self.pass_score:
            grade = "pass"
        elif total >= self.retry_score:
            grade = "retry"
        else:
            grade = "rewrite"
        
        
        _forb_sc = next((sc for n, sc, _d, w in items if n == "禁用词"), 1.0)
        if _forb_sc < 1.0:
            grade = "rewrite"
        return {"score": round(total, 3), "grade": grade,
                "items": [(n, round(sc, 2), w, d) for n, sc, d, w in items],
                "advice": advice}

    def check(self, text: str) -> dict:
        """对外主入口。未启用时仍跑禁用词底线（v4.0.2 / P1-02）。"""
        if not self.enabled:
            
            
            f_sc, f_desc = self._score_forbidden(text)
            grade = "rewrite" if f_sc < 1.0 else "pass"
            return {"score": round(f_sc, 3), "grade": grade,
                    "items": [("禁用词", round(f_sc, 2), 0.15, f_desc)],
                    "advice": "" if grade == "pass" else f"禁用表述：{f_desc}",
                    "skipped": True, "degraded": True,
                    "reason": "persona 无 style_profile，仅执行禁用词底线"}
        return self.score(text)

    
    def hard_ok(self, text: str) -> tuple[bool, list[str]]:
        """硬约束判定：禁用词 0 命中 + 句长落在目标区间。

        为什么单独有这一层：分数是加权和，一条"删掉了禁用词但整体略长"的候选
        可能总分更低，若只比分数就会被丢弃（R-49 实测：改写等于没改）。
        改写采用策略因此改为"硬约束优先，同档再比分数"。
        """
        reasons: list[str] = []
        f_sc, f_desc = self._score_forbidden(text)
        if f_sc < 1.0:
            reasons.append(f"禁用词未清零（{f_desc}）")
        l_sc, l_desc = self._score_length(text)
        if l_sc < 1.0:
            reasons.append(f"长度不合规（{l_desc}）")
        return (not reasons), reasons

    def describe(self) -> str:
        
        
        mode = ""
        try:
            mode = str(((self.cfg.get("guard") or {}).get("friend_mode")) or "").lower()
        except Exception:  
            mode = ""
        state = "有画像" if self.enabled else "无画像"
        return (f"[{state}{('/' + mode) if mode else ''}] 及格线 {self.pass_score} / "
                f"重写线 {self.retry_score} / 口头禅 {len(self.catchphrases)} 条 / "
                f"禁用词 {len(self.forbidden)} 条")


if __name__ == "__main__":
    import os
    import sys
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    from bridge.persona import load_persona

    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    p = load_persona(os.path.join(root, "persona/persona.yaml"))
    
    p.setdefault("technical", {}).setdefault("style_guard", {})["enabled"] = True
    p["style_profile"] = {"enabled": True, "avg_length": 9, "emoji_rate": 0.25,
                          "question_end": 0.2, "punctuation": {"end_with_period": 0.2}}
    g = StyleGuard({}, p)
    print(g.describe())
    print()
    for t in ["嗯，行吧。", "很高兴为您服务，请问还有什么可以帮您的？",
              "这个我帮你看看。", "哈哈哈哈可以啊😂"]:
        r = g.score(t)
        print(f"  [{r['grade']:7s} {r['score']:.2f}] {t}")
        for n, sc, w, d in r["items"]:
            if sc < 0.7:
                print(f"        · {n}: {d}")
