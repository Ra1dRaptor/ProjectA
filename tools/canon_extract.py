# -*- coding: utf-8 -*-
"""tools/canon_extract.py — 从小说/剧本/传记草拟 canon.yaml（草稿，不自动生效）

用法：
  python tools/canon_extract.py --profile <档案名>
  python tools/canon_extract.py --profile <档案名> --out private/profiles/<档案名>/canon_draft.yaml
"""
from __future__ import annotations

import argparse
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from bridge.reader import load_config
from bridge.llm import LLMClient
from bridge import persona_core as pc


def _read_docs(profile: str) -> str:
    """只读允许注入模型的历史文件；原始档案（含真名/真地址）不参与抽取。

    canon 草稿会经确认写入账本，账本又会进提示词——所以这里必须和注入侧同源，
    否则等于绕开过滤把真实身份带进模型。
    """
    from bridge import persona_v4 as _v4
    base = pc.input_dir(profile)
    try:
        names = _v4.allowed_doc_names()
    except Exception:  
        names = ("bio.md", "timeline.md")
    out = []
    for name in names:
        p = os.path.join(base, name)
        if os.path.isfile(p):
            out.append(f"--- {name} ---\n" + open(p, encoding="utf-8", errors="replace").read())
    return "\n\n".join(out)


def extract(profile: str, cfg: dict) -> str:
    docs = _read_docs(profile)
    if not docs.strip():
        raise ValueError("该档案没有 bio/memory/timeline 材料")
    llm = LLMClient(cfg)
    prompt = (
        "从下面材料中抽取角色 canon 事件草稿，输出 YAML（不要解释）。\n"
        "要求：\n"
        "1. 每条事件含 id/when/where/participants/cause/effect/source/pov；\n"
        "2. 只写材料明确支持的事实；不确定的不要编；\n"
        "3. 保留完整时间线；普通细节可合并；\n"
        "4. 输出顶层 events: 列表。\n\n"
        + docs[:120000])
    raw = llm.chat([{"role": "user", "content": prompt}], max_tokens=4000,
                   temperature=0.1)
    return str(raw or "").strip()


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--profile", default="")
    ap.add_argument("--out", default="")
    a = ap.parse_args()
    cfg = load_config("config.yaml")
    prof = a.profile or str((cfg.get("persona") or {}).get("default_profile") or "")
    text = extract(prof, cfg)
    out = a.out or os.path.join(pc.input_dir(prof), "canon_draft.yaml")
    os.makedirs(os.path.dirname(out), exist_ok=True)
    with open(out, "w", encoding="utf-8") as f:
        f.write(text + "\n")
    print(out)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
