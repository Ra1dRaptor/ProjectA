# -*- coding: utf-8 -*-
"""bridge.privacy — 隐私与试用说明版本确认（TG-06 / CO-R9-003）。

当前内置说明版本是唯一权威；配置里的 doc_version 不能自证有效。真实发送前必须同时满足：
  · 配置存在 privacy 映射（缺失或错误类型一律不确认）；
  · doc_version 与 consent_version 都等于当前内置版本；
  · consent_at 是正整数时间戳（由控制台「确认隐私与试用说明」写入）。
说明文档：docs/隐私与试用说明.md（公开包内随附）。首次发行默认 dry_run=true 且
consent_version 为空 → 不确认就不能切到实发。
"""
from __future__ import annotations

PRIVACY_DOC_VERSION = "2026-12-16"


def current_version(cfg: dict | None = None) -> str:
    """当前程序内置的隐私说明版本；不采用配置自报版本。"""
    return PRIVACY_DOC_VERSION


def _valid_consent_at(value) -> bool:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    try:
        return int(value) > 0 and float(value) == float(int(value))
    except (TypeError, ValueError, OverflowError):
        return False


def consent_ok(cfg: dict | None) -> bool:
    """以内置说明版本 + 有效确认记录判定；缺失/错误类型/旧版本/未确认均 fail closed。"""
    if not isinstance(cfg, dict):
        return False
    p = cfg.get("privacy")
    if not isinstance(p, dict):
        return False
    want = PRIVACY_DOC_VERSION
    doc = p.get("doc_version")
    got = p.get("consent_version")
    if not isinstance(doc, str) or not isinstance(got, str):
        return False
    if doc.strip() != want or got.strip() != want:
        return False
    return _valid_consent_at(p.get("consent_at"))


def state(cfg: dict | None) -> dict:
    p = ((cfg or {}).get("privacy") if isinstance((cfg or {}).get("privacy"), dict) else {})
    raw_at = p.get("consent_at")
    valid_at = _valid_consent_at(raw_at)
    try:
        at = int(raw_at) if valid_at else 0
    except (TypeError, ValueError, OverflowError):
        at = 0
    ok = consent_ok(cfg)
    doc = p.get("doc_version")
    got = p.get("consent_version")
    reason = ""
    if not ok:
        if not isinstance((cfg or {}).get("privacy"), dict):
            reason = "privacy_missing"
        elif not valid_at:
            reason = "consent_at_invalid"
        elif not isinstance(doc, str) or doc.strip() != PRIVACY_DOC_VERSION:
            reason = "doc_version_mismatch"
        elif not isinstance(got, str) or got.strip() != PRIVACY_DOC_VERSION:
            reason = "consent_version_mismatch"
        else:
            reason = "consent_required"
    return {"doc_version": PRIVACY_DOC_VERSION,
            "consent_version": got.strip() if isinstance(got, str) else "",
            "consent_at": at,
            "ok": ok,
            "required": True,
            "needs_confirmation": not ok,
            "pending_reason": reason}


def grant(cfg: dict) -> dict:
    """在配置字典上记录当前说明版本的用户确认（调用方负责落盘）。"""
    now = int(__import__("time").time())
    cfg["privacy"] = {"doc_version": PRIVACY_DOC_VERSION,
                      "consent_version": PRIVACY_DOC_VERSION,
                      "consent_at": now}
    return dict(cfg["privacy"])
