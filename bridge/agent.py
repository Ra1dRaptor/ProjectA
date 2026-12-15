# -*- coding: utf-8 -*-
"""bridge.agent — 任务执行层（接入 codebuddy CLI）

需求对应：需求 4（新建任务 / 继续提问 / 补充信息）

关键设计：
  · **BYOK 免登录**：用 CODEBUDDY_BASE_URL + CODEBUDDY_API_KEY 启动，无需 /login
  · **人格隔离**：CODEBUDDY_CONFIG_DIR 指向独立目录，不污染 ~/.workbuddy 的人格与规则
  · **异步执行**：任务耗时长（30s~数分钟），在后台线程跑，完成后把结果发回微信
  · **会话映射**：微信会话 ↔ CLI session_id 持久化在 SQLite，支持 --resume 续问
"""
from __future__ import annotations

import json
import logging
import os
import re
import subprocess
import sys
import threading
import time
import uuid
from typing import Any


sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from bridge import paths

LOG = logging.getLogger("agent")

_USAGE_LOCK = threading.Lock()


def _usage_path() -> str:
    return os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                        "data", "llm_usage.json")


def record_cli_usage(model: str, usage: dict) -> None:
    """★ v2.5.0（D10）：把 CLI 任务的 token 用量累加进 data/llm_usage.json。

    与聊天用量分开记在 "cli" 键下，便于 `projecta usage` 汇总。
    """
    if not usage:
        return
    try:
        import json as _json
        p = _usage_path()
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with _USAGE_LOCK:
            data = {}
            if os.path.exists(p):
                try:
                    with open(p, encoding="utf-8") as f:
                        data = _json.load(f)
                except Exception:  
                    data = {}
            day = data.setdefault(time.strftime("%Y-%m-%d"), {})
            cli = day.setdefault("cli", {})
            cli["calls"] = int(cli.get("calls", 0)) + 1
            for k in ("prompt", "completion", "cached"):
                cli[k] = int(cli.get(k, 0)) + int(usage.get(k, 0) or 0)
            cli[f"model_{model}_calls"] = int(cli.get(f"model_{model}_calls", 0)) + 1
            tmp = p + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                _json.dump(data, f, ensure_ascii=False, indent=1)
            os.replace(tmp, p)
        
        from bridge import pricing
        pricing.record("task", model, int(usage.get("prompt", 0) or 0),
                       int(usage.get("cached", 0) or 0),
                       int(usage.get("completion", 0) or 0))
    except Exception as e:  
        LOG.debug("CLI 用量记录失败: %r", e)


class AgentRunner:
    
    NAME = "workbuddy"

    def __init__(self, cfg: dict, store=None):
        self.cfg = cfg
        self.store = store
        a = (cfg.get("agent", {}) or {})
        self.enabled = bool(a.get("enabled", False))
        self.timeout = int(a.get("timeout_seconds", 600))
        
        self.max_turns = int(a.get("max_turns", 12))
        self.disallowed_tools = [str(x) for x in (a.get("disallowed_tools") or [])]
        self.model = a.get("model") or (cfg.get("llm", {}) or {}).get("model", "deepseek-flash")

        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        
        self.config_dir = a.get("config_dir") or os.path.join(root, ".cbconfig")
        os.makedirs(self.config_dir, exist_ok=True)
        
        self.work_dir = a.get("work_dir") or root

        
        
        
        
        
        
        
        
        self.allowed_tools = a.get("allowed_tools") or [
            "Read", "Write", "Edit", "Glob", "Grep", "Bash",
        ]

        self.node = a.get("node_exe") or paths.detect_node()
        self.cli = a.get("cli_entry") or paths.detect_cli()

        
        
        self.max_concurrent = int(a.get("max_concurrent", 2))
        self._slots = threading.Semaphore(self.max_concurrent)

    
    def _env(self) -> dict:
        llm = self.cfg.get("llm", {}) or {}
        env = dict(os.environ)
        env.update({
            "CODEBUDDY_FORCE_LITE_WB_BUNDLE": "1",          
            "CODEBUDDY_CONFIG_DIR": self.config_dir,         
            "CODEBUDDY_BASE_URL": str(llm.get("base_url", "")),
            "CODEBUDDY_API_KEY": str(llm.get("api_key", "")),
            "CODEBUDDY_API_KEY_HELPER_DISABLED": "1",
            "CODEBUDDY_DISABLE_AUTO_MEMORY": "1",            
            "CODEBUDDY_SKIP_GIT_BASH_CHECK": "1",
            "CODEBUDDY_INTERNET_ENVIRONMENT": "internal",
        })
        return env

    
    def _build_cmd(self, prompt: str, *, session_id: str | None = None,
                   resume: bool = False) -> list[str]:
        """构造 CLI 命令（独立方法便于自检）。"""
        cmd = [self.node, self.cli, "-p", prompt,
               "--output-format", "json", "--model", self.model,
               "--max-turns", str(self.max_turns)]
        
        if self.allowed_tools:
            cmd += ["--allowedTools"] + list(self.allowed_tools)
        
        if self.disallowed_tools:
            cmd += ["--disallowedTools"] + list(self.disallowed_tools)
        if resume and session_id:
            cmd += ["--resume", session_id]
        elif session_id:
            cmd += ["--session-id", session_id]
        return cmd

    def run(self, prompt: str, *, session_id: str | None = None,
            resume: bool = False) -> dict[str, Any]:
        """执行一次 CLI 任务。返回 {ok, text, session_id, duration_ms, error}。"""
        if not self.enabled:
            return {"ok": False, "error": "任务执行未启用（config.agent.enabled）"}
        if not self.cli or not os.path.exists(self.cli):
            return {"ok": False, "error": f"找不到 CLI 入口: {self.cli}"}

        cmd = self._build_cmd(prompt, session_id=session_id, resume=resume)

        t0 = time.time()
        try:
            p = subprocess.run(
                cmd, cwd=self.work_dir, env=self._env(),
                capture_output=True, timeout=self.timeout,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except subprocess.TimeoutExpired:
            return {"ok": False, "error": f"任务超时（>{self.timeout}s）",
                    "duration_ms": int((time.time() - t0) * 1000)}
        except Exception as e:  
            return {"ok": False, "error": repr(e),
                    "duration_ms": int((time.time() - t0) * 1000)}

        dur = int((time.time() - t0) * 1000)
        out = (p.stdout or b"").decode("utf-8", "replace")
        err = (p.stderr or b"").decode("utf-8", "replace")

        text = self._extract_text(out)
        usage = self._sum_usage(out)
        if usage:
            record_cli_usage(self.model, usage)
        if self.store:
            tok = ""
            if usage:
                tok = (f" tok={usage.get('prompt', 0)}/"
                       f"{usage.get('completion', 0)} cached={usage.get('cached', 0)}")
            self.store.audit("agent_run",
                             f"exit={p.returncode} dur={dur}ms prompt={prompt[:80]}{tok}")

        
        
        
        if p.returncode != 0:
            return {"ok": False, "error": (err or out or text)[:400], "duration_ms": dur,
                    "text": text, "returncode": p.returncode}

        sid = self._extract_session_id(out) or session_id
        return {"ok": True, "text": text, "session_id": sid, "duration_ms": dur,
                "raw_len": len(out), "usage": usage}

    
    @staticmethod
    def _sum_usage(raw: str) -> dict:
        """★ v2.5.0（D10）：从 CLI 输出里累加 token 用量。

        CLI 的 `--output-format json` 会在每个 assistant 事件里带 usage；
        这里对全文做一次正则求和（近似值，用于观测与预算，不作为计费凭据）。
        """
        import re as _re
        if not raw:
            return {}
        p = c = k = 0
        for m in _re.finditer(r'"prompt_tokens"\s*:\s*(\d+)', raw):
            p += int(m.group(1))
        for m in _re.finditer(r'"completion_tokens"\s*:\s*(\d+)', raw):
            c += int(m.group(1))
        for m in _re.finditer(r'"cached_tokens"\s*:\s*(\d+)', raw):
            k += int(m.group(1))
        if not (p or c):
            return {}
        return {"prompt": p, "completion": c, "cached": k, "total": p + c}

    @staticmethod
    def _extract_text(raw: str) -> str:
        """从 --output-format json 输出中取出助手正文。"""
        raw = (raw or "").strip()
        if not raw:
            return ""
        
        try:
            data = json.loads(raw)
        except Exception:
            
            i, j = raw.find("["), raw.rfind("]")
            if i >= 0 and j > i:
                try:
                    data = json.loads(raw[i:j + 1])
                except Exception:
                    return raw[-1500:]
            else:
                return raw[-1500:]

        items = data if isinstance(data, list) else [data]
        texts: list[str] = []
        for it in items:
            if not isinstance(it, dict):
                continue
            if it.get("type") == "result" and isinstance(it.get("result"), str):
                texts.append(it["result"])
                continue
            if it.get("role") != "assistant":
                continue
            c = it.get("content")
            if isinstance(c, str):
                texts.append(c)
            elif isinstance(c, list):
                for part in c:
                    if isinstance(part, dict) and part.get("type") in ("text", "output_text"):
                        texts.append(str(part.get("text", "")))
        return "\n".join(t for t in texts if t).strip() or raw[-1500:]

    @staticmethod
    def _extract_session_id(raw: str) -> str | None:
        m = re.search(r'"session_id"\s*:\s*"([0-9a-fA-F\-]{8,})"', raw or "")
        return m.group(1) if m else None

    
    def describe(self) -> str:
        return "WorkBuddy CLI"

    def resume_hint(self, sid: str) -> str:
        """任务档案里给人手敲的续跑命令（每种 agent 不同，由子类覆盖）。"""
        try:
            return f'"{self.node}" "{self.cli}" -p "你的补充指令" --resume {sid}'
        except Exception:  
            return ""

    def start_task(self, chat_id: str, title: str, prompt: str,
                   on_done=None) -> str:
        """新建任务：后台线程执行，完成后回调。返回 session_id（占位）。"""
        sid = str(uuid.uuid4())
        task_id = None
        if self.store:
            try:
                task_id = self.store.create_task(chat_id, title[:60], sid,
                                                 agent=getattr(self, "NAME", ""))
            except TypeError:                       
                task_id = self.store.create_task(chat_id, title[:60], sid)

        def worker():
            LOG.info("🚀 任务开始 #%s: %s", task_id, title[:60])
            try:
                with self._slots:                   
                    res = self.run(prompt, session_id=sid)
            except Exception as e:                  
                LOG.warning("任务执行抛异常（按失败收尾）: %r", e)
                res = {"ok": False, "text": "", "error": repr(e)[:300],
                       "session_id": sid, "duration_ms": 0}
            if res.get("ok") and res.get("session_id") and self.store:
                
                
                self.store.update_task_session(task_id, res["session_id"])
                sid_real = res["session_id"]
            else:
                sid_real = sid
            LOG.info("🏁 任务结束 #%s ok=%s (%sms)", task_id, res.get("ok"),
                     res.get("duration_ms"))
            try:
                self.store.finish_task(task_id, "done" if res.get("ok") else "failed")
            except Exception as e:  
                LOG.debug("任务状态收尾失败（忽略）: %r", e)
            if on_done:
                try:
                    on_done(res, sid_real)
                except Exception as e:  
                    LOG.warning("任务回调异常: %r", e)

        threading.Thread(target=worker, name=f"task-{task_id}", daemon=True).start()
        return sid

    def continue_task(self, chat_id: str, prompt: str, on_done=None) -> dict | None:
        """继续最近的任务（--resume）。无任务则返回 None。"""
        last = self.store.last_task(chat_id) if self.store else None
        if not last:
            return None
        _owner = str(last.get("agent") or "")
        
        if _owner and _owner != getattr(self, "NAME", ""):
            return {"ok": False, "error": (f"这个任务是 {_owner} 跑的，当前 Agent 是 "
                                           f"{getattr(self, 'NAME', '')}；切回 {_owner} 再续，"
                                           "或新开一个任务"),
                    "agent": _owner, "session_id": last.get("session_id")}
        sid = last.get("session_id")

        def worker():
            with self._slots:                       
                res = self.run(prompt, session_id=sid, resume=True)
            if self.store:
                self.store.touch_task(last["id"])
                try:
                    self.store.finish_task(last["id"], "done" if res.get("ok") else "failed")
                except Exception as e:  
                    LOG.debug("续跑任务状态收尾失败（忽略）: %r", e)
            if on_done:
                try:
                    on_done(res, sid)
                except Exception as e:  
                    LOG.warning("任务回调异常: %r", e)

        threading.Thread(target=worker, name="task-resume", daemon=True).start()
        return last


if __name__ == "__main__":
    import sys
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
    from bridge.reader import load_config
    from bridge.store import Store

    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    cfg = load_config(os.path.join(root, "config.yaml"))
    cfg.setdefault("agent", {})["enabled"] = True
    st = Store(os.path.join(root, cfg["storage"]["db_path"]))
    a = AgentRunner(cfg, st)
    print("配置目录:", a.config_dir)
    print("工作目录:", a.work_dir)
    print()
    r = a.run("用一句话说明你是什么。不要使用任何工具。")
    print("ok:", r.get("ok"))
    print("text:", (r.get("text") or r.get("error"))[:400])
    print("duration:", r.get("duration_ms"), "ms")
    st.close()
