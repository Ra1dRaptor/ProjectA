# -*- coding: utf-8 -*-
"""bridge.agent_dsh — DeepSeek Harness 适配（v6.5.3）

本机实测（2026-11-24）三种安装形态，按优先级探测：

  1. **Electron 安装版**（`DeepSeek Harness.exe`）：
     用 `ELECTRON_RUN_AS_NODE=1` 把主程序当 node，跑 app.asar 里的
     `dsh-desktop-host/lib/cli.js`。官方桌面版就是这种，**代码在 asar 里，
     没有 bin.js**——旧版只找 bin.js，所以永远探测不到。
  2. **安装目录里的 `dsh.cmd` 启动器**：内容同上，但要走 `cmd /c`。
  3. **独立 node 安装**：`node + bin.js`（旧探测逻辑，保留兼容）。

headless 协议（本机实测，0.2.1-rc.5）：
    dsh --profile headless --json -          # 任务从 stdin 读
  → NDJSON 事件：
    {"type":"session","sessionId":"session-…"}
    {"type":"text","text":"…"}
    {"type":"status","phase":"step_end","usage":{"inputTokens":…,"cacheReadTokens":…}}
    {"type":"final","text":"…"}
    {"type":"turn_end","reason":{"kind":"completed"|"error","error":{...}}}

⚠️ 两个实测坑：
  · **失败时退出码仍是 0**（如缺密钥）→ 必须看 `turn_end.reason.kind`，
    只看 returncode 会把失败当成功。
  · 键名是 `sessionId` / `inputTokens`（驼峰），不是 `session_id`。

凭据：headless profile 走 `deepseek-official` 路由，需要 DEEPSEEK_API_KEY。
本机 DSH 只在桌面端做过账号登录（`.dsh/.credentials.yaml` 是 account token），
headless 拿不到 → 这里按 `agent.dsh.api_key` 取，留空且 LLM 用官方 DeepSeek 时
复用 `llm.api_key`；换别的中转站则不注入，避免把错的 key 塞给它。
"""
from __future__ import annotations

import json
import logging
import os
import shutil
import subprocess
import time

from bridge.agent import AgentRunner, record_cli_usage

LOG = logging.getLogger("agent")


_CLI_REL = os.path.join("resources", "app.asar", "dsh", "node_modules",
                        "@deepseek-ai", "dsh-desktop-host", "lib", "cli.js")

_CMD_REL = os.path.join("resources", "runtime", "cli", "bin", "dsh.cmd")


def _program_dirs() -> list[str]:
    """DSH 可能装在哪些目录下。"""
    cands: list[str] = []
    for env in ("PROJECTA_DSH_DIR", "DSH_INSTALL_DIR"):
        v = (os.environ.get(env) or "").strip()
        if v:
            cands.append(v)
    la = os.environ.get("LOCALAPPDATA") or ""
    if la:
        cands.append(os.path.join(la, "Programs", "DeepSeek Harness"))
    for env in ("PROGRAMFILES", "PROGRAMFILES(X86)", "ProgramW6432"):
        base = os.environ.get(env) or ""
        if base:
            cands.append(os.path.join(base, "DeepSeek Harness"))
    out, seen = [], set()
    for p in cands:
        if p and os.path.isdir(p) and p not in seen:
            seen.add(p)
            out.append(p)
    return out


def _find_bin_js() -> str:
    """旧式独立安装：在 ~/.dsh/dsh-runtimes 下找 bin.js。"""
    home = os.path.expanduser("~")
    roots = [os.path.join(home, ".dsh", "dsh-runtimes")]
    for base in roots:
        if not os.path.isdir(base):
            continue
        for root, _dirs, files in os.walk(base):
            if "bin.js" in files and "dsh" in root.lower():
                return os.path.join(root, "bin.js")
    return ""


def _asar_has(asar_path: str, needle: bytes, limit: int = 16 << 20) -> bool:
    """asar 里的文件在磁盘上不存在（虚拟路径），只能查包头目录。

    asar = 4 字节 + 4 字节 header 长度 + 4 字节 JSON 长度 + JSON 索引。
    索引里出现 `dsh-desktop-host` 即说明该包被打进包内。
    """
    try:
        with open(asar_path, "rb") as f:
            head = f.read(limit)
        return needle in head
    except Exception:  
        return False


def detect_dsh() -> dict:
    """自动探测 DSH 入口。

    返回 {"mode": "electron"|"cmd"|"node", "exe":…, "entry":…, "node":…}；
    找不到返回 `{}`（调用方据此 enabled=False，绝不假装可用）。
    """
    
    
    
    for d in _program_dirs():
        exe = os.path.join(d, "DeepSeek Harness.exe")
        cli = os.path.join(d, _CLI_REL)
        asar = os.path.join(d, "resources", "app.asar")
        if os.path.isfile(exe) and os.path.isfile(asar) \
                and _asar_has(asar, b"dsh-desktop-host"):
            return {"mode": "electron", "exe": exe, "entry": cli,
                    "node": "", "asar": asar}
    
    for d in _program_dirs():
        cmd = os.path.join(d, _CMD_REL)
        if os.path.isfile(cmd):
            return {"mode": "cmd", "exe": cmd, "entry": "", "node": ""}
    
    for name in ("dsh.cmd", "dsh.exe", "dsh"):
        p = shutil.which(name)
        if p:
            mode = "node" if p.lower().endswith(".js") else "cmd"
            return {"mode": mode, "exe": p, "entry": "", "node": ""}
    
    entry = _find_bin_js()
    node = shutil.which("node") or ""
    if entry and node:
        return {"mode": "node", "exe": node, "entry": entry, "node": node}
    return {}


def _quote(s: str) -> str:
    s = str(s)
    return f'"{s}"' if (" " in s or not s) else s


class DshRunner(AgentRunner):
    NAME = "dsh"
    def __init__(self, cfg: dict, store=None):
        super().__init__(cfg, store)
        a = cfg.get("agent") or {}
        c = a.get("dsh") or {}
        det = detect_dsh()

        
        mode = str(c.get("mode") or "").strip().lower()
        entry = str(c.get("entry") or "").strip()
        exe = str(c.get("executable") or "").strip()
        if not mode:
            if entry.lower().endswith(".js"):
                mode = "node"
            elif exe:
                mode = "electron" if entry else "cmd"
            else:
                mode = str(det.get("mode") or "")
        self.mode = mode
        if mode == "node":
            self.node = str(c.get("node_exe") or det.get("node")
                            or shutil.which("node") or "")
            self.entry = entry or str(det.get("entry") or "")
            self.exe = ""
            self.asar = ""
        elif mode == "electron":
            self.exe = exe or str(det.get("exe") or "")
            self.entry = entry or str(det.get("entry") or "")
            self.node = ""
            self.asar = str(det.get("asar") or
                            os.path.join(os.path.dirname(self.exe),
                                         "resources", "app.asar"))
        else:                                    
            self.exe = exe or str(det.get("exe") or "")
            self.entry = entry
            self.node = ""
            self.asar = ""

        self.args = [str(x) for x in (c.get("args") or ["--profile", "headless", "--json"])]
        self.profile = str(c.get("profile") or "headless")
        self.timeout = int(c.get("timeout_seconds") or a.get("timeout_seconds") or 600)
        self.model = str(c.get("model") or "")

        
        self.api_key = str(c.get("api_key") or "").strip()
        self.base_url = str(c.get("base_url") or "").strip()
        self._key_from_llm = False
        if not self.api_key:
            llm = cfg.get("llm") or {}
            base = str(llm.get("base_url") or "")
            official = (not base) or ("deepseek.com" in base.lower())
            if official and llm.get("api_key"):
                self.api_key = str(llm["api_key"])
                self._key_from_llm = True
        
        
        

        self.enabled = bool(a.get("enabled", True)) and self._binary_ok()

    
    def _binary_ok(self) -> bool:
        try:
            if self.mode == "electron":
                
                return bool(self.exe and os.path.isfile(self.exe)
                            and self.entry and self.asar
                            and os.path.isfile(self.asar)
                            and _asar_has(self.asar, b"dsh-desktop-host"))
            if self.mode == "cmd":
                return bool(self.exe and os.path.isfile(self.exe))
            if self.mode == "node":
                return bool(self.node and os.path.isfile(self.node)
                            and self.entry and os.path.isfile(self.entry))
        except Exception:  
            return False
        return False

    def describe(self) -> str:
        """给控制台/自检看的一行说明。"""
        if self.mode == "electron":
            return "Electron as node · headless（asar 内 cli.js）"
        if self.mode == "cmd":
            return "dsh.cmd 启动器 · headless"
        if self.mode == "node":
            return "node + bin.js · headless"
        return "未探测到 DSH 安装"

    def resume_hint(self, sid: str) -> str:
        """任务档案里给人手敲的续跑命令（headless 只从 stdin 读任务）。"""
        cmd = self._build("", sid, True)
        return "echo 你的补充指令 | " + " ".join(_quote(x) for x in cmd)

    
    def _env(self) -> dict:
        env = dict(os.environ)
        env.update({"NO_COLOR": "1", "PYTHONUTF8": "1"})
        if self.mode == "electron":
            
            env["ELECTRON_RUN_AS_NODE"] = "1"
        if self.api_key:
            env["DEEPSEEK_API_KEY"] = self.api_key
        if self.base_url:
            env["DEEPSEEK_BASE_URL"] = self.base_url
        if self.model:
            env["DEEPSEEK_MODEL"] = self.model
        return env

    def _build(self, prompt: str, session_id: str | None, resume: bool) -> list[str]:
        args = list(self.args)
        
        if "--profile" not in args and "-p" not in args:
            args = ["--profile", self.profile] + args
        if resume and session_id:
            args += ["--session-id", session_id]
        args += ["-"]                       
        if self.mode == "electron":
            return [self.exe, "--expose-internals", self.entry] + args
        if self.mode == "cmd":
            return [os.environ.get("COMSPEC") or "cmd.exe", "/c", self.exe] + args
        return [self.node, self.entry] + args

    @staticmethod
    def _parse(raw: str) -> tuple[str, str, dict, str, str, bool]:
        """解析 NDJSON。返回 (text, session_id, usage, reason_kind, err, finished)。

        ★ v6.5.4（P1-09）：新增 `finished`——只有收到 `{"type":"final"}` 或
          `status.phase=turn_end` 才算这一轮真正结束。旧实现只要中途有 text 就判成功，
          进程被杀/缺结束事件时会假成功（Codex 二次审核实测）。
        """
        text, sid, usage, reason, err = "", "", {}, "", ""
        finished = False
        for line in (raw or "").splitlines():
            line = line.strip()
            if not line.startswith("{"):
                continue
            try:
                d = json.loads(line)
            except ValueError:
                continue
            if not isinstance(d, dict):
                continue
            t = str(d.get("type") or "")
            if t == "session":
                sid = str(d.get("sessionId") or d.get("session_id") or sid)
            elif t in ("text", "message"):
                v = d.get("text")
                if isinstance(v, str) and v.strip():
                    text = v
            elif t == "final":
                finished = True
                v = d.get("text")
                if isinstance(v, str) and v.strip():
                    text = v
            elif t == "status":
                u = d.get("usage")
                if isinstance(u, dict) and (u.get("inputTokens") or u.get("outputTokens")):
                    
                    
                    cached = int(u.get("cacheReadTokens") or 0)
                    usage = {"prompt": int(u.get("inputTokens") or 0) + cached,
                             "completion": int(u.get("outputTokens") or 0),
                             "cached": cached}
                
                
                if str(d.get("phase") or "") == "turn_end":
                    finished = True
                    r = d.get("reason") or {}
                    if isinstance(r, dict):
                        reason = str(r.get("kind") or reason)
                        if reason == "error":
                            e = r.get("error") or {}
                            if isinstance(e, dict):
                                err = str(e.get("message") or e.get("code") or err)
                            elif isinstance(e, str):
                                err = e
            elif t == "turn_end":
                finished = True
                r = d.get("reason") or {}
                if isinstance(r, dict):
                    reason = str(r.get("kind") or reason)
                    if reason == "error":
                        e = r.get("error") or {}
                        if isinstance(e, dict):
                            err = str(e.get("message") or e.get("code") or err)
        return text, sid, usage, reason, err, finished

    def run(self, prompt: str, *, session_id: str | None = None,
            resume: bool = False, timeout: int | None = None) -> dict:
        t0 = time.time()
        if not self.enabled:
            return {"ok": False, "text": "",
                    "error": "DSH 未探测到（可在控制台 Agent 组填 DSH 主程序路径）",
                    "session_id": session_id or "", "duration_ms": 0}
        cmd = self._build(prompt, session_id, resume)
        try:
            r = subprocess.run(cmd, input=prompt, capture_output=True, text=True,
                               encoding="utf-8", errors="replace",
                               timeout=timeout or self.timeout, env=self._env(),
                               cwd=self.work_dir,
                               creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        except subprocess.TimeoutExpired:
            return {"ok": False, "text": "", "error": "timeout",
                    "session_id": session_id or "", "duration_ms": int((time.time() - t0) * 1000)}
        except Exception as e:  
            return {"ok": False, "text": "", "error": repr(e)[:200],
                    "session_id": session_id or "", "duration_ms": int((time.time() - t0) * 1000)}

        text, sid, usage, reason, err, finished = self._parse(r.stdout or "")
        dur = int((time.time() - t0) * 1000)
        if usage:
            record_cli_usage(self.model or "dsh", usage)
        if self.store:
            try:
                self.store.audit("agent_run",
                                 f"dsh exit={r.returncode} dur={dur}ms reason={reason or '-'} "
                                 f"prompt={prompt[:80]}")
            except Exception:  
                pass
        if not text and not err:
            err = (r.stderr or "").strip()[-400:]
        
        ok = bool(text) and finished and reason != "error" and r.returncode == 0
        if not ok and not err:
            err = ("未收到结束事件（进程可能被中断）" if not finished
                   else (f"turn_end={reason}" if reason else f"exit={r.returncode}"))
        return {"ok": ok, "text": text,
                "error": "" if ok else (err or f"exit={r.returncode}"),
                "session_id": sid or (session_id or ""),
                "duration_ms": dur, "usage": usage, "reason": reason}
