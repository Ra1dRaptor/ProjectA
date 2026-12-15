# -*- coding: utf-8 -*-
"""bridge.wb_task — WorkBuddy 任务模式（用户指挥 · 窗口保留 · 可续指令）

需求（用户 2026-10-17）：
    "当我要求他在我电脑上的 workbuddy 开启新的研究任务时……开启研究任务，
     然后读取本地研究任务返回的结果转述告诉我，**并且开启的任务窗口要保留**，
     方便我继续发出指令让他操作，并将结果转述给我。"

与普通任务（agent.py）的区别：
    · 普通任务：后台静默跑，跑完回报。
    · 本模式：**弹出一个可见的控制台窗口**运行 WorkBuddy CLI（cmd /k 保留窗口），
      窗口标题「WorkBuddy 任务」；跑完窗口不关（保留供查看）。
    · 会话持久化（--session-id / --resume）→ 用户后续说
      「继续查 / 让 workbuddy 补充 X」时，同一会话接续。

实现：
    1. 生成 data/wb_tasks/run_<sid>.bat（node cli -p … > out.json，完成后写 done 标记，
       最后 pause —— 窗口保留）
    2. `start` 弹窗执行
    3. 桥内 watcher 线程轮询 done 标记 → 解析结果 → 回调（转述发给用户）
"""
from __future__ import annotations

import json
import logging
import os
import subprocess
import threading
import time
import uuid

LOG = logging.getLogger("wbtask")

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


_BATCH_SAFE = str.maketrans({
    '"': "“", "%": "％", "!": "！", "^": "︿", "&": "＋",
    "<": "《", ">": "》", "|": "｜",
})


def sanitize_for_batch(prompt: str) -> str:
    
    s = (prompt or "").translate(_BATCH_SAFE)
    return "".join(" " if ord(ch) < 0x20 else ch for ch in s)


class WorkbuddyTaskRunner:
    def __init__(self, cfg: dict, store=None):
        a = (cfg.get("agent", {}) or {})
        self.node = a.get("node_exe") or self._detect_node()
        self.cli = a.get("cli_entry") or self._detect_cli()
        self.model = a.get("model") or (cfg.get("llm", {}) or {}).get("model", "")
        self.allowed = a.get("wb_allowed_tools") or [   
            "Read", "WebSearch", "WebFetch"]
        self.wb_allowed_full = a.get("allowed_tools") or [
            "Read", "Write", "Edit", "Glob", "Grep", "Bash", "WebSearch", "WebFetch"]
        self.timeout = int(a.get("wb_timeout_seconds", 1800))   
        
        self.recover_max_age_hours = float(a.get("wb_recover_max_age_hours", 6))
        self.config_dir = a.get("config_dir") or os.path.join(ROOT, ".cbconfig")
        llm = (cfg.get("llm", {}) or {})
        self.base_url = str(llm.get("base_url", ""))
        self.api_key = str(llm.get("api_key", ""))
        self.dir = os.path.join(ROOT, "data", "wb_tasks")
        os.makedirs(self.dir, exist_ok=True)
        self.store = store

    @staticmethod
    def _detect_node() -> str:
        from bridge import paths
        return paths.detect_node()

    @staticmethod
    def _detect_cli() -> str:
        from bridge import paths
        return paths.detect_cli()

    
    def _meta_path(self, chat_id: str) -> str:
        safe = "".join(c if c.isalnum() else "_" for c in chat_id)[:40]
        return os.path.join(self.dir, f"current_{safe}.json")

    def current(self, chat_id: str) -> dict | None:
        try:
            with open(self._meta_path(chat_id), encoding="utf-8") as f:
                return json.load(f)
        except Exception:  
            return None

    def _save_current(self, chat_id: str, meta: dict | None) -> None:
        p = self._meta_path(chat_id)
        try:
            if meta is None:
                if os.path.exists(p):
                    os.remove(p)
            else:
                with open(p, "w", encoding="utf-8") as f:
                    json.dump(meta, f, ensure_ascii=False, indent=2)
        except OSError as e:
            LOG.warning("wb 任务状态读写失败: %r", e)

    
    def start(self, chat_id: str, prompt: str, *, resume_sid: str = "",
              on_done=None, on_timeout=None, on_progress=None) -> dict:
        """在可见控制台窗口里启动一个 WorkBuddy 任务（cmd /k 保留窗口）。

        resume_sid 非空时用 --resume 接续同一会话（用户"继续查"场景）。
        """
        sid = str(uuid.uuid4())[:8]
        safe = "".join(c if c.isalnum() else "_" for c in chat_id)[:40]
        bat = os.path.join(self.dir, f"run_{safe}_{sid}.bat")
        out_file = os.path.join(self.dir, f"out_{safe}_{sid}.json")
        done_file = os.path.join(self.dir, f"done_{safe}_{sid}.flag")
        try:
            if os.path.exists(done_file):
                os.remove(done_file)
            if os.path.exists(out_file):
                os.remove(out_file)
        except OSError:
            pass

        
        p_text = sanitize_for_batch(prompt).replace("\n", " ")[:2400]
        tools = " ".join(self.allowed)
        resume_arg = f' --resume "{resume_sid}"' if resume_sid else ""
        script = (
            "@echo off\r\n"
            "chcp 65001 >nul\r\n"
            "title WorkBuddy 任务\r\n"
            f'cd /d "{ROOT}"\r\n'
            
            f'set "CODEBUDDY_FORCE_LITE_WB_BUNDLE=1"\r\n'
            f'set "CODEBUDDY_CONFIG_DIR={self.config_dir}"\r\n'
            f'set "CODEBUDDY_API_KEY_HELPER_DISABLED=1"\r\n'
            f'set "CODEBUDDY_DISABLE_AUTO_MEMORY=1"\r\n'
            f'set "CODEBUDDY_SKIP_GIT_BASH_CHECK=1"\r\n'
            f'set "CODEBUDDY_INTERNET_ENVIRONMENT=internal"\r\n'
            f'"{self.node}" "{self.cli}" -p "{p_text}" --output-format json '
            f'--model "{self.model}" --max-turns 40 '
            f'--allowedTools {tools}{resume_arg} '
            f'> "{out_file}" 2>&1\r\n'
            f'echo DONE> "{done_file}"\r\n'
            "echo.\r\n"
            "echo ============================================\r\n"
            "echo 任务已完成，结果已回传微信。本窗口保留，可直接关闭。\r\n"
            "echo ============================================\r\n"
            "pause\r\n"
        )
        
        
        
        
        with open(bat, "w", encoding="utf-8") as f:
            f.write(script)

        meta = {"chat_id": chat_id, "sid": sid, "prompt": prompt,
                "started": int(time.time()), "status": "running",
                "out_file": out_file, "done_file": done_file, "bat": bat}
        self._save_current(chat_id, meta)

        
        try:
            
            
            wenv = dict(os.environ)
            wenv.update({
                "CODEBUDDY_FORCE_LITE_WB_BUNDLE": "1",
                "CODEBUDDY_CONFIG_DIR": self.config_dir,
                "CODEBUDDY_BASE_URL": self.base_url,
                "CODEBUDDY_API_KEY": self.api_key,
                "CODEBUDDY_API_KEY_HELPER_DISABLED": "1",
                "CODEBUDDY_DISABLE_AUTO_MEMORY": "1",
                "CODEBUDDY_SKIP_GIT_BASH_CHECK": "1",
                "CODEBUDDY_INTERNET_ENVIRONMENT": "internal",
            })
            launcher = os.path.join(os.environ.get("WINDIR", r"C:\Windows"),
                                    "System32", "cmd.exe")
            
            
            subprocess.Popen([launcher, "/c", "start", "WorkBuddy 任务", bat],
                             cwd=ROOT, env=wenv,
                             creationflags=subprocess.CREATE_NEW_CONSOLE)
        except Exception as e:  
            LOG.error("wb 任务窗口启动失败: %r", e)
            return {"ok": False, "error": repr(e)}

        LOG.info("🪟 wb 任务已开窗: sid=%s prompt=%s", sid, prompt[:60])
        threading.Thread(target=self._watch, args=(meta, on_done, on_timeout, on_progress),
                         name=f"wbtask-{sid}", daemon=True).start()
        return {"ok": True, "sid": sid}

    
    def _mark_reported(self, meta: dict) -> None:
        """★ v2.4.1：完成并回调后立刻标记「已报告」并落盘。

        缺陷（2026-10-20 实测）：旧实现只把 status 置 done、**不写 reported**，
        导致每次服务重启，recover_unreported 都会把历史任务结果重新发一遍
        （19:51 用户收到 17:05 发票任务的重复播报）。
        """
        meta["reported"] = True
        meta["reported_at"] = int(time.time())
        self._save_current(meta.get("chat_id", "_x"), meta)

    def _watch(self, meta: dict, on_done, on_timeout, on_progress=None) -> None:
        sid, done_file = meta["sid"], meta["done_file"]
        started = time.time()
        deadline = started + self.timeout
        notified_mid = False
        while time.time() < deadline:
            time.sleep(5)
            if os.path.exists(done_file):
                time.sleep(1)                       
                text, sid_real = self._parse_result(meta["out_file"])
                meta["status"] = "done"
                if sid_real:
                    meta["real_sid"] = sid_real     
                usage = self._parse_usage(meta["out_file"])
                if usage:
                    meta["usage"] = usage
                    if self.store:
                        try:
                            self.store.audit(
                                "wb_usage", f"sid={sid} prompt={usage['prompt']} "
                                            f"completion={usage['completion']} "
                                            f"cached={usage['cached']}")
                        except Exception:  
                            pass
                self._save_current(meta["chat_id"], meta)
                if on_done:
                    try:
                        on_done(text, sid)
                    except Exception as e:  
                        LOG.warning("wb 回调异常: %r", e)
                self._mark_reported(meta)
                return
            
            if not notified_mid and time.time() - started > 480:
                notified_mid = True
                if on_progress:
                    try:
                        on_progress(sid)
                    except Exception as e:  
                        LOG.warning("wb 进度回调异常: %r", e)
        meta["status"] = "timeout"
        self._save_current(meta["chat_id"], meta)
        if on_timeout:
            try:
                on_timeout(sid)
            except Exception as e:  
                LOG.warning("wb 超时回调异常: %r", e)
        
        
        
        
        
        tail_deadline = time.time() + 24 * 3600
        while time.time() < tail_deadline:
            time.sleep(600)
            if os.path.exists(done_file):
                time.sleep(2)                       
                text, sid_real = self._parse_result(meta["out_file"])
                meta["status"] = "done"
                meta["late"] = True
                if sid_real:
                    meta["real_sid"] = sid_real
                self._save_current(meta["chat_id"], meta)
                if self.store:
                    try:
                        self.store.audit("wb_task_late_done", f"sid={sid}")
                    except Exception:  
                        pass
                LOG.info("🏁 wb 任务超时后完成（尾随补报）sid=%s", sid)
                if on_done:
                    try:
                        on_done(text, sid)
                    except Exception as e:  
                        LOG.warning("wb 尾随回调异常: %r", e)
                self._mark_reported(meta)
                return
        meta["status"] = "timeout_final"
        self._save_current(meta["chat_id"], meta)

    @staticmethod
    def _parse_usage(out_file: str) -> dict:
        """★ v2.5.0（D10）：从 CLI 输出文件里累加 token 用量（近似值）。"""
        import re as _re
        try:
            with open(out_file, encoding="utf-8", errors="replace") as f:
                raw = f.read()
        except OSError:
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
    def _parse_result(out_file: str) -> tuple[str, str]:
        """从 --output-format json 输出里取最终 result 与真实 session_id。

        ⚠️ 输出重定向到文件时可能被压成**一行 JSON 数组**（非逐行事件），
        两种形态都要支持（实测 792KB 的输出是数组形态）。
        """
        text, sid = "", ""
        try:
            with open(out_file, encoding="utf-8", errors="replace") as f:
                raw = f.read()
        except OSError:
            return "", ""

        def _feed(d) -> None:
            nonlocal text, sid
            if not isinstance(d, dict):
                return
            if d.get("type") == "result" and d.get("result"):
                text = str(d["result"])
            if not sid and d.get("session_id"):
                sid = str(d["session_id"])
            if d.get("role") == "assistant" and not text:
                c = d.get("content")
                if isinstance(c, str):
                    text = c
                elif isinstance(c, list):
                    text = "".join(str(p.get("text", "")) for p in c
                                   if isinstance(p, dict)
                                   and p.get("type") in ("text", "output_text"))

        
        for line in raw.splitlines():
            line = line.strip()
            if line.startswith("{"):
                try:
                    _feed(json.loads(line))
                except Exception:
                    continue
        if text:
            return text, sid
        
        i, j = raw.find("["), raw.rfind("]")
        data = None
        if i >= 0 and j > i:
            try:
                data = json.loads(raw[i:j + 1])
            except Exception:
                data = None
        if data is None:
            i, j = raw.find("{"), raw.rfind("}")
            if i >= 0 and j > i:
                try:
                    data = json.loads(raw[i:j + 1])
                except Exception:
                    data = None
        if isinstance(data, list):
            for it in data:
                _feed(it)
        elif data is not None:
            _feed(data)
        return text, sid

    def resume(self, chat_id: str, instruction: str, *, on_done=None,
               on_timeout=None, on_progress=None) -> dict:
        """用同一会话接续用户的新指令；没有真实会话 id 时退化为开新任务。

        ★ v2.2.2 修复：补 on_progress 参数——loop 的回调工厂恒传三个回调，
        旧签名缺 on_progress 导致**一切续指令 TypeError 崩溃**（被轮询异常
        吞掉，wb 续指令功能自 v1.13 起实际不可用，17:00 实证）。
        """
        meta = self.current(chat_id) or {}
        sid = meta.get("real_sid") or ""
        if sid:
            return self.start(chat_id, sanitize_for_batch(instruction),
                              resume_sid=sid, on_done=on_done,
                              on_timeout=on_timeout, on_progress=on_progress)
        return self.start(chat_id, self.build_prompt(instruction),
                          on_done=on_done, on_timeout=on_timeout,
                          on_progress=on_progress)

    
    def recover_unreported(self) -> list[dict]:
        """找出「已完成但未报告」的任务（watcher 随服务重启丢失，实测发生过）。

        返回 [{chat_id, text, sid}]；同时把 meta 标记为 reported（每次只补报一次）。

        ★ v2.4.1：加时效门槛——只补报 `recover_max_age_hours` 内完成的任务；
        更早的僵尸任务只标记 expired+审计，**不再向用户播报**（19:51 重复播报事故）。
        """
        out: list[dict] = []
        try:
            names = sorted(os.listdir(self.dir))
        except OSError:
            return out
        max_age = int(self.recover_max_age_hours * 3600)
        now = int(time.time())
        for fn in names:
            if not (fn.startswith("current_") and fn.endswith(".json")):
                continue
            p = os.path.join(self.dir, fn)
            try:
                with open(p, encoding="utf-8") as f:
                    meta = json.load(f)
            except Exception:  
                continue
            if meta.get("reported"):
                continue
            done_file = meta.get("done_file", "")
            
            is_done = meta.get("status") == "done" or (
                done_file and os.path.exists(done_file))
            if not is_done:
                continue
            started = int(meta.get("started") or 0)
            if started and now - started > max_age:
                meta["reported"] = True
                meta["status"] = "expired"
                self._save_current(meta.get("chat_id", "_x"), meta)
                if self.store:
                    try:
                        self.store.audit(
                            "wb_task_recover_expired",
                            f"sid={meta.get('sid','')} age={(now - started) // 3600}h")
                    except Exception:  
                        pass
                LOG.info("🕰 过期任务标记为 expired（不补报）sid=%s", meta.get("sid"))
                continue
            text, sid_real = self._parse_result(meta.get("out_file", ""))
            meta["reported"] = True
            meta["status"] = "reported"
            self._save_current(meta.get("chat_id", "_x"), meta)
            if text:
                out.append({"chat_id": meta.get("chat_id", ""),
                            "text": text,
                            "sid": sid_real or meta.get("sid", ""),
                            "prompt": meta.get("prompt", "")})
        return out

    
    @staticmethod
    def build_prompt(user_text: str) -> str:
        """把用户的任务要求转成深度研究提示。

        ⚠️ 用户原话常带闲聊包装（"可以帮我一个嘛 在我的电脑workbuddy开一个新任务吗
           我想知道示例主题的充电倍率和放电倍率有多少关联"）——
           必须让 CLI 提取真正的研究问题，不能把整句当主题。
        """
        topic = user_text.strip()
        return ("用户消息：" + topic + "\n\n"
                "请从中提取**真正要研究的问题**（忽略请求性措辞）。搜索总次数不超过 6 次；某次搜索超时就改用一次直接抓取，不要反复重试。"
                "然后做一次深度研究：多来源查证（至少 3 个独立来源相互印证），"
                "对每个关键结论标注来源；信息冲突时并列说明；最后给结构化结论。")


if __name__ == "__main__":
    """自检：批处理生成（不弹窗）。"""
    import sys
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    r = WorkbuddyTaskRunner.__new__(WorkbuddyTaskRunner)
    r.node = r._detect_node()
    r.cli = r._detect_cli()
    print("node:", r.node)
    print("cli :", r.cli)
    s = sanitize_for_batch('研究"示例车型" & 输出 50% 的参数 | 检查<a>')
    print("净化:", s)
    assert '"' not in s and "&" not in s and "<" not in s
    print("OK 批处理净化通过")
    sys.exit(0)
