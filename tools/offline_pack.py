# -*- coding: utf-8 -*-
"""tools/offline_pack.py — 生成离线依赖包（A2）。

用法（联网机器上跑一次）：
    python tools/offline_pack.py --dest vendor/wheels
然后把 vendor/wheels 一起拷到目标机，安装时用 `python install.py --offline`。
"""
from __future__ import annotations

import argparse
import os
import subprocess
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dest", default=os.path.join(ROOT, "vendor", "wheels"))
    ap.add_argument("--python", default=sys.executable)
    a = ap.parse_args()
    os.makedirs(a.dest, exist_ok=True)
    req = os.path.join(ROOT, "requirements-core.txt")
    cmds = [
        [a.python, "-m", "pip", "download", "-r", req, "-d", a.dest,
         "--only-binary=:all:", "--no-cache-dir"],
        [a.python, "-m", "pip", "download", "wechatauto-replica", "--no-deps",
         "-d", a.dest, "--no-cache-dir"],
    ]
    bad = 0
    for c in cmds:
        print("→", " ".join(c))
        r = subprocess.run(c, timeout=1800)
        if r.returncode != 0:
            bad += 1
    n = len([f for f in os.listdir(a.dest) if f.endswith((".whl", ".tar.gz"))])
    print(f"完成：{n} 个包 → {a.dest}" + (f"（{bad} 个命令失败）" if bad else ""))
    return 1 if bad else 0


if __name__ == "__main__":
    raise SystemExit(main())
