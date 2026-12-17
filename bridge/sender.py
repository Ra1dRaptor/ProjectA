# -*- coding: utf-8 -*-
"""bridge.sender — 发送层适配器（wechatauto-replica）

安全设计：
  · dry_run 默认开启：只记录不发送，跑通流程前不会误发
  · 限流：最小间隔 + 每小时上限（防封号）
  · verify=True：发送后回读数据库校验，对抗"静默失败"
"""
from __future__ import annotations

import json
import logging
import os
import random
import tempfile
import threading
import time
from uuid import uuid4

from bridge.humanize import Humanizer
from bridge.input_sender import InputSender
from bridge.store import DIRECT_QUEUE_ID, send_segment_key

LOG = logging.getLogger("sender")

try:
    from bridge.text_sanitize import strip_chat_timestamps as _strip_chat_timestamps
except Exception:  
    def _strip_chat_timestamps(x):
        return str(x or "").strip()


class Sender:
    
    
    _gui = None
    
    
    _gui_lock = threading.RLock()

    def __init__(self, cfg: dict, store=None, replica_db=None, self_wxid: str = ""):
        
        self.cfg = cfg or {}
        c = (cfg or {}).get("sender", {}) or {}
        self.verify = bool(c.get("verify", True))
        self.min_interval = int(c.get("min_interval_seconds", 3))
        self.max_per_hour = int(c.get("max_per_hour", 60))
        self.per_chat_max = int(c.get("per_chat_max_per_hour", 30))
        self.target = (cfg.get("wechat", {}) or {}).get("target_wxid", "")
        
        
        self.send_name = (cfg.get("wechat", {}) or {}).get("send_name") or self.target
        self.store = store
        
        self.contact_ids: dict[str, str] = {}
        
        self.humanizer = Humanizer(cfg)
        
        self.max_retry = int(c.get("max_retry", 5))
        self.retry_delay = int(c.get("retry_delay_seconds", 10))
        
        b = (c.get("bubbles", {}) or {})
        self.bubbles_enabled = bool(b.get("enabled", True))
        self.bubble_max = int(b.get("max_bubbles", 3))
        self.bubble_max_group = int(b.get("max_bubbles_group", 2))
        self.bubble_max_len = int(b.get("max_len", 40))
        self.bubble_min_gap = float(b.get("min_gap_seconds", 3.0))
        self.bubble_max_gap = float(b.get("max_gap_seconds", 90))
        self.bubble_first_factor = float(b.get("first_delay_factor", 0.5))
        self._last_sent = 0.0
        
        self._last_block_notice: dict[str, float] = {}
        self._sent_window: list[float] = []
        
        self.pre_send_check = None      
        self._throttle_path = str(c.get("throttle_path") or "").strip() or os.path.join(
            os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
            "data", "send_throttle.json")
        
        
        if not c.get("throttle_path"):
            if not (store is not None and hasattr(store, "conn")):
                self._throttle_path = os.path.join(
                    tempfile.gettempdir(), f"projecta_send_throttle_{os.getpid()}_{id(self)}.json")
            else:
                _sp = os.path.abspath(str(getattr(store, "path", "") or ""))
                _prod = os.path.abspath(os.path.join(
                    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                    "data", "bridge.db"))
                if _sp and _sp != _prod:
                    self._throttle_path = os.path.join(os.path.dirname(_sp), "send_throttle.json")
        self._load_throttle()
        
        
        self._rate_lock = threading.Lock()
        
        self._receipts: list[dict] = []
        self._receipt_lock = threading.Lock()
        
        
        self.input = InputSender(cfg, store, replica_db=replica_db,
                                 self_wxid=self_wxid)
        self.dry_run = bool(c.get("dry_run", True))   

    
    
    @property
    def dry_run(self) -> bool:
        return self._dry_run

    @dry_run.setter
    def dry_run(self, v) -> None:
        self._dry_run = bool(v)
        if getattr(self, "input", None) is not None:
            self.input.dry_run = self._dry_run

    
    _stats_lock = threading.Lock()

    def _stats_tick(self, channel: str, ok: bool) -> None:
        """发送通道统计（键鼠比例/成功率评估数据源）。
        ★ v2.3.1 P2-2：原直接覆写 JSON（进程崩溃时可能写坏文件），改 tmp+os.replace 原子写
        （与 llm_usage 同标准）。"""
        try:
            q = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                             "data", "send_stats.json")
            with Sender._stats_lock:
                data = {}
                if os.path.exists(q):
                    with open(q, encoding="utf-8") as f:
                        data = json.load(f)
                day = data.setdefault(time.strftime("%Y-%m-%d"), {})
                key = f"{channel}_{'ok' if ok else 'fail'}"
                day[key] = day.get(key, 0) + 1
                day["total"] = day.get("total", 0) + 1
                tmp = q + ".tmp"
                with open(tmp, "w", encoding="utf-8") as f:
                    json.dump(data, f, ensure_ascii=False, indent=1)
                os.replace(tmp, q)
        except Exception:  
            pass

    def _get_gui(self):
        from wechatauto.guia import WeChatGUI  
        with Sender._gui_lock:
            gui = Sender._gui
            try:
                alive = gui is not None and gui.is_alive()
            except Exception:
                alive = False
            if not alive:
                LOG.info("初始化 WeChatGUI 会话（首次较慢，之后复用）…")
                gui = WeChatGUI()
                Sender._gui = gui
                LOG.info("WeChatGUI 会话就绪")
            return gui

    def _send_channel_mode(self) -> str:
        """规范化发送通道：空值/未知值回落到安全的 keymouse，绝不隐式走旧 GUI。"""
        from bridge import send_policy
        return send_policy.channel_mode(self.cfg)

    def _legacy_uia_allowed(self) -> bool:
        """旧 GUI/InputSender 内存写入通道需原生布尔授权 + 显式 uia/auto。"""
        from bridge import send_policy
        return send_policy.legacy_allowed(self.cfg)

    def _legacy_target_ok(self, who: str) -> bool:
        """旧通道提交前同样执行授权目标校验（白名单唯一映射 + chat_id 一致）。"""
        try:
            from bridge import keymouse_switch as _km
            gate = _km.target_gate(self, who, self._wxid_of(who))
            if not gate.get("ok"):
                if self.store:
                    self.store.audit("send_target_gate_blocked",
                                     f"legacy:{gate.get('reason')} | {gate.get('term')}")
                return False
            return True
        except Exception:
            return False

    def warmup(self) -> bool:
        """预热：仅显式授权的旧 GUI 通道才建立会话并提前打开目标会话。

        CO-R10-003：在初始化 GUI 适配器之前依次核对通道/内存写授权（严格原生布尔）、
        隐私确认、目标闸门与干跑状态；任一不满足均零适配器动作。
        """
        from bridge import send_policy
        gate = send_policy.warmup_gate(self.cfg, dry_run=bool(getattr(self, "dry_run", False)))
        if gate.get("skip"):
            LOG.info("跳过 GUI 预热：%s（send_channel=%s）", gate.get("reason"),
                     self._send_channel_mode())
            return True
        if not gate.get("ok"):
            LOG.warning("跳过 GUI 预热：%s（send_channel=%s）", gate.get("reason"),
                        self._send_channel_mode())
            try:
                if self.store:
                    self.store.audit("uia_warmup_blocked", str(gate.get("reason") or ""))
            except Exception:
                pass
            return False
        if not self._legacy_target_ok(self.send_name):
            LOG.warning("跳过 GUI 预热：目标未通过授权闸门 %r", self.send_name)
            try:
                if self.store:
                    self.store.audit("uia_warmup_blocked", "target_not_authorized")
            except Exception:
                pass
            return False
        try:
            with Sender._gui_lock:
                gui = self._get_gui()
                try:
                    uia = gui._get_uia()
                    cur = uia.current_chat() if uia is not None else None
                    if cur == self.send_name:
                        LOG.info("预热：目标会话已是当前会话")
                    else:
                        LOG.info("预热：打开目标会话 %r（当前为 %r）…", self.send_name, cur)
                        t0 = time.time()
                        
                        
                        ok = gui.open_chat(self.send_name)
                        if ok:
                            LOG.info("预热：会话已打开（%.1fs）", time.time() - t0)
                        else:
                            
                            LOG.warning("预热：未能确认打开 %r（%.1fs），交给首条消息重试",
                                        self.send_name, time.time() - t0)
                except Exception as e:  
                    LOG.warning("预热打开会话失败（不影响发送）: %r", e)
            return True
        except Exception as e:  
            LOG.warning("预热失败: %r", e)
            return False

    
    def _known_recipient(self, who: str) -> bool:
        """只允许配置里的联系人/群，防止测试状态或未知名字把消息发出去。"""
        ids = getattr(self, "contact_ids", None)
        if not ids:
            return True
        if who in ids:
            return True
        
        
        
        try:
            for c in ((self.cfg.get("wechat") or {}).get("contacts") or []):
                if str(c.get("wxid") or "") == who:
                    return True
        except Exception:  
            pass
        if who in ("文件传输助手",):
            return True
        
        try:
            _p = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                              "data", "test_targets.json")
            if os.path.exists(_p):
                _d = json.load(open(_p, encoding="utf-8")) or {}
                _ts = int(_d.get(str(who)) or 0)
                if _ts and time.time() - _ts < 86400:
                    return True
        except Exception:  
            pass
        if who and who == getattr(self, "send_name", ""):
            return True
        if who and who == getattr(self, "target", ""):
            return True
        return False

    def _chat_rate_ok(self, who: str) -> tuple[bool, str]:
        """单会话每小时上限（按 messages 的出站记录数）。"""
        cid = self._wxid_of(who) or who
        if not cid or not self.store or self.per_chat_max <= 0:
            return True, ""
        try:
            with self.store._lock:
                r = self.store.conn.execute(
                    "SELECT COUNT(DISTINCT COALESCE(NULLIF(batch_id,''), msg_key)) n"
                    " FROM messages WHERE chat_id=? AND direction='out'"
                    " AND dup_of IS NULL AND ts>=?",
                    (cid, int(time.time()) - 3600)).fetchone()
            n = int(r["n"] or 0)
            if n >= self.per_chat_max:
                return False, f"单会话已达每小时上限 {self.per_chat_max}"
        except Exception:  
            pass
        return True, ""

    def _rate_limit_ok(self) -> tuple[bool, str]:
        with self._rate_lock:
            now = time.time()
            
            self._sent_window = [t for t in self._sent_window if now - t < 3600]
            if len(self._sent_window) >= self.max_per_hour:
                return False, f"已达每小时上限 {self.max_per_hour}"
            if self.min_interval and (now - self._last_sent) < self.min_interval:
                return False, f"间隔不足（{now - self._last_sent:.1f}s < {self.min_interval}s）"
            return True, ""

    def _precheck_ok(self, who: str) -> bool:
        if self.pre_send_check is None:
            return True
        try:
            if self.pre_send_check():
                return True
        except Exception:  
            LOG.warning("⛔ 暂停检查异常，按未通过处理 → %s", who)
            return False
        LOG.warning("⛔ 提交前复核未通过，取消发送 → %s", who)
        return False

    @staticmethod
    def _window_ready(gui) -> bool:
        """窗口最小化/不可见时不硬发（G5 的最小可用版）。"""
        try:
            import ctypes
            hwnd = int(getattr(gui, "hwnd", 0) or 0)
            if not hwnd:
                win = getattr(gui, "win", None)
                hwnd = int(getattr(win, "hwnd", 0) or 0)
            if not hwnd:
                return True
            u = ctypes.windll.user32
            return bool(u.IsWindowVisible(hwnd)) and not bool(u.IsIconic(hwnd))
        except Exception:  
            return True

    def _load_throttle(self) -> None:
        try:
            import json
            with open(self._throttle_path, encoding="utf-8") as f:
                d = json.load(f)
            now = time.time()
            self._last_sent = float(d.get("last_sent") or 0)
            if self._last_sent > now + 60:
                self._last_sent = 0.0          
            self._sent_window = [float(x) for x in (d.get("window") or [])
                                 if now - float(x) < 3600]
        except Exception:  
            self._last_sent = 0.0
            self._sent_window = []

    def _save_throttle(self) -> None:
        try:
            import json
            with self._rate_lock:
                data = {"last_sent": self._last_sent,
                        "window": self._sent_window[-200:]}
            tmp = self._throttle_path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(data, f)
            os.replace(tmp, self._throttle_path)
        except Exception as e:  
            LOG.debug("节流状态落盘失败: %r", e)

    def _mark_sent(self) -> None:
        """记录一次成功发送时刻（★ v2.3.1：加锁，原跨线程裸写）。"""
        lock = getattr(self, "_rate_lock", None)
        if lock is None:          
            return
        with lock:
            self._last_sent = time.time()
            self._sent_window.append(self._last_sent)
        self._save_throttle()


    
    def _guard_text(self, text: str, who: str) -> tuple[str, str]:
        """★ v2.6.0（D8）：外发前扫描敏感凭据。

        只拦软件/代码层面的密钥与凭据；身份证/银行卡/手机号放行（用户规则）。
        返回 (处理后文本, 命中的拦截规则ID)；规则ID 非空表示**已拦截**。
        """
        from bridge import outbound_guard
        
        
        
        
        _leak = outbound_guard.tech_leak(text)
        if _leak and getattr(self, "store", None):
            try:
                self.store.audit("tech_word_seen", "%s | %s" % (_leak, str(who)[:40]))
            except Exception:  
                pass
        cfg = ((getattr(self, "cfg", None) or {}).get("safety", {}) or {}).get(
            "outbound_guard", {}) or {}
        res = outbound_guard.scan(text, cfg)
        act, rule = res.get("action"), res.get("rule") or ""
        store = getattr(self, "store", None)
        if act == "pass":
            if rule:
                try:
                    store and store.audit(
                        "outbound_audit", f"rule={rule} len={len(text or '')} to={who}")
                except Exception:  
                    pass
            return text, ""
        if act == "mask":
            try:
                store and store.audit(
                    "outbound_masked", f"rule={rule} len={len(text or '')} to={who}")
            except Exception:  
                pass
            LOG.warning("🛡 外发内容已打码（规则=%s）", rule)
            return res.get("clean") or text, ""
        
        try:
            store and store.audit(
                "outbound_blocked", f"rule={rule} len={len(text or '')} to={who}")
        except Exception:  
            pass
        LOG.warning("🛡 外发内容被拦截（规则=%s，长度=%d）", rule, len(text or ""))
        self._notify_blocked(who, rule)
        return "", rule

    def _notify_blocked(self, who: str, rule: str) -> None:
        """告知用户"有条内容被拦了"（同规则 60 秒内只提示一次，不泄露原文）。"""
        key = f"{who}|{rule}"
        now = time.time()
        notices = getattr(self, "_last_block_notice", None)
        if notices is None:
            notices = self._last_block_notice = {}
        if now - notices.get(key, 0) < 60:
            return
        notices[key] = now
        msg = (f"⚠️ 有条要发的内容我拦下了（命中：{rule}）。"
               f"看着像密钥/凭据，安全起见我不外发。"
               f"如果是误拦，跟我说一声，我把它加进例外。")
        try:
            self.send_system(msg, to_name=who, urgent=True)
        except Exception as e:  
            LOG.debug("拦截提示发送失败: %r", e)

    
    
    
    _RECENT_SENT: dict = {}
    _DEDUP_SECONDS = 180

    def _stable_key(self, name_or_id: str) -> str:
        """把显示名/微信号统一成同一个稳定标识（2026-12-09 事故根治）。

        事故：同一个人先用显示名、后用微信号各发一次，
        去重键取的是传入字符串 → 两次键不同 → 绕过 180 秒去重 → 对方收到两条。
        """
        raw = str(name_or_id or "").strip()
        if not raw:
            return ""
        try:
            for nm, wid in (getattr(self, "contact_ids", {}) or {}).items():
                if raw in (str(nm), str(wid)):
                    return str(wid or nm)
        except Exception:  
            pass
        return raw

    _PACE_LAST: dict = {}
    _PACE_LOG: list = []

    def _retry_key(self, who: str, text: str) -> str:
        """重排键必须**对同一条内容稳定**。

        2026-12-10 20:1x 实测：失败重排用 `retry:{who}:{毫秒}`，每次重试都是**新的
        msg_id** → 队列里越堆越多；微信窗口不可枚举的 3 分钟里排出 37 行，
        每轮再各自失败再各自排一行（无退避、无去重）。
        改成 `retry:{chat}:{内容哈希}`：同一条内容重复失败只 UPDATE 同一行，
        attempts 递增、next_try_at 退避，队列不会膨胀。
        """
        import hashlib as _h
        _cid = self._stable_key(str(who or ""))
        _h16 = _h.sha1(str(text or "").encode()).hexdigest()[:16]
        return f"retry:{_cid}:{_h16}"

    def _send_pace(self, chat_id: str) -> float:
        """全局发送节流（2026-12-09 P0-04）：真人节奏优先，宁慢不弹窗。返回需等待秒数。"""
        try:
            lim = ((getattr(self, "cfg", None) or {}).get("wechat") or {}).get("send_limits") or {}
            gap = float(lim.get("min_seconds_between_sends") or 8)
            per_min = int(lim.get("max_sends_per_minute") or 6)
        except Exception:  
            gap, per_min = 8.0, 6
        now = time.time()
        key = self._stable_key(str(chat_id or "")) if hasattr(self, "_stable_key") else str(chat_id)
        wait = 0.0
        last = self._PACE_LAST.get(key)
        if last and now - last < gap:
            wait = max(wait, gap - (now - last))
        recent = [x for x in self._PACE_LOG if now - x < 60]
        if len(recent) >= per_min:
            wait = max(wait, 60 - (now - min(recent)))
        if getattr(self, "_unverified_until", 0) > now:
            wait = max(wait, self._unverified_until - now)
        self._PACE_LAST[key] = now + wait
        self._PACE_LOG.append(now + wait)
        self._PACE_LOG[:] = self._PACE_LOG[-200:]
        return wait

    def _apply_persona_style(self, text: str, to_name: str) -> str:
        """发送前按目标人格的硬性输出习惯整形（2026-12-09）。

        事故：脚本直连 sender 发确认消息，绕过 brain.reply，于是 real_me（真实我）
        "不用标点、短句"的规则没生效，发出带标点的书面语。
        现在任何发送路径都过一次人格整形；拿不到人格就原样返回。
        """
        t = str(text or "")
        if not t.strip():
            return t
        try:
            import yaml as _y
            from bridge.reader import load_config as _lc
            cfg = getattr(self, "cfg", None) or {}
            wid = self._stable_key(str(to_name or ""))
            binds = ((cfg.get("persona") or {}).get("bindings") or {}) if isinstance(cfg, dict) else {}
            prof_name = str(binds.get(wid) or binds.get(str(to_name)) or "")
            if "real_me" not in prof_name:
                return t
            from bridge.brain import _apply_profile_style
            
            profiles = (cfg.get("persona") or {}).get("profiles") or {}
            prof = profiles.get(prof_name) or {}
            if not prof:
                return t
            return _apply_profile_style(t, prof) or t
        except Exception:  
            return t

    def _dedup_hit(self, chat_id: str, text: str) -> bool:
        """检查是否在 180 秒去重窗口内（**只读**，不占位）。

        2026-12-10 全量审核：原实现"先占位再发送"，一旦本次发送被限流/被闸门拦下，
        180 秒内的真实重试会被判成重复而静默丢弃（消息没发，库里却记成已发）。
        现在拆成 check / mark 两步：只有真正发出去才占位。
        """
        import hashlib as _h
        _h16 = _h.sha1(str(text or "").encode()).hexdigest()[:16]
        now = time.time()
        for key in (("%s|%s" % (self._stable_key(chat_id), _h16)), ("*|%s" % _h16)):
            last = self._RECENT_SENT.get(key)
            if last and now - last < self._DEDUP_SECONDS:
                return True
        return False

    def _dedup_mark(self, chat_id: str, text: str) -> None:
        import hashlib as _h
        _h16 = _h.sha1(str(text or "").encode()).hexdigest()[:16]
        now = time.time()
        for key in (("%s|%s" % (self._stable_key(chat_id), _h16)), ("*|%s" % _h16)):
            self._RECENT_SENT[key] = now
        if len(self._RECENT_SENT) > 256:
            self._RECENT_SENT.pop(next(iter(self._RECENT_SENT)), None)

    
    _RECEIPT_TTL = 900

    def _new_send_id(self, who: str, prefix: str = "out") -> str:
        cid = self._stable_key(self._wxid_of(str(who or "")) or str(who or "")) or "send"
        return f"{cid}:{prefix}:{int(time.time() * 1000)}:{uuid4().hex[:6]}"

    def _ensure_ctx(self, ctx, who: str, text: str, explicit_send_id=None,
                    batch_id=None) -> dict:
        if isinstance(ctx, dict):
            return ctx
        sid = str(explicit_send_id or "").strip()
        return {
            "send_id": sid or self._new_send_id(who, "out"),
            "explicit": bool(sid),
            "text": str(text or ""),
            "who": str(who or ""),
            "batch_id": str(batch_id or ""),
            "segments": [], "recorded": 0, "held": [],
            "dedup_checked": False, "dedup_done": False,
            "failure_audited": False,
        }

    def _ctx_chat_id(self, who: str) -> str:
        try:
            cid = self._wxid_of(str(who or "")) or getattr(self, "_last_chat_id", "") or ""
        except Exception:  
            cid = ""
        if not cid:
            cid = str(who or "")
        try:
            return self._stable_key(cid) or cid
        except Exception:  
            return cid

    def _ctx_origin(self, chat_id: str) -> dict | None:
        try:
            from bridge.store import current_processing_origin
            got = current_processing_origin(chat_id)
            if got:
                return dict(got)
        except Exception:  
            pass
        return None

    def _ctx_dedup_hit(self, ctx: dict, who: str, text: str) -> bool:
        if ctx.get("dedup_checked"):
            return False
        ctx["dedup_checked"] = True
        if ctx.get("explicit"):
            sid = str(ctx.get("send_id") or "")
            last = self._RECENT_SENT.get(("sid", sid))
            if last and time.time() - last < self._DEDUP_SECONDS:
                ctx["stored_state"] = "sent"
                return True
            st = getattr(self, "store", None)
            if st is not None and hasattr(st, "send_terminal_state"):
                try:
                    state = str(st.send_terminal_state(sid) or "")
                except Exception:  
                    state = ""
                if state in ("sent", "unknown", "draft-left", "partial"):
                    ctx["stored_state"] = state
                    return True
            return False
        if bool(self._dedup_hit(str(who or ""), text)):
            ctx["stored_state"] = "sent"
            return True
        return False

    @staticmethod
    def _ctx_cached_result(ctx: dict) -> dict:
        state = str(ctx.get("stored_state") or "")
        if state == "sent":
            return {"ok": True, "deduped": True, "reason": "duplicate-send-id",
                    "send_id": ctx.get("send_id")}
        return {"ok": False, "deduped": True,
                "unknown": state in ("unknown", "draft-left"),
                "reason": "already-%s" % (state or "terminal"),
                "send_id": ctx.get("send_id")}

    def _mark_ctx_dedup(self, ctx: dict, chat_key: str, text: str) -> None:
        if ctx.get("dedup_done"):
            return
        ctx["dedup_done"] = True
        try:
            if ctx.get("explicit"):
                self._RECENT_SENT[("sid", str(ctx.get("send_id") or ""))] = time.time()
            elif hasattr(self, "_dedup_mark"):
                self._dedup_mark(chat_key, text)
        except Exception:  
            pass

    def _push_receipt(self, ctx: dict, chat_id: str, content: str) -> None:
        # R17：显式 send_id 也登记回执，避免 loop/提醒/主动记账端各自探测失败后重复写 messages
        try:
            now = time.time()
            with self._receipt_lock:
                self._receipts[:] = [r for r in self._receipts
                                     if now - float(r.get("ts") or 0) < self._RECEIPT_TTL]
                self._receipts.append({"chat_id": str(chat_id or ""),
                                       "content": str(content or ""),
                                       "ts": now, "consumed": False})
                if len(self._receipts) > 256:
                    self._receipts = self._receipts[-256:]
        except Exception:  
            pass

    def consume_confirmed_receipt(self, chat_id: str, content: str) -> bool:
        """_record_out 兼容入口：本次发送已由 Store 确认记账则只消费回执。"""
        now = time.time()
        cid, txt = str(chat_id or ""), str(content or "")
        with self._receipt_lock:
            self._receipts[:] = [r for r in self._receipts
                                 if now - float(r.get("ts") or 0) < self._RECEIPT_TTL]
            for r in self._receipts:
                if (not r.get("consumed") and r.get("chat_id") == cid
                        and r.get("content") == txt):
                    r["consumed"] = True
                    return True
        return False

    def _confirm_segment(self, ctx: dict, seq: int, text: str, who: str,
                         *, single: bool = False) -> dict | None:
        st = getattr(self, "store", None)
        if st is None or not hasattr(st, "confirm_send_segment"):
            return None
        cid = self._ctx_chat_id(who)
        if not cid:
            return None
        sid = str(ctx.get("send_id") or "")
        key = send_segment_key(sid, seq, single=single)
        try:
            out = st.confirm_send_segment(
                send_id=sid, seq=int(seq), msg_key=key, chat_id=cid,
                content=str(text or ""), batch_id=(ctx.get("batch_id") or None),
                origin=self._ctx_origin(cid),
                queue_id=int(ctx.get("queue_id") or DIRECT_QUEUE_ID))
        except Exception as exc:  
            LOG.warning("分段确认失败 send_id=%s seq=%s: %r", sid, seq, exc)
            return None
        if out.get("state") == "sent":
            item = {"seq": int(seq), "msg_key": key, "text": str(text or ""),
                    "chat_id": cid, "state": "sent",
                    "recorded": bool(out.get("recorded")),
                    "message_row_id": int(out.get("message_row_id") or 0)}
            ctx.setdefault("segments", []).append(item)
            ctx["recorded"] = int(ctx.get("recorded") or 0) + 1
            self._push_receipt(ctx, cid, str(text or ""))
            return item
        return None

    def _hold_segment(self, ctx: dict, seq: int, text: str, who: str,
                      reason: str, *, single: bool = False,
                      state: str | None = None) -> None:
        st = getattr(self, "store", None)
        sid = str(ctx.get("send_id") or "")
        cid = self._ctx_chat_id(who)
        if "draft-left" in str(reason or "") or state == "draft-left":
            state_name = "draft-left"
        else:
            state_name = str(state or "unknown")
        key = send_segment_key(sid, seq, single=single)
        ctx.setdefault("held", []).append({"seq": int(seq), "text": str(text or ""),
                                           "state": state_name, "msg_key": key})
        if st is None or not hasattr(st, "hold_send_segment") or not cid:
            return
        try:
            st.hold_send_segment(send_id=sid, seq=int(seq),
                                 msg_key=key,
                                 chat_id=cid, content=str(text or ""),
                                 state=state_name, reason=str(reason or ""),
                                 queue_id=int(ctx.get("queue_id") or DIRECT_QUEUE_ID))
            if hasattr(st, "audit"):
                st.audit("send_review_hold",
                         f"{key} state={state_name} reason={str(reason or '')[:100]}")
        except Exception as exc:  
            LOG.warning("人工终态写入失败 send_id=%s seq=%s: %r", sid, seq, exc)

    def _privacy_block(self) -> dict | None:
        """真实发送前统一核对内置隐私说明版本与有效确认记录；任何异常 fail closed。"""
        if bool(getattr(self, "dry_run", False)):
            return None
        try:
            from bridge import privacy
            ver = privacy.current_version(self.cfg)
            if privacy.consent_ok(self.cfg):
                return None
            try:
                if self.store:
                    self.store.audit("privacy_consent_required", f"doc_version={ver}")
            except Exception:
                pass
            return {"ok": False, "blocked": True, "reason": "privacy_consent_required",
                    "privacy_doc_version": ver}
        except Exception as exc:
            try:
                if self.store:
                    self.store.audit("privacy_consent_required",
                                     f"doc_version=? error={type(exc).__name__}")
            except Exception:
                pass
            return {"ok": False, "blocked": True, "reason": "privacy_consent_required",
                    "privacy_doc_version": "", "error": type(exc).__name__}

    def _finish_text_ok(self, ctx: dict, text: str, who: str, res: dict) -> dict:
        res = dict(res or {})
        res.setdefault("sent_text", str(text or ""))
        if not res.get("dry_run") and not res.get("deduped"):
            self._confirm_segment(ctx, 0, text, who, single=True)
        return res

    def _finish_text_failure(self, ctx: dict, text: str, who: str, res: dict) -> dict:
        res = dict(res or {})
        if (res.get("unknown") or res.get("presubmit_blocked") or res.get("review")
                or res.get("hold_state")) and not res.get("dry_run"):
            self._hold_segment(ctx, 0, text, who,
                               str(res.get("reason") or "unknown"), single=True,
                               state=res.get("hold_state"))
        return res

    def _confirm_outbox_seg(self, row: dict, origin: dict, key: str, gseq: int,
                            cid: str, text: str) -> int:
        st = getattr(self, "store", None)
        if st is None or not hasattr(st, "confirm_send_segment"):
            return 0
        try:
            out = st.confirm_send_segment(
                send_id=str(origin.get("send_id") or row.get("msg_id") or ""),
                seq=int(gseq), msg_key=str(key), chat_id=str(cid),
                content=str(text or ""), batch_id=origin.get("round_id"),
                origin=origin if origin.get("profile") else None,
                queue_id=int(row.get("id") or 0))
            if out.get("state") in ("sent", "sending"):
                return int(out.get("message_row_id") or 0)
        except Exception as exc:  
            LOG.warning("补发分段确认失败 queue=%s key=%s: %r", row.get("id"), key, exc)
        return 0


    def _resolve_target(self, to_name: str) -> str:
        """把显示名解析成 wxid（2026-12-08 实测：显示名末尾带生僻字符时，
        WeChat 搜索匹配不到——键鼠走完却回执 unknown，消息根本没发出）。
        能解析就用 wxid，解析不到原样返回（群 chatroom 等本来就能直接搜）。
        """
        name = str(to_name or "").strip()
        if not name or name.endswith("@chatroom") or name.startswith("wxid_"):
            return name
        try:
            w = (self.cfg.get("wechat") or {})
            for c in (w.get("contacts") or []):
                if str(c.get("wxid") or "").strip() == name and c.get("name"):
                    return str(c["name"])
        except Exception:  
            pass
        return name

    def send_text(self, text: str, *, to_name: str | None = None,
                  urgent: bool = False, requeue: bool = True,
                  _no_bubble: bool = False, _no_truncate: bool = False,
                  _send_ctx: dict | None = None, _send_id: str | None = None,
                  _batch_id: str | None = None) -> dict:
        # R16：微信异常 halt 后立即停发（零提交；不排重试）
        try:
            from bridge import wechat_gate as _wg
            if _wg.is_halted():
                return {"ok": False, "blocked": True, "reason": "wechat_down_halt",
                        "presubmit_blocked": True, "review": True, "hold_state": "blocked",
                        "submitted": False}
        except Exception:
            pass
        
        
        to_name = self._resolve_target(to_name) if to_name else to_name
        who0 = to_name or self.send_name
        ctx = self._ensure_ctx(_send_ctx, who0, text, _send_id, _batch_id)
        if _send_id and not ctx.get("explicit"):
            ctx["send_id"], ctx["explicit"] = str(_send_id), True
        if not bool(getattr(self, "dry_run", False)) and not _no_bubble:
            _chat_key = str(to_name or "")
            try:
                _w = self._send_pace(_chat_key) if hasattr(self, "_send_pace") else 0.0
                if _w > 0:
                    LOG.info("⏳ 发送节流：等待 %.1fs → %s", _w, _chat_key)
                    time.sleep(min(_w, 30.0))
            except Exception as _te:  
                LOG.debug("节流失败（放行）: %r", _te)
            if hasattr(self, "_apply_persona_style"):
                text = self._apply_persona_style(text, _chat_key)
            ctx["text"] = str(text or "")
            if self._ctx_dedup_hit(ctx, _chat_key, text):
                LOG.warning("⏭ 同文 180 秒内已发过，跳过重复发送 → %s", _chat_key)
                return self._ctx_cached_result(ctx)
        if ((text or "").strip() and "\n" in str(text).strip()
                and self.bubbles_enabled and not _no_bubble):
            
            return self.send_bubbles(text, to_name=to_name, urgent=urgent,
                                     requeue=requeue, _send_ctx=ctx)
        """发送一条文本。

        urgent=True：**绕过"两条间隔≥3s"的限流**（但每小时上限仍生效）。
        用于系统关键消息——高危确认提示曾因跟在正常回复后面、撞上限流被
        **静默丢弃**，导致用户根本看不到"请回复确认"（实测缺陷，2026-10-17）。
        """
        text = _strip_chat_timestamps(text or "")
        who = to_name or self.send_name
        if not text:
            return {"ok": False, "reason": "空消息"}
        _blk = self._privacy_block()
        if _blk:
            return _blk
        
        text, blocked = self._guard_text(text, who)
        if blocked:
            return {"ok": False, "blocked": True, "reason": f"outbound_blocked:{blocked}"}
        if not self._known_recipient(who):
            if self.store:
                self.store.audit("send_unknown_recipient", who[:80])
            return {"ok": False, "reason": f"unknown-recipient:{who}"}
        if len(text) > 1200 and _no_truncate:
            
            
            return {"ok": False, "reason": "fallback-text-over-limit",
                    "length": len(text)}
        if len(text) > 1200:
            
            
            try:
                if self.store:
                    self.store.audit("outbound_truncated", f"to={who} len={len(text)}")
            except Exception:  
                pass
            LOG.warning("✂️ 外发文本超过 1200 字（%d），按上限截断", len(text))
            text = text[:1200] + "…"

        _cok, _cwhy = self._chat_rate_ok(who)
        if not _cok:
            LOG.warning("限流拦截：%s", _cwhy)
            if self.store:
                self.store.audit("send_blocked_chat", _cwhy)
            return {"ok": False, "reason": _cwhy}
        ok, why = self._rate_limit_ok()
        if not ok:
            if urgent and "每小时" not in why:
                LOG.info("⏱ 紧急消息绕过间隔限制（%s）", why)
            else:
                LOG.warning("限流拦截：%s", why)
                if self.store:
                    self.store.audit("send_blocked", why)
                return {"ok": False, "reason": why}

        if self.dry_run:
            LOG.info("🧪 [DRY-RUN] 拟发送 → %s: %s", self.target, text[:120])
            if self.store:
                self.store.audit("send_dryrun", text[:300])
            self._mark_sent()
            return {"ok": True, "dry_run": True}

        try:
            t0 = time.time()
            
            
            
            
            
            
            _channel = self._send_channel_mode()
            _allow_mem = bool((self.cfg.get("wechat") or {}).get("allow_memory_write", False))
            _legacy = self._legacy_uia_allowed()
            _td = type(getattr(self, "input", None)).__module__.startswith("unittest.mock")
            if _channel in ("auto", "keymouse") and not _td:
                try:
                    from bridge import keymouse_switch as _km
                    self.humanizer.send_pause()
                    _r = _km.deliver(self, who, text, chat_id=self._wxid_of(who))
                    if _r.get("ok"):
                        self._mark_sent()
                        self._stats_tick("keymouse", True)
                        if self.store:
                            self.store.audit("sent", f"to={who} [keymouse] {text[:200]}")
                        LOG.info("📤 已发送[纯键鼠] → %s: %s （发送 %.1fs）",
                                 who, text[:120], time.time() - t0)
                        return self._finish_text_ok(ctx, text, who,
                                                    {"ok": True, "dry_run": False})
                    if _r.get("unknown"):
                        _reason = str(_r.get("reason"))
                        if self.store:
                            try:
                                _cool = float(((self.cfg.get("wechat") or {}).get("send_limits") or {})
                                              .get("cooldown_after_unverified") or 120)
                                self._unverified_until = time.time() + _cool
                            except Exception:  
                                pass
                            self.store.audit("send_unverified",
                                             f"to={who} {_reason[:60]}")
                            if "draft-left" in _reason:
                                self.store.audit("send_draft_left_manual",
                                                 f"to={who} send_id={ctx.get('send_id')} {_reason[:60]}")
                        LOG.warning("❓ 键鼠已操作但回验不到 → %s（不重试，避免双发）", who)
                        return self._finish_text_failure(
                            ctx, text, who,
                            {"ok": False, "unknown": True, "reason": _reason,
                             "review": bool(_r.get("review")),
                             "hold_state": _r.get("hold_state") or (
                                 "draft-left" if "draft-left" in _reason else "unknown"),
                             "submitted": bool(_r.get("submitted", False)), "phase": _r.get("phase", "")})
                    if _r.get("presubmit_blocked") or _r.get("review") or _r.get("hold_state"):
                        _reason = str(_r.get("reason") or "presubmit:unverified")
                        if self.store:
                            self.store.audit("send_presubmit_blocked", f"to={who} {_reason[:80]}")
                        LOG.warning("⛔ 提交前校验未通过（%s）→ 零提交，转人工核对", _reason[:60])
                        return self._finish_text_failure(
                            ctx, text, who,
                            {"ok": False, "blocked": True, "presubmit_blocked": True,
                             "review": True, "hold_state": _r.get("hold_state") or "blocked",
                             "reason": _reason, "submitted": False,
                             "phase": str(_r.get("phase") or "presubmit"),
                             "target_check": _r.get("target_check")})
                    if _channel == "keymouse" or not _legacy:
                        _why0 = str(_r.get("reason") or "")
                        
                        
                        
                        if _why0.startswith(("defer:", "fallback:", "window-not-found")):
                            LOG.warning("纯键鼠提交前受阻（%s）→ 延后重排，不丢消息", _why0[:40])
                            if self.store and requeue:
                                try:
                                    _cid_q = self._wxid_of(who)
                                    _qkw = ({"send_id": ctx["send_id"], "segment_offset": 0}
                                            if ctx.get("explicit") else {})
                                    _qid = (f"{ctx['send_id']}:retry" if ctx.get("explicit")
                                            else self._retry_key(who, text))
                                    self.store.queue_outbox(
                                        _qid, who, text,
                                        delay=(5 if _why0.startswith("defer:") else 30),
                                        error=_why0, chat_id=_cid_q,
                                        origin=self._retry_origin(_cid_q),
                                        ttl=1800, **_qkw)
                                    self.store.audit("send_requeued_busy", f"to={who} {_why0[:60]}")
                                except Exception as e:  
                                    LOG.warning("延后重排失败: %r", e)
                            return {"ok": False, "reason": _why0, "deferred": True}
                        if self.store:
                            self.store.audit("send_keymouse_failed",
                                             f"to={who} {_why0[:60]}")
                        LOG.warning("纯键鼠未成功（%s），且禁止内存写入 → 本次不发", _why0[:40])
                        return {"ok": False, "reason": _why0, "blocked": True}
                    _why = str(_r.get("reason") or "")
                    if _why.startswith("fallback:"):
                        LOG.warning("纯键鼠提交前失败（%s）→ 重新入队，不丢消息", _why[:40])
                        if self.store and requeue:
                            try:
                                _cid_q = self._wxid_of(who)
                                _qkw = ({"send_id": ctx["send_id"], "segment_offset": 0}
                                        if ctx.get("explicit") else {})
                                _qid = (f"{ctx['send_id']}:retry" if ctx.get("explicit")
                                        else self._retry_key(who, text))
                                self.store.queue_outbox(
                                    _qid, who, text,
                                    delay=30, error=_why, chat_id=_cid_q,
                                    origin=self._retry_origin(_cid_q),
                                    ttl=1800, **_qkw)
                                self.store.audit("send_retry_scheduled", f"to={who} {_why[:60]}")
                            except Exception as e:  
                                LOG.warning("重新入队失败: %r", e)
                        return {"ok": False, "reason": _why, "deferred": True}
                    LOG.info("纯键鼠未成功（%s），落 UIA 兜底", _why[:40])
                except Exception as e:  
                    
                    LOG.warning("纯键鼠通道异常 → 转待核对（不落 UIA/不重排）: %r", e)
                    return self._finish_text_failure(ctx, text, who, {
                        "ok": False, "unknown": True, "review": True, "hold_state": "unknown",
                        "reason": "keymouse:exception:" + type(e).__name__,
                        "phase": "unknown", "submitted": False})

            
            
            
            if _channel == "uia" and not _legacy:
                if self.store:
                    self.store.audit("send_channel_strict", f"to={who} uia 未获内存写入授权")
                return {"ok": False, "blocked": True, "reason": "uia_requires_allow_memory_write"}
            if not _legacy:
                if self.store:
                    self.store.audit("send_channel_strict", f"to={who} 未授权旧通道，不切换")
                return {"ok": False, "blocked": True, "reason": "legacy_channel_not_allowed"}
            if (getattr(self, "input", None) and self.input.enabled and _legacy):
                if not self._precheck_ok(who):
                    return {"ok": False, "reason": "precheck-blocked"}
                if not self._legacy_target_ok(who):
                    return {"ok": False, "blocked": True, "reason": "legacy_target_not_authorized"}
                from bridge import keymouse_switch as _km
                _ab = _km.verify_account_binding(self)
                if not _ab.get("ok"):
                    _why_ab = str(_ab.get("reason") or "account_binding:unavailable")
                    if self.store:
                        self.store.audit("send_account_binding_blocked",
                                         f"{who[:24]} {_ab.get('binding_check')}")
                    return self._finish_text_failure(ctx, text, who, {
                        "ok": False, "blocked": True, "presubmit_blocked": True,
                        "review": True, "hold_state": "blocked", "reason": _why_ab,
                        "target_check": str(_ab.get("binding_check") or "account_unavailable"),
                        "phase": "presubmit", "submitted": False})
                with Sender._gui_lock:
                    try:
                        gui0 = self._get_gui()
                        
                        
                        already = False
                        try:
                            uia = gui0._get_uia()
                            if uia is not None:
                                already = (uia.current_chat() == who)
                        except Exception:  
                            already = False
                        if not already:
                            
                            if not gui0.open_chat(who):
                                return {"ok": False, "reason": "defer:chat-switch-unconfirmed"}
                            try:
                                _u = gui0._get_uia()
                                if _u is not None and _u.current_chat() != who:
                                    return {"ok": False,
                                            "reason": "defer:chat-switch-unconfirmed"}
                            except Exception:  
                                return {"ok": False, "reason": "defer:chat-verify-failed"}
                    except Exception as e:  
                        LOG.warning("input 切会话失败，转 guia 兜底: %r", e)
                    else:
                        if not self._precheck_ok(who):
                            return {"ok": False, "reason": "precheck-blocked"}
                        self.humanizer.send_pause()
                        r = self.input.deliver(text, chat_id=self._wxid_of(who), to_name=who,
                                               requeue=requeue, before_submit=lambda: self._submit_allowed(who))
                        if (r.get("unknown") or r.get("presubmit_blocked") or r.get("review")
                                or r.get("hold_state")):
                            return self._finish_text_failure(ctx, text, who, r)
                        if r.get("blocked"):
                            return r
                        if r.get("ok"):
                            self._mark_sent()
                            if not r.get("dry_run"):
                                self._stats_tick("keymouse", True)
                            if self.store:
                                self.store.audit("sent", f"to={who} [input] {text[:200]}")
                            LOG.info("📤 已发送[键鼠] → %s: %s （发送 %.1fs）",
                                     who, text[:120], time.time() - t0)
                            return self._finish_text_ok(
                                ctx, text, who,
                                {"ok": True, "dry_run": bool(r.get("dry_run"))})
                        reason = str(r.get("reason", ""))
                        
                        
                        
                        
                        if reason.startswith("defer:"):
                            LOG.info("⏸ 用户忙碌，本次发送推迟（不落 guia）：%s", reason)
                            if self.store and requeue:
                                self.store.audit("send_deferred_user_busy",
                                                 f"to={who} {reason} {text[:60]}")
                                try:
                                    _cid_d = self._wxid_of(who)
                                    if ctx.get("explicit"):
                                        self.store.queue_outbox(
                                            f"{ctx['send_id']}:retry", who, text,
                                            delay=5, error=reason, chat_id=_cid_d,
                                            origin=self._retry_origin(_cid_d),
                                            send_id=ctx["send_id"], segment_offset=0)
                                    else:
                                        self.store.queue_outbox(
                                            f"defer:{who}:{int(time.time()*1000)}", who, text,
                                            delay=5, error=reason,
                                            chat_id=_cid_d)
                                except Exception:  
                                    pass
                            return {"ok": False, "reason": reason, "deferred": True}
                        
                        
                        if reason.startswith("queued:"):
                            LOG.warning("键鼠通道失败且已入队（%s），不再 guia 重发", reason[:40])
                            if self.store:
                                self.store.audit("send_queued", f"to={who} {text[:60]}")
                            return {"ok": False, "reason": reason, "queued": True}
                        self._stats_tick("keymouse", False)
                        LOG.warning("键鼠通道未成功（%s），转 guia 兜底", reason[:40])
            if not self._legacy_target_ok(who):
                return {"ok": False, "blocked": True, "reason": "legacy_target_not_authorized"}
            from bridge import keymouse_switch as _km
            _ab = _km.verify_account_binding(self)
            if not _ab.get("ok"):
                _why_ab = str(_ab.get("reason") or "account_binding:unavailable")
                if self.store:
                    self.store.audit("send_account_binding_blocked",
                                     f"{who[:24]} {_ab.get('binding_check')}")
                return self._finish_text_failure(ctx, text, who, {
                    "ok": False, "blocked": True, "presubmit_blocked": True,
                    "review": True, "hold_state": "blocked", "reason": _why_ab,
                    "target_check": str(_ab.get("binding_check") or "account_unavailable"),
                    "phase": "presubmit", "submitted": False})
            with Sender._gui_lock:                 
                gui = self._get_gui()
                t_init = time.time() - t0
                
                self.humanizer.send_pause()
                if not self._window_ready(gui):
                    LOG.warning("🪟 微信窗口最小化/不可见，暂不发送 → %s", who)
                    return {"ok": False, "reason": "precheck:window-hidden"}
                if self.pre_send_check is not None:
                    try:
                        if not self.pre_send_check():
                            LOG.warning("⛔ 提交前复核未通过，取消发送 → %s", who)
                            return {"ok": False, "reason": "precheck-blocked"}
                    except Exception:  
                        pass
                if not self._precheck_ok(who):
                    return {"ok": False, "reason": "precheck-blocked"}
                if not self._submit_allowed(who):
                    return {"ok": False, "blocked": True, "reason": "origin:submit-refused"}
                LOG.info("📮 提交流程开始 → %s: %s", who, text[:30])
                try:
                    _ret = gui.send_msg(text, who, verify=self.verify)
                    if hasattr(_ret, "is_success") and not _ret.is_success:
                        return {"ok": False,
                                "reason": f"gui-failed:{str(_ret.get('message'))[:80]}"}
                except Exception as e:  
                    LOG.warning("📮 提交阶段异常 → %s: %r（可能已发出，需回读确认）", who, e)
                    return self._finish_text_failure(
                        ctx, text, who,
                        {"ok": False, "unknown": True, "reason": f"submit-error:{e}"})
                LOG.info("📮 提交阶段返回 → %s（进入回读/记账）", who)
            self._stats_tick("uia", True)
            
            
            self._mark_sent()
            if self.store:
                self.store.audit("sent", f"to={who} {text[:200]}")
            LOG.info("📤 已发送 → %s: %s （准备 %.1fs + 发送 %.1fs）",
                     who, text[:120], t_init, time.time() - t0 - t_init)
            return self._finish_text_ok(ctx, text, who, {"ok": True})
        except Exception as e:  
            LOG.error("发送失败: %r", e)
            Sender._gui = None  
            if self.store:
                self.store.audit("send_error", repr(e))
            
            try:
                if self.store and requeue:
                    if ctx.get("explicit"):
                        requeue = self.store.queue_outbox(
                            f"{ctx['send_id']}:retry", who, text,
                            delay=self.retry_delay, error=type(e).__name__,
                            chat_id=self._wxid_of(who),
                            origin=self._retry_origin(self._wxid_of(who)),
                            send_id=ctx["send_id"], segment_offset=0)
                    else:
                        requeue = self.store.queue_outbox(
                            f"{who}:{int(time.time()*1000)}", who, text,
                            delay=self.retry_delay, error=type(e).__name__,
                            chat_id=self._wxid_of(who))
                    if requeue:
                        LOG.info("已入队重发，稍后自动重试（最多 %d 次）", self.max_retry)
                else:
                    requeue = False
            except Exception as e2:  
                requeue = False
                LOG.error("入队失败: %s", type(e2).__name__)
            return {"ok": False, "reason": repr(e), "requeued": requeue}

    
    def _call_send_text_once(self, text: str, *, to_name: str | None, urgent: bool,
                             requeue: bool, no_bubble: bool | None = None,
                             ctx: dict | None = None) -> dict:
        """按确定签名调用一次 send_text，绝不因调用期异常重试（CO-R10-005）。

        兼容旧签名/测试替身时仅预先剔除不支持的参数；调用体内部抛出的任何异常
        都视为结果未知并返回待核对结构，调用方据此持久化待核对且不二次入队。
        """
        import inspect as _inspect
        fn = self.send_text
        kwargs: dict = {}
        try:
            params = _inspect.signature(fn).parameters
            var_kw = any(p.kind == p.VAR_KEYWORD for p in params.values())
            if var_kw:
                supported = lambda n: True
            else:
                supported = lambda n: n in params
        except Exception:
            supported = lambda n: True
        if supported("to_name"):
            kwargs["to_name"] = to_name
        if supported("urgent"):
            kwargs["urgent"] = urgent
        if supported("requeue"):
            kwargs["requeue"] = requeue
        if no_bubble is not None and supported("_no_bubble"):
            kwargs["_no_bubble"] = no_bubble
        if ctx is not None and supported("_send_ctx"):
            kwargs["_send_ctx"] = ctx
        try:
            res = fn(text, **kwargs)
        except Exception as exc:
            return {"ok": False, "unknown": True, "review": True,
                    "hold_state": "unknown",
                    "reason": "send:exception:" + type(exc).__name__,
                    "phase": "unknown", "submitted": False,
                    "send_id": (ctx or {}).get("send_id", "")}
        if not isinstance(res, dict):
            return {"ok": False, "unknown": True, "review": True,
                    "hold_state": "unknown", "reason": "invalid-result"}
        return res

    def _fallback_single(self, text: str, to_name: str | None, urgent: bool,
                         _send_ctx: dict | None = None, requeue: bool = True) -> dict:
        """F-200/204/205/206：气泡不可表示时整条单发的唯一实现。

        sent_texts 只表示已确认送达；回退不重入拆分、不静默截断。
        """
        LOG.warning("气泡上限不可表示，整条单发: %s", str(text)[:120])
        res = self.send_text(text, to_name=to_name, urgent=urgent, requeue=requeue,
                             _no_truncate=True, _no_bubble=True, _send_ctx=_send_ctx)
        if res.get("ok") or res.get("dry_run"):
            res.setdefault("sent_texts", [str(text or "")])
        res.setdefault("parts", [str(text or "")])
        return res

    def send_bubbles(self, text: str, *, to_name: str | None = None,
                     urgent: bool = False, requeue: bool = True,
                     _send_ctx: dict | None = None,
                     _send_id: str | None = None,
                     _batch_id: str | None = None) -> dict:
        """按真人习惯发送：拆成多条依次发出，条间有短暂停顿。

        ⚠️ 关键：**整串只做一次限流检查**。
           否则第 2、3 条会被 min_interval_seconds 拦掉，等于没拆。
        """
        from bridge.bubbles import split_bubbles
        # R16：微信异常 halt 后立即停发（零提交；不排重试）
        try:
            from bridge import wechat_gate as _wg
            if _wg.is_halted():
                return {"ok": False, "blocked": True, "reason": "wechat_down_halt",
                        "presubmit_blocked": True, "review": True, "hold_state": "blocked",
                        "submitted": False}
        except Exception:
            pass
        who = to_name or self.send_name
        ctx = self._ensure_ctx(_send_ctx, who, text, _send_id, _batch_id)
        if _send_id and not ctx.get("explicit"):
            ctx["send_id"], ctx["explicit"] = str(_send_id), True
        ctx["who"] = str(who or "")
        _blk = self._privacy_block()
        if _blk:
            return _blk
        
        text, blocked = self._guard_text((text or "").strip(), who)
        if blocked:
            return {"ok": False, "blocked": True, "reason": f"outbound_blocked:{blocked}"}
        if not self._known_recipient(who):
            if self.store:
                self.store.audit("send_unknown_recipient", who[:80])
            return {"ok": False, "reason": f"unknown-recipient:{who}"}
        _bmax = (self.bubble_max_group
                 if str(self._wxid_of(who)).endswith("@chatroom") else self.bubble_max)
        try:
            parts = split_bubbles(text, enabled=self.bubbles_enabled,
                                  max_bubbles=_bmax,
                                  max_len=self.bubble_max_len)
        except Exception as _be:  
            if type(_be).__name__ == "BubbleLimitError":
                return self._fallback_single(text, to_name, urgent, _send_ctx=ctx,
                                             requeue=requeue)
            raise
        if len(parts) <= 1:
            t_one0 = time.time()
            _one = (parts[0] if parts else str(text or "").replace("\n", " ").strip())
            res = self._call_send_text_once(_one, to_name=to_name, urgent=urgent,
                                            requeue=requeue, no_bubble=True, ctx=ctx)
            if not (res.get("ok") or res.get("dry_run")):
                res = self._finish_text_failure(ctx, _one, who, res)
            if res.get("ok") or res.get("dry_run"):
                res["timings"] = [time.time()]
                res.setdefault("parts", [text])
                
                res["bubble_ms"] = [int((time.time() - t_one0) * 1000)]
                res["gap_ms"] = [0]
            return res

        _cok, _cwhy = self._chat_rate_ok(who)
        if not _cok:
            LOG.warning("限流拦截：%s", _cwhy)
            if self.store:
                self.store.audit("send_blocked_chat", _cwhy)
            return {"ok": False, "reason": _cwhy}
        
        
        if not bool(getattr(self, "dry_run", False)) and self._ctx_dedup_hit(ctx, str(who or ""), text):
            LOG.warning("⏭ 同文 180 秒内已发过（多气泡），跳过 → %s", who)
            return self._ctx_cached_result(ctx)
        ok, why = self._rate_limit_ok()
        if not ok:
            
            
            if urgent and "每小时" not in why:
                LOG.info("⏱ 紧急消息绕过间隔限制（%s）", why)
            else:
                LOG.warning("限流拦截：%s", why)
                if self.store:
                    self.store.audit("send_blocked", why)
                return {"ok": False, "reason": why}

        results = []
        timings: list[float] = []
        bubble_ms: list[int] = []   
        gap_ms: list[int] = []      
        for i, p in enumerate(parts):
            if i == 0:
                
                
                base = self.humanizer.reply_pause()
                need = self.humanizer.typing_time(
                    p, slow=True, safety=self.bubble_first_factor)
                extra = max(0.0, need - base)
                gap_ms.append(int(base * 1000))
                if extra > 0.05:
                    time.sleep(extra)
                    gap_ms[-1] = int((base + extra) * 1000)
            else:
                
                gap = self.humanizer.bubble_gap(
                    p, min_gap=self.bubble_min_gap, max_gap=self.bubble_max_gap)
                LOG.info("　… 等待 %.1fs（下一条 %d 字，按真人打字耗时计算）",
                         gap, len(p))
                gap_ms.append(int(gap * 1000))
                time.sleep(gap)
            t_b0 = time.time()
            r = self._deliver(p, who, mark_rate=False, requeue=False)
            bubble_ms.append(int((time.time() - t_b0) * 1000))
            results.append(r)
            if r.get("ok") and not r.get("dry_run"):
                
                self._confirm_segment(ctx, i, p, who, single=False)
            if r.get("unknown"):
                self._hold_segment(ctx, i, p, who,
                                   str(r.get("reason") or "unknown"), single=False,
                                   state=r.get("hold_state"))
                LOG.warning("❓ 第 %d 条送达未知，停止后续气泡（不重试，避免双发）", i + 1)
                break
            if r.get("presubmit_blocked") or r.get("review") or r.get("hold_state"):
                self._hold_segment(ctx, i, p, who, str(r.get("reason") or "blocked"),
                                   single=False, state=r.get("hold_state") or "blocked")
                LOG.warning("⛔ 第 %d 条目标/编辑区/焦点未确认 → 停止后续且不自动重放，转人工核对",
                            i + 1)
                break
            if not (r.get("ok") or r.get("dry_run")):
                
                
                
                
                
                _rest = list(parts[i + 1:])
                LOG.warning("⚠️ 第 %d 条未成功（%s），停止后续气泡以防跳句",
                            i + 1, str(r.get("reason"))[:50])
                _sent_before = sum(1 for _x in results[:-1]
                                   if _x.get("ok") and not _x.get("dry_run"))
                if not requeue and _sent_before > 0:
                    self._hold_segment(ctx, i, p, who, str(r.get("reason") or "partial"),
                                       single=False, state="unknown")
                    r["partial"] = True
                elif requeue and not (r.get("queued") or r.get("blocked")) and self.store:
                    try:
                        from bridge.store import current_processing_origin
                        cid = self._wxid_of(who) or ""
                        origin = current_processing_origin(cid) or {}
                        identity = ctx.get("send_id") or origin.get("round_id") or str(time.time_ns())
                        _qargs = (f"{identity}:bubble:{i + 1}", who,
                                  "\n".join([p] + _rest))
                        _qkw = dict(delay=(5 if str(r.get("reason") or "").startswith(
                            ("defer:", "window-hidden")) else 20),
                            error="bubble-partial-merge",
                                    chat_id=cid, sequence=i + 1)
                        try:
                            _queued_ok = self.store.queue_outbox(
                                *_qargs, send_id=ctx.get("send_id") or "",
                                segment_offset=i, **_qkw)
                        except TypeError:
                            _queued_ok = self.store.queue_outbox(*_qargs, **_qkw)
                        if _queued_ok:
                            r["queued"] = True
                            self.store.audit("send_bubbles_merged", f"failed={i + 1} count={len(_rest)+1}")
                    except Exception as e:  
                        LOG.warning("合并补发入队失败: %s", type(e).__name__)
                break
            if r.get("ok") or r.get("dry_run"):
                timings.append(time.time())

        
        ok_all = all(r.get("ok") or r.get("dry_run") for r in results)
        sent_n = sum(1 for r in results if r.get("ok") or r.get("dry_run"))
        _real_sent = sum(1 for r in results if r.get("ok") and not r.get("dry_run"))
        _partial = (not ok_all) and _real_sent > 0 and not any(
            r.get("dry_run") for r in results)
        if sent_n:
            self._mark_sent()
        
        sent_texts = [str(r.get("text") or p) for p, r in zip(parts, results)
                      if r.get("ok") and not r.get("dry_run")]
        
        deferred = any(r.get("deferred") for r in results)
        LOG.info("📤 连发 %d 条 → %s: %s", sent_n, who,
                 " ｜ ".join(p[:20] for p in parts))
        unknown = any(r.get("unknown") for r in results) or _partial
        
        
        
        first_reason = ""
        for r in results:
            if not (r.get("ok") or r.get("dry_run")) and r.get("reason"):
                first_reason = str(r["reason"])
                break
        if _partial:
            if not first_reason:
                first_reason = "partial:segment-failed"
            elif not first_reason.startswith("partial:"):
                first_reason = "partial:" + first_reason
        return {"ok": ok_all, "dry_run": results[0].get("dry_run", False),
                "reason": first_reason, "partial": _partial,
                "hold_state": "unknown" if _partial else "",
                "review": bool(_partial),
                "parts": parts, "sent": sent_n, "sent_texts": sent_texts,
                "timings": timings, "deferred": deferred, "unknown": unknown,
                "queued": any(r.get("queued") for r in results),
                "blocked": any(r.get("blocked") for r in results),
                "bubble_ms": bubble_ms, "gap_ms": gap_ms,
                "send_id": ctx.get("send_id"),
                "segments": list(ctx.get("segments") or []),
                "segments_recorded": bool(ctx.get("recorded"))}

    
    def send_system(self, text: str, *, to_name: str | None = None,
                    urgent: bool = False) -> dict:
        """系统消息（确认请求 / 任务结果 / 进度提示）专用。

        与聊天的区别：**拆条但不按"打字耗时"等待**，只用短停顿（1.2–2.2s）。
        原因：确认提示曾误走聊天连发通道，第二条按 21 字计算等了 **58 秒**
        才发出——用户等了一分钟没看到"请回复确认"。系统消息必须及时。
        """
        from bridge.bubbles import split_bubbles
        who = to_name or self.send_name
        ctx = self._ensure_ctx(None, who, text)
        ctx["who"] = str(who or "")
        _blk = self._privacy_block()
        if _blk:
            return _blk
        text, blocked = self._guard_text((text or "").strip(), who)
        if blocked:
            return {"ok": False, "blocked": True, "reason": f"outbound_blocked:{blocked}"}
        if not self._known_recipient(who):
            if self.store:
                self.store.audit("send_unknown_recipient", who[:80])
            return {"ok": False, "reason": f"unknown-recipient:{who}"}
        _bmax = (self.bubble_max_group
                 if str(self._wxid_of(who)).endswith("@chatroom") else self.bubble_max)
        try:
            parts = split_bubbles(text, enabled=self.bubbles_enabled,
                                  max_bubbles=_bmax,
                                  max_len=self.bubble_max_len)
        except Exception as _be:  
            if type(_be).__name__ == "BubbleLimitError":
                return self._fallback_single(text, to_name, urgent, _send_ctx=ctx)
            raise
        if len(parts) <= 1:
            res = self._call_send_text_once(text, to_name=to_name, urgent=urgent,
                                            requeue=True, ctx=ctx)
            if not (res.get("ok") or res.get("dry_run")):
                res = self._finish_text_failure(ctx, text, who, res)
            return res

        
        
        
        _cok, _cwhy = self._chat_rate_ok(who)
        if not _cok:
            LOG.warning("限流拦截：%s", _cwhy)
            if self.store:
                self.store.audit("send_blocked_chat", _cwhy)
            return {"ok": False, "reason": _cwhy}
        ok, why = self._rate_limit_ok()
        
        if not ok and not (urgent and "每小时" not in why):
            LOG.warning("限流拦截：%s", why)
            if self.store:
                self.store.audit("send_blocked", why)
            return {"ok": False, "reason": why}

        results = []
        for i, p in enumerate(parts):
            if i:
                time.sleep(random.uniform(1.2, 2.2))
            
            
            r = self._deliver(p, who, mark_rate=False)
            results.append(r)
            if r.get("ok") and not r.get("dry_run"):
                self._confirm_segment(ctx, i, p, who, single=False)
            if (r.get("unknown") or r.get("presubmit_blocked") or r.get("review")
                    or r.get("hold_state")):
                self._hold_segment(ctx, i, p, who,
                                   str(r.get("reason") or "unknown"), single=False,
                                   state=r.get("hold_state"))
                break
            if not (r.get("ok") or r.get("dry_run")):
                break
        sent_n = sum(1 for r in results if r.get("ok") or r.get("dry_run"))
        if sent_n:
            self._mark_sent()
        ok_all = all(r.get("ok") or r.get("dry_run") for r in results)
        return {"ok": ok_all, "dry_run": results[0].get("dry_run", False),
                "parts": parts, "sent": sent_n,
                "send_id": ctx.get("send_id"),
                "segments": list(ctx.get("segments") or []),
                "segments_recorded": bool(ctx.get("recorded"))}

    def _wxid_of(self, who: str) -> str:
        """显示名→wxid（replica 确认/重试队列定位会话用）。

        ★ v2.3.1 P2-4：未知显示名不再误回落 target——原实现会把任何白名单外
        会话的 replica 验证指到主会话（查错会话必超时空转）。
        仅白名单命中或就是主会话时才返回 wxid，否则返回空串（调用方跳过 replica 验证）。
        """
        if who in getattr(self, "contact_ids", {}):
            return self.contact_ids[who]
        if who == getattr(self, "send_name", None) or (
                getattr(self, "target", None) and who == self.target):
            return getattr(self, "target", "") or ""
        return ""

    def _retry_origin(self, chat_id: str) -> dict:
        """续发消息的归属：必须带真实 profile/scope，否则 flush 会判 scope_changed 丢弃。"""
        try:
            from bridge import persona_v4_store as _v4s
            return _v4s.message_origin(self.store, chat_id, self.cfg) or {"chat_id": chat_id}
        except Exception:  
            return {"chat_id": chat_id}

    def _deliver(self, text: str, who: str, *, requeue: bool = True,
                 mark_rate: bool = True) -> dict:
        """实际投递一条（不含限流检查）。供 send_text / send_bubbles / flush_queue 共用。

        ★ v2.3.1：新增 defer:/queued: 处理（同 send_text，P0-1）——用户忙碌不落
        guia；input 已入队的不再重发（防同文本双发）。
        requeue=False（flush_queue 重试用）：失败时不自动入队（保留原队列行由调用方处理），
        否则会产生第二行同内容队列导致重复发送。
        """
        if not self._known_recipient(who):
            if self.store:
                self.store.audit("send_unknown_recipient", who[:80])
            return {"ok": False, "reason": f"unknown-recipient:{who}"}
        if self.dry_run:
            LOG.info("🧪 [DRY-RUN] 拟发送 → %s: %s", who, text[:120])
            if self.store:
                self.store.audit("send_dryrun", text[:300])
            if mark_rate:
                self._mark_sent()
            return {"ok": True, "dry_run": True}
        _blk = self._privacy_block()
        if _blk:
            return _blk
        text, blocked = self._guard_text((text or "").strip(), who)
        if blocked:
            return {"ok": False, "blocked": True, "reason": f"outbound_blocked:{blocked}"}
        try:
            t0 = time.time()
            
            _ch = self._send_channel_mode()
            _legacy = self._legacy_uia_allowed()
            LOG.info("发送通道选择：%s（who=%s legacy=%s）", _ch, who, _legacy)
            _allow_mem = bool((self.cfg.get("wechat") or {}).get("allow_memory_write", False))
            
            _is_test_double = type(getattr(self, "input", None)).__module__.startswith("unittest.mock")
            
            
            
            if _ch in ("auto", "keymouse") and not _is_test_double:
                try:
                    from bridge import keymouse_switch as _km
                    self.humanizer.send_pause()
                    _r = _km.deliver(self, who, text, chat_id=self._wxid_of(who))
                    if _r.get("ok"):
                        self._mark_sent()
                        self._stats_tick("keymouse", True)
                        if self.store:
                            self.store.audit("sent", f"to={who} [keymouse] {text[:200]}")
                        LOG.info("📤 已发送[纯键鼠] → %s: %s （%.1fs）",
                                 who, text[:120], time.time() - t0)
                        return {"ok": True, "dry_run": False, "text": text}
                    if _r.get("unknown"):
                        _rwhy = str(_r.get("reason"))
                        if self.store:
                            self.store.audit("send_unverified",
                                             f"to={who} {_rwhy[:60]}")
                            if "draft-left" in _rwhy:
                                self.store.audit("send_draft_left_manual",
                                                 f"to={who} {_rwhy[:60]}")
                        LOG.warning("❓ 键鼠已操作但回验不到 → %s（不重试）", who)
                        return {"ok": False, "unknown": True, "reason": _rwhy,
                                "review": bool(_r.get("review")),
                                "hold_state": _r.get("hold_state") or (
                                    "draft-left" if "draft-left" in _rwhy else "unknown"),
                                "submitted": bool(_r.get("submitted", False)),
                                "phase": _r.get("phase", "")}
                    if _r.get("presubmit_blocked") or _r.get("review") or _r.get("hold_state"):
                        _rwhy = str(_r.get("reason") or "presubmit:unverified")
                        if self.store:
                            self.store.audit("send_presubmit_blocked", f"to={who} {_rwhy[:80]}")
                        LOG.warning("⛔ 提交前校验未通过（%s）→ 零提交，转人工核对", _rwhy[:60])
                        return {"ok": False, "blocked": True, "presubmit_blocked": True,
                                "review": True, "hold_state": _r.get("hold_state") or "blocked",
                                "reason": _rwhy, "submitted": False,
                                "phase": str(_r.get("phase") or "presubmit"),
                                "target_check": _r.get("target_check")}
                    _why = str(_r.get("reason") or "")
                    
                    
                    if _why.startswith(("fallback:", "defer:", "window-not-found")):
                        LOG.warning("纯键鼠提交前失败（%s）→ 重新入队，不丢消息", _why[:40])
                        if self.store and requeue:
                            try:
                                self.store.queue_outbox(
                                    self._retry_key(who, text), who, text,
                                    delay=(5 if _why.startswith("defer:") else 30),
                                    error=_why, chat_id=self._wxid_of(who),
                                    origin=self._retry_origin(self._wxid_of(who)), ttl=1800)
                                self.store.audit("send_retry_scheduled", f"to={who} {_why[:60]}")
                            except Exception as e:
                                LOG.warning("重新入队失败: %r", e)
                        return {"ok": False, "reason": _why, "deferred": True}
                    if _ch == "keymouse" or not _legacy:
                        if self.store:
                            self.store.audit("send_channel_strict",
                                             f"to={who} {_ch} 不切换 UIA: {_why[:40]}")
                        return {"ok": False, "blocked": True, "reason": _why or "keymouse-strict"}
                    LOG.info("纯键鼠未成功（%s），落 UIA 兜底", _why[:40])
                except Exception as e:  
                    
                    LOG.warning("纯键鼠通道异常 → 转待核对（不落 UIA/不重排）: %r", e)
                    return {"ok": False, "unknown": True, "review": True, "hold_state": "unknown",
                            "reason": "keymouse:exception:" + type(e).__name__,
                            "phase": "unknown", "submitted": False}
            
            
            
            
            if _ch == "uia" and not _legacy:
                return {"ok": False, "blocked": True, "reason": "uia_requires_allow_memory_write"}
            if not _legacy:
                if self.store:
                    self.store.audit("send_channel_strict", f"to={who} 未授权旧通道，不切换")
                return {"ok": False, "blocked": True, "reason": "legacy_channel_not_allowed"}
            if (getattr(self, "input", None) and self.input.enabled and _legacy):
                if not self._precheck_ok(who):
                    return {"ok": False, "reason": "precheck-blocked"}
                if not self._legacy_target_ok(who):
                    return {"ok": False, "blocked": True, "reason": "legacy_target_not_authorized"}
                from bridge import keymouse_switch as _km
                _ab = _km.verify_account_binding(self)
                if not _ab.get("ok"):
                    _why_ab = str(_ab.get("reason") or "account_binding:unavailable")
                    if self.store:
                        self.store.audit("send_account_binding_blocked",
                                         f"{who[:24]} {_ab.get('binding_check')}")
                    return {"ok": False, "blocked": True, "presubmit_blocked": True,
                            "review": True, "hold_state": "blocked", "reason": _why_ab,
                            "target_check": str(_ab.get("binding_check") or "account_unavailable"),
                            "phase": "presubmit", "submitted": False}
                with Sender._gui_lock:
                    try:
                        _g = self._get_gui()
                        if not _g.open_chat(who):
                            return {"ok": False, "reason": "defer:chat-switch-unconfirmed"}
                    except Exception as e:  
                        LOG.warning("input 切会话失败，转 UIA 兜底: %r", e)
                    else:
                        if not self._active_origin_allowed(who):
                            return {"ok": False, "blocked": True, "reason": "origin:changed"}
                        r = self.input.deliver(text, chat_id=self._wxid_of(who), to_name=who,
                                               requeue=requeue, before_submit=lambda: self._submit_allowed(who))
                        if r.get("unknown") or r.get("blocked"):
                            return r
                        if r.get("ok"):
                            if mark_rate:
                                self._mark_sent()
                            self._stats_tick("keymouse", True)
                            if self.store:
                                self.store.audit("sent", f"to={who} [input] {text[:200]}")
                            LOG.info("📤 已发送(键鼠) → %s: %s", who, text[:120])
                            return {"ok": True}
                        reason = str(r.get("reason", ""))
                        if reason.startswith("defer:"):
                            
                            LOG.info("⏸ 用户忙碌，本次发送推迟（不落 guia）：%s", reason)
                            if self.store:
                                self.store.audit("send_deferred_user_busy",
                                                 f"to={who} {reason} {text[:60]}")
                                if requeue:
                                    try:
                                        self.store.queue_outbox(
                                            f"defer:{who}:{int(time.time()*1000)}", who, text,
                                            delay=5, error=reason,
                                            chat_id=self._wxid_of(who))
                                    except Exception:  
                                        pass
                            return {"ok": False, "reason": reason, "deferred": True}
                        if reason.startswith("queued:"):
                            LOG.warning("键鼠通道失败且已入队（%s），不再 guia 重发", reason[:40])
                            if self.store:
                                self.store.audit("send_queued", f"to={who} {text[:60]}")
                            return {"ok": False, "reason": reason, "queued": True}
                        self._stats_tick("keymouse", False)
                        LOG.warning("键鼠通道未成功（%s），转 UIA 兜底", reason[:40])
            
            
            
            if not self._legacy_target_ok(who):
                return {"ok": False, "blocked": True, "reason": "legacy_target_not_authorized"}
            from bridge import keymouse_switch as _km
            _ab = _km.verify_account_binding(self)
            if not _ab.get("ok"):
                _why_ab = str(_ab.get("reason") or "account_binding:unavailable")
                if self.store:
                    self.store.audit("send_account_binding_blocked",
                                     f"{who[:24]} {_ab.get('binding_check')}")
                return {"ok": False, "blocked": True, "presubmit_blocked": True,
                        "review": True, "hold_state": "blocked", "reason": _why_ab,
                        "target_check": str(_ab.get("binding_check") or "account_unavailable"),
                        "phase": "presubmit", "submitted": False}
            with Sender._gui_lock:
                gui = self._get_gui()
                t_init = time.time() - t0
                self.humanizer.send_pause()
                if not self._window_ready(gui):
                    LOG.warning("🪟 微信窗口最小化/不可见，暂不发送 → %s", who)
                    return {"ok": False, "reason": "precheck:window-hidden"}
                if self.pre_send_check is not None:
                    try:
                        if not self.pre_send_check():
                            LOG.warning("⛔ 提交前复核未通过，取消发送 → %s", who)
                            return {"ok": False, "reason": "precheck-blocked"}
                    except Exception:  
                        pass
                if not self._submit_allowed(who):
                    return {"ok": False, "blocked": True, "reason": "origin:submit-refused"}
                LOG.info("📮 提交流程开始 → %s: %s", who, text[:30])
                try:
                    _ret = gui.send_msg(text, who, verify=self.verify)
                    if hasattr(_ret, "is_success") and not _ret.is_success:
                        return {"ok": False,
                                "reason": f"gui-failed:{str(_ret.get('message'))[:80]}"}
                except Exception as e:  
                    LOG.warning("📮 提交阶段异常 → %s: %r（可能已发出，需回读确认）", who, e)
                    return {"ok": False, "unknown": True, "reason": f"submit-error:{e}"}
                LOG.info("📮 提交阶段返回 → %s（进入回读/记账）", who)
            self._stats_tick("uia", True)
            
            
            if mark_rate:
                self._mark_sent()
            if self.store:
                self.store.audit("sent", f"to={who} {text[:200]}")
            LOG.info("📤 已发送 → %s: %s （准备 %.1fs + 发送 %.1fs）",
                     who, text[:120], t_init, time.time() - t0 - t_init)
            return {"ok": True}
        except Exception as e:  
            LOG.error("发送失败: %r", e)
            Sender._gui = None
            if self.store:
                self.store.audit("send_error", repr(e))
            if requeue:
                try:
                    if self.store:
                        self.store.queue_outbox(
                            f"{who}:{int(time.time()*1000)}", who, text,
                            delay=self.retry_delay, error=repr(e),
                            chat_id=self._wxid_of(who))
                        LOG.info("已入队重发，稍后自动重试（最多 %d 次）", self.max_retry)
                except Exception as e2:  
                    LOG.error("入队失败: %r", e2)
            return {"ok": False, "reason": repr(e), "requeued": requeue}

    @staticmethod
    def _outbox_origin(row: dict) -> dict:
        import json
        value = json.loads(row.get("origin_json") or "{}")
        if not isinstance(value, dict):
            raise ValueError("待发送归属不是对象")
        return value

    def _submit_allowed(self, who: str) -> bool:
        try:
            gate = getattr(self, "pre_send_check", None)
            return (gate is None or gate()) and self._active_origin_allowed(who)
        except Exception:  
            return False

    def _active_origin_allowed(self, who: str) -> bool:
        from bridge.persona_v4_store import same_origin
        from bridge.store import current_processing_origin

        cid = self._wxid_of(who)
        origin = current_processing_origin(cid)
        resolver = getattr(getattr(self, "store", None), "_message_origin", None)
        if not origin:
            return True
        try:
            return resolver is not None and same_origin(origin, resolver(cid))
        except Exception:  
            return False

    def _outbox_scope_allowed(self, chat_id: str, who: str, origin: dict) -> bool:
        from bridge.persona_v4_store import same_origin

        resolver = getattr(self.store, "_message_origin", None)
        if resolver is None:
            return not bool(origin.get("profile"))   
        if not chat_id or self._wxid_of(who) != chat_id or not self._known_recipient(who):
            return False
        return same_origin(origin, resolver(chat_id))

    def _newer_outbound(self, row: dict, to_name: str = "", exclude=None) -> int:
        """零是有效水位；前序队列已确认的出站不算插入的新回复。"""
        cid = row.get("chat_id") or self._wxid_of(to_name) or ""
        base = int(row.get("base_msg_id") or 0)
        origin = self._outbox_origin(row)
        known = origin.get("watermark_known") is True or base > 0
        bound = "m.id>?" if known else "m.ts>=?"
        point = base if known else int(row.get("created_at") or 0) - 2
        
        
        _self_key = str(row.get("msg_id") or "")
        
        
        _sid = str(origin.get("send_id") or "")
        _sid_clause = " AND m.msg_key NOT LIKE ?" if _sid else ""
        _sid_args = ((_sid + ":%",) if _sid else ())
        excluded = tuple(int(x) for x in (exclude or ()) if x)
        extra = (" AND m.id NOT IN (%s)" % ",".join("?" for _ in excluded)) if excluded else ""
        with self.store._lock:
            result = self.store.conn.execute(
                "SELECT COUNT(*) FROM messages m WHERE m.chat_id=? AND m.direction='out' "
                "AND m.dup_of IS NULL AND " + bound + extra +
                " AND m.msg_key<>?" + _sid_clause +
                " AND (?='' OR m.batch_id IS NULL OR m.batch_id<>?)"
                " AND NOT EXISTS (SELECT 1 FROM outbox_delivery o WHERE o.chat_id=m.chat_id"
                " AND o.state='sent' AND o.queue_id<? AND o.message_row_id=m.id)",
                (cid, point, *excluded, _self_key, *_sid_args,
                 str(origin.get("round_id") or ""),
                 str(origin.get("round_id") or ""), int(row.get("id") or 0))).fetchone()
        return int(result[0])

    def _newer_inbound(self, row: dict, to_name: str = "") -> int:
        """触发该回复的入站之后，本会话是否又来了新入站（F-061）。

        原实现只比**出站**（`_newer_outbound`）：一条排队中的旧回复，如果对方又发来
        新问题，它仍会被当作"还没被超越"补发出去 —— 读起来就是答非所问。
        这里以队列项 created_at 为触发时刻，统计其后该会话的入站条数。
        """
        cid = row.get("chat_id") or self._wxid_of(to_name) or ""
        since = int(row.get("created_at") or 0)
        if not cid or not since:
            return 0
        try:
            with self.store._lock:
                r = self.store.conn.execute(
                    "SELECT COUNT(*) FROM messages WHERE chat_id=? AND direction='in' AND ts>?",
                    (cid, since)).fetchone()
            return int(r[0]) if r else 0
        except Exception:  
            return 0

    
    def flush_queue(self) -> int:
        """尝试重发队列中的消息。返回成功条数。由主循环周期调用。

        ★ v2.1.2：补上限流检查与拟人化停顿（原重发连发无节奏=机器特征）；
        重发成功后补写出站记录（原记录缺失 → 上下文/记忆出现空洞）。
        ★ v2.3.1 P2-5：重发复用 _deliver（含键鼠路径与 defer/queued 处理），
        原实现只走 guia（违背键鼠优先，且 defer 时会抢焦点）。
        """
        if not self.store or self.dry_run:
            return 0
        sent = 0
        try:
            old = self.store.purge_outbox()
            if old:
                LOG.warning("已清理过期待发 %d 条（超过 24h）", old)
            due = self.store.claim_outbox(limit=3, ttl=180)   
        except Exception:  
            return 0
        from bridge.store import processing_origin

        _ttl = int(((self.cfg.get("sender") or {}).get("outbox_reply_ttl_seconds", 300)) or 300)
        for row in due:
            mid, to, content = row["msg_id"], row["to_name"], row["content"]
            cid = row.get("chat_id") or self._wxid_of(to) or ""
            try:
                origin = self._outbox_origin(row)
                prior = self.store.previous_outbox_delivery(mid)
                if prior:
                    self.store.finish_outbox(row, "unknown" if prior == "sending" else prior,
                                             reason="prior:" + str(prior))
                    self.store.audit("send_unknown_manual", f"queue={row['id']} prior={prior}")
                    continue
                if not self._outbox_scope_allowed(cid, to, origin):
                    self.store.finish_outbox(row, "scope_changed")
                    self.store.audit("send_scope_changed", f"queue={row['id']}")
                    continue
                _is_notice = str(mid).startswith(("notify:", "rem:"))
                age = int(time.time()) - int(row.get("created_at") or 0)
                limit = int(origin.get("ttl") or (86400 if _is_notice else _ttl))
                if age > limit:
                    self.store.finish_outbox(row, "expired")
                    self.store.audit("send_expired", f"queue={row['id']} age={age}s")
                    continue
                attempts = int(row.get("attempts") or 0)
                if attempts >= self.max_retry:
                    self.store.finish_outbox(row, "giveup")
                    self.store.audit("send_giveup", f"queue={row['id']} attempts={attempts}")
                    continue
                if not _is_notice and self.store.has_earlier_outbox(cid, mid):
                    continue
                if not _is_notice and self._newer_outbound(row, to):
                    self.store.finish_outbox(row, "out_of_order")
                    self.store.audit("send_dropped_out_of_order", f"queue={row['id']} age={age}s")
                    continue
                
                
                if not _is_notice and self._newer_inbound(row, to):
                    self.store.finish_outbox(row, "out_of_order")
                    self.store.audit("send_dropped_stale_reply",
                                     f"queue={row['id']} age={age}s newer_inbound")
                    continue
                if getattr(self, "pre_send_check", None) is not None and not self.pre_send_check():
                    continue
                if getattr(self, "outbox_paused", None) is not None and self.outbox_paused(cid):
                    continue
                ok, _ = self._rate_limit_ok()
                if not ok or (hasattr(self, "_chat_throttle") and not self._chat_rate_ok(to)[0]):
                    continue
                _blk = self._privacy_block()
                if _blk:
                    self.store.audit("privacy_consent_required",
                                     f"queue={row['id']} doc_version={_blk.get('privacy_doc_version','')}")
                    continue
                self.store.note_outbox_delivery(row, "sending")
                _segmentized = False
                _multi = False
                _seg_progress = 0
                with processing_origin(origin if origin.get("profile") else None):
                    
                    
                    _parts = [x for x in str(content).splitlines() if x.strip()]
                    
                    
                    _err0 = str(row.get("last_error") or "")
                    _resume = 0
                    if _err0.startswith("seg:"):
                        try:
                            _resume = max(0, min(len(_parts), int(_err0[4:].split("|", 1)[0])))
                        except ValueError:
                            _resume = 0
                    _origin_sid = str(origin.get("send_id") or "").strip()
                    _seg_off = max(0, int(origin.get("segment_offset") or 0))
                    _is_notice_mid = str(mid).startswith(("notify:", "rem:"))
                    _multi = (not _is_notice_mid) and len(_parts) > 1
                    
                    
                    if _multi:
                        _plan = []
                        for _k, _p in enumerate(_parts):
                            _gseq = (_seg_off + _k) if _origin_sid else _k
                            _plan.append((_gseq, send_segment_key(
                                _origin_sid or mid, _gseq, single=False), _p))
                    elif _origin_sid:
                        _plan = [(_seg_off, send_segment_key(_origin_sid, _seg_off,
                                                             single=False), content)]
                    else:
                        _plan = [(0, mid, content)]
                    _segmentized = bool(_origin_sid) or _multi
                    _seg_progress = min(int(_resume or 0), len(_plan)) if _multi else 0
                    _legacy_arch = 0
                    if not _origin_sid:
                        try:
                            if hasattr(self.store, "legacy_outbox_archive"):
                                _legacy_arch = self.store.legacy_outbox_archive(mid, content, cid)
                        except Exception:  
                            _legacy_arch = 0
                    r = {"ok": True}
                    _last_archive = 0
                    _dry = False
                    _held_state = ""
                    if _legacy_arch:
                        _seg_progress = len(_plan)
                        _last_archive = int(_legacy_arch)
                    else:
                        for _k, (_gseq, _key, _p) in enumerate(_plan):
                            if _multi and _k < _resume:
                                
                                if _segmentized:
                                    _wr = self._confirm_outbox_seg(row, origin, _key, _gseq, cid, _p)
                                    if _wr:
                                        _last_archive = _wr
                                _seg_progress = _k + 1
                                continue
                            if _segmentized:
                                try:
                                    _prior_st = self.store.send_segment_state(_key)
                                except Exception:  
                                    _prior_st = ""
                                if _prior_st == "sent":
                                    _seg_progress = _k + 1
                                    continue
                                if _prior_st in ("unknown", "draft-left", "blocked"):
                                    r = {"ok": False, "unknown": _prior_st in ("unknown", "draft-left"),
                                         "reason": "prior:%s" % _prior_st}
                                    _held_state = _prior_st
                                    break
                            if _multi:
                                try:
                                    self._send_pace(to)
                                except Exception:  
                                    pass
                            r = self._deliver(_p, to, requeue=False)
                            if (r or {}).get("dry_run"):
                                _dry = True
                                break
                            if (r or {}).get("ok"):
                                if _segmentized:
                                    _wr = self._confirm_outbox_seg(row, origin, _key, _gseq, cid, _p)
                                    if _wr:
                                        _last_archive = _wr
                                _seg_progress = _k + 1
                                continue
                            if _segmentized and (
                                    (r or {}).get("unknown")
                                    or (r or {}).get("hold_state") in ("draft-left", "unknown")
                                    or ((r or {}).get("review")
                                        and not (r or {}).get("blocked")
                                        and not (r or {}).get("presubmit_blocked"))):
                                _rsn = str(r.get("reason") or "unknown")
                                _held_state = str(r.get("hold_state") or "")
                                if _held_state not in ("draft-left", "unknown"):
                                    _held_state = "draft-left" if "draft-left" in _rsn else "unknown"
                                if hasattr(self.store, "hold_send_segment"):
                                    try:
                                        self.store.hold_send_segment(
                                            send_id=_origin_sid or mid, seq=_gseq,
                                            msg_key=_key, chat_id=cid, content=_p,
                                            state=_held_state, reason=_rsn,
                                            queue_id=int(row["id"]))
                                    except Exception:  
                                        pass
                            
                            break
                    if _dry:
                        self.store.release_outbox_attempt(mid, claim_token=row.get("claim_token") or "")
                        continue
                    if _held_state:
                        self.store.finish_outbox(
                            row, "unknown",
                            reason=str(r.get("reason") or _held_state))
                        self.store.audit("send_unknown_manual",
                                         f"queue={row['id']} reason={_held_state}")
                        continue
                    if _segmentized and _legacy_arch:
                        r = {"ok": True}
                if r.get("dry_run"):
                    self.store.release_outbox_attempt(mid, claim_token=row.get("claim_token") or "")
                    continue
                if r.get("unknown") or r.get("queued"):
                    self.store.finish_outbox(row, "unknown",
                                             reason=str(r.get("reason") or ""))
                    self.store.audit("send_unknown_manual",
                                     f"queue={row['id']} reason={str(r.get('reason') or '')[:60]}")
                    continue
                if r.get("blocked") or str(r.get("reason") or "").startswith("origin:"):
                    self.store.finish_outbox(row, "blocked",
                                             reason=str(r.get("reason") or "blocked"))
                    self.store.audit("send_retry_blocked",
                                     f"queue={row['id']} reason={str(r.get('reason') or '')[:60]}")
                    continue
                if not r.get("ok"):
                    
                    
                    
                    # R17：用户忙碌/窗口临时隐藏是瞬时可恢复态，5 秒后即可重试（原 90 秒过慢）
                    delay = 5 if r.get("deferred") else min(self.retry_delay * 16, self.retry_delay * (2 ** attempts))
                    
                    
                    
                    _why = str(r.get("reason") or "")
                    if len(_parts) > 1 and not str(mid).startswith(("notify:", "rem:")):
                        _why = "seg:%d|%s" % (_seg_progress, _why)   
                    if not self.store.reschedule_outbox(
                            mid, claim_token=str(row.get("claim_token") or ""),
                            delay=int(delay), error=_why[:200]):
                        self.store.audit("send_reschedule_failed", f"queue={row['id']}")
                    continue
                if _segmentized:
                    _committed = False
                    try:
                        if hasattr(self.store, "commit_outbox_segments"):
                            _committed = self.store.commit_outbox_segments(
                                row, origin, archive_id=int(_last_archive or 0))
                    except Exception as e:  
                        LOG.warning("分段回执事务提交失败: %r", e)
                        _committed = False
                    if not _committed:
                        self.store.finish_outbox(row, "sent", archive_id=int(_last_archive or 0))
                    try:
                        if hasattr(self.store, "mark_proactive_send_status"):
                            self.store.mark_proactive_send_status(_origin_sid or mid, "sent")
                    except Exception:  
                        pass
                    self.store.audit("send_retry_ok",
                                     f"queue={row['id']} send_id={_origin_sid or mid}")
                    sent += 1
                    continue
                _text = str(r.get("text") or content)
                _committed = False
                
                
                
                if hasattr(self.store, "commit_confirmed_outbox"):
                    try:
                        _committed = self.store.commit_confirmed_outbox(row, origin, _text)
                    except Exception as e:  
                        LOG.warning("回执事务提交失败，回退旧路径: %r", e)
                        _committed = False
                if not _committed:
                    archive_id = 0
                    if cid:
                        self.store.add_message(msg_key=mid, chat_id=cid, sender="self", direction="out",
                                               msg_type="文本", content=_text,
                                               batch_id=origin.get("round_id"),
                                               origin=origin if origin.get("profile") else None)
                        with self.store._lock:
                            archived = self.store.conn.execute("SELECT id FROM messages WHERE msg_key=?",
                                                               (mid,)).fetchone()
                        archive_id = int(archived[0]) if archived else 0
                    self.store.finish_outbox(row, "sent", archive_id=archive_id)
                self.store.audit("send_retry_ok", f"queue={row['id']}")
                sent += 1
            except Exception as exc:  
                LOG.warning("补发未确认，保留用于诊断：queue=%s error=%r trace=%s", row.get("id"),
                            exc, __import__("traceback").format_exc(limit=3).replace(chr(10), " | ")[:300])
            finally:
                self.store.release_outbox(mid, claim_token=row.get("claim_token"))
        return sent

    def send_file(self, path: str, *, to_name: str | None = None) -> dict:
        """发送文件：与文本共用隐私、目标授权、暂停/前置与账号绑定门禁（CO-R10-004）。

        保留文件敏感检查与干跑；账号证据缺失或目标未授权时在调用 GUI 适配器之前
        零提交并留下稳定原因。
        """
        who = to_name or self.send_name
        from bridge.outbound_guard import is_sensitive_file
        gcfg = ((self.cfg or {}).get("safety", {}) or {}).get("outbound_guard", {}) or {}
        if bool(gcfg.get("enabled", True)) and is_sensitive_file(path):
            try:
                self.store and self.store.audit(
                    "outbound_blocked", f"rule=sensitive_file_file to={who}")
            except Exception:
                pass
            LOG.warning("🛡 拒绝外发凭据类文件: %s", path)
            self._notify_blocked(who, "sensitive_file")
            return {"ok": False, "blocked": True, "reason": "outbound_blocked:sensitive_file"}

        from bridge.outbound_guard import scan_file
        fres = scan_file(path, gcfg)
        if fres.get("action") == "block":
            try:
                self.store and self.store.audit(
                    "outbound_blocked", f"rule={fres.get('rule')} to={who}")
            except Exception:
                pass
            LOG.warning("🛡 文件内容含敏感凭据，拒绝外发: %s（%s）", path, fres.get("rule"))
            self._notify_blocked(who, str(fres.get("rule") or "file_content"))
            return {"ok": False, "blocked": True,
                    "reason": f"outbound_blocked:{fres.get('rule') or 'file_content'}"}
        if fres.get("action") == "audit":
            try:
                self.store and self.store.audit(
                    "outbound_unscannable", f"why={fres.get('why')} path={path}")
            except Exception:
                pass
        if not self._known_recipient(who):
            if self.store:
                self.store.audit("send_unknown_recipient", who[:80])
            return {"ok": False, "reason": f"unknown-recipient:{who}"}
        _blk = self._privacy_block()
        if _blk:
            return _blk
        ok, why = self._rate_limit_ok()
        if not ok:
            LOG.warning("发送文件被限流：%s", why)
            if self.store:
                self.store.audit("send_blocked", f"file {why}")
            return {"ok": False, "reason": why}
        if self.dry_run:
            LOG.info("🧪 [DRY-RUN] 拟发送文件 → %s: %s", who, path)
            if self.store:
                self.store.audit("send_dryrun_file", f"to={who} {path}")
            return {"ok": True, "dry_run": True}
        from bridge import send_policy
        if not send_policy.legacy_allowed(self.cfg):
            return {"ok": False, "blocked": True, "reason": "legacy_channel_not_allowed",
                    "capability": "file_requires_legacy_uia"}
        if not self._precheck_ok(who):
            return {"ok": False, "blocked": True, "reason": "precheck-blocked"}
        if not self._legacy_target_ok(who):
            return {"ok": False, "blocked": True, "reason": "legacy_target_not_authorized"}
        from bridge import keymouse_switch as _km
        _ab = _km.verify_account_binding(self)
        if not _ab.get("ok"):
            _why_ab = str(_ab.get("reason") or "account_binding:unavailable")
            if self.store:
                self.store.audit("send_account_binding_blocked",
                                 f"{who[:24]} {_ab.get('binding_check')}")
            return {"ok": False, "blocked": True, "presubmit_blocked": True,
                    "review": True, "hold_state": "blocked", "reason": _why_ab,
                    "target_check": str(_ab.get("binding_check") or "account_unavailable"),
                    "phase": "presubmit", "submitted": False}
        if not self._submit_allowed(who):
            return {"ok": False, "blocked": True, "reason": "origin:submit-refused"}
        try:
            with Sender._gui_lock:
                gui = self._get_gui()
                self.humanizer.send_pause()
                _ret = gui.send_file(path, who, verify=self.verify)
                if hasattr(_ret, "is_success") and not _ret.is_success:
                    _msg = ""
                    try:
                        _msg = str(_ret.get("message") or "")[:80]
                    except Exception:
                        pass
                    LOG.error("发送文件被 GUI 判失败 → %s: %s", who, _msg or _ret)
                    self._stats_tick("file", False)
                    if self.store:
                        self.store.audit("send_file_failed", f"{path} {_msg}")
                    return {"ok": False, "reason": f"gui-failed:{_msg}"}
            self._mark_sent()
            self._stats_tick("file", True)
            if self.store:
                self.store.audit("sent_file", path)
            return {"ok": True}
        except Exception as e:
            LOG.error("发送文件失败: %r", e)
            Sender._gui = None
            self._stats_tick("file", False)
            return {"ok": False, "reason": repr(e)}




import threading as _th

Sender._send_lock = _th.RLock()


def _serialized(fn):
    def _wrapped(self, *a, **k):
        
        
        _to = k.get("to_name") or (a[1] if len(a) > 1 else "") or getattr(self, "send_name", "")
        try:
            _style = getattr(self, "_apply_persona_style", None)
            if _style:
                if a and isinstance(a[0], str):
                    a = (_style(a[0], str(_to)),) + tuple(a[1:])
                elif a and isinstance(a[0], (list, tuple)):
                    a = (type(a[0])(_style(x, str(_to)) for x in a[0]),) + tuple(a[1:])
        except Exception:  
            pass
        
        
        _txt = str(a[0] if a else k.get("text") or "")
        _ctx = k.get("_send_ctx")
        if not isinstance(_ctx, dict):
            _ctx = self._ensure_ctx(None, str(_to or ""), _txt,
                                    k.get("_send_id"), k.get("_batch_id"))
            _ctx["text"] = _txt
            k = dict(k)
            k["_send_ctx"] = _ctx
        if not bool(getattr(self, "dry_run", False)):
            if self._ctx_dedup_hit(_ctx, str(_to or ""), _txt):
                return self._ctx_cached_result(_ctx)
        with Sender._send_lock:
            res = fn(self, *a, **k)
        try:
            if isinstance(res, dict):
                res.setdefault("send_id", _ctx.get("send_id"))
                if _ctx.get("segments"):
                    res.setdefault("segments", list(_ctx.get("segments") or []))
                res.setdefault("segments_recorded", bool(_ctx.get("recorded")))
                if not res.get("dry_run"):
                    _ok = bool(res.get("ok"))
                    
                    _cid = (self._wxid_of(str(_to)) or getattr(self, "_last_chat_id", "")
                            or str(_to or ""))
                    _cid = self._stable_key(_cid) if hasattr(self, "_stable_key") else _cid
                    if _ok and not res.get("deduped"):
                        
                        self._mark_ctx_dedup(_ctx, _cid, _txt)
                    elif not _ok and not _ctx.get("failure_audited"):
                        _ctx["failure_audited"] = True
                        try:
                            st = getattr(self, "store", None)
                            if st is not None:
                                st.audit("send_unverified",
                                         "%s | %s" % (_cid, str(res.get("reason"))[:40]))
                        except Exception:  
                            pass
        except Exception:  
            pass
        return res
    _wrapped.__name__ = getattr(fn, "__name__", "wrapped")
    _wrapped.__doc__ = getattr(fn, "__doc__", "")
    return _wrapped


Sender.send_text = _serialized(Sender.send_text)
Sender.send_bubbles = _serialized(Sender.send_bubbles)
