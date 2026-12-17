"""bridge.loop — 完整闭环：监听 → 生成 → 发送（支持多会话白名单）   # -*- coding: utf-8 -*-

需求覆盖：
  1  读取消息/图片/文件并自动回复
  2  落库 + 中文全文检索（记忆）
  3  独立人格（人格文件与 WorkBuddy 工作区隔离）
  4  任务执行（派给 codebuddy CLI，结果回传）
  5  主动问候（读空气引擎）
用法：
    python bridge/loop.py --dry-run --seconds 60      # 只生成不发送
    python bridge/loop.py --send --seconds 1800       # 真实发送
    python bridge/loop.py --send --once               # 跑一轮
    python bridge/loop.py --dry-run --replay-last 2   # 回放最近 N 条入站消息
"""
from __future__ import annotations

import argparse
import logging
import os
import random
import signal
import sys
import threading
import time
import uuid

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from bridge.agent_router import AgentRouter
from bridge.brain import Brain
from bridge.claim_guard import (ClaimGuard, claims_completion, has_negated_action,
                                llm_promises, looks_like_request, promises_action)
from bridge.outbound_guard import reply_block_reason
from bridge.taboo import tokens_from_persona
from bridge.episodes import EpisodeExtractor
from bridge.fatigue import FatigueGate
from bridge.commands import CommandRouter
from bridge.guards import _DEFAULT_CONFIRM_PHRASE, GuardMixin  
from bridge import local_ops, paths, persona_v4_store  
from bridge.task_flow import TaskFlowMixin, TASK_PREFIX_RE, split_task_prefix  
from bridge.constants import TASK_PREFIX
from bridge.media import MediaHandler
from bridge.quoteparse import format_quote, parse_quote_xml
from bridge.memory_digest import MemoryDigest
from bridge.proactive import ProactiveEngine
from bridge.reader import build_reader, load_config
from bridge.rounds import RoundBuffer
from bridge.sender import Sender
from bridge.micro_adjust import clamp as _clamp_micro  
from bridge.state_engine import StateEngine
from bridge.store import Store, current_processing_origin, processing_origin
from bridge.style_guard import StyleGuard
from bridge.assess_hook import maybe_assess as _maybe_assess, roleplay_assess as _roleplay_assess
from bridge.wb_task import WorkbuddyTaskRunner

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LOG = logging.getLogger("loop")
_OVERRIDE = os.path.join(ROOT, "config.override.yaml")  

def _effective_config() -> dict:
    """当前生效配置（config.yaml + secret + override）。抽成函数便于自检注入。"""
    from bridge.reader import load_config
    return load_config(os.path.join(ROOT, "config.yaml"))
_running = True
_HB_LOCK = threading.Lock()






def _stop(signum, frame):  
    global _running
    _running = False
from bridge.contacts import load_contacts  

class Loop(GuardMixin, TaskFlowMixin):
    def __init__(self, cfg: dict, *, dry_run: bool | None = None):
        self.cfg = cfg
        self._group_rem_defer_until = {}
        self.store = Store(os.path.join(ROOT, cfg["storage"]["db_path"]))
        self.reader = build_reader(cfg)
        if hasattr(self.reader, "store"):
            self.reader.store = self.store
        try:
            from bridge import contacts as _cs_ali
            _fx = _cs_ali.resolve_alias_to_wxid(self.cfg)
            if _fx:
                LOG.info("🔗 别名解析为 wxid：%s", _fx)
        except Exception as _e:  
            LOG.debug("别名解析失败: %r", _e)
        self.contacts = load_contacts(cfg)          
        self.target = next((c["wxid"] for c in self.contacts if not c.get("is_group")), "")
        self.brain = Brain(cfg, self.store)
        self.media = MediaHandler(cfg, self.store,
                                  db=getattr(self.reader, "db", None))
        self.agent = AgentRouter(cfg, self.store)
        self.sender = Sender(cfg, self.store,   
                             replica_db=getattr(self.reader, "db", None),
                             self_wxid=getattr(self.reader, "self_wxid", ""))
        
        
        self._dry_forced: bool | None = None if dry_run is None else bool(dry_run)   
        _cfg_dry = bool((cfg.get("sender") or {}).get("dry_run", True))
        self.dry_run = _cfg_dry if self._dry_forced is None else self._dry_forced
        self.sender.dry_run = self.dry_run
        self._flags_mtime: float | None = None
        self._last_flags_sync = 0.0
        self.sender.contact_ids = {c["name"]: c["wxid"] for c in self.contacts}   
        self.sender.pre_send_check = lambda: not self.commands.is_paused(); self.sender.outbox_paused = self._business_paused
        self.proactive = ProactiveEngine(cfg, self.store, self.brain, self.sender)
        self.fatigue = FatigueGate(cfg, self.store, self.brain, self.sender)   
        from bridge.alert import Alert   
        self.alert = Alert(self.store, self.sender, cfg)
        self._brain_fail_streak = 0
        self._last_digest_check = 0.0
        self._digest_refreshing = False
        self.digest = MemoryDigest(cfg, self.store, self.brain)
        self.brain.digest = self.digest          
        self.proactive.digest = self.digest      
        
        self.extra_proactives: list[ProactiveEngine] = []  
        for c in self.contacts:
            if c.get("is_group") or not c.get("proactive"):
                continue
            if c.get("wxid") == self.target:
                continue
            try:
                _pe = ProactiveEngine(cfg, self.store, self.brain, self.sender)
                _pe.target = str(c["wxid"])
                _pe.to_name = str(c.get("name") or "")
                _pe.digest = self.digest
                self.extra_proactives.append(_pe)
                LOG.info("附加主动引擎：%s (%s)", c.get("name"), c.get("wxid"))
            except Exception as e:  
                LOG.warning("附加主动引擎创建失败（跳过 %s）: %r", c.get("name"), e)
        if not self.target:
            self.target = ""          
        self.state_engine = StateEngine(cfg, self.store, self.brain.persona)
        self.style_guard = StyleGuard(cfg, self.brain.persona)
        self.brain.state_engine = self.state_engine
        self.taboo_tokens = tokens_from_persona(self.brain.persona)   
        from bridge.relation_runtime import RelationRuntime   
        self.relation = RelationRuntime(cfg, self.store, self.state_engine, self.brain.persona, self.brain.llm)
        self.brain.relation = self.relation; self.store.bind_message_origin(self._message_origin_for)
        self.brain.style_guard = self.style_guard
        self.claim_guard = ClaimGuard(cfg, self.store)   
        self.root_dir = ROOT  
        self.rounds = RoundBuffer(
            cfg, self._run_scoped_round,
            persist_path=os.path.join(ROOT, "data", "rounds_pending.json"))  
        self._last_progress_at: dict[str, float] = {}   
        self.wb = WorkbuddyTaskRunner(cfg, self.store)   
        self.episodes_extractor = EpisodeExtractor(cfg, self.store, self.brain)  
        
        for c in self.contacts:
            self.state_engine.set_contact(c.get("wxid") or "", c.get("relation") or "")
        self.commands = CommandRouter(cfg, self.store, self.brain, self.sender,
                                      self.agent, self.proactive, self.digest, loop=self)
        self.interval = int(cfg["reader"].get("poll_interval_seconds", 2))
        self.lookback = max(int(cfg["reader"].get("initial_lookback", 10)), 50)
        self.confirm_phrase = str((cfg.get("security") or {}).get("confirm_phrase") or "").strip()   
        self.confirm_hash = str((cfg.get("security") or {}).get("confirm_phrase_hash") or "").strip()
        self.confirm_salt = str((cfg.get("security") or {}).get("confirm_phrase_salt") or "").strip()
        
        try:
            self.stale_skip_seconds = int(
                (cfg.get("reader", {}) or {}).get("stale_skip_seconds", 600))
        except (TypeError, ValueError):
            self.stale_skip_seconds = 600
        self.stop_words = [w for w in (cfg.get("safety", {}) or {}).get("stop_words", []) if w]
        self.proactive_interval = int(
            (cfg.get("proactive", {}) or {}).get("check_interval_seconds", 300))
        try:   
            self.defer_deadline = float(
                (cfg.get("humanize", {}) or {}).get("defer_deadline_seconds", 60))
        except (TypeError, ValueError):
            self.defer_deadline = 60.0
    
    def _record_out(self, chat_id: str, text: str, batch_id: str | None = None) -> None:
        # R17：先消费本次发送回执；回执过期/缺失时再查「同会话同正文已由
        # confirm_send_segment 确认落库」的持久事实，避免慢速多气泡（>90s）重复记账。
        _consume = getattr(getattr(self, "sender", None), "consume_confirmed_receipt", None)
        if callable(_consume):
            try:
                if _consume(str(chat_id), str(text)):
                    return
            except Exception:  
                pass
        try:
            with self.store._lock:
                _hit = self.store.conn.execute(
                    "SELECT 1 FROM messages m JOIN outbox_delivery d "
                    "ON d.message_row_id=m.id WHERE d.state='sent' AND m.chat_id=? "
                    "AND m.direction='out' AND m.content=? AND m.created_at>=? LIMIT 1",
                    (str(chat_id), str(text), int(time.time()) - 1800)).fetchone()
            if _hit is not None:
                return
        except Exception:
            pass
        _mk = f"{chat_id}:out:{int(time.time() * 1000)}:{uuid.uuid4().hex[:6]}"
        self.store.add_message(msg_key=_mk, chat_id=chat_id, sender="self",
                               direction="out", msg_type="文本", content=text,
                               ts=int(time.time()), batch_id=batch_id)
        
    
    
    _WB_OPEN = ("开个任务", "开任务", "开启任务", "开个研究", "研究任务",
                "开个研究任务", "开一个任务", "开一个新的任务", "帮我开任务")
    
    
    def _enrich_async(self, msg_key: str, *, kind: str = "", path: str = "",
                      url: str = "", summary: str = "", chat_id: str = "",
                      asset_version: str = "", asset_id: str = "",
                      media_status: str = "") -> None:
        from bridge import enrich as _en9
        
        _llm = getattr(self, "llm", None) or getattr(getattr(self, "brain", None), "llm", None)
        
        _en9.enqueue(self.store, _llm, msg_key,
                     kind=kind, path=path, url=url, summary=summary,
                     cfg=getattr(self, "cfg", None), chat_id=chat_id,
                     asset_version=asset_version, asset_id=asset_id,
                     media_status=media_status)
    @staticmethod   
    def _is_system_msg(m) -> bool:
        """微信系统提示（入群/撤回/添加好友/拍一拍模板等）。
        ★ v5.2.0：这类消息的正文是 XML（`<sysmsg ...>`）。旧实现只在群聊里
          因为"没 @"被挡掉；私聊会把它当用户发言送进模型，模型看到一坨 XML
          后自由发挥（实测库里已有 `已添加为…` 这类出站）。现在一律只入库、不回复。
        """
        mt = str(getattr(m, "msg_type", "") or "")
        c = str(getattr(m, "content", "") or "")
        return ("sysmsg" in c) or ("系统" in mt)
    def _maybe_reload_cfg(self) -> None:
        """控制台改模式/人格后写 reload.flag，下一轮生效（不重启）。"""
        flag = os.path.join(ROOT, "data", "reload.flag")
        if not os.path.exists(flag):
            return
        try:
            os.remove(flag)
        except OSError:
            pass
        try:
            cfg = load_config(os.path.join(ROOT, "config.yaml"))
            try:
                from bridge import persona_core as _pc
                _pc.reload()
            except Exception:  
                pass
            self.cfg = cfg
            self.contacts = load_contacts(cfg)
            if getattr(self, "brain", None):
                self.brain.cfg = cfg
            if getattr(self, "relation", None):
                self.relation.cfg = cfg
                self.relation.persona = getattr(self.brain, "persona", None)
            if getattr(self, "state_engine", None):
                self.state_engine.cfg = cfg
            if getattr(self, "sender", None):
                self.sender.cfg = cfg
            if getattr(self, "proactive", None):
                self.proactive.cfg = cfg
            for _pe in getattr(self, "extra_proactives", []) or []:
                _pe.cfg = cfg
            LOG.info("配置热重载：模式/人格/联系人已更新")
        except Exception as e:  
            LOG.warning("配置热重载失败（沿用旧配置）: %r", e)
    def handle(self, m, contact: dict) -> None:
        self._maybe_reload_cfg()
        chat_id = m.chat_id
        to_name = contact["name"]
        text = (m.content or "").strip()
        
        try:
            from bridge.linkexpand import expand as _expand_link
            text = _expand_link(text, getattr(self, "brain", None))
        except Exception as _le:  
            LOG.debug("链接展开失败（保留原消息）: %r", _le)
        if self._is_system_msg(m):
            try:
                self.store.audit("sysmsg_skip", f"{chat_id} {str(getattr(m, 'msg_type', ''))[:20]}")
            except Exception:  
                pass
            return
        if contact.get("is_group"):
            _snd = str(getattr(m, "sender", "") or "")  
            if _snd and text.startswith(_snd + ":"):
                text = text[len(_snd) + 1:].lstrip()
            ok, text = self._group_prepare(
                contact, text,
                mention_ids=getattr(m, "mention_ids", None),
                mention_meta=getattr(m, "mention_meta", None))
            if not ok:
                _mt = str(getattr(m, "msg_type", ""))   
                _want_cache = ("图片" in _mt or "视频" in _mt or "表情" in _mt)
                
                if not bool(getattr(m, "is_media", False)):
                    try:
                        self.store.add_message(
                            msg_key=getattr(m, "msg_key", "") or "",
                            chat_id=chat_id,
                            sender=str(getattr(m, "sender", "") or ""),
                            direction="in",
                            msg_type=str(getattr(m, "msg_type", "") or "文本"),
                            content=text,
                            ts=int(getattr(m, "ts", 0) or 0) or None,
                            historical=False)
                    except Exception as _se:  
                        LOG.debug("群非@消息入库失败（忽略）: %r", _se)
                if bool(getattr(m, "is_media", False)) and _want_cache:
                    try:
                        _res = self.media.download(m)
                        if _res.get("ok") and _res.get("path"):
                            self.store.set_media_path(m.msg_key, _res["path"])
                            self.store.audit("group_media_cached",
                                             f"{chat_id} {os.path.basename(_res['path'])}")
                            LOG.info("🖼 群媒体已缓存：%s", os.path.basename(_res["path"]))
                            
                            
                            try:
                                self._enrich_async(getattr(m, "msg_key", "") or "",
                                                   kind=str(_res.get("kind") or ""),
                                                   path=str(_res.get("path") or ""),
                                                   chat_id=chat_id,
                                                   asset_version=str(_res.get("asset_version") or ""),
                                                   asset_id=str(_res.get("asset_id") or ""),
                                                   media_status=str(_res.get("status") or ""))
                            except Exception as _ee:  
                                LOG.debug("群媒体转写排队失败: %r", _ee)
                    except Exception as e:  
                        LOG.debug("群媒体预缓存失败: %r", e)
                return
        
        try:
            self.proactive.note_inbound(text, getattr(m, "ts", None),
                                        getattr(m, "msg_key", ""), chat_id=chat_id)
        except Exception as e:  
            LOG.debug("主动话题回写失败: %r", e)
        intent_result = self._classify_message(text, chat_id, msg_key=getattr(m, "msg_key", ""))
        self._maybe_set_reminder(text, chat_id, classified=intent_result, source_key=getattr(m, "msg_key", ""))
        
        
        
        
        if self._business_silent(chat_id):
            try:
                self.store.audit("biz_silent", f"{chat_id} 商家链路已关闭，跳过自动回复")
            except Exception:  
                pass
            LOG.info("商家链路已关闭，静默跳过：%s", to_name)
            return
        
        
        
        if self._business_handoff(chat_id, to_name, text):
            return
        if self._growth_pre(chat_id, text, classified=intent_result):
            return
        if self.sender.dry_run:
            LOG.info("📩 [DRY][%s] %s", to_name, text[:80])
        is_full = contact.get("mode") == "full"   
        if is_full and self._is_stop(text):
            LOG.warning("🛑 命中熔断词，停止服务：%r", text)
            self.store.audit("stop_word", f"{chat_id} {text}")
            global _running
            _running = False
            return
        if not is_full and self._is_stop(text):
            LOG.warning("⛔ 非授权会话尝试触发熔断词（已忽略）：%s", chat_id)
            self.store.audit("stop_word_denied", f"{chat_id} {text}")
        if is_full and self.commands.is_command(text):   
            LOG.info("⌨️ 命令: %s", text[:80])
            reply = self.commands.handle(text, contact)
            self.sender.send_text(reply, to_name=to_name)
            self._record_out(chat_id, reply)
            self.store.audit("command", f"{chat_id} {text[:120]}")
            return
        if self.commands.is_paused():                     
            LOG.info("⏸ 已停机，记录但不回复：[%s] %s", to_name, text[:60])
            return
        
        if is_full and self._check_confirm(chat_id, to_name, text):
            return
        
        has_prefix, task_text = split_task_prefix(text)   
        if has_prefix:
            if not task_text:
                msg = "前缀后头还没写要做什么，直接说事儿。"
                self.sender.send_text(msg, to_name=to_name)
                self._record_out(chat_id, msg)
                return
            if not is_full:
                self.sender.send_text(self.brain.say_in_persona(
                    "cannot", chat_id, f"对方要求：{task_text[:80]}；当前不是完整好友模式，不能执行"),
                    to_name=to_name)
                self.store.audit("task_denied", f"{chat_id} mode={contact.get('mode')}")
                return
            
            
            self._begin_task(chat_id, to_name, task_text)
            return
        raw = None  
        if ("<refermsg" in (text or "")) or (getattr(m, "msg_type", "") in
                                              ("文件/链接/卡片", "链接/文件", "引用")):
            getter = getattr(self.reader, "raw_message", None)
            if getter:
                try:
                    raw = getter(chat_id, getattr(m, "local_id", None))
                except Exception as e:  
                    LOG.debug("引用原文读取失败: %r", e)
            quote = parse_quote_xml((raw or {}).get("content") or text)
            if quote:
                note = format_quote(quote)
                paths: list[str] = []
                if quote.get("md5"):
                    qres = self.media.download_quoted_image(quote["md5"], chat_id)
                    if qres.get("ok"):
                        paths.append(qres["path"])
                    else:
                        note += f"（被引用图片本机没解密出来：{qres.get('error')}）"
                item = {"text": "", "msg_key": getattr(m, "msg_key", ""),
                        "origin": current_processing_origin(chat_id), "sender": getattr(m, "sender", ""),
                        "ts": time.time(), "media": {"note": note, "paths": paths}}
                self.rounds.add(chat_id, to_name, item)
                LOG.info("🧺 入轮：%s（引用消息，图=%d）", chat_id, len(paths))
        
        is_media = bool(getattr(m, "is_media", False))   
        item = {"text": "" if is_media else text, "sender": getattr(m, "sender", ""),
                "origin": current_processing_origin(chat_id),
                "msg_key": getattr(m, "msg_key", ""), "ts": time.time()}
        if is_media:
            res = self.media.download(m)
            note = self.media.summarize_for_context(m, res)
            paths: list[str] = []
            if res.get("ok") and res.get("kind") in ("image", "emoji", "file", "video") \
                    and not str(res.get("path") or "").lower().endswith((".wxgf", ".dat")):
                _p = str(res.get("path") or "")   
                if _p.lower().endswith((".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp")):   
                    paths.append(_p)
                    if res.get("kind") == "video":
                        note = (note + "\n[下面是这条视频的**截图画面**（本机不点开播放），按截图回答；看不见就说没看清，不要拿别的图代替]")
                
                try:
                    if not os.path.exists(res.get("path") or ""):
                        LOG.info("🧹 媒体已按配置清理，不写入路径：%s",
                                 os.path.basename(res.get("path") or ""))
                    elif self.store.set_media_path(m.msg_key, res["path"]):
                        LOG.info("📎 媒体已落盘入库：%s", os.path.basename(res["path"]))
                except Exception as e:  
                    LOG.warning("媒体路径回写失败：%r", e)
            elif not res.get("ok"):
                LOG.warning("媒体处理失败：%s", res.get("error"))
                
                
                note = ("[对方的这条消息你没能看到（图/视频/文件没显示出来）。"
                        "按真人反应处理：说没看到、请对方再发一次，或直接问一句；"
                        "禁止使用：占位符/缓存/加载/系统/接口/文件/参数/日志/错误/XML 这类词]")
                if res.get("kind") == "video":
                    note += "\n[别归因网络；只说没拿到，请对方点开播放再发或发文件]"
            item["media"] = {"note": note, "paths": paths}
            try:
                self._enrich_async(item.get("msg_key") or "",
                                   kind=str(res.get("kind") or ""),
                                   path=str(res.get("path") or ""),
                                   chat_id=chat_id,
                                   asset_version=str(res.get("asset_version") or ""),
                                   asset_id=str(res.get("asset_id") or ""),
                                   media_status=str(res.get("status") or ""))
            except Exception as e:  
                LOG.debug("媒体转写排队失败: %r", e)
        
        
        
        try:
            from bridge import enrich as _en0
            _u = _en0.find_url(text) or _en0.find_url(str((raw or {}).get("content") or ""))
            if _u:
                self._enrich_async(item.get("msg_key") or "", url=_u)
        except Exception as e:  
            LOG.debug("链接转写排队失败: %r", e)
        item["intent"] = intent_result
        if not is_media and text and not intent_result:
            self._prefetch_intent(chat_id, text, msg_key=item["msg_key"])
        self.rounds.add(chat_id, to_name, item)
        LOG.info("🧺 入轮：%s（当前待处理 %d 条）", chat_id, self.rounds.pending(chat_id))
    
    def _process_round(self, chat_id: str, to_name: str, items: list[dict]) -> None:
        """处理一轮聚合消息（1..N 条），回复一次。"""
        
        
        
        _org = current_processing_origin(chat_id) or {}
        batch_id = str(_org.get("round_id") or "") or "%s:%d" % (chat_id, int(time.time() * 1000))
        texts = [it.get("text") or "" for it in items if (it.get("text") or "").strip()]
        notes = [it["media"]["note"] for it in items
                 if it.get("media") and it["media"].get("note")]
        image_paths: list[str] = []
        for it in items:
            med = it.get("media") or {}
            image_paths.extend(med.get("paths") or [])   
        if len(texts) > 1:
            text = ("[对方连续发来 %d 条消息]\n" % len(texts)) + "\n".join(texts)
        else:
            text = texts[0] if texts else ""
        ask = text
        if notes:
            ask = (text + "\n" + "\n".join(notes)).strip() if text else "\n".join(notes)
        if not ask:
            return
        LOG.info("🧺 轮处理：%s 条=%d 图=%d 文本=%s", chat_id, len(items),
                 len(image_paths), (text or notes[0])[:60])
        round_meta = items[0].get("_round") or {}  
        first_ts = float(round_meta.get("first_ts") or items[0].get("ts") or time.time())
        
        if self.fatigue.enabled:
            key = items[0].get("msg_key") or f"round:{int(time.time() * 1000)}"
            act = self.fatigue.on_user_message(chat_id, to_name, key, text or ask,
                                               n_msgs=len(items))
            if act == "enqueue":
                info = self.fatigue.summary(chat_id)
                LOG.info("😴 疲劳积压：入队（状态 %s，队列 %d，F=%.0f）",
                         info["state"], info["queue"], info["F"])
        taboo_tokens = getattr(self, "taboo_tokens", set())

        def block_reason(draft: str, *, sources: int = 0, weather: str = "") -> str:
            reason = reply_block_reason(draft, taboo_tokens=taboo_tokens,
                                        sources=sources, weather=weather)
            if reason:
                LOG.warning("回复未提交（%s）", reason)
                try:
                    self.store.audit(reason, f"chat={chat_id} len={len(draft)}")
                except Exception as exc:  
                    LOG.debug("回复拦截审计写入失败: %s", type(exc).__name__)
            return reason

        t0 = time.time()
        r = self.brain.reply(ask, image_paths=image_paths or None,
                             chat_id=chat_id, round_items=items)   
        cost = int((time.time() - t0) * 1000)
        if not r.get("ok"):
            LOG.error("生成失败: %s", r.get("error"))
            self.store.audit("brain_error", str(r.get("error"))[:300])
            self._note_brain_failure(r.get("error"))   
            self._record_round_metrics(chat_id, items, text, first_ts, cost, {}, 0)
            fallback = self.brain.say_in_persona("failed", chat_id, f"对方说：{text[:80]}")
            if fallback and not block_reason(fallback):
                self.sender.send_text(fallback, to_name=to_name)
            return
        try:
            r["text"] = self.brain.polish_outbound(str(r.get("text") or ""), text)
        except Exception as _pe:  
            LOG.debug("出口终检调用失败: %r", _pe)
        if not str(r.get("text") or "").strip():
            LOG.warning("生成结果为空，按完整回复兜底")
            fallback = self.brain.say_in_persona("failed", chat_id, f"对方说：{text[:80]}")
            if fallback and not block_reason(fallback):
                self.sender.send_text(fallback, to_name=to_name)
            return
        
        try:
            if bool((self.cfg.get("business") or {}).get("enabled")):
                from bridge import business as _biz
                _b = _biz.get_binding(self.store, chat_id)
                if _b and _biz.intake_missing(_b, self.cfg):
                    threading.Thread(
                        target=_biz.capture_intake,
                        args=(self.store, self.cfg, chat_id, text, self.brain.llm),
                        name=f"intake-{chat_id}", daemon=True).start()
        except Exception as e:  
            LOG.debug("商家新客抽取失败（忽略）: %r", e)
        out = r["text"]
        sources = int(r.get("research_sources") or 0)
        weather = str(r.get("weather") or "")
        reason = block_reason(out, sources=sources, weather=weather)
        if reason == "taboo_reply_blocked":
            return
        if reason:
            out = self.brain.say_in_persona("no_source", chat_id, f"对方问：{text[:80]}")
            if not out or block_reason(out):
                return

        
        if not r.get("is_task"):
            req_like = looks_like_request(text) or looks_like_request(ask)
            if self.claim_guard.suspicious(
                    out, task_ran=False, request_like=req_like,
                    recent_success=self.claim_guard.recent_success(chat_id)):
                LOG.warning("⚠️ 拦截谎报完成（无任务执行却声称完成），要求重写")
                self.store.audit("claim_guard_hit", out[:150])
                fixed = self.brain.rewrite_no_false_claim(out)
                if fixed and not claims_completion(fixed):
                    out = fixed
                else:
                    out = "还没弄好，我先看看情况。"
                LOG.info("   重写后: %s", out[:120])

        
        
        
        
        
        
        
        
        try:
            if self.store:
                from bridge import report as _rp
                if _rp.business_on(self, chat_id):
                    
                    
                    try:
                        from bridge.delivery_kit import compliance as _cg
                        _bcfg = self.cfg.get("business") or {}
                        if bool(_bcfg.get("compliance_guard", True)):
                            _new, _r = _cg.guard(out)
                            if _r.get("action") != "pass":
                                self.store.audit(
                                    "compliance_guard",
                                    f"{_r.get('rule')} hit={_r.get('hit')} | {str(out)[:100]}")
                                out = _new
                    except Exception as _e:  
                        LOG.debug("话术边界检查失败（放行）: %r", _e)
                    _k = _rp.classify_escalation(self.brain.llm, out)
                    if _k:
                        _rp.notify(self, _k, chat_id, to_name, text,
                                   reason="机器人说需要老板定")
                        
                        self.store.audit("escalate_detected", f"{chat_id} {text[:60]}")  
        except Exception as e:  
            LOG.debug("请示老板识别失败（忽略）: %r", e)

        
        if not str(out or "").strip() or block_reason(out, sources=sources, weather=weather):
            return

        
        if r.get("is_task"):
            msg = (f"要动手的话，请用「{TASK_PREFIX}」开头把指令发我，比如：\n"
                   f"{TASK_PREFIX} {text[:60]}\n"
                   f"我收到后会先跟你确认执行词，确认完才执行。")
            if block_reason(msg):
                return
            self.sender.send_text(msg, to_name=to_name)
            self._record_out(chat_id, msg, batch_id)
            self.store.audit("task_prefix_required", f"{chat_id} {text[:80]}")
            return

        
        if not claims_completion(out):
            req_like = looks_like_request(text) or looks_like_request(ask)
            if req_like and (promises_action(out) or
                             (not has_negated_action(out)
                              and llm_promises(self.brain.llm, out))):
                LOG.warning("⚠️ 拦截空承诺（聊天路径不可能执行）：%s", out[:80])
                self.store.audit("promise_guard_hit", out[:150])
                msg = (f"这条我当聊天处理，没动手。要我真去弄就用「{TASK_PREFIX}」开头再发一遍。")
                self.sender.send_text(msg, to_name=to_name)
                self._record_out(chat_id, msg, batch_id)
                self._on_turn(chat_id, text, msg)
                return

        
        try:
            _extra = self.fatigue.extra_delay(chat_id) if self.fatigue.enabled else 0.0
            if _extra > 0:
                LOG.info("⏳ 群/会话爆发，额外等待 %.1fs（拟人 + 防刷屏）", _extra)
                time.sleep(_extra)
        except Exception as e:  
            LOG.debug("爆发延迟失败: %r", e)

        t_send0 = time.time()          
        res = self.sender.send_bubbles(out, to_name=to_name)
        send_ms = int((time.time() - t_send0) * 1000)
        self._record_round_metrics(chat_id, items, text, first_ts, cost, res, send_ms)
        if not res.get("ok") and not res.get("dry_run") \
                and "间隔不足" in str(res.get("reason", "")) \
                and not res.get("deferred"):
            self._defer_chat_reply(chat_id, to_name, out, batch_id=batch_id,
                                   deadline_ts=time.time() + self.defer_deadline)
            return
        if not res.get("ok") and not res.get("dry_run"):
            if self._handle_send_failure(chat_id, to_name, out, batch_id, res):
                return
            
            
            try:
                self.store.audit("reply_dropped",
                                 f"{chat_id} reason={str(res.get('reason') or '')[:90]}")
                LOG.warning("⚠️ 回复未被补偿处理，丢弃留痕：%s %s",
                            chat_id, str(res.get("reason") or "")[:90])
            except Exception:  
                pass
        if res.get("ok") and not res.get("dry_run") and not res.get("deduped"):
            for p in (res.get("parts") or [out]):
                self._record_out(chat_id, p, batch_id)
            self._on_turn(chat_id, text, out)
            self._flush_receipt(chat_id)   
        elif res.get("dry_run"):
            for p in (res.get("parts") or [out]):
                self._record_out(chat_id, p, batch_id)
                self.store.audit("dryrun_reply", p[:300])
            self._on_turn(chat_id, text, out)
        elif res.get("deferred"):
            sent_texts = res.get("sent_texts") or []
            for p in sent_texts:
                self._record_out(chat_id, p, batch_id)
            if sent_texts:
                self._on_turn(chat_id, text, out)

    
    def _record_round_metrics(self, chat_id: str, items: list[dict], text: str,
                              first_ts: float, gen_ms: int, res: dict,
                              send_ms: int) -> None:
        """记录「等待 / 生成 / 发送 / 首气泡 / 整轮」五段耗时。

        等待是有意为之，单独一列；优化时只看 gen/send 两列。
        """
        try:
            from bridge import metrics
            round_meta = items[0].get("_round") or {}
            flush_ts = float(round_meta.get("flush_ts") or 0)
            wait_ms = int((flush_ts - first_ts) * 1000) if flush_ts else 0
            timings = [t for t in (res.get("timings") or []) if t]
            now = time.time()
            first_ms = (int((timings[0] - first_ts) * 1000) if timings
                        else int((now - first_ts) * 1000))
            total_ms = (int((timings[-1] - first_ts) * 1000) if timings
                        else first_ms)
            metrics.record({
                "chat": chat_id, "items": len(items), "chars": len(text or ""),
                "wait_ms": wait_ms, "gen_ms": int(gen_ms or 0),
                "send_ms": int(send_ms or 0), "first_ms": first_ms,
                "total_ms": total_ms,
                "bubbles": len(res.get("parts") or []) or 1,
                "ok": bool(res.get("ok") or res.get("dry_run")),
                
                "bubble_ms": [int(x) for x in (res.get("bubble_ms") or [])],
                "gap_ms": [int(x) for x in (res.get("gap_ms") or [])],
            })
            bub = sum(int(x) for x in (res.get("bubble_ms") or []))
            gap = sum(int(x) for x in (res.get("gap_ms") or []))
            self.store.audit(
                "round_timing",
                f"wait={wait_ms} gen={int(gen_ms or 0)} send={int(send_ms or 0)} "
                f"first={first_ms} total={total_ms} n={len(items)}"
                f" bub={bub} gap={gap}")
            LOG.info("⏱ 耗时：等待 %dms | 生成 %dms | 发送 %dms | 首气泡 %dms | 整轮 %dms",
                     wait_ms, int(gen_ms or 0), int(send_ms or 0), first_ms, total_ms)
        except Exception as e:  
            LOG.debug("耗时打点失败: %r", e)

    
    
    

    def _defer_chat_reply(self, chat_id: str, to_name: str, out: str,
                          tries: int = 0, deadline_ts: float | None = None,
                          batch_id: str | None = None) -> None:
        """限流拦截时的**延迟补发**（修复"连发丢回复"）。

        ★ v2.9.0（A3）：加有效期（默认 60s，用户要求"拉长一点"）。
        过期仍发不出去就丢弃并审计 `send_expired`，避免旧回复插进新对话。
        """
        if tries >= 2:
            self.store.audit("send_dropped", out[:80])
            LOG.warning("延迟补发 %d 次仍被限流，放弃: %s", tries, out[:40])
            return
        if deadline_ts and time.time() > deadline_ts:
            self.store.audit("send_expired", f"tries={tries} {out[:60]}")
            LOG.info("⌛ 延迟补发已过期（%.0fs），丢弃: %s", self.defer_deadline, out[:40])
            return
        delay = 3.4 + random.uniform(0.4, 1.6)
        ttl = max(1, int((deadline_ts or time.time() + self.defer_deadline) - time.time()))  
        mid = f"{batch_id or time.time_ns()}:deferred"
        if delay >= ttl:
            self.store.audit("send_expired", f"try={tries} ttl={ttl}")
            return
        if self.store.queue_outbox(mid, to_name, out, delay=int(delay + 0.999),
                                   error="defer:rate", chat_id=chat_id, ttl=ttl):
            self.store.audit("send_deferred", f"delay={delay:.1f}s ttl={ttl}")
        else:
            self.store.audit("send_deferred_rejected", f"try={tries}")

        
        
        
        
        
        
        
        
        
        

    def _on_turn(self, chat_id: str, user_text: str, reply_text: str) -> None:
        """一轮对话结束：推进关系/情绪（按 relation.mode 分派，失败不影响主流程）。"""
        try:
            
            
            
            
            _is_rp = self.relation.is_roleplay_for(chat_id)  
            _assess = (_roleplay_assess(self, chat_id, user_text)
                       if _is_rp else None)
            self.relation.on_turn(chat_id, user_text, reply_text, assess=_assess)
            if not _is_rp:
                _maybe_assess(self, chat_id, user_text, reply_text)   
        except Exception as e:  
            LOG.debug("状态演化失败（忽略）: %r", e)

    @property  
    def _heartbeat_path(self) -> str:
        return os.path.join(ROOT, "data", "heartbeat.json")
    def _beat(self, note: str = "") -> None:
        """写心跳。supervisor 靠它识别"进程活着但卡死"。R17：加锁防主线程/守护线程竞态。"""
        import json
        try:
            with _HB_LOCK:
                d = {"ts": int(time.time()), "pid": os.getpid(), "note": note,
                     "reader": getattr(self.reader, "last_engine", "")}
                tmp = self._heartbeat_path + ".tmp"
                with open(tmp, "w", encoding="utf-8") as f:
                    json.dump(d, f, ensure_ascii=False)
                os.replace(tmp, self._heartbeat_path)
        except Exception as e:  
            LOG.debug("心跳写入失败: %r", e)

    def _keep_hb(self, seconds: float = 420.0, note: str = "busy") -> None:
        """R17：长耗时同步键鼠发送/提醒/收消息处理期间续命心跳（有上限）。

        背景：主线程同步发送多气泡可超过 180 秒（20:34、21:44 两次被 supervisor 判假死强杀，
        发送状态停在 unknown）。只在已知的长操作期间由守护线程续写心跳，上限 420 秒；
        真卡死超过上限仍会停搏，由 supervisor 照旧拉起。
        """
        try:
            self._hb_keep_note = str(note or "busy")
            self._hb_keep_until = max(float(getattr(self, "_hb_keep_until", 0) or 0),
                                      time.time() + float(seconds))
        except Exception:
            pass

    def _hb_keeper_tick(self, now: float | None = None) -> bool:
        """守护线程单步：仍在长操作续命窗口内 → 写一次心跳并返回 True。"""
        try:
            _now = time.time() if now is None else float(now)
            if _now >= float(getattr(self, "_hb_keep_until", 0) or 0):
                return False
            self._beat(str(getattr(self, "_hb_keep_note", "busy") or "busy"))
            return True
        except Exception:
            return False

    def _hb_keeper_loop(self) -> None:
        while bool(getattr(self, "_hb_keep_running", False)) and _running:
            try:
                self._hb_keeper_tick()
            except Exception:
                pass
            time.sleep(5.0)

    
    
    
    
    
    def _business_silent(self, chat_id: str) -> bool:
        """该会话是否属于"商家链路已关停"→ 应静默。

        只对 mode_type=business 生效；普通好友/角色/群完全不受影响。
        商家开但没配店名/职务时不静默（仍按客人接待，由身份段缺失兜底）。
        """
        try:
            if not self.relation or self.relation.mode_type(chat_id) != "business":
                return False
            return not bool((self.cfg.get("business") or {}).get("enabled"))
        except Exception:  
            return False

    def _maybe_refresh_digest(self) -> None:
        """启动/周期检查长期记忆：缺失或超过配置小时数就在后台重建。"""
        try:
            if self._digest_refreshing:
                return
            if time.time() < float(getattr(self, "_digest_retry_after", 0)):
                return                     
            d = self.digest.load()
            age = time.time() - int((d or {}).get("updated_at") or 0)
            hours = float((self.cfg.get("memory", {}) or {}).get(
                "digest_refresh_hours", 6) or 6)
            if d and age < hours * 3600:
                LOG.debug("长期记忆：%.1f 小时前更新，跳过", age / 3600)
                return
            LOG.info("长期记忆：%s，后台生成中…",
                     "缺失" if not d else f"已超过 {hours:g}h")
            self._digest_refreshing = True
            threading.Thread(target=self._refresh_digest, daemon=True).start()
        except Exception as e:  
            LOG.warning("长期记忆检查失败: %r", e)
    def _refresh_digest(self) -> None:
        try:
            d = self.digest.build(limit=400)
            if d.get("_failed"):
                self._note_digest_failure(str(d.get("reason") or "unknown"))
                return
            self._digest_fail_streak = 0
            self._digest_retry_after = 0
            LOG.info("长期记忆已刷新：画像 %d 条 / 偏好 %d 条",
                     len(d.get("user_profile") or []), len(d.get("preferences") or []))
        except Exception as e:  
            self._note_digest_failure(f"exception:{type(e).__name__}")
        finally:
            self._digest_refreshing = False

    def _sync_runtime_flags(self) -> None:
        """★ v4.0.2（审核 P0-03）：把控制台开关同步到运行进程。

        控制台的「干跑 / 主动问候」写的是 `config.override.yaml`；旧实现只在启动时
        读一次，页面改了要重启才生效，用户会以为已经关了。这里按文件 mtime 变化
        重新合并配置并应用；CLI 显式传了 --dry-run/--send 时以 CLI 为准。
        """
        
        
        
        _files = (os.path.join(ROOT, "config.yaml"),
                  os.path.join(ROOT, "config.secret.yaml"), _OVERRIDE)
        try:
            mtime = max([os.path.getmtime(f) for f in _files if os.path.exists(f)] or [0.0])
        except OSError:
            mtime = 0.0
        if self._flags_mtime is not None and mtime == self._flags_mtime:
            return
        self._flags_mtime = mtime
        try:
            c = _effective_config()
        except Exception as e:  
            LOG.warning("运行开关同步失败（沿用当前值）: %r", e)
            return
        if self._dry_forced is None:
            dr = bool((c.get("sender") or {}).get("dry_run", True))
            if dr != bool(self.sender.dry_run):
                LOG.info("运行开关变更：dry_run=%s（来自配置）", dr)
                self.sender.dry_run = dr
                self.dry_run = dr
        pa = bool((c.get("proactive") or {}).get("enabled", False))
        if pa != bool(getattr(self.proactive, "enabled", pa)):
            LOG.info("运行开关变更：proactive=%s（来自配置）", pa)
            self.proactive.enabled = pa
        for _pe in getattr(self, "extra_proactives", []):
            _pe.enabled = pa

    def run(self, seconds: int = 0, once: bool = False, replay_last: int = 0) -> None:
        
        
        try:
            from bridge.delivery_kit import migrations as _mig
            _m = _mig.run_all()
            if (_m.get("config") or {}).get("added") or (_m.get("db") or {}).get("from"):
                LOG.info("配置/DB 迁移：%s", _m)
        except Exception:  
            LOG.warning("启动迁移失败（继续启动）", exc_info=True)
        try:
            _n = self.store.mark_stale_tasks(24)
            if _n:
                LOG.info("任务清理：%d 条超过 24h 的 running 标为 stale", _n)
        except Exception:  
            LOG.debug("任务 stale 清理失败（忽略）", exc_info=True)
        try:
            _a = self.store.compact_audit(30, 20000)
            if _a:
                LOG.info("审计清理：移除 %d 条旧/高频噪声", _a)
        except Exception:  
            LOG.debug("审计清理失败（忽略）", exc_info=True)
        self._beat("starting")
        
        try:
            if bool((self.cfg.get("update") or {}).get("enabled")):
                from bridge.delivery_kit import updater as _up
                threading.Thread(target=_up.auto_check, name="update_check", daemon=True).start()
        except Exception:  
            LOG.debug("更新检查启动失败（忽略）", exc_info=True)
        self._maybe_refresh_digest()
        info = self.reader.self_info()
        LOG.info("=" * 62)
        LOG.info("本机账号 : %s", info.get("nick_name") or info.get("username"))
        for c in self.contacts:
            LOG.info("会话     : %s (%s) 模式=%s", c["name"], c["wxid"], c["mode"])
        LOG.info("模式     : %s", "🧪 DRY-RUN（不发送）" if self.sender.dry_run else "🔴 真实发送")
        LOG.info("任务执行 : %s | 主动问候 : %s", "开" if self.agent.enabled else "关",
                 "开" if self.proactive.enabled else "关")
        if self.extra_proactives:
            LOG.info("附加主动 : %s", "、".join(
                f"{c.get('name')}({c.get('wxid')})" for c in self.contacts
                if c.get("proactive") and not c.get("is_group")
                and c.get("wxid") != self.target))
        LOG.info("风格护栏 : %s", self.style_guard.describe())
        LOG.info("关系状态（按联系人分别记录）：")
        for _line in self.state_engine.all_summaries().splitlines():
            LOG.info("  %s", _line.strip())
        try:
            from bridge import winsta as _ws
            LOG.info("输入桌面 : %s（交互式=%s）", _ws.current(), _ws.is_interactive())
        except Exception:  
            pass
        LOG.info("保险     : 间隔≥%ss / 每小时≤%s / 熔断词 %s",
                 self.sender.min_interval, self.sender.max_per_hour, self.stop_words or "无")
        LOG.info("=" * 62)

        if not self.sender.dry_run:
            from bridge import wechat_guard as _wg  
            _ok_warm, _why = _wg.warmup_allowed(self.cfg)
            if _ok_warm and self.sender.warmup():
                LOG.info("发送层就绪（%s）", _why)
            else:
                LOG.info("本轮不预热：%s（首次发送时再激活）", _why)
                self.store.audit("uia_warmup_skipped", _why)

        
        try:
            missed = self.wb.recover_unreported()
            for m in missed:
                who = next((c["name"] for c in self.contacts
                            if c["wxid"] == m["chat_id"]), m["chat_id"])
                from bridge.untrusted import audit_if_suspicious, wrap
                audit_if_suspicious(self.store, m["text"], source="workbuddy_recovered")
                body = self.brain.speak_result(wrap(m["text"], source="workbuddy_recovered"))
                if not body:
                    body = m["text"][:600]
                self.sender.send_system(body, to_name=who)
                self._record_out(m["chat_id"], body)
                self.store.audit("wb_task_recovered",
                                 f"chat={m['chat_id']} sid={m['sid']}")
                
                path = self._archive_task(
                    m["chat_id"], m.get("prompt") or "（重启补报的 wb 任务）",
                    m["text"], m["sid"], kind="wb_recovered")
                if path:
                    self.store.audit("task_archived", path)
                LOG.info("↩️ wb 补报完成 → %s（sid=%s）", who, m["sid"])
        except Exception as e:  
            LOG.warning("wb 结果补报失败: %r", e)

        cursors: dict[str, str | None] = {}
        rcfg = self.cfg.get("reader", {}) or {}
        backfill_on_start = bool(rcfg.get("backfill_on_start", True))
        backfill_max = int(rcfg.get("backfill_max", 50000))
        backfill_page = int(rcfg.get("backfill_page", 5000))
        for c in self.contacts:
            key = f"cursor:{c['wxid']}"
            cur = self.store.get_cursor(key)
            
            if backfill_on_start:
                try:
                    if hasattr(self.reader, "fetch_all"):
                        hist = self.reader.fetch_all(
                            c["wxid"], page=backfill_page, max_messages=backfill_max)
                    else:
                        hist = self.reader.fetch(c["wxid"], limit=backfill_max)
                except Exception as e:  
                    hist = []
                    LOG.warning("历史回填读取失败 %s: %r", c["name"], e)
                added = 0
                skipped = 0
                old = self.store.recent_messages(c["wxid"], limit=backfill_max)
                seen = {(int(x.get("ts") or 0), x.get("direction"), (x.get("content") or ""))
                        for x in old}
                for mm in hist:
                    
                    
                    if mm.ts and (time.time() - int(mm.ts)) <= self.stale_skip_seconds:
                        continue
                    sig = (int(mm.ts or 0), mm.direction, mm.content or "")
                    if sig in seen:
                        skipped += 1
                        continue
                    seen.add(sig)
                    if self.store.add_message(
                            msg_key=mm.msg_key, chat_id=mm.chat_id, sender=mm.sender,
                            direction=mm.direction, msg_type=mm.msg_type,
                            content=mm.content, media_path=mm.media_path, ts=mm.ts, historical=True):
                        added += 1
                if hist:
                    _last = hist[-1]
                    _fresh = bool(_last.ts) and \
                        (time.time() - int(_last.ts)) <= self.stale_skip_seconds
                    if _fresh:
                        
                        LOG.info("历史回填 %s：末条为 %d 秒内新消息，游标不前进，交给轮询",
                                 c["name"], int(time.time() - int(_last.ts)))
                    else:
                        cur = _last.msg_key
                        self.store.set_cursor(key, cur)
                LOG.info("历史回填 %s：读到 %d 条，新入库 %d 条，跳过重复 %d 条",
                         c["name"], len(hist), added, skipped)
            if cur is None:
                seed = self.reader.fetch(c["wxid"], limit=int(
                    rcfg.get("initial_lookback", 10)))
                added = 0
                for mm in seed:
                    if self.store.add_message(
                            msg_key=mm.msg_key, chat_id=mm.chat_id, sender=mm.sender,
                            direction=mm.direction, msg_type=mm.msg_type,
                            content=mm.content, media_path=mm.media_path, ts=mm.ts, historical=True):
                        added += 1
                if seed:
                    cur = seed[-1].msg_key
                    self.store.set_cursor(key, cur)
                LOG.info("初始化 %s：回溯 %d 条，新入库 %d 条", c["name"], len(seed), added)
            cursors[c["wxid"]] = cur

        if replay_last:
            for c in self.contacts:
                msgs = [x for x in self.reader.fetch(c["wxid"], limit=replay_last)
                        if x.direction == "in"]
                LOG.info("回放 %s：%d 条入站消息", c["name"], len(msgs))
                for mm in msgs:
                    self.handle(mm, c)
                    if not _running:
                        break
            if once or not seconds:
                self._finish()
                return

        deadline = time.time() + seconds if seconds else None
        next_proactive = time.time() + self.proactive_interval
        self._beat("started")
        self._hb_keep_running = True
        try:
            threading.Thread(target=self._hb_keeper_loop, name="hb_keeper",
                             daemon=True).start()
        except Exception:
            self._hb_keep_running = False

        while _running and not paths.stop_requested():
            # R16：微信进程/主窗异常退出 → 立即停止助手轮询/发送/主动引擎与 UIA；
            # 只续写心跳（note=halted:wechat-down）避免被 supervisor 误判假死；人工重启 loop 后恢复。
            try:
                from bridge import wechat_gate as _wg
                _alive = _wg.ensure_alive(self.store, LOG)
                if not _alive.get("ok"):
                    self._beat("halted:wechat-down")
                    time.sleep(max(1.0, float(getattr(self, "interval", 2) or 2)))
                    continue
            except Exception as _wge:
                LOG.debug("微信状态检查异常: %r", _wge)
            
            if not self.commands.is_paused():
                self.fatigue.tick()
            for c in self.contacts:
                if not _running:
                    break
                chat_id, key = c["wxid"], f"cursor:{c['wxid']}"
                new_cursor = None
                try:
                    new, new_cursor = self.reader.poll(chat_id, cursors.get(chat_id),
                                                       lookback=self.lookback)
                    for mm in new:
                        if mm.direction != "in":
                            continue
                        stale = self.stale_skip_seconds > 0 and time.time() - mm.ts > self.stale_skip_seconds
                        origin = None if stale else self._message_origin_for(chat_id)
                        input_key = self.store.canonical_message_key(mm.msg_key, mm.ts)
                        if not self.store.add_message(
                                msg_key=input_key, chat_id=mm.chat_id, sender=mm.sender,
                                direction=mm.direction, msg_type=mm.msg_type, content=mm.content,
                                media_path=mm.media_path, ts=mm.ts, origin=origin, historical=stale):
                            continue
                        mm.msg_key = input_key
                        if self.stale_skip_seconds > 0 and \
                                (time.time() - mm.ts) > self.stale_skip_seconds:
                            LOG.info("🗃 过期消息（%.0f 分钟前）只存档不回复: %s",
                                     (time.time() - mm.ts) / 60,
                                     (mm.content or "")[:40].replace("\n", " "))
                            self.store.audit("stale_skipped",
                                             f"age={int(time.time() - mm.ts)}s {mm.msg_key}")
                            continue
                        self.store.audit("recv", f"{mm.msg_type} {mm.content[:120]}")
                        LOG.info("📩 收到 [%s][%s] %s", c["name"], mm.msg_type,
                                 (mm.content or "")[:80].replace("\n", " "))
                        self._keep_hb(420.0, "handling")
                        try:
                            with processing_origin(origin): self.handle(mm, c)
                        finally:
                            self._hb_keep_until = 0.0
                        if not _running:
                            break
                    if new_cursor and new_cursor != cursors.get(chat_id):
                        cursors[chat_id] = new_cursor
                        self.store.set_cursor(key, new_cursor)
                except Exception as e:  
                    
                    
                    if new_cursor and new_cursor != cursors.get(chat_id):
                        cursors[chat_id] = new_cursor
                        try:
                            self.store.set_cursor(key, new_cursor)
                        except Exception:  
                            pass
                    LOG.warning("轮询异常（%s，继续）: %r", c["name"], e)

            self._keep_hb(420.0, "reminders")
            try:
                self._tick_reminders()          
            finally:
                self._hb_keep_until = 0.0
            self._tick_reports()            
            self._beat(f"cursors={len(cursors)}")   

            try:                            
                if self._may_send():
                    self._keep_hb(420.0, "flush")
                    try:
                        n = self.sender.flush_queue()
                    finally:
                        self._hb_keep_until = 0.0
                else:
                    n = 0
                if n:
                    LOG.info("🔁 重发成功 %d 条", n)
            except Exception as e:  
                LOG.warning("重发队列异常（继续）: %r", e)

            
            for c in [x for x in self.contacts if not x.get("is_group")]:
                try:
                    self.episodes_extractor.maybe_extract_async(c["wxid"], c["name"])
                except Exception as e:  
                    LOG.debug("情景记忆调度异常（忽略）: %r", e)

            if time.time() >= self._last_digest_check:   
                self._last_digest_check = time.time() + 300
                self._maybe_refresh_digest()

            
            
            
            if time.time() >= next_proactive:
                next_proactive = time.time() + self.proactive_interval

                def _proactive_once() -> None:
                    if not self._may_send():
                        return
                    try:
                        r = self.proactive.tick()
                        if r.get("sent"):
                            LOG.info("👋 主动问候已发出: %s", str(r.get("text"))[:60])
                    except Exception as e:  
                        LOG.warning("主动引擎异常（继续）: %r", e)
                    
                    for _pe in getattr(self, "extra_proactives", []):
                        try:
                            _r = _pe.tick()
                            if _r.get("sent"):
                                LOG.info("👋 附加主动已发出 → %s: %s",
                                         _pe.target, str(_r.get("text"))[:60])
                        except Exception as e:  
                            LOG.warning("附加主动引擎异常（%s，继续）: %r", _pe.target, e)

                threading.Thread(target=_proactive_once, daemon=True).start()

            if time.time() >= self._last_flags_sync:   
                self._last_flags_sync = time.time() + 60
                self._sync_runtime_flags()

            if once or (deadline and time.time() >= deadline):
                break
            time.sleep(self.interval)

        self._finish()
    def _finish(self) -> None:
        self._hb_keep_running = False
        LOG.info("已停止。统计: %s", self.store.stats())
        self.store.close()

def build_parser() -> argparse.ArgumentParser:
    """★ v4.0.2（P0-03）：--dry-run/--send 改为**可选**。

    原来这里是 `add_mutually_exclusive_group(required=True)`，而 supervisor 已不再
    固定传 --send → 守护拉起时 argparse 直接报错 rc=2，服务起不来（实测 3 次连崩）。
    现在两个开关都不传 = 以 config 的 sender.dry_run 为准。
    """
    ap = argparse.ArgumentParser()
    g = ap.add_mutually_exclusive_group()
    g.add_argument("--dry-run", action="store_true", help="只生成不发送（覆盖配置）")
    g.add_argument("--send", action="store_true", help="真实发送（覆盖配置）")
    ap.add_argument("--seconds", type=int, default=0)
    ap.add_argument("--once", action="store_true")
    ap.add_argument("--replay-last", type=int, default=0)
    return ap

def main() -> None:
    try:
        from bridge.delivery_kit import crashhook
        crashhook.install()
    except Exception:  
        pass
    ap = build_parser()
    args = ap.parse_args()

    cfg = load_config(os.path.join(ROOT, "config.yaml"))
    try:
        from bridge import dailylog as _dl
        _dl.install(os.path.join(ROOT, "logs"), "loop")
    except Exception:  
        pass
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s [%(levelname)s] %(message)s", datefmt="%H:%M:%S")

    signal.signal(signal.SIGINT, _stop)
    try:
        signal.signal(signal.SIGTERM, _stop)
    except Exception:
        pass

    
    
    if args.dry_run and args.send:
        ap.error("--dry-run 与 --send 不能同时使用")
    _dry: bool | None = True if args.dry_run else (False if args.send else None)
    loop = Loop(cfg, dry_run=_dry)
    if args.seconds:
        import threading
        threading.Timer(args.seconds, lambda: _stop(None, None)).start()
    loop.run(seconds=args.seconds, once=args.once, replay_last=args.replay_last)

if __name__ == "__main__":
    main()
