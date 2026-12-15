# -*- coding: utf-8 -*-
"""bridge/wechat_guard.py — 微信启动静默窗口（v6.5.20）

背景（2026-12-01 实机）：
  助手开机自启时与微信几乎同时启动。`wechatauto` 的 UIA 热激活会向
  `Weixin.dll` 的 Qt accessibility gate 写入 1 个字节（日志：
  `Weixin.dll+0xb4aa448: 0 -> 1`）。微信 4.x 在**启动阶段**做完整性自检
  （`ComponentVerification.dll`），撞上这次内存改写就弹
  「应用程序被修改，请重新安装」并拒绝正常运行。

判据：
  · 只在微信进程启动后的静默窗口（默认 120s）之外才允许热激活；
  · 窗口内不预热、不切会话，真实消息到达时再惰性激活（此时自检早已结束）；
  · 读不到进程启动时间时**不拦**（宁可少拦，不制造新的静默失败）。

只读进程信息，不写内存、不影响发送内容。
"""
from __future__ import annotations

import logging
import os
import subprocess
import time

LOG = logging.getLogger("wechat_guard")

DEFAULT_SETTLE_SECONDS = 120


def _wechat_pids() -> list[int]:
    """拿微信主进程 PID。psutil 在部分环境看不到微信，退回 tasklist。"""
    pids: list[int] = []
    try:
        import psutil

        for p in psutil.process_iter(["pid", "name"]):
            name = str((p.info or {}).get("name") or "").lower()
            if name in ("weixin.exe", "wechat.exe"):
                pids.append(int(p.info["pid"]))
    except Exception:  
        pids = []
    if pids:
        return pids
    try:
        out = subprocess.run(["tasklist", "/FI", "IMAGENAME eq Weixin.exe", "/FO", "CSV", "/NH"],
                             capture_output=True, text=True, timeout=5,
                             encoding="utf-8", errors="replace").stdout
        for line in out.splitlines():
            parts = [x.strip('"') for x in line.split('","')]
            if len(parts) >= 2 and parts[0].lower() in ("weixin.exe", "wechat.exe"):
                pids.append(int(parts[1]))
    except Exception:  
        pass
    return pids


def wechat_uptime_seconds(now: float | None = None) -> float | None:
    """微信主进程已运行秒数；读不到返回 None（调用方按"不拦"处理）。"""
    now = float(now if now is not None else time.time())
    best: float | None = None
    for pid in _wechat_pids():
        ts: float | None = None
        try:
            import psutil

            ts = float(psutil.Process(pid).create_time())
        except Exception:  
            ts = None
        if ts is None:
            
            continue
        up = now - ts
        if best is None or up < best:
            best = up
    return best


def settle_seconds(cfg: dict | None = None) -> int:
    try:
        raw = ((cfg or {}).get("wechat") or {}).get("uia_settle_seconds", DEFAULT_SETTLE_SECONDS)
        val = int(raw)
    except Exception:  
        val = DEFAULT_SETTLE_SECONDS
    return max(0, min(val, 3600))


def warmup_allowed(cfg: dict | None = None, *, now: float | None = None) -> tuple[bool, str]:
    """现在能不能做 UIA 热激活/预热。返回 (允许, 原因)。"""
    settle = settle_seconds(cfg)
    if settle <= 0:
        return True, "静默窗口已关闭（uia_settle_seconds=0）"
    up = wechat_uptime_seconds(now)
    if up is None:
        return True, "读不到微信启动时间，不拦"
    if up < settle:
        return False, f"微信启动 {up:.0f}s < 静默窗口 {settle}s"
    return True, f"微信已运行 {up:.0f}s ≥ {settle}s"
