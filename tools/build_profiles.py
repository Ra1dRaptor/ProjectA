# -*- coding: utf-8 -*-
"""tools/build_profiles.py — 编译全部人格 profile（v4.6.0）

用法：
  python tools/build_profiles.py                 # 编译 config 里所有 profile
  python tools/build_profiles.py <档案名>        # 只编译一个
  python tools/build_profiles.py --list
"""
from __future__ import annotations

import os
import subprocess
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.stdout.reconfigure(encoding="utf-8", errors="replace")


def main() -> int:
    
    
    
    try:
        from bridge.reader import load_config
        cfg = load_config(os.path.join(ROOT, "config.yaml")) or {}
    except Exception:  
        import yaml
        cfg = yaml.safe_load(open(os.path.join(ROOT, "config.yaml"), encoding="utf-8")) or {}
    p = cfg.get("persona") or {}
    profiles = p.get("profiles") or {}
    args = [a for a in sys.argv[1:] if a]
    if "--list" in args:
        for k, v in profiles.items():
            print(k, v.get("label") or "", v.get("status") or "active")
        return 0
    names = [a for a in args if not a.startswith("-")] or list(profiles)
    py = sys.executable
    ok = 0
    for name in names:
        pc = profiles.get(name) or {}
        idir = pc.get("input_dir")
        bdir = pc.get("build_dir")
        if not idir or not bdir:
            print(f"SKIP {name}: 缺 input_dir/build_dir")
            continue
        env = dict(os.environ)
        env["PROJECTA_PERSONA_INPUT"] = idir
        env["PROJECTA_PERSONA_BUILD"] = bdir
        print(f"=== compile {name} ===")
        r = subprocess.run([py, os.path.join(ROOT, "tools", "persona_compile.py")],
                           cwd=ROOT, env=env)
        if r.returncode == 0:
            ok += 1
        else:
            print(f"FAIL {name} rc={r.returncode}")
    print(f"done: {ok}/{len(names)}")
    return 0 if ok == len(names) else 1


if __name__ == "__main__":
    raise SystemExit(main())
