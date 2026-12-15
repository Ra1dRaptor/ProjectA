# -*- coding: utf-8 -*-
"""bridge/dailylog.py — 按"写入时刻"切换日期的文件日志处理器

为什么需要它：`logging.FileHandler(path)` 的路径在创建时就算死，进程跨天后仍写
同一个文件。2026-12-02 06:58 启动的助手到 12-05 20:43 仍写 `loop_20261202.log`，
三天的日志挤在一个文件里，按日期检索和审计都会出错（2026-12-05 实测）。

本处理器每次 emit 前比较当前日期与打开时的日期，跨天就关闭旧文件、按新日期
新建，文件名沿用项目既有约定 `<prefix>_<YYYYMMDD>.log`。
"""
from __future__ import annotations

import logging
import os
import time


class DailyFileHandler(logging.Handler):
    """按天滚动的文件处理器（文件名 `<prefix>_YYYYMMDD.log`）。"""

    def __init__(self, log_dir: str, prefix: str, *, encoding: str = "utf-8", delay: bool = False):
        super().__init__()
        self.log_dir = log_dir
        self.prefix = prefix
        self.encoding = encoding
        self._day = ""
        self._stream = None
        if not delay:
            self._open(self._today())

    
    @staticmethod
    def _today() -> str:
        return time.strftime("%Y%m%d")

    def _path(self, day: str) -> str:
        return os.path.join(self.log_dir, f"{self.prefix}_{day}.log")

    def _open(self, day: str) -> None:
        try:
            os.makedirs(self.log_dir, exist_ok=True)
        except OSError:
            pass
        self._stream = open(self._path(day), "a", encoding=self.encoding, errors="replace")
        self._day = day

    def _close_stream(self) -> None:
        try:
            if self._stream:
                self._stream.close()
        except Exception:  
            pass
        self._stream = None

    
    def emit(self, record: logging.LogRecord) -> None:
        try:
            day = self._today()
            if day != self._day or self._stream is None:
                self._close_stream()
                self._open(day)
            msg = self.format(record)
            self._stream.write(msg + "\n")
            self._stream.flush()
        except Exception:  
            self.handleError(record)

    def close(self) -> None:
        self._close_stream()
        super().close()


def _purge_legacy(root, prefix):
    """删掉同前缀的普通 FileHandler：它把文件名钉死在启动那天，会与按天处理器双写。"""
    n = 0
    for h in list(root.handlers):
        if isinstance(h, logging.FileHandler) and not isinstance(h, DailyFileHandler):
            base = os.path.basename(getattr(h, "baseFilename", "") or "")
            if base.startswith(prefix + "_"):
                root.removeHandler(h)
                try:
                    h.close()
                except Exception:
                    pass
                n += 1
    return n


def install(log_dir: str, prefix: str, *, level: int = logging.INFO,
            fmt: str = "%(asctime)s [%(levelname)s] [%(name)s] %(message)s") -> DailyFileHandler:
    """挂到 root logger 上（同时保留控制台输出）。反复调用不会重复挂同一个 handler。"""
    root = logging.getLogger()
    _purge_legacy(root, prefix)
    for h in list(root.handlers):
        if isinstance(h, DailyFileHandler) and h.prefix == prefix:
            return h
    handler = DailyFileHandler(log_dir, prefix)
    handler.setFormatter(logging.Formatter(fmt))
    handler.setLevel(level)
    root.addHandler(handler)
    if root.level > level or root.level == logging.NOTSET:
        root.setLevel(level)
    return handler
