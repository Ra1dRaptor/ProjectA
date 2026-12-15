# -*- coding: utf-8 -*-
"""bridge/winsta.py — 当前进程的窗口站 / 桌面名（诊断键鼠注入被拒的根因）

键鼠注入（SetCursorPos / SetForegroundWindow / SendInput）只在调用进程位于
**交互式窗口站（WinSta0）的默认桌面（Default）** 时生效。计划任务、服务、
或带 UI 限制的令牌会让进程落到别的桌面，此时窗口枚举能成功、但输入全部失败。
"""
from __future__ import annotations

import ctypes
from ctypes import wintypes


def _name(handle) -> str:
    if not handle:
        return "?"
    buf = ctypes.create_unicode_buffer(256)
    need = wintypes.DWORD()
    ok = ctypes.windll.user32.GetUserObjectInformationW(
        handle, 2, buf, ctypes.sizeof(buf), ctypes.byref(need))  
    return buf.value if ok else "?"


def current() -> str:
    """返回“窗口站名”加反斜杠加“桌面名”。"""
    try:
        ws = ctypes.windll.user32.GetProcessWindowStation()
        desk = ctypes.windll.user32.GetThreadDesktop(
            ctypes.windll.kernel32.GetCurrentThreadId())
        return _name(ws) + chr(92) + _name(desk)
    except Exception as e:  
        return f"err:{e!r}"


def is_interactive() -> bool:
    return current().lower() == ("winsta0" + chr(92) + "default")
