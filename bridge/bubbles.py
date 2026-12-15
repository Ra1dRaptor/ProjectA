# -*- coding: utf-8 -*-
"""bridge.bubbles — 回复气泡拆分

问题（用户实测发现）：
    助手把两句话用换行拼在**一条**消息里发出去——
        「好久不见啊
        最近咋样，感觉好久没你消息了」
    但真人不会这样。真人打一句话就发一条，隔一两秒再发下一条。
    一条长消息 + 换行 = 一眼就是机器。

本模块把一条回复拆成若干条，由 sender 依次发出，模拟真人的连发节奏。

拆分规则（确定性，可单测）：
  1. 先按换行拆 —— 模型用换行表达"这是分开的几句话"
  2. 去掉空段与多余空白
  3. 某段仍然过长（超过 max_len）时，按句末标点再拆
  4. 总数超过 max_bubbles 时，把多余的合并进最后一条（避免刷屏）
  5. 全文很短时**不拆**（一句话没什么好拆的）

刻意不做的事：
  · 不按逗号拆（"嗯，行吧" 拆成两条会很怪）
  · 不拆开头过短的碎片（如单独的"嗯"）—— 会显得像在挤牙膏
"""
from __future__ import annotations

import re


SENT_END = re.compile(r"(?<=[。！？!?…])")

NEWLINE = re.compile(r"\n+")


def _clean(s: str) -> str:
    return (s or "").strip().strip("\u200b").strip()


def _split_long(seg: str, max_len: int) -> list[str]:
    """把过长的一段切开。优先级：句末标点 > 逗号/顿号 > 硬切。

    ⚠️ 必须保证**任何超长文本都被拆开**——实测中一段 150 字、全用逗号连接的
    参数罗列因没有句末标点而原样通过了，变成一个巨型气泡（2026-10-17）。
    """
    if len(seg) <= max_len:
        return [seg]
    
    parts = [p for p in SENT_END.split(seg) if _clean(p)]
    if len(parts) <= 1:
        
        
        
        parts, buf = [], ""
        for ch in seg:
            buf += ch
            if ch in "，、":
                parts.append(buf)
                buf = ""
            elif ch == ",":
                if not (buf[-2:-1].isdigit() and (len(buf) < len(seg) and seg[len(buf)].isdigit())):
                    parts.append(buf)
                    buf = ""
        if buf:
            parts.append(buf)
        parts = [x for x in parts if _clean(x)]
    out: list[str] = []
    if len(parts) > 1:
        buf = ""
        for p in parts:
            if buf and len(buf) + len(p) > max_len:
                out.append(buf)
                buf = p
            else:
                buf += p
        if buf:
            out.append(buf)
        if out:
            return out
    
    
    
    return _hard_split(seg, max_len)


def _is_word_char(ch: str) -> bool:
    return ch.isalnum() and not ("\u4e00" <= ch <= "\u9fff")


def _safe_cut(seg: str, start: int, limit: int) -> int:
    """找一个不切进数字/价格/拉丁词内部的切点（最远 start+limit，必要时后延）。"""
    n = len(seg)
    cut = min(start + limit, n)
    if cut >= n:
        return n
    
    for m in re.finditer(r"[\u00a5$\uffe5]?\d[\d,.]*(?:%|\uff05)?", seg):
        if m.start() < cut < m.end():
            if m.end() - start <= limit + 8:
                return m.end()
            return max(start + 1, m.start())
    
    while (cut < n and cut - start < limit + 12
           and _is_word_char(seg[cut - 1]) and _is_word_char(seg[cut])):
        cut += 1
    
    
    if cut - start > limit:
        cut = start + limit
    return cut

def _hard_split(seg: str, max_len: int) -> list[str]:
    out, i = [], 0
    n = len(seg)
    while i < n:
        cut = _safe_cut(seg, i, max_len)
        if cut <= i:
            cut = min(i + max_len, n)
        out.append(seg[i:cut])
        i = cut
    return [x for x in out if x]


class BubbleLimitError(ValueError):
    """max_bubbles/max_len 无法在不丢字符的前提下表示文本；调用方应整条单发。"""


def split_bubbles(text: str, *, enabled: bool = True,
                  max_bubbles: int = 3, max_len: int = 40,
                  min_split_len: int = 6) -> list[str]:
    """把一段回复拆成多条待发气泡（纯函数）。

    核心原则：**换行就是模型的意图，直接采纳，不二次猜测。**
    模型用换行表达"这是分开的几句话"，那就是要分开发的。

    拆分路径：
      · 有换行 → 按换行拆（超出上限的并入最后一条）
      · 无换行但过长 → 按句末标点拆
      · 其余 → 原样单条

    enabled=False 时原样返回单条。
    """
    t = (text or "").strip()
    if not t:
        return []
    if not enabled:
        return [t]
    
    if max_bubbles < 1 or max_len < 1:
        raise BubbleLimitError("max_bubbles/max_len must be >= 1: %s/%s" % (max_bubbles, max_len))
    if len(t) > max_bubbles * max_len:
        raise BubbleLimitError("text %d chars exceeds %d bubbles x %d chars" %
                               (len(t), max_bubbles, max_len))

    segs = [_clean(x) for x in NEWLINE.split(t)]
    segs = [x for x in segs if x]

    
    
    
    
    segs = [piece for s in segs for piece in
            (_split_long(s, max_len) if len(s) > max_len else [s])]

    
    
    
    
    
    
    
    if len(segs) > 1:
        _merged: list[str] = []
        for seg in segs:
            if _merged and len(seg) <= 1 and len(_merged[-1]) >= 3:
                _merged[-1] += seg
            else:
                _merged.append(seg)
        segs = _merged

    
    
    
    
    
    
    if len(segs) > max_bubbles:
        
        tail = "".join(segs[max_bubbles - 1:])
        if len(tail) <= max_len:
            segs = segs[: max_bubbles - 1] + [tail]
        else:
            
            
            
            _hard = _hard_split(t.replace("\n", ""), max_len)
            if len(_hard) <= max_bubbles:
                segs = _hard
            else:
                raise BubbleLimitError("tail %d chars cannot fit remaining bubble (max_len=%d)" %
                                       (len(tail), max_len))

    out = [x for x in segs if x] or [t]
    
    if len(out) > max_bubbles or any(len(x) > max_len for x in out):
        raise BubbleLimitError("result violates limits: parts=%d lens=%s" %
                               (len(out), [len(x) for x in out]))
    return out


def describe(cfg: dict) -> str:
    b = (cfg.get("sender", {}) or {}).get("bubbles", {}) or {}
    if not b.get("enabled", True):
        return "[停用] 单条整段发送"
    return (f"[启用] 最多 {int(b.get('max_bubbles', 3))} 条气泡，"
            f"条间延迟 {b.get('delay_seconds', [0.8, 1.8])}，"
            f"单条上限 {int(b.get('max_len', 40))} 字")


if __name__ == "__main__":
    """自检：确定性用例，全过退出 0，否则退出 1。"""
    import json
    import os
    import sys
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    from bridge.reader import load_config

    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    cfg = load_config(os.path.join(root, "config.yaml"))
    bc = (cfg.get("sender", {}) or {}).get("bubbles", {}) or {}
    kw = dict(enabled=bc.get("enabled", True),
              max_bubbles=int(bc.get("max_bubbles", 3)),
              max_len=int(bc.get("max_len", 40)))

    
    CASES = [
        ("好久不见啊\n\n最近咋样，感觉好久没你消息了", 2, "好久不见啊",
         "★ 用户实测报告的问题：两句话必须分两条发"),
        ("嗯，也没多久吧😂 今天干啥了", 1, "嗯",
         "单句不拆"),
        ("在啊", 1, "在啊", "短回复不拆"),
        ("行。我看看。回头跟你说。", 1, "行",
         "无换行且不超长 → 不按句号拆（否则像挤牙膏）"),
        ("第一句\n第二句\n第三句\n第四句\n第五句", 3, "第一句",
         "超上限时并入最后一条"),
        ("一二三四五六七八九十" * 5, None, "一二三",
         "无换行且超长 → 按句末标点拆开"),
        ("车长5米05，轴距3米，挺大的动力是1.5T电混加四驱，综合390千瓦、755牛米，"
         "零百5秒1亏电油耗4.2，综合续航能到1400公里电池分两种，小的18.4度，大的38.2度，"
         "大电池那版纯电续航240公里一共四个版型，限时价16.58万起",
         None, "车长",
         "★ 用户实测：150字全逗号罗列必须被拆开（不能一个巨型气泡）"),
    ]

    print("=" * 66)
    print(" 气泡拆分自检")
    print("=" * 66)
    print(f" 配置：最多 {kw['max_bubbles']} 条 / 单条上限 {kw['max_len']} 字")
    print()

    bad = 0
    for text, want_n, want_head, note in CASES:
        parts = split_bubbles(text, **kw)
        ok = True
        if want_n is not None and len(parts) != want_n:
            ok = False
        if parts and not parts[0].startswith(want_head):
            ok = False
        
        if any(len(p) > kw["max_len"] * 1.5 for p in parts):
            ok = False
        if not ok:
            bad += 1
        print(f"  [{'OK  ' if ok else 'FAIL'}] {note}")
        print(f"        {len(parts)} 条: {json.dumps(parts, ensure_ascii=False)}")

    print("=" * 66)
    if bad:
        print(f"  {bad} 项未通过")
    else:
        print("  全部通过：两句话会分两条发，单句不会被拆")
    sys.exit(1 if bad else 0)
