# -*- coding: utf-8 -*-
"""bridge.audio_events — 本地声音事件识别（YAMNet ONNX）

只回答“有什么声音”，不转写人话；与 ASR 并行，用于狗叫、门铃、玻璃碎等。
"""
from __future__ import annotations

import logging
import os
import wave

LOG = logging.getLogger("audio_events")
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
MODEL = os.path.join(ROOT, "models", "yamnet", "yamnet_3s.onnx")
LABELS = os.path.join(ROOT, "models", "yamnet", "class_map.txt")

_ZH = {
    "Dog": "狗", "Bark": "狗叫", "Growling": "低吼", "Animal": "动物",
    "Speech": "人说话", "Male speech, man speaking": "男声", "Female speech, woman speaking": "女声",
    "Silence": "安静", "Music": "音乐", "Doorbell": "门铃", "Door": "门",
    "Glass": "玻璃", "Shatter": "破碎", "Baby cry, infant cry": "婴儿哭",
    "Laughter": "笑声", "Crying, sobbing": "哭声", "Screaming": "尖叫",
    "Vehicle": "车辆", "Traffic noise, roadway noise": "交通噪声",
    "Domestic animals, pets": "宠物", "Pets": "宠物",
}
_session = None
_classes: list[str] = []


def available() -> bool:
    return os.path.exists(MODEL) and os.path.exists(LABELS)


def _load():
    global _session, _classes
    if _session is None:
        import onnxruntime as ort
        _session = ort.InferenceSession(MODEL, providers=["CPUExecutionProvider"])
    if not _classes:
        rows = []
        with open(LABELS, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                parts = line.split(" ", 1)
                rows.append((int(parts[0]), parts[1] if len(parts) > 1 else ""))
        rows.sort()
        _classes = [x[1] for x in rows]
    return _session, _classes


def _read_wav(path: str) -> tuple[list[float], int]:
    with wave.open(path, "rb") as w:
        rate, ch, width = w.getframerate(), w.getnchannels(), w.getsampwidth()
        raw = w.readframes(w.getnframes())
    import struct
    if width != 2:
        raise ValueError("只支持 16bit WAV")
    vals = struct.unpack("<" + "h" * (len(raw) // 2), raw)
    if ch > 1:
        vals = vals[::ch]
    return [v / 32768.0 for v in vals], rate


def detect(wav_path: str, top: int = 3) -> dict:
    """返回 {ok, events:[{label,zh,score}], error}。"""
    if not available():
        return {"ok": False, "events": [], "error": "缺少 YAMNet 模型/类别表"}
    try:
        import numpy as np
        s, classes = _load()
        data, rate = _read_wav(wav_path)
        if rate != 16000:
            return {"ok": False, "events": [], "error": f"采样率 {rate}，需 16k"}
        chunk = 48000
        scores = []
        for i in range(0, max(len(data), 1), chunk):
            seg = data[i:i + chunk]
            if len(seg) < chunk:
                seg = seg + [0.0] * (chunk - len(seg))
            x = np.asarray(seg, dtype="float32").reshape(1, -1)
            out = s.run(["scores"], {"new_input": x})[0]
            scores.append(np.mean(out, axis=0))
        avg = np.max(np.vstack(scores), axis=0)   
        idx = avg.argsort()[::-1]
        skip = {"Silence", "Speech", "Music", "Breathing", "Snoring",
                "Inside, small room", "Outside, urban or manmade"}
        events = []
        for j in idx:
            name = classes[int(j)] if int(j) < len(classes) else str(j)
            if name in skip or float(avg[int(j)]) < 0.08:
                continue
            events.append({"label": name, "zh": _ZH.get(name, name),
                           "score": round(float(avg[int(j)]), 3)})
            if len(events) >= top:
                break
        return {"ok": True, "events": events, "error": ""}
    except Exception as e:  
        return {"ok": False, "events": [], "error": repr(e)[:200]}
