# -*- coding: utf-8 -*-
"""bridge.text_sim — 纯确定性文本相似度/公共子串（多模块共用）。

原在 episodes/fatigue（3-gram）、business/guards（LCS）各写两份且逐字相同，
收口到这里。不依赖配置/模型，行为与原来完全一致。
"""
from __future__ import annotations

import re


def ngrams(s: str, n: int = 3) -> set:
    s = re.sub(r"\s", "", s or "")
    return {s[i:i + n] for i in range(max(0, len(s) - n + 1))}


def similarity(a: str, b: str) -> float:
    A, B = ngrams(a), ngrams(b)
    return len(A & B) / max(1, len(A | B))


def lcs_len(a: str, b: str) -> int:
    """最长公共子串长度（短串，动态规划足够）。"""
    if not a or not b:
        return 0
    prev = [0] * (len(b) + 1)
    best = 0
    for ca in a:
        cur = [0] * (len(b) + 1)
        for j, cb in enumerate(b, 1):
            if ca == cb:
                cur[j] = prev[j - 1] + 1
                if cur[j] > best:
                    best = cur[j]
        prev = cur
    return best
