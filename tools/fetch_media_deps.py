# -*- coding: utf-8 -*-
"""tools/fetch_media_deps.py — 一次性安装语音/视频依赖

用法：  python tools/fetch_media_deps.py
做四件事（缺什么补什么）：
  1. pip 安装 faster-whisper / onnxruntime / imageio-ffmpeg / pillow
  2. 下载 SILK 解码器 → tools/bin/silk_v3_decoder.exe
  3. 下载 ffmpeg 静态包 → tools/bin/ffmpeg.exe、ffprobe.exe
  4. 下载 YAMNet → models/yamnet/
"""
from __future__ import annotations

import io
import os
import shutil
import subprocess
import sys
import urllib.request
import zipfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BIN = os.path.join(ROOT, "tools", "bin")
MODEL = os.path.join(ROOT, "models", "yamnet")

SILK_URL = "https://raw.githubusercontent.com/kn007/silk-v3-decoder/master/windows/silk_v3_decoder.exe"
FFMPEG_URL = "https://www.gyan.dev/ffmpeg/builds/ffmpeg-release-essentials.zip"
YAM_URL = "https://ftrg.zbox.filez.com/v2/delivery/data/95f00b0fc900458ba134f8b180b3f7a1/examples/yamnet/yamnet_3s.onnx"
YAM_LABELS = "https://raw.githubusercontent.com/airockchip/rknn_model_zoo/main/examples/yamnet/model/yamnet_class_map.txt"


def _get(url: str, dst: str, min_size: int = 1024) -> bool:
    if os.path.exists(dst) and os.path.getsize(dst) > min_size:
        print(f"  已存在 {os.path.relpath(dst, ROOT)}")
        return True
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    print(f"  下载 {url}")
    try:
        with urllib.request.urlopen(url, timeout=120) as r, open(dst, "wb") as f:
            shutil.copyfileobj(r, f)
        return os.path.getsize(dst) > min_size
    except Exception as e:  
        print(f"  失败：{e}")
        try:
            os.remove(dst)
        except OSError:
            pass
        return False


def pip_install() -> None:
    pkgs = ["faster-whisper", "onnxruntime", "imageio-ffmpeg", "pillow"]
    print("[1/4] Python 依赖")
    r = subprocess.run([sys.executable, "-m", "pip", "install", "-q", *pkgs],
                       capture_output=True, text=True, timeout=1800)
    if r.returncode != 0:
        raise SystemExit(f"pip 依赖安装失败：{r.stderr[-300:]}")
    try:
        import faster_whisper, onnxruntime, imageio_ffmpeg  
    except Exception as e:  
        raise SystemExit(f"依赖导入失败：{e!r}")


def ffmpeg() -> None:
    print("[2/4] ffmpeg")
    if os.path.exists(os.path.join(BIN, "ffmpeg.exe")):
        print("  已存在 tools/bin/ffmpeg.exe")
        return
    tmp = os.path.join(ROOT, "data", "_ffmpeg.zip")
    os.makedirs(BIN, exist_ok=True)
    if not _get(FFMPEG_URL, tmp, min_size=50_000_000):
        return
    try:
        with zipfile.ZipFile(tmp) as z:
            for n in z.namelist():
                if n.endswith("/bin/ffmpeg.exe") or n.endswith("/bin/ffprobe.exe"):
                    with z.open(n) as src, open(os.path.join(BIN, os.path.basename(n)), "wb") as dst:
                        shutil.copyfileobj(src, dst)
        print("  解压完成")
    finally:
        try:
            os.remove(tmp)
        except OSError:
            pass


def silk() -> None:
    print("[3/4] SILK 解码器")
    _get(SILK_URL, os.path.join(BIN, "silk_v3_decoder.exe"), min_size=50_000)


def yamnet() -> None:
    print("[4/4] YAMNet")
    _get(YAM_URL, os.path.join(MODEL, "yamnet_3s.onnx"), min_size=10_000_000)
    _get(YAM_LABELS, os.path.join(MODEL, "class_map.txt"), min_size=5_000)


def main() -> int:
    print("ProjectA 音视频依赖安装")
    pip_install()
    silk()
    ffmpeg()
    yamnet()
    ok = all(os.path.exists(os.path.join(BIN, f)) for f in
             ("silk_v3_decoder.exe", "ffmpeg.exe"))
    print("完成" if ok else "部分完成，请看上面失败项")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
