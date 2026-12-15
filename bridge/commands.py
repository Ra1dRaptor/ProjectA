# -*- coding: utf-8 -*-
"""bridge.commands — ProjectA 命令系统

在微信里以 `projecta` 前缀下命令。**仅白名单会话可用**。

v5 起聊天区只保留两类指令：
    projecta                    帮助（指向控制台）
    projecta debug              进入只读诊断
    projecta exit               退出调试
    projecta status / version / usage / latency / cost / memory
                                诊断项（只读）
    projectatask执行任务 …       派任务（前缀消息，需单发执行词确认）

所有**设置与操作**已迁到控制台：启停、联系人、模型/Key、人格、三种模式、
主动聊天、天气、备份、升级与回滚。后端仍保留部分写方法供控制台复用，
但不再从聊天文本路由。
"""
from __future__ import annotations

import logging
import os
import sys
import time


sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from bridge import paths

LOG = logging.getLogger("commands")

PREFIX = "projecta"


def _read_version() -> str:
    """从 VERSION.txt 读取版本号（打包时自动递增，避免代码里硬编码不同步）。"""
    try:
        import re
        p = os.path.join(str(paths.ROOT), "VERSION.txt")
        with open(p, encoding="utf-8") as f:
            m = re.search(r"version\s*=\s*([0-9.]+)", f.read())
            return m.group(1) if m else "unknown"
    except Exception:  
        return "unknown"


VERSION = _read_version()


def _load_yaml(p: str) -> dict:
    import yaml
    try:
        with open(p, encoding="utf-8") as f:
            return yaml.safe_load(f) or {}
    except Exception:  
        return {}



class CommandRouter:
    """命令解析与执行。通过 loop 回调操作运行中的服务。"""

    def __init__(self, cfg: dict, store, brain, sender, agent, proactive, digest,
                 loop=None):
        self.cfg = cfg
        self.store = store
        self.brain = brain
        self.sender = sender
        self.agent = agent
        self.proactive = proactive
        self.digest = digest
        self.loop = loop
        self.state_path = os.path.join(str(paths.DATA_DIR), "state.json")
        paths.ensure_dirs()

    
    
    DEBUG_TTL = 600

    def state(self) -> dict:
        import json
        try:
            with open(self.state_path, encoding="utf-8") as f:
                d = json.load(f)
        except Exception:  
            d = {}
        d.setdefault("paused", False)
        d.setdefault("debug", False)
        
        
        if d.get("debug"):
            until = int(d.get("debug_until") or 0)
            if until and time.time() > until:
                d["debug"] = False
                d.pop("debug_until", None)
                try:
                    with open(self.state_path, "w", encoding="utf-8") as f:
                        json.dump(d, f, ensure_ascii=False, indent=2)
                except Exception:  
                    pass
                LOG.info("调试模式已超时自动关闭")
        return d

    def set_state(self, **kw) -> dict:
        import json
        d = self.state()
        d.update(kw)
        if d.get("debug"):
            d["debug_until"] = int(time.time()) + self.DEBUG_TTL
        else:
            d.pop("debug_until", None)
        with open(self.state_path, "w", encoding="utf-8") as f:
            json.dump(d, f, ensure_ascii=False, indent=2)
        return d

    def is_paused(self) -> bool:
        return bool(self.state().get("paused"))

    
    @staticmethod
    def is_command(text: str) -> bool:
        t = (text or "").strip().lower()
        return t == PREFIX or t.startswith(PREFIX + " ")

    def handle(self, text: str, contact: dict) -> str:
        """执行命令并返回要回复的文本。

        ⚠️ 权限闸门（双重保险，第一道在 loop 层）：
           只有 mode=full 的会话能使用命令。chat_only 会话下命令**完全无效**，
           调用方会把它当普通聊天处理。
        """
        if (contact or {}).get("mode") != "full":
            LOG.warning("拒绝非授权会话的命令请求: %s", (contact or {}).get("wxid"))
            return ""

        raw = (text or "").strip()
        body = raw[len(PREFIX):].strip()
        parts = body.split()
        cmd = parts[0].lower() if parts else ""
        args = parts[1:]

        try:
            return self._dispatch(cmd, args, contact)
        except Exception as e:  
            LOG.exception("命令执行失败")
            return f"命令执行出错：{e!r}"

    def _dispatch(self, cmd: str, args: list[str], contact: dict) -> str:
        """聊天窗口只保留两条线：debug 诊断 + 任务执行（v5.0.0）。

        ★ 2026-11-21（所有者硬性要求）：
          「聊天区仅保留 debug 指令和执行任务指令，其他功能入口、设置与操作
            一律迁移至控制台，避免消息语义混淆。」
        因此这里不再分发任何**写操作 / 设置 / 增删联系人 / 改 Key** 命令——
        它们全在控制台，聊天里只回一条指引。这样"这句话是人说的还是命令"
        不再模糊，也不会出现"在微信里删了个联系人"这种不可回溯操作。
        """
        
        if cmd in ("", "help", "?"):
            return self._help()
        if cmd == "debug":
            self.set_state(debug=True)
            return self._debug_help()
        if cmd in ("exit", "end"):
            self.set_state(debug=False)
            return "已退出调试模式。"

        _MOVED = {
            "stop": "概览 → 暂停 / 启动助手",
            "start": "概览 → 启动助手",
            "list": "设置 → 联系人",
            "add": "设置 → 联系人 → 添加一行",
            "del": "设置 → 联系人 → 删除该行",
            "apikey": "设置 → 模型与接口 → API Key",
            "model": "设置 → 模型与接口 → 模型名",
            "baseurl": "设置 → 模型与接口 → 接口地址",
            "persona": "人格 → 编辑并编译",
            "proactive": "设置 → 主动聊天",
            "weather": "设置 → 其他 → 天气",
            "digest": "人格 → 长期记忆 → 立即重建",
            "mode": "设置 → 三种模式",
            "roleplay": "设置 → 三种模式",
        }
        if not self.state().get("debug"):
            _w = _MOVED.get(cmd)
            if _w:
                
                return (f"`{cmd}` 已经移到控制台了：\n"
                        f"  {self._console_url()} → {_w}\n"
                        f"聊天窗口只保留 debug 诊断与任务指令，避免消息语义混淆。")
            if cmd in ("status", "version", "usage", "latency", "cost", "memory"):
                
                return (f"`{cmd}` 是调试诊断，先发 `projecta debug` 再查。\n"
                        f"聊天里只保留 debug 诊断与任务指令；其余功能在控制台："
                        f"{self._console_url()}")
            return (f"未知命令 `{cmd}`。\n"
                    f"聊天里只保留 debug 诊断与任务指令：\n"
                    f"· `projecta debug` 进入诊断（只读）\n"
                    f"· `projectatask执行任务 …` 派任务\n"
                    f"其余功能都在控制台：{self._console_url()}")

        
        if cmd == "status":
            return self._status()
        if cmd == "version":
            return (f"ProjectA v{VERSION}\n"
                    f"项目目录：{paths.ROOT}\n"
                    f"Python：{paths.python_exe()}")
        if cmd == "usage":
            return self._usage()
        if cmd == "latency":
            return self._latency()
        if cmd == "cost":
            return self._cost()
        if cmd == "memory":
            return self._memory(args)

        
        where = _MOVED.get(cmd)
        if where:
            return (f"`{cmd}` 已经移到控制台了：\n"
                    f"  {self._console_url()} → {where}\n"
                    f"聊天窗口只保留 debug 诊断与任务指令，避免消息语义混淆。")
        return (f"调试模式下也没有 `{cmd}` 这个命令。\n"
                f"可用：status / version / usage / latency / cost / memory / exit，\n"
                f"其余功能见控制台：{self._console_url()}")

    @staticmethod
    def _console_url() -> str:
        """控制台地址：读实际端口，不写死 625（625 被占时会顺延到 626/627）。

        ★ v5.1.0（修 F4）：v5 把写操作全迁到控制台，但地址只读
          `data/console.port`。实锤：该文件残留的是审核临时实例的 6299，
          主服务重启后临时实例被清掉，文件没清 → 用户发 `projecta stop`
          得到 `http://127.0.0.1:6299` 的死链。
          现在先探活；死的就依次试 625/626/627；全都不通时给出启动提示。
        """
        import socket

        def _alive(p: int) -> bool:
            s = None
            try:
                s = socket.create_connection(("127.0.0.1", p), timeout=0.15)
                return True
            except OSError:
                return False
            finally:
                try:
                    if s:
                        s.close()
                except Exception:  
                    pass

        port = 625
        fp = os.path.join(paths.DATA_DIR, "console.port")
        recorded = None
        try:
            if os.path.exists(fp):
                recorded = int(open(fp, encoding="utf-8").read().strip() or 625)
                port = recorded
        except Exception:  
            port = 625
        for cand in (port, 625, 626, 627):
            if _alive(cand):
                return f"http://127.0.0.1:{cand}"
        
        
        
        if recorded is not None:
            try:
                os.remove(fp)
            except OSError:
                pass
        return "http://127.0.0.1:625（控制台未启动：双击 启动控制台.bat）"

    
    def _cost(self) -> str:
        """★ v2.8.0：近 30 天 token 费用估算（聊天 / 任务分开）。"""
        from bridge import pricing
        s = pricing.summary(30)
        if not s.get("rows"):
            return "还没有费用明细（v2.8.0 起开始记录，聊几句就有了）。"
        names = {"chat": "聊天", "task": "后台任务"}
        lines = [f"近 {s['days']} 天费用估算（人民币，峰谷价）："]
        for k, d in s["by_kind"].items():
            lines.append(
                f"· {names.get(k, k)}：{d['calls']} 次，输入 {d['prompt']:,}"
                f"（缓存 {d['cached']:,} / 未命中 {d['miss']:,}），"
                f"输出 {d['completion']:,} → {pricing.fmt(d['cost'])}")
        lines.append(f"· 今日：{pricing.fmt(s['today_cost'])} ｜ 合计：{pricing.fmt(s['total_cost'])}")
        leg = pricing.legacy()
        if leg:
            lp = sum(v["prompt"] for v in leg.values())
            lc = sum(v["completion"] for v in leg.values())
            lines.append(f"（历史 {len(leg)} 天仅有总量：输入 {lp:,} / 输出 {lc:,}，"
                         f"未拆缓存，未计入上方合计）")
        lines.append("单价：缓存命中 0.02/0.04、未命中 1/2、输出 4/8 元每百万 tokens（空闲/高峰）")
        return "\n".join(lines)

    def _memory(self, args: list[str]) -> str:
        """`projecta memory list | show <id>` —— 读历史记忆快照（只读）。"""
        st = self.store
        sub = (args[0].lower() if args else "list")
        titles = [("user_profile", "关于对方"), ("preferences", "偏好习惯"),
                  ("ongoing_threads", "未完结话题"), ("recurring_topics", "常聊话题"),
                  ("important_dates", "时间节点"), ("open_questions", "悬置提问")]

        if sub in ("list", "ls"):
            
            try:
                if st.count_memory_snapshots() == 0 and getattr(self, "digest", None):
                    self.digest.migrate()
            except Exception as e:  
                LOG.debug("记忆快照迁移失败: %r", e)
            rows = st.list_memory_snapshots(limit=20)
            if not rows:
                return ("还没有记忆快照。\n"
                        "到控制台「人格 → 长期记忆 → 立即重建」生成一次后，这里就会留下第一条。")
            total = st.count_memory_snapshots()
            lines = [f"记忆快照（共 {total} 条，最新在前）："]
            for r in rows:
                t = time.strftime("%Y-%m-%d %H:%M", time.localtime(int(r["ts"])))
                c = r["counts"]
                lines.append(
                    f"· #{r['id']}  {t}  画像{c['user_profile']}·偏好{c['preferences']}"
                    f"·未完结{c['ongoing_threads']}  源{r['source_count']}条  [{r['reason']}]")
            lines.append("看内容：`projecta memory show <id>`")
            return "\n".join(lines)

        if sub == "show":
            if len(args) < 2:
                return "用法：`projecta memory show <id>`（id 从 list 里看）"
            try:
                sid = int(args[1])
            except ValueError:
                return "id 必须是数字。"
            snap = st.get_memory_snapshot(sid)
            if not snap:
                return f"没有 #{sid} 这条快照。发 `projecta memory list` 看现有 id。"
            t = time.strftime("%Y-%m-%d %H:%M", time.localtime(int(snap["ts"])))
            out = [f"# 记忆快照 #{sid}（{t}，原因 {snap['reason']}，源 {snap['source_count']} 条）"]
            p = snap["payload"]
            for k, title in titles:
                items = p.get(k) or []
                if items:
                    out.append(f"## {title}")
                    out += [f"- {x}" for x in items]
            return "\n".join(out)

        return "用法：`projecta memory list` ｜ `projecta memory show <id>`"

    @staticmethod
    def _latency() -> str:
        """★ v2.7.1：近 50 轮耗时（等待/生成/发送分开看，优化只压后两项）。"""
        from bridge import metrics
        s = metrics.summary(50)
        if not s.get("count"):
            return "还没有轮次耗时记录（等下次对话后就有了）。"

        def f(ms: int) -> str:
            return f"{ms / 1000:.1f}s"

        def row(label: str, k: str) -> str:
            d = s.get(k) or {}
            return (f"· {label}   avg {f(d.get('avg', 0))} ｜ p50 {f(d.get('p50', 0))}"
                    f" ｜ p90 {f(d.get('p90', 0))} ｜ max {f(d.get('max', 0))}")

        return ("近 %d 轮耗时（从你发第一条算起）：\n" % s.get("count", 0)
                + row("轮等待（有意）", "wait_ms") + "\n"
                + row("生成（软件）  ", "gen_ms") + "\n"
                + row("发送（软件）  ", "send_ms") + "\n"
                + row("　├ 机械投递  ", "bubble_ms") + "\n"
                + row("　└ 条间节奏  ", "gap_ms") + "\n"
                + row("首气泡到达    ", "first_ms") + "\n"
                + row("整轮结束      ", "total_ms") + "\n"
                + "（优化只动「生成 / 机械投递」；轮等待与条间节奏属拟人/防封，不压）")

    @staticmethod
    def _usage() -> str:
        """★ v2.9.0（A5）：近七日 token 用量（聊天 + 任务分开，含缓存与合计）。"""
        import json
        import os
        p = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                         "data", "llm_usage.json")
        try:
            with open(p, encoding="utf-8") as f:
                data = json.load(f)
        except Exception:  
            return "还没有用量记录。"
        if not data:
            return "还没有用量记录。"
        lines = []
        t_chat = t_task = t_cached = 0
        for day in sorted(data)[-7:]:
            d = data.get(day) or {}
            ctot = int(d.get("total", 0))
            t_chat += ctot
            chat = f"聊天 {int(d.get('calls', 0))} 次 / {ctot:,} tok"
            cli = d.get("cli") or {}
            if cli:
                ktot = int(cli.get("prompt", 0)) + int(cli.get("completion", 0))
                kc = int(cli.get("cached", 0))
                t_task += ktot
                t_cached += kc
                clid = (f"任务 {int(cli.get('calls', 0))} 次 / {ktot:,} tok"
                        f"（缓存 {kc:,}）")
            else:
                clid = "任务 0 次"
            lines.append(f"{day}：{chat} ｜ {clid}")
        lines.append(f"合计：聊天 {t_chat:,} tok ｜ 任务 {t_task:,} tok（缓存 {t_cached:,}）")
        return "近七日用量：\n" + "\n".join(lines)

    def _help(self) -> str:
        url = self._console_url()
        if self.state().get("debug"):
            return self._debug_help()
        return (
            "聊天里只保留两类指令：\n"
            "· `projecta debug`   进入诊断（只读查看）\n"
            "· `projectatask执行任务 …`  派任务（需执行词确认）\n\n"
            "其余功能都在控制台：\n"
            f"  {url}\n"
            "  · 启动/停止、联系人、模型与接口、人格、主动聊天、天气 → 设置\n"
            "  · 三种模式（聊天/角色扮演/商家）、故事分期 → 设置 → 三种模式\n"
            "  · 知识库、客户绑定、待跟进 → 商家\n"
            "  · 升级与回滚 → 设置 → 维护\n\n"
            "这样做是为了避免「聊天」和「命令」混在一起，误把设置当聊天发出去。"
        )

    def _debug_help(self) -> str:
        url = self._console_url()
        return (
            "已进入调试模式（只读诊断，改配置请去控制台）。\n"
            "· projecta status    运行状态\n"
            "· projecta version   版本与路径\n"
            "· projecta usage     近三日 token 用量\n"
            "· projecta latency   近 50 轮耗时（等待/生成/发送分开）\n"
            "· projecta cost      近 30 天费用估算\n"
            "· projecta memory    记忆快照（list / show <id>）\n"
            "· projecta exit      退出调试\n\n"
            "所有**设置与操作**（启停、联系人、Key、人格、模式、天气、备份、升级）\n"
            f"都已移到控制台：{url}\n"
            "（拟人化节奏为常驻风控项，不提供开关）"
        )

    def _status(self) -> str:
        st = self.state()
        llm = self.cfg.get("llm", {}) or {}
        w = self.cfg.get("weather", {}) or {}
        s = self.store.stats()
        contacts = self.cfg.get("wechat", {}).get("contacts") or []
        key = str(llm.get("api_key") or "")
        
        key_txt = "已配置（不显示）" if key else "未配置"
        lines = [
            f"ProjectA v{VERSION}",
            f"— 运行中：{'否（已停机）' if st.get('paused') else '是'}",
            f"— 调试模式：{'开' if st.get('debug') else '关'}",
            f"— 模型：{llm.get('model')}",
            f"— 接口：{llm.get('base_url')}",
            f"— API Key：{key_txt}",
            f"— 聊天对象：{len(contacts)} 个",
            f"— 主动聊天：{'开' if (self.cfg.get('proactive') or {}).get('enabled') else '关'}",
            "— 拟人化：常驻（风控加固，无开关）",
            f"— 天气城市：{w.get('city') or '未设置'}"
            f"（{'已启用' if w.get('enabled') else '未启用'}）",
            f"— 消息 {s['messages']} / 任务 {s['tasks']} / 主动 {s['proactive']}",
        ]
        return "\n".join(lines)

    def apply_api_key(self, key: str) -> str:
        """写入 config.secret.yaml 并热重载（由 loop 在执行词确认后调用）。"""
        if not key:
            return "Key 为空，未更新。"
        import yaml
        p = os.path.join(str(paths.ROOT), "config.secret.yaml")
        d = _load_yaml(p)
        d.setdefault("llm", {})["api_key"] = key
        with open(p, "w", encoding="utf-8") as f:
            yaml.safe_dump(d, f, allow_unicode=True, sort_keys=False)
        self.cfg.setdefault("llm", {})["api_key"] = key
        hot = ""
        try:
            if self.brain is not None:
                info = self.brain.reload_llm(self.cfg)
                hot = f"已热重载：模型 {info.get('model')} @ {info.get('base_url')}"
            else:
                hot = "（热重载不可用，需重启服务）"
        except Exception as e:  
            hot = f"（热重载失败，需重启服务：{e!r}）"
        return f"API Key 已更新（写入 config.secret.yaml）。{hot}"



if __name__ == "__main__":
    import sys
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    from bridge.brain import Brain
    from bridge.reader import load_config
    from bridge.sender import Sender
    from bridge.store import Store

    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    cfg = load_config(os.path.join(root, "config.yaml"))
    st = Store(os.path.join(root, cfg["storage"]["db_path"]))
    r = CommandRouter(cfg, st, Brain(cfg, st), Sender(cfg, st), None, None, None)
    for cmd in ["projecta", "projecta debug", "projecta status", "projecta exit"]:
        print(f"> {cmd}")
        print(" " + r.handle(cmd, {"name": "M"}).replace("\n", "\n "))
        print()
    st.close()
