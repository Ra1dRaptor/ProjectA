# -*- coding: utf-8 -*-
"""bridge.send_policy — 发送通道、内存写入授权与隐私确认的统一判定。

CO-R10-003：运行、暖机、队列补发、文件发送与控制台必须使用同一套严格规则：
  · send_channel 仅接受 keymouse / auto / uia；空值、非字符串或未知值一律按 keymouse；
  · allow_memory_write 仅原生布尔 True 才算授权；字符串 "false"/"true"、数字 1 等一律拒绝；
  · 旧 GUI/UIA 内存写入通道必须同时具备显式 uia/auto 与原生布尔授权；
  · 隐私确认由 bridge.privacy.consent_ok 统一判定（当前内置版本 + 有效记录）。
"""
from __future__ import annotations

VALID_CHANNELS = ("keymouse", "auto", "uia")


def channel_mode(cfg: dict | None) -> str:
    raw = ((cfg or {}).get("wechat") or {}).get("send_channel")
    if isinstance(raw, str):
        ch = raw.strip().lower()
        if ch in VALID_CHANNELS:
            return ch
    return "keymouse"


def strict_true(value) -> bool:
    """只接受原生布尔 True（bool 是 int 子类，必须先排除非 bool）。"""
    return type(value) is bool and value is True


def memory_write_enabled(cfg: dict | None) -> bool:
    return strict_true(((cfg or {}).get("wechat") or {}).get("allow_memory_write", False))


def legacy_allowed(cfg: dict | None) -> bool:
    return memory_write_enabled(cfg) and channel_mode(cfg) in ("uia", "auto")


def privacy_ok(cfg: dict | None) -> bool:
    try:
        from bridge import privacy as _p
        return bool(_p.consent_ok(cfg))
    except Exception:
        return False


def warmup_gate(cfg: dict | None, *, dry_run: bool = False) -> dict:
    """暖机前统一许可：返回 {ok, reason, mode, legacy}。"""
    mode = channel_mode(cfg)
    legacy = legacy_allowed(cfg)
    if not legacy:
        return {"ok": True, "skip": True, "reason": "legacy_not_enabled",
                "mode": mode, "legacy": False}
    if dry_run:
        return {"ok": True, "skip": True, "reason": "dry_run",
                "mode": mode, "legacy": True}
    if not privacy_ok(cfg):
        return {"ok": False, "skip": False, "reason": "privacy_consent_required",
                "mode": mode, "legacy": True}
    return {"ok": True, "skip": False, "reason": "ready", "mode": mode, "legacy": True}


def channel_state(cfg: dict | None, *, dry_run: bool = False) -> dict:
    """控制台/启动状态展示的单一来源，与运行时判定一致。"""
    mode = channel_mode(cfg)
    mem = memory_write_enabled(cfg)
    legacy = legacy_allowed(cfg)
    raw = ((cfg or {}).get("wechat") or {}).get("send_channel")
    invalid = raw is not None and not (isinstance(raw, str) and raw.strip().lower() in VALID_CHANNELS)
    if dry_run:
        hint = "当前干跑：只演练不真实发送"
    elif mode == "keymouse":
        hint = "纯键鼠通道（不写微信进程内存）"
    elif not legacy:
        hint = "旧通道未授权：需显式 send_channel=uia/auto 且 allow_memory_write=true"
    else:
        hint = "已授权旧 GUI 通道"
    return {"send_channel": mode, "configured_channel": raw, "dry_run": bool(dry_run),
            "memory_write": mem, "legacy_allowed": legacy,
            "channel_invalid": bool(invalid), "ok": True, "hint": hint,
            "file_send": {"supported": bool(legacy and not dry_run),
                          "reason": ("requires_legacy_uia" if not legacy
                                     else ("dry_run" if dry_run else "ready"))}}
