# -*- coding: utf-8 -*-
"""bridge.episodes — M4 情景记忆激活（方案A，2026-10-19 用户批准落地）

背景（v2.1.2 审核发现）：episodes 表自创建以来 0 条——store.add_episode 全项目
零调用，brain 注入的「你们之间发生过的事」与主动问候话题池永远为空（只读不写缺口）。

本模块补全写路径：
    loop 主循环周期调用 maybe_extract(chat_id) →
      ① 频控（间隔 + 新消息数阈值，均从 config memory.episode_extract 读，缺省安全）
      ② 增量取对话（state_kv 游标：episode_cursor:<chat> = 上次处理到的消息 id）
      ③ 一次 LLM 调用抽取事件（最多 3 件，宁缺毋滥）
      ④ 相似去重（3-gram ≥ 0.72 跳过）→ store.add_episode（dedupe_key 精确兜底）
      ⑤ 游标推进；全程失败静默（LOG.warning），绝不影响聊天主流程

读端（已存在，激活后自动生效）：
    brain._context_blocks → store.episodes()（上下文注入「你们之间发生过的事」）
    memory_digest.suggest_topics → episodes 未完结事件（主动问候话题池）
"""
from __future__ import annotations

import json
import logging
import re
import threading
import time

LOG = logging.getLogger("episodes")

SENSITIVE = re.compile(r"(wxid_\w+|sk-[A-Za-z0-9]{8,}|\d{16,19})")


def _mask(t: str) -> str:
    return SENSITIVE.sub("***", t or "")


from bridge.text_sim import ngrams as _ngrams, similarity as _similarity  


EXTRACT_PROMPT = (
    "下面是你和一位朋友最近的一段对话记录。请从中提取**值得长期记住的事情**"
    "（约定、承诺、对方的计划/困扰、一起做的事、明显的情绪事件、没聊完的话题）。\n\n"
    "{dialogue}\n\n"
    "硬性要求：\n"
    "1. 只输出 JSON：{{\"events\": [...]}}，最多 3 件；没有值得记的就输出 {{\"events\": []}}。\n"
    "2. 宁缺毋滥：寒暄、单句玩笑、日常问候**不要记**。\n"
    "3. 每件事件字段：\n"
    "   topic: 4-8 字的小标题；\n"
    "   summary: 一句话概括（30 字内，用你和朋友之间的口吻也能看懂）；\n"
    "   people: 相关的人名数组（没有就空数组）；\n"
    "   emotion: 情绪色彩（如 开心/期待/困扰/平淡，可空）；\n"
    "   status: \"finished\"（已了结）或 \"unfinished\"（还没完/有下文）；\n"
    "   follow_up: 仅 unfinished 填「下次可以接的话头」，否则空字符串；\n"
    "   weight: 0.5（日常）/ 1.0（普通）/ 2.0（重要），按分量给；\n"
    "   time_hint: 事件大约发生在几点，格式 HH:MM（能从对话上下文推断就填，"
    "推断不出给空字符串）。\n"
    "4. **只记能核实的事实**：对方明确说过的，或图片/视频里明确可见的。\n"
    "   助手（我）的猜测、玩笑、推测**不能当事实记**；对方没有确认的说法，"
    "不要写成已发生的事实。\n"
    "   媒体消息只记“对方发了什么”，**不要为画面补背景**："
    "画面里没出现的原因、经历、身份、数量都不能补。\n"
    "5. 名称与身份以**对话或媒体里明确出现**的为准；没出现就用泛称，"
    "不要沿用你记忆里相似的对象。"
)


def _resolve_when(ev: dict, msgs: list[dict]) -> int:
    """★ v2.3.1 P2-13：事件时间优先用模型给的 time_hint（HH:MM，日期取本批
    末条消息的日期，未来时间回退一天）；推断不出再用末条消息时间
    （原实现恒取末条消息时间，几小时内的事件全部被记成同一时刻）。"""
    base = int(msgs[-1].get("ts") or time.time()) if msgs else int(time.time())
    hint = str((ev or {}).get("time_hint") or "").strip()
    m = re.match(r"^(\d{1,2}):(\d{2})$", hint)
    if not m:
        return base
    hh, mm = int(m.group(1)), int(m.group(2))
    if not (0 <= hh < 24 and 0 <= mm < 60):
        return base
    lt = time.localtime(base)
    try:
        cand = time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, hh, mm, 0, 0, 0, -1))
    except (OverflowError, ValueError):
        return base
    if cand > base + 60:          
        cand -= 86400
    return int(cand)


class EpisodeExtractor:
    def __init__(self, cfg: dict, store, brain):
        self.store = store
        self.brain = brain
        m = ((cfg.get("memory") or {}).get("episode_extract") or {})
        self.enabled = bool(m.get("enabled", True))
        self.interval = float(m.get("interval_minutes", 20)) * 60
        self.min_new = int(m.get("min_new_messages", 3))
        self.lookback = int(m.get("lookback_limit", 40))
        
        
        try:
            _me = int(m.get("max_events", 3))
        except (TypeError, ValueError):
            _me = 3
        self.max_events = _me if _me > 0 else 3
        self.sim_threshold = float(m.get("dedupe_similarity", 0.72))
        self._last_run: dict[str, float] = {}       
        self._locks: dict[str, threading.Lock] = {}
        self._sup_lock = threading.Lock()
        
        
        
        self._fail_streak: dict[str, int] = {}
        self._cooldown_until: dict[str, float] = {}
        self._max_streak = int(m.get("max_fail_streak", 3))
        self._cooldown_s = float(m.get("fail_cooldown_minutes", 120)) * 60

    
    def _cursor_key(self, chat_id: str) -> str:
        return f"episode_cursor:{chat_id}"

    def _get_cursor(self, chat_id: str) -> int:
        return int(self.store.get_state(self._cursor_key(chat_id), 0) or 0)

    def _set_cursor(self, chat_id: str, msg_id: int) -> None:
        self.store.set_state(self._cursor_key(chat_id), int(msg_id))

    
    def should_extract(self, chat_id: str) -> bool:
        """轻量判断（不调 LLM、不阻塞）：冷却 + 频控 + 增量新消息数是否达标。"""
        if not self.enabled or self.brain is None or self.store is None:
            return False
        now = time.time()
        if now < self._cooldown_until.get(chat_id, 0.0):     
            return False
        if now - self._last_run.get(chat_id, 0.0) < self.interval:
            return False
        cursor = self._get_cursor(chat_id)
        new = [m for m in self.store.recent_messages(chat_id, limit=self.lookback)
               if int(m.get("id") or 0) > cursor]
        return len(new) >= self.min_new

    def maybe_extract_async(self, chat_id: str, to_name: str = "") -> bool:
        """满足条件时在后台线程执行抽取（LLM 耗时不阻塞主循环）。
        返回是否成功派发。同聊天并发进入由 per-chat 锁拒绝。"""
        if not self.should_extract(chat_id):
            return False
        with self._sup_lock:
            lock = self._locks.setdefault(chat_id, threading.Lock())
        if not lock.acquire(blocking=False):
            return False
        self._last_run[chat_id] = time.time()     

        def _run() -> None:
            try:
                cursor = self._get_cursor(chat_id)
                msgs = [m for m in self.store.recent_messages(chat_id, limit=self.lookback)
                        if int(m.get("id") or 0) > cursor]
                if len(msgs) < self.min_new:
                    return
                self._extract(chat_id, to_name, msgs)
            except Exception as e:  
                LOG.warning("情景记忆抽取异常（静默跳过）: %r", e)
            finally:
                lock.release()

        threading.Thread(target=_run, name=f"episode-{chat_id}", daemon=True).start()
        return True

    def maybe_extract(self, chat_id: str, to_name: str = "") -> bool:
        """同步版抽取（自检/测试用）。返回是否执行了抽取。"""
        if not self.enabled or self.brain is None or self.store is None:
            return False
        with self._sup_lock:
            lock = self._locks.setdefault(chat_id, threading.Lock())
        if not lock.acquire(blocking=False):        
            return False
        try:
            now = time.time()
            if now - self._last_run.get(chat_id, 0.0) < self.interval:
                return False
            self._last_run[chat_id] = now

            cursor = self._get_cursor(chat_id)
            msgs = [m for m in self.store.recent_messages(chat_id, limit=self.lookback)
                    if int(m.get("id") or 0) > cursor]
            if len(msgs) < self.min_new:
                return False
            return self._extract(chat_id, to_name, msgs)
        except Exception as e:  
            LOG.warning("情景记忆抽取异常（静默跳过）: %r", e)
            return False
        finally:
            lock.release()

    
    def _mark_failure(self, chat_id: str) -> None:
        """连续失败计数 → 达阈值冷却（防持续失败反复烧大 prompt）。"""
        streak = self._fail_streak.get(chat_id, 0) + 1
        if streak >= self._max_streak:
            self._cooldown_until[chat_id] = time.time() + self._cooldown_s
            self._fail_streak[chat_id] = 0
            LOG.warning("情景记忆连续失败 %d 次，冷却 %.0f 分钟（chat=%s）",
                        streak, self._cooldown_s / 60, chat_id)
            try:
                self.store.audit("episode_cooldown",
                                 f"chat={chat_id} streak={streak}")
            except Exception:  
                pass
        else:
            self._fail_streak[chat_id] = streak

    def _extract(self, chat_id: str, to_name: str, msgs: list[dict]) -> bool:
        lines = []
        for m in msgs:
            who = "对方" if m.get("direction") == "in" else "我"
            t = time.strftime("%m-%d %H:%M", time.localtime(int(m.get("ts") or 0)))
            txt = (m.get("content") or "").strip()
            _mt = str(m.get("msg_type") or "")
            if "表情" in _mt:
                txt = "[表情]"
            elif "图片" in _mt:
                txt = "[图片]"
            elif "视频" in _mt:
                txt = "[视频]"
            elif "语音" in _mt:
                txt = "[语音]"
            if txt:
                lines.append(f"[{t}] {who}：{_mask(txt[:200])}")
        if not lines:
            return False
        dialogue = "\n".join(lines)
        try:
            d = self.brain.llm.chat_json(
                [{"role": "user", "content": EXTRACT_PROMPT.format(dialogue=dialogue)}],
                max_tokens=600, temperature=0.3, thinking="disabled")
        except Exception as e:  
            self._mark_failure(chat_id)
            LOG.warning("事件抽取 LLM 调用失败（跳过）: %r", e)
            return False
        if d.get("_parse_error"):
            self._mark_failure(chat_id)
            LOG.warning("事件抽取 JSON 解析失败（跳过）: %r", str(d.get("_raw"))[:120])
            return False
        self._fail_streak[chat_id] = 0                

        events = d.get("events") or []
        if not isinstance(events, list):
            return False
        existing = [e.get("summary") or "" for e in self.store.episodes(chat_id, limit=60)]
        added = 0
        max_id = self._get_cursor(chat_id)
        for ev in events[: self.max_events]:
            if not isinstance(ev, dict):
                continue
            summary = str(ev.get("summary") or "").strip()
            if not summary:
                continue
            if any(_similarity(summary, s) > self.sim_threshold for s in existing):
                LOG.debug("事件去重跳过: %s", summary[:30])
                continue
            weight = ev.get("weight") or 1.0
            try:
                weight = float(weight)
            except (TypeError, ValueError):
                weight = 1.0
            status = "unfinished" if str(ev.get("status")) == "unfinished" else "finished"
            people = json.dumps([str(p) for p in (ev.get("people") or [])][:5],
                                ensure_ascii=False)
            ep_id = self.store.add_episode(
                chat_id=chat_id,
                when_ts=_resolve_when(ev, msgs),   
                topic=_mask(str(ev.get("topic") or "事件")[:20]),
                summary=_mask(summary[:120]),
                people=people,
                emotion=_mask(str(ev.get("emotion") or "")[:16]),
                status=status,
                follow_up=_mask(str(ev.get("follow_up") or "")[:80]) if status == "unfinished" else "",
                base_weight=min(max(weight, 0.5), 2.0),
                dedupe_key=f"{chat_id}:{summary[:60]}",
            )
            if ep_id:
                added += 1
                existing.append(summary)
        
        if msgs:
            max_id = max(int(m.get("id") or 0) for m in msgs)
            self._set_cursor(chat_id, max_id)
        if added:
            LOG.info("🧠 情景记忆新增 %d 件（chat=%s，对话 %d 条）", added, chat_id, len(msgs))
            if self.store:
                try:
                    self.store.audit("episode_extracted",
                                     f"chat={chat_id} added={added} msgs={len(msgs)}")
                except Exception:  
                    pass
        return True
