# -*- coding: utf-8 -*-
"""bridge.agent_codex — Codex CLI 适配（v4）

两种接入方式：
  · 官方账户：本机 `codex login` 后的 `~/.codex/auth.json`（不填 key）；
  · 中转站：配置 `agent.codex.base_url` + `api_key`（ccswitch 之类的 OpenAI 兼容中转），
    通过环境变量 OPENAI_BASE_URL / OPENAI_API_KEY 传给 codex。

安全边界：沿用 v3 的任务双闸（前缀 + 执行词 + full 会话）；不传
`--dangerously-skip-permissions`；默认 read-only，需要写文件才显式开 workspace-write。
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import time
import logging

from bridge.agent import AgentRunner

LOG = logging.getLogger("agent")


def _quote(s: str) -> str:
    """Windows 命令行里带空格就加引号（只用于拼给人看的续跑命令）。"""
    s = str(s)
    return f'"{s}"' if (" " in s or not s) else s


def detect_codex() -> str:
    p = shutil.which("codex")
    if p:
        return p
    base = os.path.join(os.environ.get("LOCALAPPDATA", ""), "OpenAI", "Codex", "bin")
    if os.path.isdir(base):
        for d in sorted(os.listdir(base), reverse=True):
            exe = os.path.join(base, d, "codex.exe")
            if os.path.exists(exe):
                return exe
    return ""


class CodexRunner(AgentRunner):
    NAME = "codex"
    """与 AgentRunner 同接口，换成 `codex exec` 命令。"""

    def __init__(self, cfg: dict, store=None):
        super().__init__(cfg, store)
        a = cfg.get("agent") or {}
        c = a.get("codex") or {}
        self.exe = str(c.get("executable") or "") or detect_codex()
        self.sandbox = str(c.get("sandbox") or ("workspace-write" if a.get("allowed_tools") else "read-only"))
        self.model = str(c.get("model") or "")   
        self.base_url = str(c.get("base_url") or "").strip()
        self.api_key = str(c.get("api_key") or "").strip()
        self.max_turns = int(c.get("max_turns") or a.get("max_turns") or 12)
        self.use_existing = bool(c.get("use_existing_config", True))
        self.effort = str(c.get("reasoning_effort") or "").strip()
        self.timeout = int(c.get("timeout_seconds") or a.get("timeout_seconds") or 600)
        self.enabled = bool(a.get("enabled", True)) and bool(self.exe) and os.path.exists(self.exe)

    def _env(self) -> dict:
        env = dict(os.environ)
        env.update({"NO_COLOR": "1", "PYTHONUTF8": "1"})
        
        
        
        if not self.use_existing:
            if self.base_url:
                env["OPENAI_BASE_URL"] = self.base_url
            if self.api_key:
                env["OPENAI_API_KEY"] = self.api_key
        return env

    def _build(self, prompt: str, session_id: str | None, resume: bool) -> list[str]:
        cmd = [self.exe, "exec", "--skip-git-repo-check", "--json",
               "--sandbox", self.sandbox, "-C", self.work_dir]
        if self.model:
            cmd += ["--model", self.model]
        if self.effort:
            cmd += ["-c", f'model_reasoning_effort="{self.effort}"']
        if resume and session_id:
            cmd += ["resume", session_id]
        cmd += ["-"]
        return cmd

    @staticmethod
    def _parse(raw: str) -> tuple[str, str]:
        """从 JSONL 里取最后一条 agent_message 与 thread_id。"""
        text, sid = "", ""
        for line in (raw or "").splitlines():
            line = line.strip()
            if not line.startswith("{"):
                continue
            try:
                d = json.loads(line)
            except ValueError:
                continue
            if d.get("thread_id"):
                sid = str(d["thread_id"])
            if d.get("session_id"):
                sid = str(d["session_id"])
            item = d.get("item") if isinstance(d.get("item"), dict) else {}
            if item.get("type") in ("agent_message", "assistant_message"):
                if item.get("text"):
                    text = str(item["text"])
            elif d.get("type") in ("agent_message", "assistant_message") and d.get("text"):
                text = str(d["text"])
        return text.strip(), sid

    def run(self, prompt: str, *, session_id: str | None = None,
            resume: bool = False, timeout: int | None = None) -> dict:
        t0 = time.time()
        if not self.enabled:
            return {"ok": False, "text": "", "error": "codex 未安装/未启用",
                    "session_id": session_id or "", "duration_ms": 0}
        cmd = self._build(prompt, session_id, resume)
        try:
            r = subprocess.run(cmd, input=prompt, capture_output=True, text=True,
                               encoding="utf-8", errors="replace",
                               timeout=timeout or self.timeout, env=self._env(),
                               creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        except subprocess.TimeoutExpired:
            return {"ok": False, "text": "", "error": "timeout",
                    "session_id": session_id or "", "duration_ms": int((time.time() - t0) * 1000)}
        except Exception as e:  
            return {"ok": False, "text": "", "error": repr(e)[:200],
                    "session_id": session_id or "", "duration_ms": int((time.time() - t0) * 1000)}
        text, sid = self._parse(r.stdout or "")
        
        
        
        err = ""
        if not text:
            err = ((r.stderr or "").strip() or (r.stdout or "").strip())[-400:] \
                or f"exit={r.returncode}"
        ok = bool(r.returncode == 0 and text)
        return {"ok": ok, "text": text,
                "error": "" if ok else (err or f"exit={r.returncode}"),
                "session_id": sid or (session_id or ""),
                "duration_ms": int((time.time() - t0) * 1000)}

    def describe(self) -> str:
        if not self.exe:
            return "未探测到 codex"
        return f"codex exec · sandbox={self.sandbox}"

    def resume_hint(self, sid: str) -> str:
        """任务档案里给人手敲的续跑命令。"""
        parts = [self.exe, "exec"]
        if self.sandbox:
            parts += ["--sandbox", self.sandbox]
        parts += ["resume", sid, "你的补充指令"]
        return " ".join(_quote(x) for x in parts)

    
    
    
