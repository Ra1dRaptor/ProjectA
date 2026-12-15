# -*- coding: utf-8 -*-
"""tools/persona_v4_compile.py — 一次编译角色 character.json（V4）

不替代 v3 产物；生成一个角色级索引，供 V4 运行时/账本/工作台读取。
用法：python tools/persona_v4_compile.py --profile <档案名>
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import yaml
from bridge import persona_core as pc


def build(profile: str) -> dict:
    base = pc.input_dir(profile)
    core = {}
    py = os.path.join(base, "persona.yaml")
    if os.path.isfile(py):
        core = yaml.safe_load(open(py, encoding="utf-8")) or {}
    docs = {}
    
    
    try:
        from bridge import persona_v4 as _v4
        _names = _v4.allowed_doc_names()
    except Exception:  
        _names = ("bio.md", "timeline.md")
    for n in _names:
        p = os.path.join(base, n)
        if os.path.isfile(p):
            docs[n] = open(p, encoding="utf-8", errors="replace").read()
    bd = pc.build_dir(profile)
    cards = []
    cm = os.path.join(bd, "chronicle", "memories.yaml")
    if os.path.isfile(cm):
        try:
            cards = (yaml.safe_load(open(cm, encoding="utf-8")) or {}).get("cards") or []
        except Exception:  
            cards = []
    return {"schema": 4, "profile": profile, "built_at": int(time.time()),
            "core": core, "docs": docs, "cards": cards,
            "counts": {"docs": len(docs), "cards": len(cards)}}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--profile", default="")
    a = ap.parse_args()
    prof = a.profile or str((yaml.safe_load(open("config.yaml", encoding="utf-8")) or {}).get("persona", {}).get("default_profile") or "")
    out_dir = pc.build_dir(prof)
    os.makedirs(out_dir, exist_ok=True)
    out = os.path.join(out_dir, "character.json")
    d = build(prof)
    with open(out, "w", encoding="utf-8") as f:
        json.dump(d, f, ensure_ascii=False, indent=2)
    print(out)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
