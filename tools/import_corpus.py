# -*- coding: utf-8 -*-
"""tools/import_corpus.py — 聊天记录导入（L3 人格还原）

把真实聊天记录提炼成**风格画像**与**真实示例**，
这是"尽可能还原真人"最有效的一条途径。

产出：
    persona/style_profile.yaml     量化风格画像（供风格护栏使用）
    persona/examples_auto.yaml     从语料中自动挑选的真实对话片段
    persona/corpus_import_report.md 人可读的分析报告

全部统计为**确定性计算**（正则 + 计数），**不把原文发给任何模型**。
"""
from __future__ import annotations

import glob
import json
import os
import random
import re
import sys
from collections import Counter

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

sys.path.insert(0, ROOT)
from bridge.style_guard import EMOJI_RE  




ARCHIVE_LINE = re.compile(
    r"^-\s+\*\*(\d{2}:\d{2})\s+(对方|我)\*\*（([^）]+)）：(.*)$")
ARCHIVE_DATE = re.compile(r"^##\s+(\d{4}-\d{2}-\d{2})")


def load_archive(path: str, target_speaker: str = "") -> list[dict]:
    """读取本系统 export_archive.py 产出的 markdown 归档。"""
    files: list[str] = []
    if os.path.isdir(path):
        files = sorted(glob.glob(os.path.join(path, "*.md")))
    elif os.path.isfile(path):
        files = [path]
    msgs: list[dict] = []
    for fp in files:
        day = ""
        with open(fp, encoding="utf-8", errors="replace") as f:
            for line in f:
                dm = ARCHIVE_DATE.match(line.strip())
                if dm:
                    day = dm.group(1)
                    continue
                m = ARCHIVE_LINE.match(line.strip())
                if m:
                    hhmm, who, typ, content = m.groups()
                    msgs.append({"day": day, "time": hhmm, "who": who,
                                 "type": typ, "text": content.strip()})
    
    
    
    want = target_speaker if target_speaker in ("对方", "我") else "对方"
    for m in msgs:
        m["is_target"] = (m["who"] == want)
    return msgs


def load_plain(path: str, speaker_a: str = "A") -> list[dict]:
    """读取手工整理的对话文本，每行 `A: 内容` 或 `B: 内容`。"""
    msgs: list[dict] = []
    pat = re.compile(r"^\s*([A-Za-z\u4e00-\u9fff]{1,6})\s*[:：]\s*(.+)$")
    with open(path, encoding="utf-8", errors="replace") as f:
        for line in f:
            m = pat.match(line)
            if m:
                who, txt = m.group(1), m.group(2).strip()
                msgs.append({"day": "", "time": "", "who": who,
                             "type": "文本", "text": txt,
                             "is_target": who == speaker_a})
    return msgs


def load_wechat_export(path: str, pattern: str = "") -> list[dict]:
    """读取微信导出的 txt。格式不统一，用 pattern 指定正则（组1=说话人，组2=内容）。"""
    msgs: list[dict] = []
    rx = re.compile(pattern) if pattern else re.compile(
        r"^\s*([^:：\s]{1,20})\s*[:：]\s*(.+)$")
    with open(path, encoding="utf-8", errors="replace") as f:
        for line in f:
            m = rx.match(line)
            if m and m.lastindex and m.lastindex >= 2:
                msgs.append({"day": "", "time": "", "who": m.group(1).strip(),
                             "type": "文本", "text": m.group(2).strip(),
                             "is_target": False})
    
    if msgs:
        c = Counter(m["who"] for m in msgs)
        top = c.most_common(1)[0][0]
        for m in msgs:
            m["is_target"] = (m["who"] == top)
    return msgs


def load_messages(cfg: dict) -> list[dict]:
    c = cfg.get("corpus") or {}
    f = c.get("filter") or {}
    out: list[dict] = []
    for s in (c.get("sources") or []):
        t = (s.get("type") or "").lower()
        p = s.get("path") or ""
        p = p if os.path.isabs(p) else os.path.join(ROOT, p)
        try:
            if t == "archive":
                out += load_archive(p, f.get("target_speaker") or "")
            elif t == "plain":
                out += load_plain(p, s.get("speaker_a") or "A")
            elif t == "wechat_export":
                out += load_wechat_export(p, s.get("line_pattern") or "")
        except Exception as e:  
            print(f"  ⚠️ 读取失败 {p}: {e!r}")
    
    kw = [k for k in (f.get("exclude_keywords") or []) if k]
    lo, hi = f.get("date_from") or "", f.get("date_to") or ""
    minlen = int(f.get("min_message_length") or 1)
    keep = []
    for m in out:
        if not m.get("is_target"):
            continue
        if len(m.get("text") or "") < minlen:
            continue
        if any(k in m["text"] for k in kw):
            continue
        d = m.get("day") or ""
        if lo and d and d < lo:
            continue
        if hi and d and d > hi:
            continue
        keep.append(m)
    mx = int(f.get("max_messages") or 20000)
    return keep[:mx]





CJK = re.compile(r"[\u4e00-\u9fff]")
STOP = set("的了是我你他她它不都也就还很和与或但在有会要这那一个没什么很怎么呢吧啊呀哦嗯")


def ngrams(text: str, n: int) -> list[str]:
    s = "".join(ch for ch in text if CJK.match(ch))
    return [s[i:i + n] for i in range(len(s) - n + 1)] if len(s) >= n else []


def analyze(msgs: list[dict], cfg: dict) -> dict:
    ex = (cfg.get("corpus") or {}).get("extract") or {}
    if not msgs:
        return {}
    texts = [m["text"] for m in msgs]
    joined = "\n".join(texts)

    
    lens = [len(CJK.findall(t)) or len(t) for t in texts]
    avg_len = sum(lens) / len(lens)
    var = sum((x - avg_len) ** 2 for x in lens) / len(lens)
    
    per_turn = 1.0

    
    n = len(texts)
    end_period = sum(1 for t in texts if re.search(r"[。]\s*$", t)) / n
    exclaim = sum(1 for t in texts if "！" in t) / n
    ellipsis = sum(1 for t in texts if ("..." in t or "…" in t)) / n
    question = sum(1 for t in texts if re.search(r"[?？]\s*$", t)) / n

    
    emoji_msgs = sum(1 for t in texts if EMOJI_RE.search(t))
    emoji_rate = emoji_msgs / n
    fav = Counter()
    for t in texts:
        fav.update(EMOJI_RE.findall(t))
    tilde = sum(1 for t in texts if ("~" in t or "～" in t)) / n

    
    cp_cfg = (cfg.get("corpus") or {}).get("catchphrase") or {}
    lo, hi = (cp_cfg.get("ngram_range") or [2, 4])
    mino = int(cp_cfg.get("min_occurrences") or 3)
    top_n = int(cp_cfg.get("top_n") or 15)
    counter: Counter = Counter()
    for t in texts:
        for k in range(int(lo), int(hi) + 1):
            for g in ngrams(t, k):
                counter[g] += 1
    catch = [g for g, c in counter.most_common(200)
             if c >= mino and not any(ch in STOP for ch in g)][:top_n]

    
    strong = ("太", "超级", "特别", "非常", "受不了", "烦", "好想", "真的")
    intensity = sum(1 for t in texts if any(w in t for w in strong)) / n

    out: dict = {}
    if ex.get("syntax", True):
        out["syntax"] = {"avg_length": round(avg_len, 1),
                         "length_variance": round(var, 1),
                         "messages_per_turn": per_turn}
    if ex.get("punctuation", True):
        out["punctuation"] = {"end_with_period": round(end_period, 3),
                              "exclamation": round(exclaim, 3),
                              "ellipsis": round(ellipsis, 3),
                              "question_end": round(question, 3)}
    if ex.get("symbols", True):
        out["symbols"] = {"emoji_rate": round(emoji_rate, 3),
                          "favorites": [e for e, _ in fav.most_common(5)],
                          "uses_tilde": round(tilde, 3) > 0.05}
    if ex.get("vocabulary", True) or True:
        out["catchphrases"] = catch
    if ex.get("emotion", True):
        out["emotional_intensity"] = round(intensity, 3)

    out["_meta"] = {"messages": len(msgs), "chars": len(joined),
                    "avg_chars": round(len(joined) / max(len(msgs), 1), 1)}
    return out





def pick_examples(msgs: list[dict], cfg: dict) -> list[dict]:
    e = (cfg.get("corpus") or {}).get("examples") or {}
    if not e.get("enabled", True):
        return []
    want = int(e.get("count") or 50)
    mn = int(e.get("min_turns") or 2)
    mx = int(e.get("max_turns") or 6)

    
    pairs: list[dict] = []
    for i, m in enumerate(msgs):
        if not m.get("is_target"):
            continue
        
        user = ""
        for j in range(i - 1, max(-1, i - 3), -1):
            if not msgs[j].get("is_target"):
                user = msgs[j]["text"]
                break
        if not user:
            continue
        pairs.append({"user": user[:120], "assistant": m["text"][:200],
                      "len": len(m["text"])})
    if not pairs:
        return []
    random.seed(20261017)
    if e.get("strategy") == "random":
        random.shuffle(pairs)
    else:
        
        pairs.sort(key=lambda p: abs(p["len"] - 12))
    picked, seen = [], set()
    for p in pairs:
        k = (p["user"][:20], p["assistant"][:20])
        if k in seen:
            continue
        seen.add(k)
        picked.append({"user": p["user"], "assistant": p["assistant"]})
        if len(picked) >= want:
            break
    return picked





def run(config_path: str) -> dict:
    import yaml
    with open(config_path, encoding="utf-8") as f:
        cfg = yaml.safe_load(f) or {}

    print("  读取语料…")
    msgs = load_messages(cfg)
    if not msgs:
        print("  ⚠️ 没有读到符合条件的消息。请检查 corpus_import.yaml 里的来源与过滤条件。")
        return {}
    print(f"  共 {len(msgs)} 条目标发言（已按条件过滤）")

    feats = analyze(msgs, cfg)
    examples = pick_examples(msgs, cfg)

    out_dir = os.path.join(ROOT, (cfg.get("output", {}) or {}).get("dir") or "persona")
    os.makedirs(out_dir, exist_ok=True)
    sp = os.path.join(ROOT, (cfg.get("output", {}) or {}).get(
        "style_profile") or "persona/style_profile.yaml")
    ep = os.path.join(ROOT, (cfg.get("output", {}) or {}).get(
        "examples_auto") or "persona/examples_auto.yaml")
    rp = os.path.join(ROOT, (cfg.get("output", {}) or {}).get(
        "report") or "persona/corpus_import_report.md")

    os.makedirs(os.path.dirname(sp), exist_ok=True)
    with open(sp, "w", encoding="utf-8") as f:
        yaml.safe_dump(feats, f, allow_unicode=True, sort_keys=False)
    with open(ep, "w", encoding="utf-8") as f:
        yaml.safe_dump({"examples_file": True, "examples": examples}, f,
                       allow_unicode=True, sort_keys=False)

    report = [
        "# 语料导入报告", "",
        f"- 目标发言条数：{len(msgs)}",
        f"- 文本总量：约 {feats.get('_meta', {}).get('chars', 0)} 字",
        f"- 平均每条：{feats.get('_meta', {}).get('avg_chars', 0)} 字", "",
        "## 说话风格画像", "", "```yaml",
        yaml.safe_dump(feats, allow_unicode=True, sort_keys=False).strip(),
        "```", "",
        "## 自动挑选的示例", "",
        f"共 {len(examples)} 组，前 5 组：", "",
    ]
    for e in examples[:5]:
        report.append(f"- 对方：{e['user']}")
        report.append(f"  它回：{e['assistant']}")
    report += ["", "## 下一步", "",
               "1. 打开 `persona/style_profile.yaml` 复核数值是否合理",
               "2. 在 `persona/persona.yaml` 里加： `style_profile: {enabled: true, file: persona/style_profile.yaml}`",
               "3. 加： `examples_file: persona/examples_auto.yaml`",
               "4. 跑 `python tools\\build_profiles.py`（或控制台「人格 → 编译人格」）", ""]
    with open(rp, "w", encoding="utf-8") as f:
        f.write("\n".join(report))

    print(f"  ✅ 风格画像 → {os.path.relpath(sp, ROOT)}")
    print(f"  ✅ 真实示例 {len(examples)} 组 → {os.path.relpath(ep, ROOT)}")
    print(f"  ✅ 分析报告 → {os.path.relpath(rp, ROOT)}")
    return {"style_profile": feats, "examples": len(examples)}


if __name__ == "__main__":
    p = sys.argv[1] if len(sys.argv) > 1 else os.path.join(
        ROOT, "persona", "corpus_import.yaml")
    if not os.path.exists(p):
        print(f" 未找到配置：{p}")
        print(" 请先复制 persona/corpus_import_template.yaml 为 corpus_import.yaml 并填写。")
        sys.exit(1)
    run(p)
