# -*- coding: utf-8 -*-
"""bridge.media_decode — 语音/视频解码（v4）

语音：微信 .silk → PCM → WAV（自带 silk_v3_decoder.exe，不依赖编译器/ffmpeg）
视频：mp4 → 音轨/关键帧需要 ffmpeg；未安装时明确返回不可用，不猜。
"""
from __future__ import annotations

import logging
import os
import struct
import subprocess
import tempfile

LOG = logging.getLogger("media_decode")
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SILK = os.path.join(ROOT, "tools", "bin", "silk_v3_decoder.exe")


def silk_to_wav(silk_path: str, wav_path: str, rate: int = 24000) -> dict:
    """微信 SILK v3 → WAV（16bit 单声道）。返回 {ok,path,error}。"""
    if not os.path.exists(SILK):
        return {"ok": False, "error": "缺少 tools/bin/silk_v3_decoder.exe"}
    if not os.path.exists(silk_path):
        return {"ok": False, "error": "silk 文件不存在"}
    fd, pcm = tempfile.mkstemp(suffix=".pcm")
    os.close(fd)
    try:
        r = subprocess.run([SILK, silk_path, pcm, "-quiet"],
                           capture_output=True, timeout=30,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        if r.returncode != 0 or not os.path.exists(pcm):
            return {"ok": False, "error": f"解码失败 exit={r.returncode}"}
        data = open(pcm, "rb").read()
        if not data:
            return {"ok": False, "error": "解码为空"}
        with open(wav_path, "wb") as f:
            f.write(b"RIFF" + struct.pack("<I", 36 + len(data)) + b"WAVEfmt ")
            f.write(struct.pack("<IHHIIHH", 16, 1, 1, rate, rate * 2, 2, 16))
            f.write(b"data" + struct.pack("<I", len(data)) + data)
        return {"ok": True, "path": wav_path, "seconds": round(len(data) / (rate * 2), 1)}
    except Exception as e:  
        return {"ok": False, "error": repr(e)[:200]}
    finally:
        try:
            os.remove(pcm)
        except Exception:  
            pass


def ffmpeg_path() -> str:
    import shutil
    local = os.path.join(ROOT, "tools", "bin", "ffmpeg.exe")
    if os.path.exists(local):
        return local
    return shutil.which("ffmpeg") or ""


def video_assets(mp4_path: str, out_dir: str, frames: int = 3) -> dict:
    """抽音轨 + 关键帧；没有 ffmpeg 就返回不可用。"""
    ff = ffmpeg_path()
    if not ff:
        return {"ok": False, "error": "未安装 ffmpeg（视频功能不可用）"}
    try:
        wav = os.path.join(out_dir, "audio.wav")
        subprocess.run([ff, "-y", "-i", mp4_path, "-vn", "-ac", "1", "-ar", "16000", wav],
                       capture_output=True, timeout=60,
                       creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        pics = []
        for i in range(max(1, frames)):
            pic = os.path.join(out_dir, f"frame{i}.jpg")
            
            subprocess.run([ff, "-y", "-ss", str(i * 3), "-i", mp4_path, "-frames:v", "1",
                            "-q:v", "3", "-update", "1", pic], capture_output=True, timeout=30,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            if os.path.exists(pic):
                pics.append(pic)
        return {"ok": bool(pics), "audio": wav if os.path.exists(wav) else "",
                "frames": pics, "error": "" if pics else "抽帧失败"}
    except Exception as e:  
        return {"ok": False, "error": repr(e)[:200]}
