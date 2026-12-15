# -*- coding: utf-8 -*-
"""bridge.paths — 路径自动探测（跨设备可移植的关键）

设计原则：
  · **项目内部路径**一律相对 `__file__` 推导 → 换目录、换电脑都不用改
  · **外部依赖路径**（Node / CLI / 微信数据目录）自动探测多个候选位置
  · 探测结果缓存到 `data/paths.json`，下次启动直接复用（可被 install.py 覆盖）

这样同一份代码可以在任意电脑上运行，只要该电脑装了微信客户端与 WorkBuddy。
"""
from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path




ROOT = Path(__file__).resolve().parent.parent          
DATA_DIR = ROOT / "data"
LOGS_DIR = ROOT / "logs"
INBOX_DIR = ROOT / "inbox"
OUTBOX_DIR = ROOT / "outbox"
ARCHIVE_DIR = ROOT / "archive"
PERSONA_DIR = ROOT / "persona"
CACHE_FILE = DATA_DIR / "paths.json"


def ensure_dirs() -> None:
    for d in (DATA_DIR, LOGS_DIR, INBOX_DIR, OUTBOX_DIR, ARCHIVE_DIR, PERSONA_DIR):
        d.mkdir(parents=True, exist_ok=True)





def _load_cache() -> dict:
    try:
        return json.loads(CACHE_FILE.read_text(encoding="utf-8"))
    except Exception:  
        return {}


def _save_cache(d: dict) -> None:
    try:
        CACHE_FILE.parent.mkdir(parents=True, exist_ok=True)
        CACHE_FILE.write_text(json.dumps(d, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception:  
        pass


def _first_existing(cands: list[str | None], *, kind: str = "file") -> str | None:
    for c in cands:
        if not c:
            continue
        try:
            p = Path(c)
            if p.exists() and (p.is_file() if kind == "file" else p.is_dir()):
                return str(p)
        except Exception:  
            continue
    return None


def detect_node() -> str | None:
    """探测 Node 可执行文件。可移植的关键：优先用运行本项目的解释器同源的 Node。"""
    cache = _load_cache()
    if cache.get("node") and Path(cache["node"]).exists():
        
        if detect_cli() is not None:
            return cache["node"]
    home = Path.home()
    cands = [
        os.environ.get("PROJECTA_NODE"),
        
        
        *(str(p) for p in sorted(
            home.glob(".workbuddy/binaries/node/versions/*/node.exe"),
            key=lambda q: tuple(int(x) if x.isdigit() else 0
                                for x in re.findall(r"\d+", q.parent.name)),
            reverse=True)),
        *(str(p) for p in sorted(Path(os.environ.get("LOCALAPPDATA", ""))
                                 .glob("Programs/*/resources/app.asar.unpacked/**/node.exe"))
          if p.is_file()),
    ]
    
    from shutil import which
    cands.append(which("node"))
    got = _first_existing([str(c) for c in cands if c])
    if got:
        
        
        
        if detect_cli() is None:
            return None
        cache["node"] = got
        _save_cache(cache)
    return got


def detect_cli() -> str | None:
    """探测 codebuddy CLI 入口（WorkBuddy 自带）。"""
    cache = _load_cache()
    if cache.get("cli") and Path(cache["cli"]).exists():
        return cache["cli"]
    la = os.environ.get("LOCALAPPDATA", "")
    pf = os.environ.get("ProgramFiles", r"C:\Program Files")
    cands = [
        os.environ.get("PROJECTA_CLI"),
        str(Path(la) / "Programs/WorkBuddy/resources/app.asar.unpacked/cli/bin/codebuddy"),
        str(Path(pf) / "WorkBuddy/resources/app.asar.unpacked/cli/bin/codebuddy"),
        
        str(Path.home() / "AppData/Local/Programs/WorkBuddy/resources/"
            "app.asar.unpacked/cli/bin/codebuddy"),
    ]
    
    for base in (Path(la) / "Programs", Path(pf), Path.home() / "AppData/Local/Programs"):
        try:
            if base.is_dir():
                for p in base.glob("WorkBuddy/resources/app.asar.unpacked/cli/bin/codebuddy"):
                    cands.append(str(p))
        except Exception:  
            continue
    got = _first_existing(cands)
    if got:
        cache["cli"] = got
        _save_cache(cache)
    return got


def detect_config_dir() -> str | None:
    """探测 codebuddy 配置目录（默认 ~/.workbuddy）。"""
    cache = _load_cache()
    if cache.get("config_dir") and Path(cache["config_dir"]).is_dir():
        return cache["config_dir"]
    cands = [
        os.environ.get("CODEBUDDY_CONFIG_DIR"),
        str(Path.home() / ".workbuddy"),
    ]
    got = _first_existing(cands, kind="dir")
    if got:
        cache["config_dir"] = got
        _save_cache(cache)
    return got


def detect_wechat_data() -> str | None:
    """探测微信数据根目录（含各账号子目录）。"""
    cache = _load_cache()
    if cache.get("wechat_data") and Path(cache["wechat_data"]).is_dir():
        return cache["wechat_data"]
    cands = [
        os.environ.get("PROJECTA_WECHAT_DATA"),
        str(Path.home() / "Documents/xwechat_files"),
        str(Path.home() / "Documents/WeChat Files"),
        str(Path(os.environ.get("USERPROFILE", str(Path.home()))) / "Documents/xwechat_files"),
    ]
    got = _first_existing(cands, kind="dir")
    if got:
        cache["wechat_data"] = got
        _save_cache(cache)
    return got


def python_exe() -> str:
    """当前解释器（用于启动子进程）。"""
    return sys.executable


def summary() -> dict:
    """一次性返回全部探测结果（供 install.py / 自检使用）。"""
    ensure_dirs()
    return {
        "root": str(ROOT),
        "python": python_exe(),
        "node": detect_node(),
        "cli": detect_cli(),
        "config_dir": detect_config_dir(),
        "wechat_data": detect_wechat_data(),
    }


if __name__ == "__main__":
    import platform
    print("平台:", platform.platform())
    for k, v in summary().items():
        mark = "OK " if v else "MISS"
        print(f"  [{mark}] {k:12s} {v}")


def stop_requested() -> bool:
    """协作式重启：看到 data/loop_stop.flag 就删掉并返回 True（v6.5.7）。

    为什么放这里：loop.py 已经 import 了 paths，加这一行不会让主循环变长
    （loop.py 有 1200 行软约束）；也不依赖杀进程权限。
    """
    fp = os.path.join(str(ROOT), "data", "loop_stop.flag")
    try:
        if os.path.exists(fp):
            os.remove(fp)
            return True
    except Exception:  
        return False
    return False
