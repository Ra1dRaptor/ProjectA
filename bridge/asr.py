# -*- coding: utf-8 -*-
"""bridge.asr — 本地语音转写（faster-whisper，可选依赖）

未安装 faster-whisper 或模型不可用时返回明确错误，不假装听懂。
"""
from __future__ import annotations

import logging
import os

LOG = logging.getLogger("asr")
_MODEL = {}
_AV_PATCHED = False   


def available() -> bool:
    try:
        import faster_whisper  
        return True
    except Exception:  
        return False


def _model(size: str):
    global _AV_PATCHED
    os.environ.setdefault("HF_ENDPOINT", "https://hf-mirror.com")
    
    
    
    
    if not _AV_PATCHED:
        try:
            import av
            _doc = getattr(av.open, "__doc__", None) or ""
            if "metadata_errors" not in _doc:
                _orig = av.open
                def _open(*a, **kw):
                    kw.pop("metadata_errors", None)
                    return _orig(*a, **kw)
                av.open = _open
            _AV_PATCHED = True
        except Exception:  
            pass
    from faster_whisper import WhisperModel
    if size not in _MODEL:
        try:
            _MODEL[size] = WhisperModel(size, device="cpu", compute_type="int8",
                                        local_files_only=True)
        except Exception:
            _MODEL[size] = WhisperModel(size, device="cpu", compute_type="int8")
    return _MODEL[size]


def transcribe(wav_path: str, cfg: dict | None = None) -> dict:
    """返回 {ok,text,confidence,error}；confidence 取平均 logprob 的近似映射。"""
    c = ((cfg or {}).get("asr") or {})
    if not bool(c.get("enabled", True)):
        return {"ok": False, "error": "ASR 未启用"}
    if not os.path.exists(wav_path):
        return {"ok": False, "error": "wav 不存在"}
    if not available():
        return {"ok": False, "error": "未安装 faster-whisper（pip install faster-whisper）"}
    try:
        size = str(c.get("model") or "base")
        segs, info = _model(size).transcribe(
            wav_path, language=str(c.get("language") or "zh"),
            vad_filter=True, beam_size=1,
            initial_prompt="以下是普通话对话，请用简体中文转写。")
        parts, probs = [], []
        for s in segs:
            parts.append(s.text.strip())
            if getattr(s, "avg_logprob", None) is not None:
                probs.append(float(s.avg_logprob))
        text = "".join(parts).strip()
        conf = 0.0
        if probs:
            avg = sum(probs) / len(probs)
            conf = max(0.0, min(1.0, 1.0 + avg / 2.0))   
        return {"ok": bool(text), "text": text, "confidence": round(conf, 2),
                "error": "" if text else "没识别出文字"}
    except Exception as e:  
        return {"ok": False, "error": repr(e)[:200]}
