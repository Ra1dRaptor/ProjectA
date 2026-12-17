# -*- coding: utf-8 -*-
"""下载并校验 YAMNet ONNX 模型（公开仓库不直接存放 16MB 二进制，构建/打包前运行）。

来源与许可见 THIRD_PARTY_NOTICES.md；下载后逐字节核对 SHA-256，不符即失败且不保留坏文件。
用法：
    python tools/fetch_model.py
    python tools/fetch_model.py --url <mirror-url>  # 可选镜像（仍需同一 SHA-256）
"""
from __future__ import annotations

import argparse
import hashlib
import os
from pathlib import Path
import sys
import urllib.request

ROOT = Path(__file__).resolve().parent.parent
TARGET = ROOT / "models" / "yamnet" / "yamnet_3s.onnx"
SHA256 = "47363761b27c34fe1f9da8177c40589e9714b422e129f3210be730338f8cf72c"
DEFAULT_URL = ("https://ftrg.zbox.filez.com/v2/delivery/data/"
               "95f00b0fc900458ba134f8b180b3f7a1/examples/yamnet/yamnet_3s.onnx")


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--url", default=DEFAULT_URL)
    ap.add_argument("--force", action="store_true", help="已存在且匹配时也重新下载")
    args = ap.parse_args()
    if TARGET.is_file() and not args.force:
        got = sha256_file(TARGET)
        if got == SHA256:
            print(f"[OK] 模型已存在且 SHA-256 匹配：{TARGET}")
            return 0
        print(f"[WARN] 现有模型 SHA-256 不匹配（{got[:16]}…），重新下载")
    TARGET.parent.mkdir(parents=True, exist_ok=True)
    tmp = TARGET.with_name(TARGET.name + ".part")
    req = urllib.request.Request(args.url, headers={
        "User-Agent": "ProjectA-fetch-model/1.0",
    })
    try:
        with urllib.request.urlopen(req, timeout=120) as resp, open(tmp, "wb") as out:
            total = 0
            while True:
                chunk = resp.read(1024 * 1024)
                if not chunk:
                    break
                out.write(chunk)
                total += len(chunk)
        got = sha256_file(tmp)
        if got != SHA256:
            try:
                tmp.unlink()
            except OSError:
                pass
            print(f"[FAIL] 模型 SHA-256 不匹配：期望 {SHA256}，实际 {got}")
            return 1
        os.replace(tmp, TARGET)
        print(f"[OK] 已下载并校验：{TARGET}（{total} bytes）")
        return 0
    except Exception as exc:
        try:
            if tmp.exists():
                tmp.unlink()
        except OSError:
            pass
        print(f"[FAIL] 下载失败：{type(exc).__name__}: {exc}")
        print("可手动从 THIRD_PARTY_NOTICES.md 登记地址下载到 models/yamnet/yamnet_3s.onnx 并核对 SHA-256")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
