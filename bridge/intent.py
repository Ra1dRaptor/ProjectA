# -*- coding: utf-8 -*-
"""bridge.intent — 一次 LLM 意图判定（v4）

为什么存在：v3 把「天气/搜索/提醒/目标/情绪/任务续接」拆成十几个正则与关键词表，
换一种说法就漏。这里统一让模型判一次，返回结构化结果；失败再回退旧正则。

安全类（停机/高危/密钥/任务前缀/执行词）**不**走这里，仍用固定规则。
"""
from __future__ import annotations

import copy
import hashlib
import logging
import re
import threading
import time
from collections.abc import Iterable
from concurrent.futures import Future, TimeoutError

LOG = logging.getLogger("intent")
from bridge import strictbool as _sb

_Key = tuple[int, bytes]
_CACHE: dict[_Key, tuple[float, dict, object]] = {}
_LOCK = threading.Lock()
_TTL = 90.0
_INFLIGHT: dict[_Key, Future] = {}
_USER_LINE = re.compile(r"(?:客人|对方|用户|user)\s*[:：]\s*(.*)", re.IGNORECASE)
_ID_REFERENCE = re.compile(
    r"(?:#|＃|编号|\bid)\s*[:：]?\s*([0-9]{1,19})(?![0-9])"
    r"|(?<![0-9])([0-9]{1,19})\s*号提醒", re.IGNORECASE)
_REMINDER_ACTIONS = ("add", "modify", "cancel", "clarify")

PROMPT = """判断这句话的意图，严格返回 JSON（不要解释）：
{{
 "intents": ["weather"|"search"|"reminder"|"goal"|"task"|"recall"|"handoff"|"chat"],
 "city": "提到的城市名或空串",
 "query": "如果要搜索，给出一条搜索词；否则空串",
 "reminder": {{"what": "第一条提醒事项", "when_text": "时间原话", "repeat": "daily|weekdays|once",
               "action": "add|modify|cancel|clarify", "actor": "you|me|"}},
 "reminders": [{{"what": "事项", "when_text": "时间原话", "repeat": "daily|weekdays|once",
                 "action": "add|modify|cancel|clarify", "actor": "you|me|",
                 "subject": "可区分旧项的主体", "location": "地点或空串",
                 "kind": "task|informational|weather|news", "target_id": null, "same_goal": false}}],
 "goal": {{"title": "要做的事", "owner": "other|me|", "cadence": "daily|weekly|once|",
          "at": "HH:MM 或空串", "weekday": null}},
 "checkin": "done|skip|none",
 "sentiment": {{"praise": false, "conflict": false, "lively": false}},
 "is_promise": false,
 "is_claim": false
}}

规则：
- 只标**确实存在**的意图；闲聊返回 ["chat"]。
- 天气：任何问天气/气温/下雨/穿什么的都算，city 取句中城市。
  注意 city 只填**城市名本身**（"昆明"），不要带"的""那边"或动词。
- 搜索：想查实时信息、新闻、政策、价格、人物近况才算。
- recall：**要求翻查/整理/回顾双方过去的聊天记录或历史内容**才算
  （"整理所有聊天记录""回顾一下我们之前聊的""把我俩之前扯的都捋一遍"）。
  注意这与"让你现在帮忙做一件新事"的任务不同：对象是**已有的聊天历史**就标 recall，
  对象是新工作（写文档/查资料/做表）才标 task。两者都像时可同时标。
- 提醒：只标明确请求的定时提醒／定时动作，或明确要求修改、取消已有提醒。
  只回答时间（"明天2点的吧"）、陈述安排（"周五出差"）或即时问天气/新闻不算新增提醒。
- reminders：按子意图分别列出，最多 4 条；reminder 与第一条一致。
  action：明确新增才填 add，改期填 modify，取消填 cancel，操作有歧义填 clarify；不能把改期或取消猜成新增。
  target_id：仅在用户原话明确点名编号、且该编号在所列已存提醒中时填写；否则为 null。不要编造或从相似文字猜编号。
  subject/location：填写能区分旧项的主体、地点（如早间新闻、城市名），未说不猜；定时推送天气/新闻分别填 weather/news，其他信息填 informational。
  actor：以助手视角，"提醒我跑步"→ you（用户跑步），"你五小时后来找我"或"给我发天气"→ me（助手执行）；未知填空。
  repeat：明确每天填 daily，明确"每个工作日/工作日"填 weekdays（周末不触发），否则 once。改已有周期推送时可沿用历史的周期，除非明确只改这一次。
- 目标：用户明确承诺自己做才标 goal，owner 填 other；助手执行填 me，未知填空，后二者均不标 goal。
  周目标 weekday 填用户明确指定的星期（周一 0，周日 6），未指定填 null。目标时间只取目标自己的子句，不借用独立提醒的时间。
  "我每天跑步，另外每天早上推天气"应同时输出用户目标和助手提醒。提醒确实是对同一个用户动作的打卡时才填 same_goal=true；独立提醒填 false。
- checkin：这是对"做到了吗/完成没"这类**打卡询问的回答**做判定，必须结合上下文。
  肯定（"搞定啦""做了""跑完了""打卡"）填 done；否定（"今天摆了""忘了""没顾上"）填 skip；
  不是打卡回答、或判不准，一律填 none。不要在闲聊里凭"有/没"这类单字臆断。
- sentiment：praise=真心夸/感谢；conflict=不满/顶撞/冷淡；lively=明显兴奋/热闹。
- handoff：投诉/退款/索赔/受伤/报警/要求负责人出面/明显情绪激烈，需要转人工。
  注意「负责人」在不同行业叫法不同（老板/店长/主任/院长/经理），只要是要求"能做主的人"就算。
- is_promise：助手式承诺（我去/马上/等我）；is_claim：声称已完成某事。

最近对话（可能为空；按原发言者区分）：
{ctx}{reminder_context}

用户原话：{text}"""


def _fast_client(llm):
    """从当前客户端配置派生快速客户端，不跨实例共享配置。"""
    if llm is None:
        return None
    from bridge.llm import LLMClient
    cfg = getattr(llm, "cfg", {}) or {}
    return LLMClient({**cfg, "llm": {**(cfg.get("llm") or {}),
                                     "timeout_seconds": 3, "max_retries": 0}})


def _wire_input(text: str, ctx: str, reminder_ids: Iterable[int],
                dedupe_current: bool) -> tuple[str, set[int]]:
    t = (text or "").strip()
    if not t or len(t) > 300:
        return "", set()
    lines = (ctx or "").strip().splitlines()
    
    if dedupe_current and lines:
        last = _USER_LINE.fullmatch(lines[-1].strip())
        if last and last[1].strip() == t:
            lines.pop()
    while len(lines) > 1 and len("\n".join(lines)) > 600:
        lines.pop(0)
    history = "\n".join(lines)[:600] or "（无）"
    ids = {i for i in reminder_ids if type(i) is int and 0 < i <= 2**63 - 1}
    explicit_ids = ids.intersection(int(marked or numbered) for marked, numbered in _ID_REFERENCE.findall(t))
    reminder_context = ("\n\n本轮明确引用且仍已存的提醒编号：" + "、".join(f"#{i}" for i in sorted(explicit_ids))
                        if explicit_ids else "")
    return PROMPT.format(text=t, ctx=history, reminder_context=reminder_context), explicit_ids


def _claim(key: _Key, use_cache: bool) -> tuple[Future | None, bool, dict | None]:
    with _LOCK:
        active = _INFLIGHT.get(key)
        if active is not None:
            return active, False, None
        hit = _CACHE.get(key)
        if use_cache and hit and time.monotonic() - hit[0] < _TTL:
            return None, False, hit[1]
        active = _INFLIGHT[key] = Future()
        return active, True, None


def _finish(llm, key: _Key, active: Future, result: dict) -> None:
    with _LOCK:
        if result:
            
            _CACHE[key] = (time.monotonic(), result, llm)
            if len(_CACHE) > 500:
                for k in list(_CACHE)[:100]:
                    _CACHE.pop(k, None)
        active.set_result(result)
        _INFLIGHT.pop(key, None)


def _run(llm, key: _Key, active: Future, prompt: str, explicit_ids: set[int]) -> None:
    result = {}
    try:
        client = _fast_client(llm)
        if client is not None:
            data = client.chat_json([{"role": "user", "content": prompt}],
                                    max_tokens=1000, temperature=0.0, thinking="disabled")
            if isinstance(data, dict) and not data.get("_parse_error"):
                result = _normalize_result(data, explicit_ids)
    except Exception as e:  
        LOG.debug("意图判定失败: %s", type(e).__name__)
    finally:
        _finish(llm, key, active, result)


def prefetch(llm, text: str, ctx: str = "", *, reminder_ids: Iterable[int] = (),
             dedupe_current: bool = True) -> None:
    """非阻塞启动一次分类；使用与 classify 相同的请求签名。"""
    prompt, explicit_ids = _wire_input(text, ctx, reminder_ids, dedupe_current)
    if not prompt:
        return
    key = (id(llm), hashlib.sha256(prompt.encode("utf-8")).digest())
    active, leader, _ = _claim(key, True)
    if not leader:
        return
    try:
        threading.Thread(target=_run, args=(llm, key, active, prompt, explicit_ids),
                         name="intent-prefetch", daemon=True).start()
    except RuntimeError:
        _finish(llm, key, active, {})


DEFAULT_WAIT_SECONDS = 12.0   


def classify(llm, text: str, *, use_cache: bool = True, wait: float | None = None,
             ctx: str = "", reminder_ids: Iterable[int] = (), dedupe_current: bool = True) -> dict:
    """返回共享的分类结果副本；失败或等超时返回 {}，不另发同一个请求。"""
    wait = DEFAULT_WAIT_SECONDS if wait is None else wait
    prompt, explicit_ids = _wire_input(text, ctx, reminder_ids, dedupe_current)
    if not prompt:
        return {}
    key = (id(llm), hashlib.sha256(prompt.encode("utf-8")).digest())
    active, leader, hit = _claim(key, use_cache)
    if hit is not None:
        return copy.deepcopy(hit)
    if leader:
        _run(llm, key, active, prompt, explicit_ids)
    try:
        return copy.deepcopy(active.result(timeout=wait))
    except TimeoutError:
        return {}


def _reminder_fields(item: dict, explicit_ids: set[int]) -> dict:
    out = {k: item[k] for k in ("what", "when_text", "repeat", "actor", "action", "subject", "location", "kind")
           if isinstance(item.get(k), str)}
    if "action" in out:
        action = out["action"].strip().lower()
        out["action"] = action if action in _REMINDER_ACTIONS else "clarify"
    if "actor" in out:
        actor = out["actor"].strip().lower()
        out["actor"] = actor if actor in ("you", "me") else ""
    if "target_id" in item:
        target = item["target_id"]
        if isinstance(target, str) and re.fullmatch(r"[0-9]{1,19}", target):
            target = int(target)
        out["target_id"] = target if (type(target) is int and target in explicit_ids
                                      and out.get("action") in ("modify", "cancel")) else None
    if type(item.get("same_goal")) is bool:
        out["same_goal"] = item["same_goal"]
    return out


def _normalize_result(d: dict, explicit_ids: set[int]) -> dict:
    singular = d.get("reminder") if isinstance(d.get("reminder"), dict) else {}
    entries = d.get("reminders") if isinstance(d.get("reminders"), list) else []
    reminders = []
    for index, item in enumerate(entries):
        if not isinstance(item, dict):
            continue
        if index == 0 and singular.get("what") and item.get("what") == singular["what"] and (
            not singular.get("when_text") or not item.get("when_text")
            or singular["when_text"] == item["when_text"]
        ):
            
            item = {**singular, **item}
        entry = _reminder_fields(item, explicit_ids)
        if entry.get("what") or entry.get("action") in ("modify", "cancel", "clarify"):
            reminders.append(entry)
        if len(reminders) == 4:
            break
    if not reminders and singular:
        entry = _reminder_fields(singular, explicit_ids)
        if entry.get("what") or entry.get("action") in ("modify", "cancel", "clarify"):
            reminders.append(entry)
    intents = d.get("intents") if isinstance(d.get("intents"), list) else []
    out = {
        "intents": [str(x) for x in intents if str(x) in
                    ("weather", "search", "reminder", "goal", "task", "recall", "handoff", "chat")],
        "city": str(d.get("city") or "").strip()[:20],
        "query": str(d.get("query") or "").strip()[:80],
        "reminder": dict(reminders[0]) if reminders else {},
        "reminders": reminders,
        "goal": d.get("goal") if isinstance(d.get("goal"), dict) else {},
        
        "checkin": (str(d.get("checkin")).strip().lower()
                    if str(d.get("checkin") or "").strip().lower() in ("done", "skip", "none")
                    else "none"),
        "sentiment": d.get("sentiment") if isinstance(d.get("sentiment"), dict) else {},
        "is_promise": _sb.as_bool(d.get("is_promise")),
        "is_claim": _sb.as_bool(d.get("is_claim")),
    }
    return out


def has(d: dict, name: str) -> bool:
    return name in (d or {}).get("intents", [])
