# -*- coding: utf-8 -*-
"""仅从当前源码的公开来源生成纯净候选包；不从历史 ZIP 继承正文。"""
from __future__ import annotations

import argparse
from pathlib import Path
import sys

if __package__:
    from . import package
else:
    import package

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "delivery/pure"


def build_one(standard: Path, *, root: Path = ROOT, out_dir: Path = OUT) -> dict:
    version = package.version_from_text((root / "VERSION.txt").read_text(encoding="utf-8"))
    failures = package.verify_zip(standard, root=root, version=version, kind="standard")
    if failures:
        raise ValueError("标准输入与当前公开源码不一致：\n" + "\n".join(failures))
    out = out_dir / f"ProjectA_v{version}_pure.zip"
    out_dir.mkdir(parents=True, exist_ok=True)
    files = package.verified_candidate(out, root, version, "pure")
    return {"version": version, "zip": str(out), "files": files,
            "docs": [Path(rel).name for rel in package.document_templates(version)]}


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--standard", type=Path, required=True, help="显式指定本轮已生成的标准候选 ZIP")
    args = p.parse_args()
    try:
        result = build_one(args.standard)
    except OSError as exc:
        print(f"纯净候选包生成失败（{type(exc).__name__}）", file=sys.stderr)
        return 1
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    print(f"纯净候选包：{Path(result['zip']).name}（{result['files']} 项）；仅通过 ZIP 门禁，未完成放行复验。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
