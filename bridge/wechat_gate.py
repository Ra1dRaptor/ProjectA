# -*- coding: utf-8 -*-
"""R16/R17 微信异常闸：只有微信进程异常/报错退出才立即停止助手与 UIA 模块。

原则（R17 2026-12-17 修订，按用户要求区分"真正异常"与"用户临时收起窗口"）：
  · 只读检测微信进程是否在（Weixin.exe / WeChat.exe；psutil 优先，tasklist 兜底）；
  · 进程消失（崩溃/被结束/报错退出）→ halt：
      - `is_halted()` 变 True；loop 主循环停止轮询/发送/主动引擎（只写心跳 note=halted:wechat-down）；
      - UIA 标题识别入口直接拒绝（wechat_down_halt）；键鼠投递入口也拒绝；
      - supervisor 看到心跳仍在，不会把"主动停住"当成假死强杀；
      - 恢复需人工重启 loop（写 data/loop_stop.flag / 控制台重启）；重启后若微信已恢复则继续，否则再次 halt。
  · 窗口最小化（IsIconic）或被用户点 X 收起到托盘（不可见）**不是异常退出**：
      - 进程仍在 → 不 halt、助手继续收消息/排队/维护；
      - 发送入口用 `defer:window-hidden` 延后重试（零键鼠注入），窗口恢复可见后自动补发；
  · 检测器自身异常一律 fail-open（不因检测器故障误停助手）。
"""
from __future__ import annotations

import subprocess
import threading
import time

_LOCK = threading.Lock()
_STATE = {"halted": False, "reason": "", "ts": 0.0}
PROC_NAMES = ("weixin.exe", "wechat.exe")


def reset_for_tests() -> None:
    with _LOCK:
        _STATE.update({"halted": False, "reason": "", "ts": 0.0})


def is_halted() -> bool:
    return bool(_STATE.get("halted"))


def halted_reason() -> str:
    return str(_STATE.get("reason") or "")


def halt(reason: str, store=None, logger=None) -> dict:
    """进入 halt。只在首次触发时写日志与审计（避免每次循环刷屏）。"""
    with _LOCK:
        if _STATE["halted"]:
            return dict(_STATE)
        _STATE.update({"halted": True, "reason": str(reason or "wechat_down")[:80],
                       "ts": time.time()})
    try:
        if logger is not None:
            logger.error("⛔ 微信异常（%s）→ 立即停止助手与 UIA 模块；"
                         "恢复：确认微信正常后重启助手（loop）", reason)
    except Exception:
        pass
    try:
        if store is not None and hasattr(store, "audit"):
            store.audit("wechat_down_halt", str(reason or "wechat_down")[:120])
    except Exception:
        pass
    return dict(_STATE)


def _tasklist_has_wechat() -> bool:
    """tasklist 兜底（受限会话下 psutil 可能枚举不全）。异常 → False。"""
    for img in ("Weixin.exe", "WeChat.exe"):
        try:
            r = subprocess.run(
                ["tasklist", "/FI", "IMAGENAME eq " + img, "/NH", "/FO", "CSV"],
                capture_output=True, text=True, encoding="mbcs", errors="replace",
                timeout=8, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            for line in (r.stdout or "").splitlines():
                cols = [x.strip().strip('"') for x in line.split(",")]
                if len(cols) >= 2 and cols[0].lower() == img.lower():
                    return True
        except Exception:
            continue
    return False


def wechat_proc_alive() -> bool:
    """微信进程是否在运行（只读）。psutil 优先；psutil 空结果或异常时用 tasklist 兜底；
    两路都不可用 → True（fail-open，不因检测器故障误停助手）。"""
    psutil_ok = True
    try:
        import psutil
        for p in psutil.process_iter(["name"]):
            try:
                nm = str((p.info or {}).get("name") or "").lower()
            except Exception:
                continue
            if nm in PROC_NAMES:
                return True
    except Exception:
        psutil_ok = False
    try:
        if _tasklist_has_wechat():
            return True
        return False
    except Exception:
        return True


def _enum_candidates() -> list:
    """枚举可见的微信顶层窗口 -> [(hwnd, title, cls)]。
    最小化时 IsWindowVisible 仍为 1，照样在列；收起到托盘/隐藏则不在列。"""
    import win32gui
    out = []

    def _cb(h, _):
        try:
            if not win32gui.IsWindowVisible(h):
                return
            title = win32gui.GetWindowText(h) or ""
            cls = win32gui.GetClassName(h) or ""
            if ("微信" in title or "WeChat" in title or "Weixin" in title
                    or cls == "WeChatMainWndForPC" or cls.startswith("Weixin")
                    or cls == "mmui::MainWindow"):
                out.append((int(h), title, cls))
        except Exception:
            pass

    win32gui.EnumWindows(_cb, None)
    return out


def wechat_window_alive() -> bool:
    """微信主窗口当前是否可见可用（最小化算可用；收起到托盘/隐藏为 False）。
    只用于发送前提示/探针，不触发 halt——窗口临时收起不是异常退出。"""
    try:
        return bool(_enum_candidates())
    except Exception:
        return True


def ensure_alive(store=None, logger=None) -> dict:
    """守门检查：halt 中直接返回；只有微信进程缺失才触发 halt。
    窗口隐藏/最小化时仍返回 ok=True（window_available=False），由发送层延后补发。"""
    if is_halted():
        return {"ok": False, "reason": halted_reason() or "wechat_down_halt"}
    if not wechat_proc_alive():
        halt("wechat_process_gone", store, logger)
        return {"ok": False, "reason": "wechat_process_gone"}
    try:
        win_ok = bool(wechat_window_alive())
    except Exception:
        win_ok = True
    return {"ok": True, "reason": "", "window_available": win_ok,
            "window": win_ok}


def note_uia_exception(store=None, logger=None) -> None:
    """UIA 读取异常兜底：只有进程已不在才 halt；窗口隐藏/单次 UIA 异常只让本次 fail closed。"""
    if is_halted():
        return
    if not wechat_proc_alive():
        halt("wechat_uia_failed_process_gone", store, logger)
