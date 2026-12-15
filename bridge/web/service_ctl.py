# -*- coding: utf-8 -*-
"""ProjectA 进程归属、停启结果和就绪心跳。"""
from __future__ import annotations

import json
import logging
import os
from pathlib import Path
import re
import subprocess
import sys
import time

LOG = logging.getLogger("service_ctl")
ROOT = Path(__file__).resolve().parents[2]
TASK = "ProjectA_Service"
RUNNING, STOPPED, UNKNOWN = "running", "stopped", "unknown"
_ENTRIES = {"tools/supervisor.py": "supervisor", "bridge/loop.py": "loop",
            "run_bridge.bat": "launcher", "hidden_launcher.vbs": "launcher"}
_NAMES = {os.path.basename(path) for path in _ENTRIES}
_LAUNCHERS = {"cmd", "cmd.exe", "wscript", "wscript.exe", "cscript", "cscript.exe"}


def _run(ps: str, timeout: int = 30) -> tuple[int | None, str]:
    try:
        r = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", ps],
                           capture_output=True, text=True, encoding="utf-8",
                           errors="replace", timeout=timeout)
        return r.returncode, ((r.stdout or "") + (r.stderr or ""))[:300]
    except (OSError, subprocess.TimeoutExpired) as exc:
        return None, repr(exc)[:300]


def _task(action: str, root: str) -> tuple[int | None, str]:
    
    base = str(Path(root).resolve()).replace("'", "''")
    rc, out = _run(
        "$ErrorActionPreference = 'Stop'; "
        f"$t = Get-ScheduledTask -TaskName '{TASK}' -TaskPath '\\'; "
        "$a = @($t.Actions); if ($a.Count -ne 1) { throw 'Unexpected task actions' }; "
        f"$root = '{base}'; $exe = ([string]$a[0].Execute).Trim('" + '"' + "'); "
        "$arg = ([string]$a[0].Arguments).Trim(); "
        "$vbs = Join-Path $root 'hidden_launcher.vbs'; $bat = Join-Path $root 'run_bridge.bat'; "
        "$script = ($arg -replace '^(?:(?://B|//Nologo)\\s+)*', '').Trim('" + '"' + "'); "
        "if (-not (($exe -eq $bat -and !$arg) -or "
        "([IO.Path]::GetFileName($exe) -in @('wscript.exe','cscript.exe','wscript','cscript') "
        "-and $script -eq $vbs))) { throw 'Task action does not match this project root' }; "
        f"{action}-ScheduledTask -InputObject $t -ErrorAction Stop; exit 0"
    )
    LOG.log(logging.INFO if rc == 0 else logging.WARNING,
            "service task action=%s exit_code=%s detail=%s", action, rc, out)
    return rc, out


def stop() -> tuple[bool, str]:
    """旧调用兼容；完整流程用 stop_service(root)。"""
    rc, out = _task("Stop", str(ROOT))
    return rc == 0, out


def start() -> tuple[bool, str]:
    """旧调用兼容；完整流程用 start_service(root)。"""
    rc, out = _task("Start", str(ROOT))
    return rc == 0, out


class ProbeUnavailable(RuntimeError):
    """无法确认服务进程是否全部退出。"""


def _norm(path: str) -> str:
    return os.path.normcase(os.path.realpath(path))


def _entry(cmd: list[str], name: str, cwd: str | None, entries: dict[str, str]) -> str | None:
    args = list(cmd[1:])
    if name in _LAUNCHERS:
        if name in {"cmd", "cmd.exe"}:
            while args and args[0].lower() in {"/d", "/s", "/c", "/k", "/q"}:
                args.pop(0)
            args = [" ".join(args)] if args else []
        else:
            args = [arg for arg in args if not arg.startswith("//")]
    else:
        while args and args[0].startswith("-") and args[0] not in ("-m", "-c", "--", "-"):
            opt = args.pop(0)
            
            if opt in ("-X", "-W", "-Q", "--check-hash-based-pycs") and args:
                args.pop(0)
        if args and args[0] == "-m":
            if args[1:2] != ["bridge.loop"]:
                return None
            args[0:2] = [os.path.join("bridge", "loop.py")]
        elif args and args[0] == "--":
            args.pop(0)
    if not args:
        return None
    path = args[0].strip('"')
    if os.path.basename(path).lower() not in _NAMES:
        return None
    if not os.path.isabs(path):
        if not cwd:
            raise ProbeUnavailable("服务候选进程的工作目录不可读")
        path = os.path.join(cwd, path)
    role = entries.get(_norm(path))
    return None if role == "supervisor" and "--check" in args[1:] else role


def _scan(root: str) -> tuple[list, list[str]]:
    matches, unknown = [], []
    try:
        import psutil
        entries = {_norm(os.path.join(root, path)): role for path, role in _ENTRIES.items()}
        interpreters = {os.path.basename(sys.executable).lower(), "py", "py.exe", "pyw.exe"}
        pyfile = Path(root) / "data" / "python_exe.txt"
        try:
            interpreters.add(os.path.basename(pyfile.read_text(encoding="utf-8-sig").strip().strip('"')).lower())
        except OSError:
            pass
        for proc in psutil.process_iter(["pid", "name", "cmdline", "cwd"], ad_value=None):
            try:
                pid = proc.info["pid"]
                if pid in (0, 4, os.getpid()):
                    continue
                name = (proc.info.get("name") or "").lower()
                cmd = proc.info.get("cmdline")
                if cmd is None:
                    if not name or name in interpreters | _LAUNCHERS or name.startswith(("python", "pypy")):
                        unknown.append(f"{pid}:命令行不可读")
                    continue
                if not cmd:
                    continue
                role = _entry(cmd, name or os.path.basename(cmd[0]).lower(),
                              proc.info.get("cwd"), entries)
                if role:
                    matches.append((proc, f"{pid}:{role}"))
            except psutil.NoSuchProcess:
                continue
            except Exception as exc:  
                unknown.append(str(exc) or type(exc).__name__)
    except Exception as exc:
        unknown.append(f"进程枚举不可用：{exc!r}")
    return matches, unknown


def probe(root: str) -> dict:
    matches, unknown = _scan(root)
    return {"state": RUNNING if matches else UNKNOWN if unknown else STOPPED,
            "still_alive": [label for _, label in matches], "probe_detail": "；".join(unknown)[:500]}


def _wait_stopped(root: str, timeout: float) -> dict:
    deadline = time.monotonic() + max(0.0, timeout)
    while True:
        status = probe(root)
        remaining = deadline - time.monotonic()
        if status["state"] != RUNNING or remaining <= 0:
            return status
        time.sleep(min(0.5, remaining))


def alive(root: str) -> list[str]:
    status = probe(root)
    if status["state"] == UNKNOWN:
        raise ProbeUnavailable(status["probe_detail"])
    return status["still_alive"]


def wait_dead(root: str, timeout: float = 10.0) -> list[str]:
    status = _wait_stopped(root, timeout)
    if status["state"] == UNKNOWN:
        raise ProbeUnavailable(status["probe_detail"])
    return status["still_alive"]


def kill_loop(root: str) -> int:
    matches, unknown = _scan(root)
    if unknown:
        LOG.warning("service process cleanup skipped: %s", "；".join(unknown)[:500])
        return 0
    killed = 0
    for proc, label in matches:
        try:
            proc.kill()
            killed += 1
        except Exception as exc:
            LOG.warning("service process cleanup failed process=%s: %r", label, exc)
    return killed


def kill_wx(root: str) -> int:
    """只清理本项目 bin/wx.exe，避免 Windows 文件锁阻塞升级。"""
    try:
        import psutil
        exe = _norm(os.path.join(root, "bin", "wx.exe"))
        killed = 0
        for proc in psutil.process_iter(["name", "exe"], ad_value=None):
            if proc.info.get("name", "").lower() == "wx.exe" and proc.info.get("exe") and _norm(proc.info["exe"]) == exe:
                try:
                    proc.kill()
                    killed += 1
                except (psutil.NoSuchProcess, psutil.AccessDenied) as exc:
                    LOG.warning("wx process cleanup failed: %r", exc)
        return killed
    except Exception as exc:
        LOG.warning("wx process enumeration failed: %r", exc)
        return 0


def stop_service(root: str, timeout: float = 5.0) -> dict:
    status = probe(root)
    killed, rc, out = 0, None, ""
    if status["state"] != UNKNOWN:
        rc, out = _task("Stop", root)
        status = _wait_stopped(root, timeout) if rc == 0 else probe(root)
        if rc == 0 and status["state"] == RUNNING:
            killed = kill_loop(root)
            status = _wait_stopped(root, timeout)
    ok = rc == 0 and status["state"] == STOPPED
    detail = "；".join(part for part in (out, status["probe_detail"],
                        "已确认停止" if ok else f"停服未确认（exit_code={rc}, state={status['state']}）") if part)
    LOG.log(logging.INFO if ok else logging.WARNING, "service stop exit_code=%s state=%s killed=%s detail=%s",
            rc, status["state"], killed, detail)
    return {**status, "ok": ok, "stop_exit_code": rc, "killed": killed, "detail": detail}


def _heartbeat(root: str) -> tuple[int, int, int] | None:
    try:
        with open(os.path.join(root, "data", "heartbeat.json"), encoding="utf-8") as f:
            data = json.load(f)
            return int(data["pid"]), int(data["ts"]), os.fstat(f.fileno()).st_mtime_ns
    except (OSError, ValueError, TypeError, KeyError):
        return None


def _wait_ready(root: str, before: tuple | None, since: float, timeout: float,
                excluded: tuple[str, ...] = ()) -> tuple[dict, str]:
    deadline = time.monotonic() + max(0.0, timeout)
    while True:
        status = probe(root)
        beat = _heartbeat(root)
        
        
        if beat and beat != before and beat[1] >= int(since) and beat[2] >= int((since - 0.05) * 1e9):
            loop = f"{beat[0]}:loop"
            if loop in status["still_alive"] and loop not in excluded:
                return status, "ready"
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return status, UNKNOWN if status["state"] == UNKNOWN else "timeout"
        time.sleep(min(0.5, remaining))


def start_service(root: str, timeout: float = 30.0) -> dict:
    status = probe(root)
    rc, out, readiness = None, "", "not_checked"
    if status["state"] == STOPPED:
        before, since = _heartbeat(root), time.time()
        rc, out = _task("Start", root)
        if rc == 0:
            status, readiness = _wait_ready(root, before, since, timeout)
        else:
            status = probe(root)
    ready = readiness == "ready"
    detail = "；".join(part for part in (out, status["probe_detail"],
                        f"启动命令退出码={rc}，就绪={readiness}，状态={status['state']}") if part)
    LOG.log(logging.INFO if ready else logging.WARNING,
            "service start exit_code=%s readiness=%s state=%s detail=%s", rc, readiness, status["state"], detail)
    return {**status, "ok": ready, "start_exit_code": rc, "ready": ready,
            "readiness": readiness, "detail": detail}


def restart(root: str, wait: float = 2.0) -> dict:
    """重启：先尝试协作式（保留守护进程），否则 stop_service + start_service。

    `wait` 仅为旧调用签名兼容保留；停启等待由 stop_service/start_service 的超时控制。
    """
    status = probe(root)
    if status["state"] == RUNNING and any(p.endswith(":supervisor") for p in status["still_alive"]):
        
        before, since = _heartbeat(root), time.time()
        try:
            (Path(root) / "data" / "loop_stop.flag").write_text(str(int(since)), encoding="utf-8")
        except OSError as exc:
            LOG.warning("service cooperative restart request failed: %r", exc)
        else:
            final, readiness = _wait_ready(root, before, since, 18.0, tuple(status["still_alive"]))
            LOG.info("service cooperative restart exit_code=None readiness=%s state=%s", readiness, final["state"])
            if readiness == "ready":
                return {**final, "ok": True, "killed": 0, "start_exit_code": None, "ready": True,
                        "readiness": readiness, "detail": "协作式重启完成，新进程已写入心跳"}
    stopped = stop_service(root)
    if not stopped["ok"]:
        return {**stopped, "start_exit_code": None, "ready": False, "readiness": "not_checked"}
    return {**start_service(root), "stop_exit_code": stopped["stop_exit_code"], "killed": stopped["killed"]}
