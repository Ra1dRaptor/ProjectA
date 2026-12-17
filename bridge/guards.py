# -*- coding: utf-8 -*-
"""bridge.guards — 安全闸门（v2.5.0 从 loop.py 拆出，D9）

包含：
  · 高危词表与 LLM 风险分类
  · 执行词确认（唯一词、单条气泡、单次询问）
  · pending（待确认项）持久化
  · 熔断词判定

本模块是 Loop 的 mixin：所有方法都通过 self 访问 Loop 的成员
（store / sender / brain / commands / wb / _record_out …）。
"""
from __future__ import annotations

import hashlib
import hmac
import logging
import os
import re as _re
import time

from bridge.text_sim import lcs_len as _lcs_len  

LOG = logging.getLogger("loop")











_TOPIC_PREFIX_RE = (
    _re.compile(r"^(?:每天|每日|天天|每周|每星期|每个星期|每晚|每早)\s*"),
    
    _re.compile(r"^(?:早上|早晨|清晨|上午|中午|下午|傍晚|晚上|晚间|夜里|凌晨)?\s*"
                r"[0-9一二三四五六七八九十两]{1,3}\s*(?:点|时|:：)"
                r"\s*[0-9一二三四五六七八九十]{0,3}\s*(?:分|半)?\s*"),
    _re.compile(r"^(?:提醒我|叫我|通知我|推送|推|发给|发|播报|报|推荐|预报|提醒)\s*"),
)


def _topic_core(t: str) -> str:
    """剥掉频率/时点/动作前缀，只留"话题本身"，用于判是不是同一件事。

    ★ v6.5.17（2026-12-01 自查）：`supersede_reminders` 原来在**原文**上算最长公共
      子串，共同前缀（"每天早上六点推送"）会把不同话题抬过阈值：
        · "每天早上六点推送天气预报" × "每天早上六点推送早间新闻" → LCS=8 → 误取消
        · "每天早上八点叫我起床"     × "每天早上八点叫我吃饭"     → LCS=8 → 误取消
      剥掉前缀后比的是"天气预报"vs"早间新闻"（LCS=2）、"起床"vs"吃饭"（LCS=0），
      不再互相误杀；而真正改时间的说法（"给示例市天气预报"×"推送天气预报"）仍命中。
    """
    s = str(t or "").strip()
    changed = True
    while changed and s:
        changed = False
        for rx in _TOPIC_PREFIX_RE:
            m = rx.match(s)
            if m:
                s = s[m.end():].strip(" 　，,。.、")
                changed = True
    return s or str(t or "").strip()


def supersede_reminders(store, chat_id: str, rid: int, what: str,
                        min_lcs: int = 4) -> list:
    """把同一话题的旧 daily 提醒停掉，返回被取消的 [(id, text)]。

    ★ v6.5.16（2026-11-30 19:34 实录）：用户说「每天的天气预报给我改到6点钟」，
      系统新建了 6 点那条，却没取消原来的 8 点 —— 从次日起每天收两遍。
      改时间＝替换。判据是最长公共子串 ≥ 4（"给示例市天气预报"/"推送天气预报" → "天气预报"）；
      不用 ≥3，否则「早间新闻」和「晚间新闻」（同为"间新闻"）会互相误杀。
    """
    out = []
    try:
        for old in store.pending_daily_reminders(chat_id):
            if int(old["id"]) == int(rid):
                continue
            _na, _ob = _topic_core(str(what)), _topic_core(str(old["text"]))
            _n = _lcs_len(_na, _ob)
            
            if _n >= int(min_lcs) and _n >= 0.5 * min(len(_na), len(_ob)):
                if store.cancel_reminder(int(old["id"]),
                                         f"superseded by #{rid} {str(what)[:24]}"):
                    out.append((int(old["id"]), str(old["text"])))
    except Exception as e:  
        LOG.debug("旧提醒替换失败（忽略）: %r", e)
    return out


















def looks_like_complaint(llm, text: str, *, ctx: str = "") -> bool | None:
    """兼容入口：投诉判定（转 semantic.business_judge 的 complaint 维度）。

    v5.0.0：签名新增 llm；单参数旧调用没有合法语义，故意不兼容，
    以便"还在用词表"的调用点直接报错暴露，而不是静默继续。
    返回 True/False；None = LLM 不可用（调用方自行决定保守动作）。
    """
    from bridge import semantic as _sem
    d = _sem.business_judge(llm, text, ctx=ctx)
    if d is None:
        return None
    return str(d.get("complaint") or "none") != "none"






HIGH_RISK_PATTERNS = (
    
    "删除", "删掉", "清空", "格式化", "抹掉", "销毁", "remove", "delete",
    "del ", "rm ", "rmdir", "format", "wipe",
    
    "覆盖", "替换掉", "移动到", "移走", "改名",
    
    "c:\\windows", "system32", "注册表", "regedit", "hosts", "启动项",
    "计划任务", "环境变量", "防火墙", "卸载",
    
    "转账", "付款", "支付", "发红包", "下单", "购买",
    
    "密码", "token", "密钥", "api key", "cookie", "浏览器数据",
)
CONFIRM_WORDS = {"确认", "确定", "是的", "对", "做吧", "同意", "yes", "y", "ok", "好"}   






_DEFAULT_CONFIRM_PHRASE = ""   


def _phrase_digest(phrase: str, salt_hex: str) -> str:
    """执行词的加盐摘要（配置只存 salt+digest，不存明文）。"""
    return hashlib.pbkdf2_hmac("sha256", phrase.encode("utf-8"),
                               bytes.fromhex(salt_hex), 120_000).hex()


def biz_partial_answer_allowed(complaint: str, hits: list) -> bool:
    """P1-06 判定规则：非严重投诉 + 有命中 → 先答已知部分，不整句转人工。"""
    return str(complaint or "none").lower() != "severe" and bool(hits)


BOOKING_WORDS = ("预约", "订", "取货", "到店", "上门", "看房", "试驾", "挂号")


def should_skip_biz_reminder(chat_id: str, text: str, cfg: dict | None = None,
                             actor: str = "you") -> bool:
    """商家会话里的预约类问句，不落"提醒我"（纯函数，可单测）。

    2026-12-08（五审 P1-09）：实测 B07 —— 顾客问"周末能取吗"，系统同时转人工
    又给顾客建了一条他没要的取货提醒。规则：商家会话 + 预约类词 + 非用户明确
    自用提醒（actor != you_explicit）→ 跳过落库。
    """
    try:
        from bridge.persona_v4_store import is_business_chat
        if not is_business_chat(str(chat_id or ""), cfg):
            return False
    except Exception:  
        return False
    if str(actor or "you").lower() == "you_explicit":
        return False
    return any(k in str(text or "") for k in BOOKING_WORDS)


class GuardMixin:
    def _note_digest_failure(self, reason: str) -> None:
        """长期记忆刷新失败仅留本地日志、审计和重试时间。"""
        streak = int(getattr(self, "_digest_fail_streak", 0)) + 1
        self._digest_fail_streak = streak
        wait = min(7200, 300 * (2 ** (streak - 1)))
        self._digest_retry_after = time.time() + wait
        try:
            old = self.digest.load() or {}
            age_h = (time.time() - int(old.get("updated_at") or 0)) / 3600.0
        except Exception:  
            age_h = -1
        LOG.warning("长期记忆刷新失败（%s）：沿用 %.1f 小时前的快照，%d 分钟后重试",
                    reason, age_h, max(1, wait // 60))
        try:
            self.store.audit("digest_fail", f"reason={reason} streak={streak}")
        except Exception:  
            pass
        
        
        
        
        if streak >= 3:
            try:
                self.store.audit(
                    "digest_fail_alert_suppressed",
                    f"streak={streak} age_h={age_h:.0f} reason={reason[:40]}")
            except Exception:  
                pass

    
    def _classify_message(self, text: str, chat_id: str, *, msg_key: str = "") -> dict:
        from bridge import intent

        if not text:
            return {}
        origin = self._message_origin_for(chat_id)
        if msg_key:
            from bridge.persona_v4_store import recorded_origin_matches
            if not recorded_origin_matches(self.store, origin, [msg_key]):
                return {}
        ctx = self._recent_ctx(chat_id, excluded=(msg_key,) if msg_key else ())
        ids = [r["id"] for r in self.store.reminder_candidates(chat_id)] if not str(chat_id).endswith("@chatroom") else ()
        return intent.classify(self.brain.llm, text, ctx=ctx, reminder_ids=ids, dedupe_current=False)

    def _maybe_set_reminder(self, text: str, chat_id: str, *, classified=None, source_key: str = "") -> None:
        """语义确定操作，持久化只接受本会话唯一 ID 或准确的既有主体/地点。"""
        import hashlib
        import unicodedata
        from bridge import reminders

        if not text or str(chat_id).endswith("@chatroom"):
            return
        try:
            d = self._classify_message(text, chat_id, msg_key=source_key) if classified is None else classified
            if "reminder" not in (d.get("intents") or ()):
                return
            candidates = self.store.reminder_candidates(chat_id)
            entries = d.get("reminders") or ([d["reminder"]] if d.get("reminder") else [])
            event = source_key or hashlib.sha256(f"{chat_id}:{text}".encode()).hexdigest()
            now = time.time()
            seen = set()
            receipts = []

            def exact(value):
                return " ".join(unicodedata.normalize("NFKC", str(value or "")).casefold().split())

            for index, item in enumerate(entries[:4]):
                action = item.get("action") or "clarify"
                subject = str(item.get("subject") or "").strip()[:80]
                location = str(item.get("location") or "").strip()[:50]
                what = str(item.get("what") or "").strip()[:160]
                kind = str(item.get("kind") or "task")
                actor = str(item.get("actor") or "")
                row = None
                if action in ("modify", "cancel"):
                    target = item.get("target_id")
                    if type(target) is int:
                        hits = [r for r in candidates if r["id"] == target]
                    else:
                        hits = [r for r in candidates if (
                            subject and exact(r["identity"].get("subject")) == exact(subject)
                            and exact(r["identity"].get("location")) == exact(location)
                            and (not item.get("kind") or r["identity"].get("kind") == kind)
                        ) or (not subject and not location and what and exact(r["text"]) == exact(what))]
                    if len(hits) != 1:
                        ids = "、".join(f"#{r['id']} {r['text'][:28]}" for r in candidates[:5])
                        receipts.append(f"没改动提醒。请指定提醒编号。{ids}" if ids else "没找到可修改的提醒。")
                        continue
                    row = hits[0]
                if action == "clarify" or (action == "cancel" and row is None):
                    receipts.append("这条提醒要新增、改期还是取消？先不改动已有提醒。")
                    continue
                repeat = (row or {}).get("repeat_rule", "") if row else (
                    str(item.get("repeat") or "").strip().lower()
                    if str(item.get("repeat") or "").strip().lower() in ("daily", "weekdays") else "")
                
                _wt_for_parse = str(item.get("when_text") or "")
                if "工作日" in _wt_for_parse:
                    repeat = "weekdays"
                parsed = reminders.parse(_wt_for_parse, now=now,
                                         force_repeat=repeat in ("daily", "weekdays")) if action != "cancel" else None
                if action != "cancel" and (not parsed or parsed["due_ts"] <= int(now)):
                    hint = f"提醒 #{row['id']}" if row else (what or "这件事")
                    receipts.append(f"{hint} 的时间没确定，请说一下具体时间。")
                    continue
                if action == "add" and (not what or actor not in ("me", "you")):
                    receipts.append("提醒事项或执行人没确定，先不创建。")
                    continue
                key = (action, (row or {}).get("id"), (parsed or {}).get("due_ts"), exact(what), repeat, actor)
                if key in seen:
                    continue
                seen.add(key)
                origin = self._message_origin_for(chat_id)
                request_key = f"{event}:{index}"
                if action == "add" and actor == "me" and not repeat and kind == "task":
                    from bridge import semantic
                    allowed = semantic.can_schedule_chat_contact(self.brain.llm, what)
                    if allowed is not True:
                        receipts.append("这件事不能确认会在聊天里完成，先不作承诺。")
                        continue
                    pid = self.store.add_promise(chat_id, parsed["due_ts"], what, source_key=request_key, origin=origin)
                    receipts.append(f"行，{parsed['when_text']}在这儿联系你。")
                    self.store.audit("promise_added", f"id={pid}")
                    continue
                identity = {"subject": subject or what, "location": location, "kind": kind,
                            "actor": actor, "origin": origin}
                rid, status = self.store.update_reminder_request(chat_id, request_key, action,
                    target_id=(row or {}).get("id"), due_ts=(parsed or {}).get("due_ts"),
                    text=what, repeat_rule=repeat, identity=identity)
                if not rid:
                    receipts.append("提醒没有变更，请核对编号和时间。")
                elif status != "replayed":
                    if action == "cancel":
                        receipts.append(f"提醒 #{rid} 已取消。")
                    else:
                        stamp = str(parsed["when_text"])
                        body = (row or {}).get("text") or what
                        receipts.append(f"提醒 #{rid}：{stamp}，{body}。")
                    self.store.audit("reminder_" + action, f"id={rid}")
            if receipts:
                self._receipts()[chat_id] = "\n".join(dict.fromkeys(receipts))
        except Exception as exc:  
            LOG.warning("提醒没有写入：%s", type(exc).__name__)


    def _receipts(self) -> dict:
        """回执暂存：{chat_id: text}。兼容旧版单字符串字段。"""
        cur = getattr(self, "_receipt_pending", None)
        if not isinstance(cur, dict):
            self._receipt_pending = {}
        return self._receipt_pending

    def _business_paused(self, chat_id: str) -> bool:
        try:
            if not bool((self.cfg.get("business") or {}).get("enabled")):
                return False
            from bridge import business as _biz
            
            
            if not _biz.get_binding(self.store, chat_id):
                return False
            
            _role = ((self.cfg.get("business") or {}).get("role") or {})
            if not (str(_role.get("shop_name") or "").strip()
                    or str(_role.get("staff_title") or "").strip()):
                return False
            return _biz.paused(self.store, chat_id)
        except Exception:  
            return False

    def _owner_name(self) -> str:
        """转人工通知发给谁：有全功能权限的那个人。

        ★ 2026-11-19：原实现取 `contacts[0]`。加新好友时把它插到列表第一位，
          通知就发给了那个好友本身（实锤：好友收到“客户需要你：…”）。
          顺序固定为：business.owner_name → 第一个 mode=full 的联系人 → 单会话目标。
        """
        _cfg = self.cfg or {}
        _o = ((_cfg.get("business") or {}).get("owner_name") or "").strip()
        if _o:
            return _o
        for c in (getattr(self, "contacts", None) or []):
            if str(c.get("mode") or "") == "full" and c.get("name"):
                return str(c.get("name"))
        _w = _cfg.get("wechat") or {}
        return str(_w.get("send_name") or _w.get("target_display") or "")

    def _message_origin_for(self, chat_id: str) -> dict:
        from bridge import persona_v4_store as ledger

        brain = self.brain
        profile = brain.profile_for(chat_id) if hasattr(brain, "profile_for") else ""
        persona = brain.persona_for(chat_id) if hasattr(brain, "persona_for") else None
        return ledger.message_origin(self.store, chat_id, getattr(self, "cfg", None),
                                     profile=profile, persona=persona)

    def _run_scoped_round(self, chat_id: str, to_name: str, items: list[dict]) -> None:
        from bridge import persona_v4_store as ledger
        from bridge.store import processing_origin

        origin = self._message_origin_for(chat_id)
        keys = [str(it["msg_key"]) for it in items if it.get("msg_key")]
        if not origin or not ledger.recorded_origin_matches(self.store, origin, keys):
            self.store.audit("round_scope_changed", f"messages={len(keys)}")
            return
        captured = [it["origin"] for it in items if it.get("origin")]
        if any(not ledger.same_origin(saved, origin) for saved in captured):
            self.store.audit("round_scope_changed", f"messages={len(keys)}")
            return
        origin["base_msg_id"] = self.store.chat_watermark(chat_id)
        origin["round_id"] = str(((items[0].get("_round") or {}).get("id") if items else "") or
                                 ((items[0].get("msg_key") or "") if items else "") or time.time_ns())
        with processing_origin(origin):
            self._process_round(chat_id, to_name, items)

    def _recent_ctx(self, chat_id: str, limit: int = 6, *, excluded=()) -> str:
        """前置语义、召回和正式回复使用同一授权历史；失败时不回退裸会话。"""
        try:
            from bridge import persona_v4_store as ledger
            from bridge.store import current_processing_origin

            origin = current_processing_origin(chat_id) or self._message_origin_for(chat_id)
            rows = ledger.authorized_history(self.store, origin, limit=limit + len(excluded),
                                             excluded=excluded)[-limit:]
        except Exception as exc:  
            LOG.debug("授权历史不可读：%s", type(exc).__name__)
            return ""
        lines = []
        for r in rows:
            who = "对方" if r.get("direction") == "in" else "我"
            if who == "对方" and str(chat_id).endswith("@chatroom"):
                who = "一位群成员"
            content = str(r.get("content") or "").strip().replace("\n", " ")
            if content:
                lines.append(f"{who}：{content[:80]}")
        return "\n".join(lines)

    def _business_handoff(self, chat_id: str, to_name: str, text: str) -> bool:
        """商家场景：投诉/退款/受伤等 → 暂停自动回并转人工。"""
        try:
            
            
            
            from bridge import persona_v4_store as _bz
            if not _bz.is_business_chat(chat_id, self.cfg):
                return False
            if not bool((self.cfg.get("business") or {}).get("enabled")):
                return False
            from bridge import intent as _it
            from bridge import business as _biz
            
            
            
            _bind = _biz.get_binding(self.store, chat_id) if self.store else {}
            _biz_cfg = self.cfg.get("business") or {}
            _role = (_biz_cfg.get("role") or {})
            
            
            
            
            if not (str(_role.get("shop_name") or "").strip()
                    or str(_role.get("staff_title") or "").strip()):
                return False
            
            
            
            
            
            
            _scope = (str((_bind or {}).get("scope") or "")
                      or str(_biz_cfg.get("default_scope") or "") or chat_id)
            
            if str(chat_id).endswith("@chatroom"):
                try:
                    from bridge import persona_v4_store as _pvg
                    _scope = (_pvg.group_business_scope(chat_id, self.cfg)
                              or _scope)
                except Exception:  
                    pass
            
            
            
            
            
            if not _bind and not str(_biz_cfg.get("default_scope") or "").strip():
                return False
            _ctx = self._recent_ctx(chat_id)
            _d = None
            try:
                from bridge import semantic as _sem
                _d = _sem.business_judge(self.brain.llm, text, ctx=_ctx)
            except Exception as e:  
                LOG.warning("商家语义判定异常（按保守动作处理）: %r", e)
                _d = None

            _why = ""
            if _d is None:
                
                
                _handoff = True
                _why = "语义判定不可用，保守转人工"
            else:
                _handoff = bool(_d.get("handoff"))
                if _handoff:
                    _why = str(_d.get("reason") or "语义判定需转人工")
                elif _d.get("needs_facts"):
                    
                    
                    
                    
                    _has_kb = bool(_biz.list_kb(self.store, _scope)) if self.store else False
                    _hits = []
                    if _has_kb:
                        try:
                            
                            
                            _hits = _biz.search_kb_multi(self.store, _scope, text, limit=3)
                        except Exception as e:  
                            LOG.debug("知识库召回失败（按无相关内容处理）: %r", e)
                            _hits = []
                    if not _hits:
                        _handoff = True
                        _why = (f"需要业务事实但知识库没有相关内容（scope={_scope}）"
                                if _has_kb else
                                f"需要业务事实但知识库为空（scope={_scope}）")
            
            
            
            if _handoff and str((_d or {}).get("complaint") or "none") != "severe":
                _partial = []
                try:
                    if self.store:
                        _partial = _biz.search_kb_multi(self.store, _scope, text, limit=3) or []
                except Exception as e:  
                    LOG.debug("部分可答判定失败（按整句转人工）: %r", e)
                    _partial = []
                if biz_partial_answer_allowed((_d or {}).get("complaint"), _partial):
                    LOG.info("商家复合问：%d 条可答事实，先答已知部分（原判：%s）",
                             len(_partial), _why or "语义判定")
                    self.store.audit("business_partial_answer",
                                     f"{chat_id} hits={len(_partial)} why={_why or '-'}")
                    _handoff = False
            if not _handoff:
                return False
            _owner = self._owner_name()
            
            
            
            _notified = "unavailable"
            try:
                from bridge import report as _rp
                
                
                _lvl = str((_d or {}).get("complaint") or "none")
                if _lvl == "severe":
                    _kind = "complain"
                elif "知识库" in (_why or ""):
                    _kind = "escalate"
                else:
                    _kind = "need"
                _notified = _rp.notify(self, _kind, chat_id, to_name, text,
                                       reason=_why or "语义判定需转人工",
                                       urgent=(_lvl == "severe"))
            except Exception as e:  
                LOG.debug("report.notify 失败（回退朴素通知）: %r", e)
            
            
            
            if str(_notified or "") == "unavailable" and _owner and _owner != to_name:
                try:                              
                    _t = _biz.titles(self.cfg)
                    self.sender.send_text(f"{_t['guest']}需要你：{text[:60]}（会话 {chat_id[-6:]}）",
                                          to_name=_owner)
                except Exception:  
                    pass
            
            
            
            
            try:
                
                
                if str(_owner or "") != str(to_name or ""):
                    _biz.pause(self.store, chat_id, 120)
                    self.store.audit("handoff_pause", f"{chat_id} 120min")
            except Exception as e:  
                LOG.debug("转人工暂停失败（忽略）: %r", e)
            
            
            try:
                _msg = f"这个我让{_biz.titles(self.cfg)['owner']}看一下，稍等。"
            except Exception:  
                _msg = "这个我让老板看一下，稍等。"
            msg = _msg
            self.sender.send_text(msg, to_name=to_name)
            self._record_out(chat_id, msg)
            
            self.store.audit("handoff", f"{chat_id} {text[:60]} | {_why or '-'}")
            LOG.warning("🙋 转人工：%s %s（%s）", chat_id, text[:40], _why or "-")
            return True
        except Exception as e:  
            LOG.debug("转人工判定失败（忽略）: %r", e)
            return False

    def _growth_pre(self, chat_id: str, text: str, *, classified=None) -> bool:
        """「提升自己」入口：立目标 / 回打卡。返回 True 表示已处理。"""
        if str(chat_id or "").endswith("@chatroom"):
            return False                      
        if not bool((self.cfg.get("growth") or {}).get("enabled", True)):
            return False
        try:
            from bridge import growth
            msg = growth.capture(self, chat_id, text, ctx=self._recent_ctx(chat_id),
                                 classified=classified) or growth.checkin(self, chat_id, text)
            if not msg:
                return False
            result = self.sender.send_text(msg, to_name=self._name_of(chat_id) or None) or {}
            if result.get("ok") and not result.get("dry_run"):
                self._record_out(chat_id, str(result.get("text") or msg))
            self._flush_receipt(chat_id)
            return True
        except Exception as e:  
            LOG.debug("成长入口异常（忽略）: %r", e)
            return False

    def _resolve_self_account_identity(self) -> dict:
        """解析当前本机账号 (wxid + 昵称) 的成对证据（CO-R9-006）。

        仅信任当前 reader 的 self_info，或同一 wxid 的只读副本补证；缺账号 ID、
        缺昵称、读取异常、账号与本人 wxid 不一致时返回 {} → 上层零入轮零限流。
        """
        try:
            from bridge.groups import resolve_self_account
            return resolve_self_account(getattr(self, "reader", None),
                                        getattr(self, "cfg", {}) or {})
        except Exception:
            return {}

    def _resolve_self_account_nick(self) -> str:
        ident = GuardMixin._resolve_self_account_identity(self)
        return str(ident.get("nick_name") or "") if ident else ""

    def _group_prepare(self, contact: dict, text: str, raw_content: str | None = None,
                       mention_ids: list[str] | None = None,
                       mention_meta: str | None = None):
        """群消息预处理（必须 @ / 每群限流）。返回 (是否处理, 文本)。

        CO-R10-006：只采用 reader 从消息库可信 source 字段提取的 mention_ids /
        mention_meta；raw_content 仅为旧调用签名兼容保留，绝不从正文/引用解析 @ 账号。
        """
        try:
            from bridge.groups import group_prepare
            ident = GuardMixin._resolve_self_account_identity(self)
            _nick = str(ident.get("nick_name") or "") if ident else ""
            _acct = str(ident.get("wxid") or "") if ident else ""
            names = [_nick] if _nick else []
            try:
                _media = self.store.has_recent_media(str(contact.get("wxid") or ""), 1800)
            except Exception:
                _media = False
            return group_prepare(text, contact, names, store=self.store,
                                 has_recent_media=_media,
                                 mention_ids=mention_ids,
                                 self_account_id=_acct,
                                 mention_meta=mention_meta)
        except Exception as e:
            LOG.debug("群消息预处理失败（忽略）: %r", e)
            return False, ""

    def _may_send(self) -> bool:
        """统一外发闸：暂停或熔断后，提醒/回执/主动/任务结果一律不发。"""
        try:
            
            
            
            val = getattr(self, "_running", None)
            if val is None:
                try:
                    from bridge import loop as _loop_mod
                    val = getattr(_loop_mod, "_running", True)
                except Exception:  
                    val = True
            if val is False:
                return False
            return not self.commands.is_paused()
        except Exception:  
            return True

    def _name_of(self, chat_id: str) -> str:
        """chat_id → 配置里的会话显示名；找不到返回空（宁可跳过也不发错人）。"""
        for c in (getattr(self, "contacts", None) or []):
            if str(c.get("wxid") or "") == str(chat_id or ""):
                return str(c.get("name") or "")
        return ""

    def _shape_chat_template(self, text: str, chat_id: str) -> str:
        """★ v4.7.0：让**系统模板/确定性文本**也遵守当前 profile 的输出习惯。

        实锤（11-15）：某档案说好「不用标点、短句」，但提醒回执
        「⏰ 记下了：11-16 02:00 提醒你…」、商家话术、周复盘等模板直接走
        `sender.send_text()`，绕过 `brain._apply_profile_style`，带标点书面语
        照样出门。此前只在 Brain 生成路径与主动消息路径做了整形，模板漏网。

        边界（刻意不做全局 Sender 下沉，避免影响安全链路）：
          · 只用于**聊天类模板**（提醒回执、提醒文案、群提醒、追问时间）；
          · 执行词确认 / 任务回执 / 商家通知等安全与结构化文本保持原样，
            避免把确认词、任务内容拆成多气泡或抹掉必要标点；
          · 非 real_me 类 profile 的 `_apply_profile_style` 原样返回，零影响。
        """
        try:
            from bridge.brain import _apply_profile_style
            brain = getattr(self, "brain", None)
            persona = brain.persona_for(str(chat_id or "")) if brain else {}
            return _apply_profile_style(str(text or ""), persona)
        except Exception as _e:  
            LOG.debug("模板整形跳过（保留原稿）: %r", _e)
            return str(text or "")

    def _flush_receipt(self, chat_id: str | None = None) -> None:
        """把"记下了"回执发出去（发失败就留着，下个 tick 再试，不丢）。"""
        box = self._receipts()
        key = str(chat_id) if chat_id else next(iter(box), "")
        txt = box.get(key, "")
        if not txt:
            return
        if not self._may_send():
            return                      
        box.pop(key, None)
        to_name = self._name_of(key) or None
        try:
            res = self.sender.send_system(txt, to_name=to_name)
            if (res or {}).get("ok") or (res or {}).get("dry_run"):
                self.store.audit("reminder_receipt", f"{key} {txt[:80]}")
                LOG.info("🧾 提醒回执已发：%s", txt[:40])
            else:
                box[key] = txt
        except Exception as e:  
            box[key] = txt
            LOG.debug("回执发送失败（留待重试）: %r", e)

    def _tick_media_backfill(self) -> None:
        """补齐最近 48 小时的图片/表情（停机、失败、未 @ 都可能漏），每 5 分钟最多 3 条。

        只补图片和表情（纯本地解密/HTTP，不碰键鼠）；视频有预览操作，不自动补。
        """
        try:
            from types import SimpleNamespace
            rows = self.store.conn.execute(
                "SELECT chat_id,msg_key,msg_type,content,ts FROM messages"
                " WHERE direction='in' AND dup_of IS NULL AND ts>=?"
                " AND (msg_type LIKE '%图片%' OR msg_type LIKE '%表情%')"
                " AND (media_path IS NULL OR media_path='')"
                " ORDER BY ts DESC LIMIT 3",
                (int(time.time()) - 48 * 3600,)).fetchall()
            for r in rows:
                d = dict(r)
                key = str(d.get("msg_key") or "")
                lid = None
                try:
                    lid = int(key.rsplit(":", 2)[-2])
                except (ValueError, IndexError):
                    try:
                        lid = int(key.rsplit(":", 1)[-1])
                    except (ValueError, IndexError):
                        lid = None
                m = SimpleNamespace(
                    chat_id=str(d.get("chat_id") or ""),
                    msg_key=key, msg_type=str(d.get("msg_type") or ""),
                    content=str(d.get("content") or ""),
                    ts=int(d.get("ts") or 0), local_id=lid, shard=None)
                res = self.media.download(m)
                if res.get("ok") and res.get("path"):
                    self.store.set_media_path(key, res["path"])
                    self.store.audit("media_backfill",
                                     f"{m.chat_id} {os.path.basename(res['path'])}")
                    LOG.info("🖼 媒体补齐：%s", os.path.basename(res["path"]))
        except Exception as e:  
            LOG.debug("媒体补齐失败（忽略）: %r", e)

    def _group_reminder_record_sent(self, cid: str, gmk: str, txt: str) -> None:
        """群提醒成功后的单一历史记账（Sender 已按稳定 _send_id 入账则跳过）。"""
        _already = False
        try:
            with self.store._lock:
                _gr = self.store.conn.execute(
                    "SELECT 1 FROM messages WHERE msg_key=? OR msg_key LIKE ? LIMIT 1",
                    (gmk, gmk + ":seg:%")).fetchone()
            _already = _gr is not None
        except Exception:  
            _already = False
        try:
            if not _already:
                self.store.add_message(msg_key=gmk, chat_id=cid, sender="self",
                                       direction="out", msg_type="文本",
                                       content=txt, ts=int(time.time()))
            self._pin_scope(cid, gmk)
        except Exception as _e:  
            LOG.debug("群提醒写库失败: %r", _e)

    def _tick_group_reminders(self) -> None:
        """群每日提醒：到点发送；每个提醒每天只发一次。

        CO-R7-004：业务 ID 固定为 `<chat>:grem:<rid>:<due_day>`；发送显式
        `requeue=False`（由定时器唯一拥有重试，队列不再另建）；签名支持在调用前
        选定，调用中的 TypeError 视作可能已越过边界 → 待核对不二次调用；
        预占原子校验 enabled 与 time_hm。
        """
        import inspect as _inspect

        def _supported(fn, names):
            try:
                ps = _inspect.signature(fn).parameters
            except Exception:  
                return set()
            if any(p.kind == p.VAR_KEYWORD for p in ps.values()):
                return set(names)
            return {n for n in names if n in ps}

        try:
            if not self._may_send():
                return
            now = time.localtime()
            day = time.strftime("%Y-%m-%d", now)
            try:
                _grace = int((self.cfg.get("guard") or {}).get(
                    "group_reminder_grace_minutes", 360) or 360)
            except Exception:  
                _grace = 360
            rows = self.store.due_group_reminders_window(time.time(), _grace)
            _gd = getattr(self, "_group_rem_defer_until", None)
            for r in rows:
                _gkey = (int(r["id"]), str(r.get("due_day") or day))
                if _gd is not None and time.time() < float(_gd.get(_gkey, 0) or 0):
                    continue
                cid = str(r.get("chat_id") or "")
                to_name = self._name_of(cid)
                if not to_name:
                    self.store.audit("group_reminder_skipped",
                                     f"id={r['id']} 找不到群 {cid}")
                    continue
                _txt = self._shape_chat_template(str(r.get("text") or ""), cid)
                _due_day = str(r.get("due_day") or day)
                _g_sid = f"{cid}:grem:{int(r['id'])}:{_due_day}"
                if not bool(getattr(self.sender, "dry_run", False)):
                    _mk = self.store.mark_group_reminder_sent
                    _mkw = _supported(_mk, {"time_hm"})
                    try:
                        _claimed = _mk(r["id"], _due_day, **(
                            {"time_hm": str(r.get("time_hm") or "")} if "time_hm" in _mkw else {}))
                    except Exception as _pe:  
                        LOG.error("群提醒 #%s 预占失败，本轮不发（避免重复投递）: %r",
                                  r["id"], _pe)
                        try:
                            self.store.audit("group_reminder_preclaim_failed",
                                             "id=%s %r" % (r["id"], _pe))
                        except Exception:  
                            pass
                        continue
                    if not _claimed:
                        LOG.info("群提醒 #%s 当天名额已被占用/已停用/计划已变更，本 worker 跳过",
                                 r["id"])
                        try:
                            self.store.audit("group_reminder_claim_lost",
                                             f"id={r['id']} day={_due_day}")
                        except Exception:  
                            pass
                        continue
                _send = self.sender.send_text
                _skw = _supported(_send, {"_send_id", "requeue", "to_name"})
                _call_kw = {}
                if "to_name" in _skw:
                    _call_kw["to_name"] = to_name
                if "requeue" in _skw:
                    _call_kw["requeue"] = False
                _explicit_sid = "_send_id" in _skw
                if _explicit_sid:
                    _call_kw["_send_id"] = _g_sid
                try:
                    res = _send(_txt, **_call_kw)
                except Exception as _se:  
                    
                    LOG.warning("群提醒 #%s 发送调用异常 → 待核对不二次调用: %r",
                                r["id"], _se)
                    res = {"ok": False, "unknown": True, "review": True,
                           "hold_state": "unknown",
                           "reason": f"exception:{type(_se).__name__}"}
                _res = res or {}
                _g_ok = bool(_res.get("ok"))
                _g_dry = bool(_res.get("dry_run"))
                if _g_ok and _g_dry:
                    self.store.audit("group_reminder_dryrun",
                                     f"id={r['id']} 演练未真正发送，保持待发")
                    LOG.info("🧪 群提醒 #%s 演练（不标已发）", r["id"])
                elif _g_ok:
                    GuardMixin._group_reminder_record_sent(self, cid, _g_sid, _txt)
                    self.store.audit("group_reminder_sent",
                                     f"id={r['id']} {cid} {str(r.get('text'))[:60]}")
                    _late = int(r.get("late_minutes") or 0)
                    LOG.info("⏰ 群提醒 #%s → %s%s：%s", r["id"], to_name,
                             (f"（补发，晚了 {_late} 分钟）" if _late >= 5 else ""),
                             str(r.get("text"))[:40])
                else:
                    _rsn = str(_res.get("reason") or "")
                    _hold_state = str(_res.get("hold_state") or "")
                    _held = bool(
                        _res.get("unknown") or _res.get("queued") or _res.get("requeued") or _res.get("partial")
                        or _res.get("submitted") or _res.get("presubmit_blocked")
                        or _res.get("review") or _hold_state
                        or _rsn.startswith(("gui-failed:", "submit-error:",
                                            "keymouse:unverified", "keymouse:unknown",
                                            "keymouse:draft-left", "presubmit:")))
                    if _held:
                        if _hold_state not in ("draft-left", "unknown", "blocked"):
                            _hold_state = ("draft-left" if "draft-left" in _rsn
                                           else ("blocked" if _res.get("presubmit_blocked")
                                                 else "unknown"))
                        try:
                            if hasattr(self.store, "hold_send_segment"):
                                self.store.hold_send_segment(
                                    send_id=_g_sid, seq=0, msg_key=_g_sid,
                                    chat_id=cid, content=_txt,
                                    state=_hold_state, reason=_rsn or "unknown")
                        except Exception:  
                            pass
                        self.store.audit(
                            "group_reminder_unverified",
                            f"id={r['id']} state={_hold_state} {_rsn[:60]}")
                        LOG.warning("⚠️ 群提醒 #%s 已进入待核对（%s/%s）→ 保持预占，不自动重试",
                                    r["id"], _hold_state, _rsn[:40])
                    else:
                        # R16：用户正在操作电脑（defer:user-busy 等）是瞬时可恢复态：
                        # 回滚当日预占并稍后重试，不计失败次数（否则连续 3 次即"今日放弃"，
                        # 用户在键盘前时当晚提醒会永久丢失——2026-12-17 21:55 实测 19 秒 3 连败弃发）。
                        if _rsn.startswith("defer:"):
                            try:
                                self.store.unmark_group_reminder_sent(r["id"], _due_day)
                            except Exception as _ue:  
                                LOG.error("群提醒 #%s 回滚预占失败（今日将视为已发）: %r",
                                          r["id"], _ue)
                            self.store.audit("group_reminder_deferred",
                                             f"id={r['id']} {_rsn[:50]}")
                            LOG.info("群提醒 #%s 瞬时受阻（%s）→ 回滚预占稍后重试，不计失败",
                                     r["id"], _rsn[:40])
                            try:
                                if _gd is not None:
                                    _gd[_gkey] = time.time() + 5
                            except Exception:
                                pass
                            continue
                        _fc = self._group_reminder_fail_count(r["id"])
                        self.store.audit(
                            "group_reminder_failed",
                            "id=%s n=%s %s" % (r["id"], _fc + 1, _rsn[:50]))
                        if _fc + 1 >= 3:
                            self.store.audit(
                                "group_reminder_gaveup",
                                "id=%s 连续 %s 次未提交，今日放弃" % (r["id"], _fc + 1))
                            LOG.error("⛔ 群提醒 #%s 连续 %s 次未提交，今日放弃：%s",
                                      r["id"], _fc + 1, _rsn[:40])
                        else:
                            try:
                                self.store.unmark_group_reminder_sent(r["id"], _due_day)
                            except Exception as _ue:  
                                LOG.error("群提醒 #%s 回滚预占失败（今日将视为已发）: %r",
                                          r["id"], _ue)
                            LOG.warning("群提醒未提交 #%s（第 %s 次，回滚预占后重试）：%s",
                                        r["id"], _fc + 1, _rsn[:60])
        except Exception as e:  
            LOG.warning("群提醒扫描异常: %r", e)

    def _group_reminder_fail_count(self, rid: int) -> int:
        """今天（本地日）该群提醒"确认未提交"的次数。

        为什么查库而不是记内存：21:04 那次事故里进程正好重启，内存计数清零 →
        重启后又发一遍。库里的计数跨重启有效，且不需要给 group_reminders 加列。
        """
        try:
            import datetime as _dt
            _d0 = int(_dt.datetime.combine(_dt.date.today(), _dt.time.min).timestamp())
            with self.store._lock:
                row = self.store.conn.execute(
                    "SELECT count(*) FROM audit WHERE action='group_reminder_failed'"
                    " AND ts>=? AND detail LIKE ?",
                    (_d0, f"id={int(rid)} %")).fetchone()
            return int(row[0] or 0) if row else 0
        except Exception:  
            return 0

    def _push_content(self, chat_id: str, text: str, *, identity: dict | None = None) -> str:
        """只发送已核实的天气或新闻；同一任务可同时包含两者。"""
        from datetime import datetime
        from bridge import intent, news, weather

        item = identity or {}
        kind = item.get("kind")
        if kind == "task":
            return ""
        wanted = ({str(kind)} if kind else set())
        city = str(item.get("location") or "").strip()
        llm = getattr(getattr(self, "brain", None), "llm", None)
        if llm is not None and kind not in ("weather", "news"):
            result = intent.classify(llm, str(text or ""))
            intents = result.get("intents") or []
            if "weather" in intents:
                wanted.add("weather")
                city = city or str(result.get("city") or "").strip()
            if "search" in intents:
                from bridge import semantic
                selected = semantic.scheduled_information(llm, text)
                if selected and selected.get("news"):
                    wanted.add("news")
        
        
        
        if not wanted and llm is not None:
            try:
                from bridge import semantic as _sem
                _w = _sem.weather_want(llm, str(text or ""))
                if _w and _w.get("weather"):
                    wanted.add("weather")
                    city = city or str(_w.get("city") or "").strip()
                _n = _sem.scheduled_information(llm, str(text or ""))
                if _n and _n.get("news"):
                    wanted.add("news")
                LOG.info("推送补判：wanted=%s city=%s", sorted(wanted), city)
            except Exception as _e:  
                LOG.debug("推送补判失败（按原文发送）: %r", _e)
        weather_line = None
        if "weather" in wanted:
            try:
                weather_line = (weather.to_text(weather.fetch(city)) if city else weather.for_config(self.cfg)) or ""
            except Exception as exc:  
                LOG.info("定时天气未取得：%s", type(exc).__name__)
                weather_line = ""
        if "news" in wanted:
            try:
                day = datetime.now(news.BEIJING).date()
                rows = news.headlines(per_source=12, day=day)
            except Exception as exc:  
                LOG.info("定时新闻未核实：%s", type(exc).__name__)
                rows = []
            
            
            
            if not rows and not weather_line:
                LOG.info("定时新闻无已核实条目 → 本次不生成推送内容（不发送空提醒）")
                return ""
            for limit in range(6, 0, -1):
                
                
                _links = True
                try:
                    _c = str(chat_id or "")
                    _lst = (self.cfg.get("wechat") or {}).get("contacts") or []
                    _pref = None
                    if isinstance(_lst, dict):
                        _pref = (_lst.get(_c) or {}).get("news_links")
                    elif isinstance(_lst, list):
                        for _it in _lst:
                            if str((_it or {}).get("wxid") or "") == _c:
                                _pref = (_it or {}).get("news_links")
                                break
                    if _pref is None:
                        _pref = (self.cfg.get("news") or {}).get("links", True)
                    _links = bool(_pref)
                except Exception:  
                    _links = True
                rendered = news.render_headlines(rows, limit=limit, weather=weather_line, links=_links)
                if len(rendered) <= 1200:
                    return rendered
                
                if _links:
                    rendered = news.render_headlines(rows, limit=limit, weather=weather_line, links=False)
                    if len(rendered) <= 1200:
                        return rendered
            
            
            try:
                self.store.audit("reminder_news_over_limit",
                                 "rows=%d longest=%d" % (len(rows), max((len(str(r.get("title") or ""))
                                 for r in rows), default=0)))
            except Exception:  
                pass
            LOG.info("定时新闻有 %d 条已核实但 >1200 字，跳过本次（不谎称未核实）", len(rows))
            return ""
        if "weather" in wanted:
            
            return f"天气：{weather_line}" if weather_line else ""
        return ""


    def _tick_promises(self) -> None:
        """到期承诺只由本状态机发送；演练、未知、延期和成功各有独立判定。"""
        from bridge.persona_v4_store import same_origin
        from bridge.store import processing_origin

        now = int(time.time())
        try:
            if getattr(self.sender, "dry_run", False):
                return
            expired, interrupted = self.store.expire_promises(now)
            if expired or interrupted:
                self.store.audit("promise_sweep", f"expired={expired} unknown={interrupted}")
            due = self.store.due_promises(now)
        except Exception as e:  
            LOG.warning("承诺扫描失败：%s", type(e).__name__)
            return
        for x in due:
            cid, pid = str(x.get("chat_id") or ""), int(x["id"])
            claimed = False
            try:
                if self._business_paused(cid):
                    continue
                to_name = self._name_of(cid)
                origin = (x.get("context") or {}).get("origin") or {}
                current = self._message_origin_for(cid)
                if not (claimed := self.store.claim_promise(pid, int(time.time()))):
                    continue
                if not to_name or (origin and not same_origin(origin, current)) or (
                        not origin and str(current.get("scope") or "").startswith("rp:")):
                    self.store.finish_promise(pid, "cancelled")
                    self.store.audit("promise_scope_changed", f"id={pid}")
                    continue
                delay = min(300, 30 * 2**min(int(x.get("attempts") or 0), 4))
                with processing_origin(origin or current):
                    drafted = self._promise_text(cid, str(x.get("what") or ""))
                    if not drafted:
                        self.store.finish_promise(pid, "pending", delay=delay)
                        continue
                    shaped = self._shape_chat_template(drafted, cid)
                    res = self.sender.send_text(shaped, to_name=to_name, requeue=False) or {}
                if res.get("dry_run"):
                    self.store.finish_promise(pid, "pending")
                    continue
                if res.get("unknown") or res.get("queued") or res.get("requeued"):
                    self.store.finish_promise(pid, "unknown")
                    self.store.audit("promise_delivery_unknown", f"id={pid}")
                    continue
                if not res.get("ok"):
                    self.store.finish_promise(pid, "pending", delay=delay)
                    self.store.audit("promise_retry", f"id={pid} delay={delay}")
                    continue
                self.store.add_message(msg_key=f"{cid}:promise:{pid}", chat_id=cid, sender="self",
                    direction="out", msg_type="文本", content=str(res.get("text") or shaped),
                    ts=int(time.time()), origin=origin or current)
                if self.store.finish_promise(pid, "sent"):
                    self.store.audit("promise_kept", f"id={pid}")
            except Exception as e:  
                if claimed:
                    self.store.finish_promise(pid, "unknown")
                LOG.warning("承诺执行未确认 #%s：%s", pid, type(e).__name__)

    def _promise_text(self, chat_id: str, what: str) -> str:
        """把"当时答应的事"写成一句自然的话（不提到点/提醒/系统）。"""
        try:
            llm = getattr(getattr(self, "brain", None), "llm", None)
            if llm is None:
                return ""
            sys_p = ("你之前答应过对方一件要晚点兑现的事，现在到时候了，主动发一条过去。"
                     "用你平时的口气，一到两句，提一下当时说好的那件事，"
                     "不要提「提醒」「到点」「系统」「AI」，也不要长篇解释。")
            user = f"当时答应的事：{what}"
            out = llm.chat([{"role": "system", "content": sys_p},
                            {"role": "user", "content": user}],
                           max_tokens=120, temperature=0.7, thinking="disabled")
            return _re.sub(r"\s*\[S\d+\]", "", str(out or "")).strip()
        except Exception as e:  
            LOG.debug("承诺文案生成失败: %r", e)
            return ""

    def _prefetch_intent(self, chat_id: str, text: str, *, msg_key: str = "") -> None:
        """预取与正式分类共享同一授权历史和去重口径。"""
        try:
            from bridge import intent
            ctx = self._recent_ctx(chat_id, excluded=(msg_key,) if msg_key else ())
            ids = [r["id"] for r in self.store.reminder_candidates(chat_id)] if not str(chat_id).endswith("@chatroom") else ()
            intent.prefetch(self.brain.llm, text, ctx, reminder_ids=ids, dedupe_current=False)
        except Exception as exc:  
            LOG.debug("意图预取不可用：%s", type(exc).__name__)

    def _pin_scope(self, chat_id: str, msg_key: str) -> None:
        """入库即钉 scope（★ v6.5.14 / P0-03）。失败只记日志，不影响收消息。"""
        try:
            from bridge import persona_v4_store as _v4s
            _v4s.assign_scope_now(self.store, chat_id, msg_key, self.cfg,
                                  self.brain.profile_for(chat_id))
        except Exception as e:  
            LOG.debug("入库钉 scope 失败（忽略）: %r", e)


    def _run_due_reminder(self, item: dict) -> None:
        import inspect as _inspect
        from bridge.persona_v4_store import same_origin
        from bridge.store import processing_origin

        def _supported(fn, names):
            try:
                ps = _inspect.signature(fn).parameters
            except Exception:
                return set()
            if any(p.kind == p.VAR_KEYWORD for p in ps.values()):
                return set(names)
            return {n for n in names if n in ps}

        rid, due_ts, chat_id = item["id"], item["due_ts"], item["chat_id"]
        if self._business_paused(chat_id):
            return
        to_name = self._name_of(chat_id)
        if not to_name:
            return
        token = self.store.claim_reminder(rid, due_ts=due_ts, now_ts=int(time.time()))
        if not token:
            return
        claim = {"due_ts": due_ts, "token": token}
        submitted = False
        outcome, reason = "retry", "no_content"
        res = {}
        current = origin = {}
        text = ""
        _rem_sid = f"{chat_id}:rem:{rid}:{due_ts}"
        try:
            identity = item.get("identity") or {}
            origin = identity.get("origin") or {}
            current = self._message_origin_for(chat_id)
            if origin and not same_origin(origin, current):
                outcome = "cancelled"
            else:
                push = identity.get("kind") in ("weather", "news", "informational") or (
                    not identity and item.get("repeat_rule") in ("daily", "weekdays"))
                body = str(item.get("text") or "")
                prefix = "" if chat_id.endswith("@chatroom") else "⏰ 提醒你："
                text = self._push_content(chat_id, body, identity=identity) if push else (
                    self._shape_chat_template(f"{prefix}{body}", chat_id))
                if text.strip():
                    if not self._may_send() or self._business_paused(chat_id):
                        outcome = "disabled"
                    elif self.store.begin_reminder_submission(rid, **claim, now_ts=int(time.time())):
                        submitted = True
                        fn = self.sender.send_text
                        _skw = _supported(fn, {"to_name", "requeue", "_send_id", "_no_bubble"})
                        _call_kw = {}
                        if "to_name" in _skw:
                            _call_kw["to_name"] = to_name
                        if "requeue" in _skw:
                            _call_kw["requeue"] = False
                        if "_no_bubble" in _skw:
                            _call_kw["_no_bubble"] = push
                        if "_send_id" in _skw:
                            _call_kw["_send_id"] = _rem_sid
                        with processing_origin(origin or current):
                            try:
                                res = fn(text, **_call_kw) or {}
                            except Exception as exc:
                                reason = f"exception:{type(exc).__name__}"
                                res = {"ok": False, "unknown": True, "review": True,
                                       "hold_state": "unknown", "reason": reason,
                                       "submitted": submitted}
                        if not isinstance(res, dict):
                            res = {"ok": False, "unknown": True, "review": True,
                                   "hold_state": "unknown", "reason": "invalid-result"}
                        _hold_state = str(res.get("hold_state") or "")
                        _rsn = str(res.get("reason") or reason or "")
                        _unknown = bool(
                            res.get("unknown") or res.get("queued") or res.get("requeued")
                            or res.get("partial") or _hold_state
                            or (res.get("submitted") and not res.get("ok"))
                            or res.get("review") or res.get("presubmit_blocked"))
                        if _unknown:
                            outcome = "unknown"
                            _hs = (_hold_state if _hold_state in ("draft-left", "unknown", "blocked")
                                   else ("draft-left" if "draft-left" in _rsn
                                         else ("blocked" if res.get("presubmit_blocked")
                                               else "unknown")))
                            try:
                                if hasattr(self.store, "hold_send_segment"):
                                    self.store.hold_send_segment(
                                        send_id=_rem_sid, seq=0, msg_key=_rem_sid,
                                        chat_id=chat_id, content=str(text),
                                        state=_hs, reason=_rsn or "unknown")
                            except Exception:
                                pass
                            try:
                                self.store.audit("reminder_unverified",
                                                 f"id={rid} state={_hs} {_rsn[:60]}")
                            except Exception:
                                pass
                        elif res.get("dry_run"):
                            outcome = "dry_run"
                        elif res.get("ok"):
                            outcome = "confirmed"
                        else:
                            outcome = "retry"
                            reason = str(res.get("reason") or "not_submitted")
                    else:
                        return
        except Exception as exc:
            reason = f"exception:{type(exc).__name__}"
            if submitted:
                outcome = "unknown"
                try:
                    if hasattr(self.store, "hold_send_segment"):
                        self.store.hold_send_segment(
                            send_id=_rem_sid, seq=0, msg_key=_rem_sid,
                            chat_id=chat_id, content=str(text or ""),
                            state="unknown", reason=reason)
                except Exception:
                    pass
            else:
                outcome = "retry"
            LOG.warning("提醒 #%s 执行异常：%s", rid, reason)

        now = int(time.time())
        if outcome == "retry":
            delay = self.store.defer_reminder(rid, **claim, now_ts=now, reason=reason)
            if delay:
                LOG.info("提醒 #%s 已退避 %ss：%s", rid, delay, reason)
            return
        if self.store.settle_reminder(rid, **claim, now_ts=now, outcome=outcome) and outcome == "confirmed":
            _already = False
            try:
                with self.store._lock:
                    _row = self.store.conn.execute(
                        "SELECT 1 FROM messages WHERE msg_key=? OR msg_key LIKE ? LIMIT 1",
                        (_rem_sid, _rem_sid + ":seg:%")).fetchone()
                _already = _row is not None
            except Exception:
                _already = False
            if not _already:
                self.store.add_message(msg_key=_rem_sid, chat_id=chat_id,
                                       sender="self", direction="out", msg_type="文本",
                                       content=str(res.get("text") or text), ts=now,
                                       origin=origin or current)

    def _tick_reminders(self) -> None:
        """到点的提醒发出去；顺带推进后台维护。

        ★ v4.0.3（交叉审核 P1-06）：原实现在第一行 `if not self._may_send(): return`，
          把「暂停期间不外发」放大成「暂停期间所有后台维护全停」——回执、跟进、
          增量记忆、成长、磁盘预算一并静默停摆。现在拆成两闸：
            · 外发闸 `_may_send()`：只管"发不发"
            · 维护闸：无论暂停与否都要跑（记忆/磁盘必须继续）
        """
        _send_ok = self._may_send()
        if _send_ok:
            now = int(time.time())
            try:
                self.store.expire_reminder_submissions(now)
                due = self.store.due_reminders(now)
            except Exception as exc:  
                LOG.error("提醒扫描或未知回执恢复失败：%s", type(exc).__name__)
                due = []
            for item in due:
                try:
                    self._run_due_reminder(item)
                except Exception as exc:  
                    
                    LOG.error("提醒 #%s 状态写入失败：%s", item["id"], type(exc).__name__)
            self._tick_promises()
            self._tick_group_reminders()
            self._tick_media_backfill()
            self._flush_receipt()
            self._tick_followups()

        
        self._tick_chat_memory()
        if hasattr(self, "_tick_group_memory"):
            self._tick_group_memory()
        
        try:
            from bridge import shared_memory as _smd
            _smd.tick(self)
        except Exception as e:  
            LOG.debug("逐日摘要调度异常（忽略）: %r", e)
        if _send_ok and time.time() >= getattr(self, "_next_growth", 0):
            self._next_growth = time.time() + 60
            try:
                from bridge import growth
                growth.tick(self)
            except Exception as e:  
                LOG.debug("成长调度异常（忽略）: %r", e)
        self._check_disk_budget()

    def _tick_followups(self) -> None:
        """到点发送通用跟进；每 5 分钟一轮，发过写标记防重复。

        ★ 2026-11-19：改为**后台线程**执行。
          跟进消息现在要过人格生成（一次 LLM 调用 3-8 秒），
          而本方法是在主轮询线程里被 _tick_reminders 调起的——
          放主线程会在这几秒里完全不收新消息，违反"不阻塞轮询"的底线。
          发送失败仍然只是记日志，不影响下一轮。
        """
        now = time.time()
        if now < getattr(self, "_next_followup", 0):
            return
        self._next_followup = now + 300
        if getattr(self, "_followup_thread", None) is not None \
                and self._followup_thread.is_alive():
            return                                  
        import threading as _th

        def _job():
            try:
                self._do_followups()
            except Exception as e:  
                LOG.debug("跟进发送失败（忽略）: %r", e)

        self._followup_thread = _th.Thread(target=_job, name="followups", daemon=True)
        self._followup_thread.start()

    def _do_followups(self) -> None:
        """跟进的实际发送逻辑（跑在后台线程）。"""
        now = time.time()
        try:
            from bridge import business as _biz
            cfg = self.cfg
            if not bool((cfg.get("business") or {}).get("enabled")):
                return
            
            
            
            
            if not _biz.open_now(cfg):
                return
            _catch_h = float((cfg.get("business") or {}).get("followup_catchup_hours", 24) or 24)
            items = _biz.followups_due(self.store, cfg, within_hours=0,
                                       past_minutes=int(max(0.0, _catch_h) * 60))
            items = [x for x in items if not _biz.paused(self.store, x["chat_id"])]
            names = {c["wxid"]: c["name"] for c in (getattr(self, "contacts", None) or [])}
            _use_persona = bool((cfg.get("business") or {}).get("followup_persona", True))
            for it in items[:5]:
                to = names.get(it["chat_id"])
                if not to:
                    continue
                text = it["template"]
                
                
                
                if _use_persona:
                    try:
                        _p = self.brain.say_as_followup(it["chat_id"], text, to)
                        if _p and len(str(_p).strip()) >= 4:
                            text = str(_p).strip()
                    except Exception as e:  
                        LOG.debug("跟进人格化失败（用模板）: %r", e)
                r = self.sender.send_text(text, to_name=to)
                
                if (r or {}).get("ok") and (r or {}).get("dry_run"):
                    self.store.audit("followup_dryrun",
                                     f"{it['chat_id']} 演练未真正发送，保持待发")
                elif (r or {}).get("ok"):
                    self.store.set_state(it["key"], {"sent": int(now)})
                    self._record_out(it["chat_id"], text)
                    self.store.audit("followup_sent", f"{it['chat_id']} {it['name']}")
                    LOG.info("⏰ 跟进已发：%s %s", it["chat_id"], it["name"])
        except Exception as e:  
            LOG.debug("跟进发送失败（忽略）: %r", e)

    def _tick_reports(self) -> None:
        """老板日报：每天固定时间一条汇总；内部 5 分钟节流。"""
        try:
            from bridge import report as _rp
            _rp.tick(self)
        except Exception as e:  
            LOG.debug("老板日报调度异常（忽略）: %r", e)

    def _tick_chat_memory(self) -> None:
        """每 30 分钟检查一次「按会话」增量长期记忆（后台线程，不阻塞轮询）。

        ★ v4.0.4：原条件是「有新消息」且「距上次摘要超 6 小时」双满足才跑，
          并且每轮只处理一个会话 —— 实际使用中几乎不触发，
          控制台就一直显示「已记到 <旧日期>」。
          现在：① 刷新间隔取 memory.digest_refresh_hours；
                ② 积压 ≥ memory.digest_pending_trigger 条也立即跑，不等满间隔；
                ③ 每轮最多处理 3 个会话（按积压条数降序）。
        """
        now = time.time()
        if now < getattr(self, "_next_chatmem", 0):
            return
        self._next_chatmem = now + 1800
        try:
            from bridge import chat_memory as _cm
            mem = ((getattr(self, "cfg", None) or {}).get("memory") or {})
            hours = float(mem.get("digest_refresh_hours") or 6)
            trigger = int(mem.get("digest_pending_trigger") or 20)
            cand = []
            for c in (getattr(self, "contacts", None) or []):
                st = _cm.stats(self.store, c["wxid"])
                if st["messages"] < 4:
                    continue
                fresh = st["last_ts"] > st["digest_until"]
                stale = now - (st["digest_at"] or 0) > hours * 3600
                if fresh and (stale or st["pending"] >= trigger):
                    cand.append((st["pending"], c["wxid"]))
            if not cand:
                return
            cand.sort(reverse=True)
            import threading as _th
            for _pending, cid in cand[:3]:
                _th.Thread(target=lambda c=cid: self._chat_mem_update(c), daemon=True).start()
        except Exception as e:  
            LOG.debug("长期记忆调度异常: %r", e)

    def _tick_group_memory(self) -> None:
        """群聊按天摘要：每 N 分钟检查一次，积压够多就后台跑。"""
        now = time.time()
        if now < getattr(self, "_next_groupmem", 0):
            return
        mem = ((getattr(self, "cfg", None) or {}).get("memory") or {})
        mins = float(mem.get("group_digest_refresh_minutes") or 15)
        trigger = int(mem.get("group_digest_pending_trigger") or 50)
        self._next_groupmem = now + max(60, int(mins * 60))
        try:
            from bridge import group_memory as _gm
            cand = []
            for c in (getattr(self, "contacts", None) or []):
                if not c.get("is_group"):
                    continue
                n = _gm.pending(self.store, c["wxid"])
                miss = _gm.missing_days(self.store, c["wxid"], days=365)
                if n >= trigger or miss or not _gm.has_digest(self.store, c["wxid"]):
                    cand.append((n + len(miss), c["wxid"]))
            if not cand:
                return
            cand.sort(reverse=True)
            import threading as _th
            for _n, cid in cand[:1]:
                _th.Thread(target=lambda c=cid: self._group_mem_update(c), daemon=True).start()
        except Exception as e:  
            LOG.debug("群聊记忆调度异常: %r", e)

    def _group_mem_update(self, chat_id: str) -> None:
        try:
            from bridge import group_memory as _gm
            r = _gm.update(self.store, self.brain.llm, chat_id)
            LOG.info("🧠 群聊日摘要 %s：%s", chat_id, r)
        except Exception as e:  
            LOG.warning("群聊日摘要失败 %s: %r", chat_id, e)

    def _chat_mem_update(self, chat_id: str) -> None:
        try:
            from bridge import chat_memory as _cm
            r = _cm.update(self.store, self.brain, chat_id)
            LOG.info("🧠 长期记忆更新 %s：%s", chat_id, r)
        except Exception as e:  
            LOG.warning("长期记忆更新失败 %s: %r", chat_id, e)

    def _check_disk_budget(self) -> None:
        """数据库体积提示（每小时最多查一次；超阈值告警一次，冷却由 Alert 管）。"""
        now = time.time()
        if now - float(getattr(self, "_last_disk_check", 0)) < 3600:
            return
        self._last_disk_check = now
        try:
            root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
            rel = ((self.cfg or {}).get("storage") or {}).get("db_path") or "data/bridge.db"
            path = rel if os.path.isabs(rel) else os.path.join(root, rel)
            if not os.path.exists(path):
                return
            mb = os.path.getsize(path) / (1024 * 1024)
            warn = float(((self.cfg or {}).get("memory") or {}).get("warn_db_mb", 500))
            if mb >= warn:
                self.store.audit("db_size_warn", f"size_mb={mb:.1f} warn={warn:.0f}")
                self.alert.notify("db_size",
                                  f"ProjectA：聊天库已 {mb:.0f}MB（阈值 {warn:.0f}MB），"
                                  f"建议跑一次每周归档并清理旧媒体。")
        except Exception as e:  
            LOG.debug("体积检查异常（忽略）: %r", e)


    def _note_brain_failure(self, err) -> None:
        """连续生成失败计数 + 达到阈值时主动告警一次（v3.0.3 / 批次3-6）。

        放在 mixin 里而不是 loop.py：loop.py 有 850 行红线（项目硬规矩），
        这类"出事了通知我"的旁路逻辑属于护栏范畴。
        """
        self._brain_fail_streak = int(getattr(self, "_brain_fail_streak", 0)) + 1
        if self._brain_fail_streak < 3:
            return
        try:
            self.alert.notify(
                "brain_fail",
                f"ProjectA：连续 {self._brain_fail_streak} 轮回复生成失败。"
                f"最后一条错误：{str(err)[:80]}")
        except Exception as e:  
            LOG.debug("告警失败: %r", e)

    """安全闸门（mixin）。"""

    
    def _is_stop(self, text: str) -> bool:
        """★ v3.1.0：只认整句精确匹配。原实现是"包含即停"，一句「怎么又停机了」会停服。"""
        t = (text or "").strip().rstrip("。．.!！?？")
        return t in self.stop_words

    
    @property
    def _pending_path(self) -> str:
        return os.path.join(self.root_dir, "data", "pending_task.json")

    def _pending_all(self) -> dict:
        """读取全部待确认项：{chat_id: item}。兼容旧的单条格式。"""
        import json
        try:
            with open(self._pending_path, encoding="utf-8") as f:
                d = json.load(f)
        except Exception:  
            return {}
        if isinstance(d.get("items"), dict):
            return {str(k): v for k, v in d["items"].items() if isinstance(v, dict)}
        cid = str(d.get("chat_id") or "")
        return {cid: d} if cid else {}

    def _load_pending(self, chat_id: str = "") -> dict | None:
        """★ v3.1.0：按会话取待确认项，避免 A 的任务被 B 覆盖/误确认。"""
        items = self._pending_all()
        key = str(chat_id or "")
        d = items.get(key)
        if d is None and not key and items:
            d = next(iter(items.values()))
        if not d:
            return None
        
        if time.time() - int(d.get("ts") or 0) > 600:
            self._save_pending(None, key)
            return None
        return d

    def _save_pending(self, d: dict | None, chat_id: str = "") -> None:
        import json
        try:
            items = self._pending_all()
            key = str(chat_id or (d or {}).get("chat_id") or "")
            if d is None:
                items.pop(key, None)
            else:
                items[key] = d
            if not items:
                if os.path.exists(self._pending_path):
                    os.remove(self._pending_path)
                return
            with open(self._pending_path, "w", encoding="utf-8") as f:
                json.dump({"items": items}, f, ensure_ascii=False, indent=2)
        except Exception as e:  
            LOG.warning("待确认任务读写失败: %r", e)


    

    def _handle_send_failure(self, chat_id: str, to_name: str, out, batch_id: str, res: dict) -> bool:
        """发送失败后的补偿。返回 True 表示已转队列、本轮应结束。

        ★ v3.1.0：
          · 每小时上限 / 被出站闸拦下 → 入 outbox 延后补发，不让回复凭空消失；
          · 多气泡部分成功 → 已发出的气泡补记入库，避免"助手忘了自己刚说过"。
        """
        reason = str((res or {}).get("reason") or "")
        for part in (res or {}).get("sent_texts") or []:
            self._record_out(chat_id, part, batch_id)
        if (res or {}).get("queued") or (res or {}).get("requeued") or (res or {}).get("blocked"):
            return True
        if (res or {}).get("unknown"):
            self.store.audit("send_unknown", f"{chat_id} {reason[:80]}")
            LOG.warning("❓ 送达未知（不重试，避免双发）→ %s: %s", chat_id, reason[:60])
            return True
        texts = out if isinstance(out, (list, tuple)) else [out]
        
        
        
        if reason.startswith("precheck") or "窗口最小化" in reason or "window-hidden" in reason:
            for i, p in enumerate(texts):
                try:
                    self.store.queue_outbox(f"{batch_id}:pre:{i}", to_name, p,
                                            delay=5, error=reason, chat_id=chat_id)
                except Exception as e:  
                    LOG.warning("窗口异常补发入队失败: %r", e)
            self.store.audit("reply_queued_precheck", f"{chat_id} {reason[:60]}")
            return True
        if "每小时上限" in reason:
            for i, p in enumerate(texts):
                try:
                    self.store.queue_outbox(f"{batch_id}:rate:{i}", to_name, p,
                                            delay=180, error=reason, chat_id=chat_id)
                except Exception as e:  
                    LOG.warning("限流补发入队失败: %r", e)
            self.store.audit("reply_queued_rate", f"{chat_id} {reason[:60]}")
            return True
        
        
        
        if reason.startswith("gui-failed") or reason.startswith("send_failed"):
            for i, p in enumerate(texts):
                try:
                    self.store.queue_outbox(f"{batch_id}:gui:{i}", to_name, p,
                                            delay=60, error=reason, chat_id=chat_id)
                except Exception as e:  
                    LOG.warning("GUI 失败补发入队失败: %r", e)
            self.store.audit("reply_queued_gui_failed", f"{chat_id} {reason[:60]}")
            return True
        return bool((res or {}).get("sent_texts"))

    def _is_confirm(self, text: str) -> bool:
        """只认唯一执行词（单条消息全文 = 执行词，允许尾部标点）。

        ★ v3.1.0：优先用加盐哈希比对（配置里不存明文）；旧配置仍有明文时兼容。
        """
        t = (text or "").strip().rstrip("。．.!！?？")
        
        
        t = "".join(t.split())
        ph = getattr(self, "confirm_hash", "")
        salt = getattr(self, "confirm_salt", "")
        if ph and salt:
            try:
                return hmac.compare_digest(_phrase_digest(t, salt), ph)
            except Exception:  
                return False
        if not getattr(self, "confirm_phrase", ""):
            return False
        return t == "".join(str(self.confirm_phrase).split())

    def _check_confirm(self, chat_id: str, to_name: str, text: str) -> bool:
        """若存在待确认项且用户回复了执行词 → 执行并返回 True。

        ★ v2.4.0：所有任务（local/wb/agent）都要走这里；
          单次询问：下一条不是执行词 → pending 直接作废。
        """
        pend = self._load_pending(chat_id)
        if not pend or pend.get("chat_id") != chat_id:
            return False
        if self._is_confirm(text):
            self._save_pending(None, chat_id)
            mode = pend.get("mode") or "agent"
            LOG.info("✅ 执行词确认，开始执行（mode=%s）", mode)
            if mode == "apikey":
                key = str(pend.get("prompt") or "")
                out = self.commands.apply_api_key(key)
                ack = f"执行词确认。{out}"
                self.sender.send_text(ack, to_name=to_name, urgent=True)
                self._record_out(chat_id, ack)
                self.store.audit("confirm_apikey_applied", f"{chat_id} key=***{key[-4:] if len(key) > 4 else ''}")
                return True
            
            ack = f"执行词确认。现在开始：{(pend.get('prompt') or '')[:80]}"
            self.sender.send_text(ack, to_name=to_name, urgent=True)
            self._record_out(chat_id, ack)
            self.store.audit("task_confirm_ok", f"{chat_id} mode={mode}")
            if mode in ("wb", "wb_followup") and not self.agent.enabled:
                
                self.sender.send_text(
                    self.brain.say_in_persona(
                        "agent_off", chat_id,
                        f"对方确认要执行：{str(pend.get('prompt') or '')[:80]}；但动手能力当前关着"),
                    to_name=to_name, urgent=True)
                self.store.audit("task_denied", f"{chat_id} agent disabled at confirm")
                return True
            if mode == "wb":
                on_done, on_timeout, on_progress = self._wb_callbacks(
                    chat_id, to_name, pend.get("prompt") or "")
                self.wb.start(chat_id, self.wb.build_prompt(pend["prompt"]),
                              on_done=on_done, on_timeout=on_timeout,
                              on_progress=on_progress)
            elif mode == "wb_followup":
                on_done, on_timeout, on_progress = self._wb_callbacks(
                    chat_id, to_name, pend.get("prompt") or "")
                self.wb.resume(chat_id, pend["prompt"], on_done=on_done,
                               on_timeout=on_timeout, on_progress=on_progress)
            elif mode == "local":
                self._run_local(chat_id, to_name, pend)
            elif mode == "recap":
                
                self._run_local(chat_id, to_name, pend)
            else:
                self._dispatch_task(chat_id, to_name, pend["prompt"])
            return True
        
        self._save_pending(None, chat_id)
        self.store.audit("confirm_discard", f"{chat_id} 非执行词，pending 作废")
        LOG.info("待确认项已作废（非执行词），消息按普通聊天处理")
        
        
        if ("确认执行" in (text or "")) or ("执行词" in (text or "")):
            msg = "执行词不对，任务已作废。要重来请重新发完整任务。"
            try:
                self.sender.send_system(msg, to_name=to_name, urgent=True)
                self._record_out(chat_id, msg)
            except Exception:  
                pass
            self.store.audit("confirm_bad_word", f"{chat_id} {text[:60]}")
            return True
        return False

    
    def _start_pending(self, chat_id: str, prompt: str, mode: str = "agent",
                       plan: dict | None = None, summary: str = "") -> None:
        """★ v2.3.1：创建待确认项（供任务与 apikey 命令共用）。"""
        d = {"chat_id": chat_id, "prompt": prompt, "ts": int(time.time()), "mode": mode}
        if plan:
            d["plan"] = plan
        if summary:
            d["summary"] = summary
        self._save_pending(d, chat_id)

    def _request_confirm(self, chat_id: str, to_name: str,
                         prompt: str, mode: str = "agent",
                         plan: dict | None = None, summary: str = "") -> None:
        """发出确认请求（v2.4.0 起：所有任务一律确认，不可配置关闭）。

        硬性要求：
          1. urgent=True —— 确认提示绝不能被限流丢弃
          2. 必须入库 —— 事后可追溯
          3. 提示绝不透露执行词
          4. 回显任务摘要（防"不知道确认了什么"）
        """
        self._start_pending(chat_id, prompt, mode=mode, plan=plan, summary=summary)
        body = summary or (prompt[:42] + ("…" if len(prompt) > 42 else ""))
        msg = (f"收到任务：{body}。\n"
               f"为防冒用，请单发一条你的执行词，我再执行。"
               f"（只问一次，下一条不是执行词就作废）")
        res = self.sender.send_system(msg, to_name=to_name, urgent=True)
        if not (res.get("ok") or res.get("dry_run")):
            
            
            self._save_pending(None, chat_id)
            self.store.audit("confirm_prompt_failed",
                             f"{chat_id} mode={mode} reason={str(res.get('reason'))[:120]}")
            LOG.error("❌ 确认提示未送达，已作废待确认项（mode=%s）：%s", mode, res.get("reason"))
            return
        for p in (res.get("parts") or [msg]):
            self._record_out(chat_id, p)
        self.store.audit("task_need_confirm", f"{chat_id} mode={mode} {prompt[:100]}")
        LOG.warning("⚠️ 任务已请求执行词确认（mode=%s，提示不含执行词）", mode)
