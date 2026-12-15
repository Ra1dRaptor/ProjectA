# -*- coding: utf-8 -*-
"""bridge.semantic — 统一语义判定层（v5.0.0）

所有者硬性要求（2026-11-21）：
  「商家相关的任何转人工及其他判断类都必须由 LLM 根据上下文评估决定，
    所有模式下不得使用写死词表或简单关键词匹配。」

因此本模块是**唯一**的"判断类"入口：
  投诉/转人工、是否需要业务事实、是否在问媒体、打卡结果、是否想设提醒、
  商家汇报归类 —— 全部由 LLM 结合上下文判定。

三条设计红线：
  1. **不设词表兜底**。LLM 判不出来就返回 None，调用方按"保守动作"处理
     （不编造 / 不猜 / 宁可多问一句），绝不退回关键词匹配。
  2. **不做静默降级**。None 会被打审计标签，便于事后统计"判定不可用率"。
  3. **一次调用判多维度**。商家场景一次拿回 handoff/needs_facts/complaint，
     避免为一句话连发 3 个模型请求（延迟与费用都会失控）。

确定性解析（时间、日期、数字、URL、执行词哈希比对）不属于"判断类"，
仍在各自模块保留——那是解析，不是语义猜测。
"""
from __future__ import annotations

import hashlib
import logging
import threading
import time

LOG = logging.getLogger("semantic")
from bridge import strictbool as _sb

_LOCK = threading.RLock()
_CACHE: dict[str, tuple[float, object]] = {}
_TTL = 180          
_MAX = 400


def _cache_get(key: str):
    with _LOCK:
        hit = _CACHE.get(key)
    if hit and time.time() - hit[0] < _TTL:
        return hit[1]
    return None


def _cache_put(key: str, val) -> None:
    with _LOCK:
        _CACHE[key] = (time.time(), val)
        if len(_CACHE) > _MAX:
            for k in list(_CACHE)[:80]:
                _CACHE.pop(k, None)


def _client(llm):
    """拿一个可用的 chat_json 客户端。

    ★ v5.0.0：先看 duck-typing——测试桩/适配器只要实现了 chat_json 就直接用，
      不必是 LLMClient 实例。否则再按 intent 的快速客户端构造（复用其配置）。

    ★ v5.1.0（修 F10）：真实运行里 `Brain.llm` 是 LLMClient，也有 chat_json，
      旧逻辑会直接用它 —— 那是 **60 秒超时**的主客户端，一条私聊的提醒判定
      最坏能把回复拖住一分钟。现在 LLMClient 一律换 3 秒快速客户端；
      只有非 LLMClient 的测试桩/适配器才原样使用。
    """
    try:
        from bridge.llm import LLMClient
        if isinstance(llm, LLMClient):
            from bridge.intent import _fast_client
            return _fast_client(llm)
    except Exception:  
        pass
    if llm is not None and hasattr(llm, "chat_json"):
        return llm
    try:
        from bridge.intent import _fast_client
        return _fast_client(llm)
    except Exception:  
        return None


def _ask(llm, *, kind: str, prompt: str, text: str, ctx: str = "",
         max_tokens: int = 260) -> dict | None:
    """统一调用：返回 dict；**任何失败都返回 None**（调用方走保守动作）。"""
    t = (text or "").strip()
    if not t:
        return None
    
    
    
    _cli_for_key = _client(llm)
    _model_tag = (getattr(_cli_for_key, "model", None)
                  or getattr(llm, "model", None)
                  or type(_cli_for_key).__name__)
    _prompt_text, _prompt_ctx = t[:600], (ctx or "")[-700:]
    ck = hashlib.sha1(
        f"{kind}\x00{_model_tag}\x00{_prompt_text}\x00{_prompt_ctx}".encode()
    ).hexdigest()
    hit = _cache_get(ck)
    if hit is not None:
        return hit
    cli = _client(llm)
    if cli is None:
        LOG.debug("语义判定不可用（无 LLM 客户端）：%s", kind)
        return None
    try:
        d = cli.chat_json([{"role": "user",
                            "content": prompt.format(text=_prompt_text, ctx=_prompt_ctx or "（无）")}],
                          max_tokens=max_tokens, temperature=0.0, thinking="disabled")
    except Exception as e:  
        LOG.warning("语义判定失败（%s），本次不猜: %r", kind, e)
        return None
    if not isinstance(d, dict) or d.get("_parse_error"):
        return None
    d["_kind"] = kind
    _cache_put(ck, d)
    return d



_BIZ_PROMPT = """你是微信客服消息的语义判定器。只输出 JSON，不要解释。

【上下文（最近的对话，按时间顺序）】
{ctx}

【要判定的这一句】
{text}

请结合上下文判断以下四项。**看语义和意图，不要只看字面词**：
例如"不用退款，但空调坏了我要投诉"是投诉；"房间脏了"是投诉；
"你们这WiFi是摆设吗"是不满；"我家狗吐了"可能只是陈述，也可能是质问，要结合上下文。

1. handoff：这一句是否需要立刻转给老板/真人处理？
   true 的情形：投诉、要求退款/赔偿、身体受伤、明确要人、情绪激烈指责、
   要求承诺或拍板（价格例外/特殊安排）、话题涉及法律或安全风险。
   false 的情形：普通咨询、闲聊、已经解释清楚的追问。
2. needs_facts：回答这一句是否**必须**依赖本店的事实（价格/库存/房态/预约/政策/流程）？
3. complaint：none / mild（不满但没追责）/ severe（投诉或追责）。
4. reason：20 字内说明理由。

输出：
{{"handoff": false, "needs_facts": false, "complaint": "none", "reason": ""}}"""


def business_judge(llm, text: str, *, ctx: str = "") -> dict | None:
    """商家语义判定。

    返回 {"handoff": bool, "needs_facts": bool, "complaint": str, "reason": str}
    或 None（LLM 不可用）。**不提供词表兜底。**
    """
    d = _ask(llm, kind="business", prompt=_BIZ_PROMPT, text=text, ctx=ctx, max_tokens=200)
    if d is None:
        return None
    lvl = str(d.get("complaint") or "none").strip().lower()
    if lvl not in ("none", "mild", "severe"):
        lvl = "none"
    return {"handoff": _sb.as_bool(d.get("handoff")),
            "needs_facts": _sb.as_bool(d.get("needs_facts")),
            "complaint": lvl,
            "reason": str(d.get("reason") or "")[:60]}



_LINK_PROMPT = """判断这一句是否在**要求读取/讲解刚发的链接或文章内容**。只输出 JSON。

【上下文】
{ctx}

【这一句】
{text}

true：明确让你看链接、读文章、讲这条视频/公众号写了什么（"这篇讲啥""看看这个""里面说了什么"）。
false：只是转发/分享，没有让你读；或者聊的是别的事。
注意：短句也算（"这个呢""讲一下"），只要上下文里刚出现链接、且这句是在指它。

输出：{{"link": false, "reason": ""}}"""


def link_want(llm, text: str, *, ctx: str = "") -> bool | None:
    """是否需要讲解链接内容。None = LLM 不可用（调用方保守：不读）。"""
    d = _ask(llm, kind="link", prompt=_LINK_PROMPT, text=text, ctx=ctx, max_tokens=120)
    if d is None:
        return None
    return _sb.as_bool(d.get("link"))



_MEDIA_PROMPT = """判断这一句是否在**针对刚发来的媒体内容**提问或要求处理。只输出 JSON。

【上下文】
{ctx}

【这一句】
{text}

about：
  "image"  —— 明确在问图片里的内容（"这图里是什么""照片上写的啥""你看出啥了"）
  "video"  —— 明确在问视频内容
  "media"  —— 只泛指"这个/刚才那个"，无法区分图或视频
  "none"   —— 不是在问媒体（包括：在说别的事、只是在 @ 人、"你看这个"但没有疑问）

注意：仅 @ 或仅说"在吗"不算问媒体。看的是**有没有针对媒体内容的信息需求**。

输出：{{"about": "none", "reason": ""}}"""


def media_ask(llm, text: str, *, ctx: str = "") -> str | None:
    """返回 image/video/media/none，或 None（不可用）。"""
    d = _ask(llm, kind="media", prompt=_MEDIA_PROMPT, text=text, ctx=ctx, max_tokens=120)
    if d is None:
        return None
    v = str(d.get("about") or "none").strip().lower()
    return v if v in ("image", "video", "media", "none") else "none"



_CHECKIN_PROMPT = """判断这一句是不是在**回答"做到了吗"这类打卡提问**。只输出 JSON。

【上下文（最近问过的话）】
{ctx}

【这一句】
{text}

done —— 表示已完成（"搞定啦""跑了""做完了""打卡"）
skip —— 表示没做/放弃（"今天摆了""忘了""没顾上""算了"）
none —— 不是打卡回答，或判不准

不要凭单字"有/没"臆断，要看整句意思。

输出：{{"checkin": "none", "reason": ""}}"""


def checkin_state(llm, text: str, *, ctx: str = "") -> str | None:
    """返回 done/skip/none，或 None（不可用）。"""
    d = _ask(llm, kind="checkin", prompt=_CHECKIN_PROMPT, text=text, ctx=ctx, max_tokens=120)
    if d is None:
        return None
    v = str(d.get("checkin") or "none").strip().lower()
    return v if v in ("done", "skip", "none") else "none"



_REMIND_PROMPT = """判断这一句是否在**要求助手到点提醒自己**。只输出 JSON。

【上下文】
{ctx}

【这一句】
{text}

want=true：明确要助手记着某件事并在某个时间提醒（"明天八点叫我""记得提醒我交材料"）。
want=false：只是提到时间、只是在陈述安排、在问回忆、在开玩笑。

输出：{{"want": false, "what": "要提醒的事（10 字内，没有就空）"}}"""


def reminder_want(llm, text: str, *, ctx: str = "") -> dict | None:
    """返回 {"want": bool, "what": str} 或 None（不可用）。"""
    d = _ask(llm, kind="reminder", prompt=_REMIND_PROMPT, text=text, ctx=ctx, max_tokens=140)
    if d is None:
        return None
    return {"want": _sb.as_bool(d.get("want")), "what": str(d.get("what") or "")[:40]}


_CHAT_CONTACT_PROMPT = """判断这个到期承诺能否仅靠稍后在当前微信会话发一条消息兑现。只输出 JSON。
问候、明确的回访、道歉、指定文字可以；需要打电话、见面、代办、在线查证、处理未知附件或声称已完成外部动作的不可以。
当前事项：{text}
输出 {{"allowed": false}}。无法确认就 false。"""


def can_schedule_chat_contact(llm, text: str) -> bool | None:
    result = _ask(llm, kind="scheduled_chat_contact", prompt=_CHAT_CONTACT_PROMPT,
                  text=text, max_tokens=64)
    return result.get("allowed") is True if result is not None else None


_SCHEDULED_INFORMATION_PROMPT = """只判断这项定时请求是否包含新闻简报，输出 JSON。
新闻简报指概括公开报道的当日事件。
注意：这里给的往往是**定时任务名**，只有几个字（如「推荐早间新闻」「推荐晚间新闻」），
任务名本身即在说要推送新闻，不要因为句子短就判 false。
个人待办、行程、天气仍不算新闻；可与其他事项并存。
请求：{text}
输出 {{"news": false}}。"""


def scheduled_information(llm, text: str) -> dict | None:
    result = _ask(llm, kind="scheduled_information", prompt=_SCHEDULED_INFORMATION_PROMPT,
                  text=text, max_tokens=50)
    return {"news": result.get("news") is True} if result is not None else None



_KIND_PROMPT = """把这条客人诉求归到一个类别。只输出 JSON。

【上下文】
{ctx}

【这一句】
{text}

kind：
  "complain" —— 投诉、不满、要求退款/赔偿
  "escalate" —— 助手答不上来、需要老板补充信息
  "need"     —— 客人有明确需求要老板拍板（特殊安排、例外价格、定制）
  "order"    —— 下单/预订/预约类
  "chase"    —— 催进度、催回复
  "other"    —— 其他

输出：{{"kind": "other", "reason": ""}}"""


def report_kind(llm, text: str, *, ctx: str = "") -> str | None:
    """返回 complain/escalate/need/order/chase/other，或 None。"""
    d = _ask(llm, kind="report_kind", prompt=_KIND_PROMPT, text=text, ctx=ctx, max_tokens=120)
    if d is None:
        return None
    v = str(d.get("kind") or "other").strip().lower()
    return v if v in ("complain", "escalate", "need", "order", "chase", "other") else "other"



_FACTS_PROMPT = """判断这一句是否在**向本店询问必须用本店事实才能回答的问题**。只输出 JSON。

【上下文】
{ctx}

【这一句】
{text}

true：问价格、库存、房态、营业时间、地址、政策、流程、能否预约、有没有某项服务。
false：闲聊、问候、表达情绪、已经在道谢、跟本店业务无关的话题。

注意：短名词也算（"房价""WiFi密码""咨询费""菜单""疫苗"），
只要它在当前对话里是在索要本店信息就是 true。

输出：{{"needs_facts": false, "reason": ""}}"""


def needs_business_facts(llm, text: str, *, ctx: str = "") -> bool | None:
    """返回 True/False，或 None（不可用）。"""
    d = _ask(llm, kind="facts", prompt=_FACTS_PROMPT, text=text, ctx=ctx, max_tokens=120)
    if d is None:
        return None
    return _sb.as_bool(d.get("needs_facts"))


_ROBOT_PROMPT = """你要判断：这句话**会不会是一个普通微信用户在正常聊天里说出来的**。
只输出 JSON：{{"robotic": true/false, "why": "不超过20字的理由"}}

判断原则（按语义与口吻，不要靠关键词清单）：
1. 视角：说话人是否在描述"只有软件本体才可能知道的状态或过程"。
   真人只会说"我没看到/没收到"，不会解释自己内部怎么处理信息。
2. 口吻：是否客服腔、说明书腔，或是在解释自己的能力边界。
3. 具体度：真人的抱怨是具体的（图没来、卡了、你发错了），
   机器式表述是抽象的（格式不对、参数错误、无法解析）。
4. 关系：是否符合当前这段关系的说话方式（熟人更短更随意）。
5. 术语门槛：扫一遍句子里的名词——**有没有哪个词是普通人在微信聊天里根本不会说的**
   （你自己判断，不要套用固定清单）。判法：把这句话念给一个不懂电脑的长辈听，
   他会不会反问"这是什么意思"？会 → 判 true。

如果一个普通人读完会想"这不像人说的"，判 true；否则 false。
判不准时判 false（宁可不改，也不要乱改真人的话）。

【待判定】
{text}
（上下文：{ctx}）
"""


def looks_robotic(llm, text: str, *, ctx: str = "") -> dict | None:
    """LLM 判定这句话是否暴露"系统/机器"身份。不可用时返回 None（不拦）。
举例（不是清单，只示意边界）：描述文件、缓存、加载、接口、参数、报错这类内部机制，或者把自己说成程序或模型、解释自己做不到的系统限制，都算不像真人。"""
    q = str(text or "").strip()
    if not q:
        return None
    
    
    if len(q) > 600:
        q = q[:400] + " …… " + q[-300:]
    try:
        d = _ask(llm, kind="robot", prompt=_ROBOT_PROMPT, text=q, ctx=ctx, max_tokens=200)
    except Exception:  
        return None
    if d is None:
        return None
    return {"robotic": _sb.as_bool(d.get("robotic")), "why": str(d.get("why") or "")[:40]}

_WEATHER_PROMPT = """判断这条定时任务要求推送给对方的内容里，是否包含**当地天气**。只输出 JSON。
{{"weather": false, "city": ""}}

判断原则：看的是"到点时要不要给出天气实况"，不是这句话里出现过"天气"两个字。
个人待办、行程提醒、新闻、问候都不算。

【这条任务】
{text}
"""


def weather_want(llm, text: str) -> dict | None:
    """返回 {"weather": bool, "city": str}，或 None（不可用）。"""
    d = _ask(llm, kind="weather_want", prompt=_WEATHER_PROMPT, text=text, max_tokens=120)
    if d is None:
        return None
    return {"weather": _sb.as_bool(d.get("weather")), "city": str(d.get("city") or "")[:20]}
