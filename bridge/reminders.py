# -*- coding: utf-8 -*-
"""bridge.reminders — 定时提醒（v3.0.3 / 批次 3 第 7 项）

需求来源：所有者 2026-10-21 遗留清单 B2「定时提醒/待办：明早八点叫我、周五提醒我」——
原话是「微信里最高频的真实需求」。

**为什么要确定性的时间解析（不用 LLM）**：
    提醒必须准。让模型去算"周五下午三点是哪天"，一旦算错就是错过约会。
    这里只用规则解析，解析不出来就如实说"没听懂"，绝不猜。

支持的表达（实测用例见 selfcheck_v303_batch3 的 R-1..R-10）：
    · 相对：「30分钟后」「两小时后」「10 秒后」
    · 钟点：「8点」「8:30」「晚上八点半」+ 可选 今天/明天/后天/明早/今晚
    · 星期：「周五」「星期五」「下周三」+ 可选钟点
    · 触发词：提醒我 / 叫我 / 记得 / 别忘了（缺一不可，避免误触）

不支持（会明确回"没听懂"）：模糊时间（过一会儿/晚点）、重复提醒（每天）。
"""
from __future__ import annotations

import re
import time
from datetime import datetime, timedelta








_CN_NUM = {"零": 0, "一": 1, "两": 2, "二": 2, "三": 3, "四": 4, "五": 5,
           "六": 6, "七": 7, "八": 8, "九": 9, "十": 10, "十一": 11, "十二": 12}

_WEEKDAY = {"一": 0, "二": 1, "三": 2, "四": 3, "五": 4, "六": 5, "日": 6, "天": 6}


def _num(s: str) -> int | None:
    s = (s or "").strip()
    if not s:
        return None
    if s.isdigit():
        return int(s)
    return _CN_NUM.get(s)


def _at_hm(base: datetime, hour: int, minute: int = 0) -> datetime:
    return base.replace(hour=hour, minute=minute, second=0, microsecond=0)


_DAILY_RE = re.compile(r"(每天|每日|天天|每晚|每早|每晨|每个?工作日)")
_WEEKDAY_RE = re.compile(r"每个?工作日")   


def _everyday(t: str) -> bool:
    """这句话是不是「每天」口吻。

    ★ v6.5.11（2026-11-27 实录）：律师要"每天早上 8 点推天气、7:30 早间新闻、
      19:30 晚间新闻"，原实现只支持一次性，parse 直接返回 None，
      助手嘴上"记下了"、库里一条没有。这里只识别"是否周期"，时间仍交给确定性解析。
    """
    return bool(_DAILY_RE.search(t or ""))


def parse(text: str, now: float | None = None, *, require_trigger: bool = True,
          force_repeat: bool = False) -> dict | None:
    """解析一句提醒。返回 {due_ts, what, when_text, repeat_rule} 或 None（不猜）。

    require_trigger=False：意图层已判定这是提醒，只解析时间，不再要求"提醒我"字样。
    force_repeat=True：意图层已判"每天"，即使句子里没有"每天"二字也按 daily 处理
      （实录：他说"你能每天推天气吗""每天早上8点"之后，又补一句"明天七点半推早间新闻"，
       字面是"明天"，语义是每天；只靠字面会漏）。

    ★ v6.5.11：支持"每天"——repeat_rule='daily'，due_ts 取**下一次**该时刻
      （今天已过就顺延到明天）；由 guards 在发送后推次日，不改成 sent。
    """
    t = (text or "").strip()
    if not t:
        return None
    
    base = datetime.fromtimestamp(now or time.time())
    
    
    if force_repeat or _everyday(t):
        _repeat = "weekdays" if _WEEKDAY_RE.search(t) else "daily"
    else:
        _repeat = ""

    
    m = re.search(r"([0-9]+|[零一两二三四五六七八九十]+)\s*(分钟|分|小时|钟头|秒)\s*(?:之?后)", t)
    if m:
        n = _num(m.group(1))
        unit = m.group(2)
        if n is not None:
            delta = {"分钟": 60, "分": 60, "小时": 3600, "钟头": 3600, "秒": 1}[unit] * n
            due = base + timedelta(seconds=delta)
            return {"due_ts": int(due.timestamp()), "what": _what(t),
                    "when_text": f"{n}{unit}后（{due:%H:%M}）", "repeat_rule": ""}

    
    m = re.search(r"(下)?(?:周|星期)([一二三四五六日天])", t)
    if m:
        target = _WEEKDAY[m.group(2)]
        ahead = (target - base.weekday()) % 7
        if ahead == 0 and not m.group(1):
            ahead = 7 if _only_weekday(t) else 0
        if m.group(1):
            
            
            days_to_next_monday = (7 - base.weekday()) % 7 or 7
            ahead = days_to_next_monday + target
        due_date = (base + timedelta(days=ahead)).date()
        hm = _find_clock(t)
        hour, minute = hm if hm else (9, 0)      
        due = datetime.combine(due_date, datetime.min.time()).replace(hour=hour, minute=minute)
        if due <= base:
            due += timedelta(days=7)
        return {"due_ts": int(due.timestamp()), "what": _what(t),
                "when_text": f"{due:%m-%d %H:%M}", "repeat_rule": _repeat}

    
    hm = _find_clock(t)
    if hm:
        hour, minute = hm
        day_off = 0
        if "后天" in t:
            day_off = 2
        elif "明天" in t or "明早" in t or "明晚" in t:
            day_off = 1
        elif "今晚" in t or "今天晚上" in t:
            day_off = 0
        if _repeat:
            
            due = _at_hm(base, hour, minute)
            if due <= base:
                due += timedelta(days=1)
            if _repeat == "weekdays":                
                while due.weekday() >= 5:
                    due += timedelta(days=1)
        else:
            due = _at_hm(base + timedelta(days=day_off), hour, minute)
            if due <= base and day_off == 0 and "今天" not in t:
                due += timedelta(days=1)             
        _wt = f"{'每个工作日' if _repeat == 'weekdays' else '每天'} {due:%H:%M}" if _repeat else f"{due:%m-%d %H:%M}"
        return {"due_ts": int(due.timestamp()), "what": _what(t),
                "when_text": _wt, "repeat_rule": _repeat}
    return None


def _only_weekday(t: str) -> bool:
    """只说"周五"、没说钟点也没说"提醒我几号"时，按"下周那天"理解。"""
    return not _find_clock(t)


_HOUR_CN = r"(?:[0-9]{1,2}|[零一两二三四五六七八九十]{1,3})"






_SLEEP_HOURS = (0, 1, 2, 3, 4)
_NIGHT_WORDS = ("凌晨", "半夜", "深夜", "夜里", "午夜", "大半夜", "天亮前")


def _cross_night(t: str, hour: int) -> bool:
    """「今晚两点」「明晚两点」= 次日凌晨两点，不是今天下午两点。

    只对 0–4 点生效；「今晚八点」仍然是 20:00（走 pm 的 +12）。
    """
    return hour in _SLEEP_HOURS and ("今晚" in t or "明晚" in t)


def _find_clock(t: str) -> tuple[int, int] | None:
    """找 8点 / 8:30 / 八点半 / 晚上八点 / 下午三点 这类钟点。"""
    pm = any(k in t for k in ("下午", "晚上", "傍晚", "今晚", "明晚"))
    am = any(k in t for k in ("早上", "上午", "明早") + _NIGHT_WORDS)

    m = re.search(r"([0-9]{1,2})[:：]([0-9]{2})", t)
    if m:
        h, mi = int(m.group(1)), int(m.group(2))
        if pm and h < 12 and not _cross_night(t, h):
            h += 12
        if 0 <= h <= 23 and 0 <= mi <= 59:
            return h, mi

    m = re.search(_HOUR_CN + r"\s*[点時时]", t)
    if m:
        raw = m.group(0).replace("点", "").replace("時", "").replace("时", "").strip()
        h = _num(raw)
        if h is None or not (0 <= h <= 24):
            return None
        mi = 0
        
        
        m2 = re.search(
            r"[点時时]\s*(半|[0-9]{1,2}|[零一二三四五六七八九十]{1,3})"
            r"(?:分(?![钟]))?(?![0-9号日月])", t)
        if m2:
            g = m2.group(1)
            mi = 30 if g == "半" else (_num(g) or 0)
        if pm and h < 12:
            if not _cross_night(t, h):
                h += 12
        elif am and h == 12:
            h = 0
        elif not pm and not am and h in _SLEEP_HOURS:
            
            h += 12
        if h == 24:
            h = 0
        if 0 <= h <= 23 and 0 <= mi <= 59:
            return h, mi
    return None


def _what(t: str) -> str:
    """兜底正文：只去掉时间词，不再剥离"提醒我"之类触发词。

    ★ v5.0.0：触发词剥离本质是关键词匹配，已删除。正常路径下"要做的事"
      由 LLM 给出（intent 的 reminder.what / semantic 的 what）；
      这里只在没有 LLM 结果时用作兜底，所以整句保留比乱删更安全
      （删错会变成"提醒你"却不知道提醒什么）。
    """
    s = t
    s = re.sub(r"(每天|每日|天天|每晚|每早|每晨|每个?工作日)", " ", s)
    s = re.sub(r"(今天|明天|后天|明早|今晚|上午|下午|晚上|凌晨|傍晚|早上|早晨|清晨|中午|半夜)", " ", s)
    s = re.sub(r"(下)?(?:周|星期)[一二三四五六日天]", " ", s)
    s = re.sub(r"([0-9]+|[零一两二三四五六七八九十]+)\s*(分钟|分|小时|钟头|秒)\s*(?:之?后)", " ", s)
    s = re.sub(r"[0-9]{1,2}[:：][0-9]{2}", " ", s)
    s = re.sub(_HOUR_CN + r"\s*[点時时]\s*(半|[0-9]{1,2}|[零一二三四五六七八九十]{1,3})?", " ", s)
    s = re.sub(r"[，,。！!？?~\s]+", " ", s).strip()
    return s[:60] or "（没写具体内容）"
