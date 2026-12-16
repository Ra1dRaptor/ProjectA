# -*- coding: utf-8 -*-
"""bridge.topics — 主动话题供给（v3.0.7）

背景（方案 v1，所有者 2026-11-05 批准）：
    v3.0.6 用标签冷却止住了"重复问"，但候选只有长期记忆摘要一处来源，冷却后池子几乎空。
    本模块把五类**事实源**统一成带稳定 ID 的候选，交给 proactive 选择与表达。

五类来源：
    fresh     48 小时内新增的情景记忆（天然"新话题"）
    context   情境（周末/深夜/久未联系）——低强度填充，天然不重复
    episode   未完结且有 follow_up 的情景（53 条可用）
    card      记忆卡（47 张，"她自己的事"；严格限定卡片原文）
    summary   长期记忆摘要的 ongoing/open/questions（原有来源）

设计红线：
    · 候选只带**事实锚**（anchor），模型只能基于锚点表达，不得扩写；
    · 冷却按 topic_id（精确），不靠字符串相似；
    · 账本只记"问过/答过"，不删任何历史。
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import subprocess
import time
import urllib.request
from html import unescape as html_unescape
from datetime import datetime

LOG = logging.getLogger("topics")
_HOT_CACHE: tuple[float, list[str]] | None = None
_HOT_MAX_BYTES = 2 * 1024 * 1024       
_MOM_MAX_BYTES = 2 * 1024 * 1024       
_MOM_MAX_ROWS = 200                    
_HOT_BLOCK = re.compile(
    r"死亡|遇难|事故|地震|疫情|枪击|战争|自杀|坠亡|失联"
    
    r"|党|政|人大|政协|两会|书记|主席|总理|国务院|中央|使命|根基|强国|复兴"
    r"|选举|国防|外交|军队|革命|斗争|抗日|建国|建党")



COOLDOWN_DAYS = {"fresh": 3, "context": 3, "episode": 14, "card": 14, "summary": 14}
ANSWERED_DAYS = 30          


def _norm(s: str) -> str:
    s = (s or "").strip()
    s = re.sub(r"^[（(][^）)]{1,8}[）)]", "", s)      
    s = re.sub(r"[「」\"'“”]", "", s)
    return s.strip()


def _tid(prefix: str, key: str) -> str:
    h = hashlib.sha1(str(key).encode("utf-8")).hexdigest()[:10]
    return f"{prefix}:{h}"


class TopicSupply:
    """把五类事实源变成候选列表；账本在 store 里。"""

    def __init__(self, cfg: dict, store, digest=None, target: str = "", weather=None):
        self.cfg = cfg or {}
        p = (self.cfg.get("proactive", {}) or {})
        self.store = store
        self.digest = digest
        self.target = target
        self.weather = weather
        self.sources = dict(p.get("sources") or {}) or {}
        self.cooldown_days = dict(COOLDOWN_DAYS)
        self.cooldown_days.update(p.get("cooldown_days") or {})
        self.max_card_share = float(p.get("self_share_ratio", 0.33))
        self._cards = None

    
    def _on(self, name: str) -> bool:
        if name in ("hot", "moments"):
            return bool(self.sources.get(name, False))
        return bool(self.sources.get(name, True))

    def _ledger(self) -> dict[str, dict]:
        try:
            return {r["topic_id"]: r for r in self.store.ledger_all()}
        except Exception as e:  
            LOG.debug("账本读取失败: %r", e)
            return {}

    def _blocked_by_ledger(self, item: dict, led: dict) -> bool:
        r = led.get(item["id"])
        if not r:
            return False
        now = int(time.time())
        last = int(r.get("last_asked") or 0)
        days = float(self.cooldown_days.get(item["source"], 14))
        
        
        if item.get("source") == "context":
            return bool(last and now - last < days * 86400)
        if r.get("status") == "answered" and now - last < ANSWERED_DAYS * 86400:
            return True
        return bool(last and now - last < days * 86400)

    
    def _from_summary(self) -> list[dict]:
        if not (self._on("summary") and self.digest):
            return []
        try:
            raw = self.digest.suggest_topics() or []
        except Exception as e:  
            LOG.debug("摘要候选失败: %r", e)
            return []
        out = []
        for t in raw:
            a = _norm(t)
            if len(a) < 4:
                continue
            out.append({"id": _tid("dg", a), "source": "summary", "anchor": a})
        return out

    def _from_episodes(self) -> list[dict]:
        if not self._on("episodes") or self.store is None:
            return []
        try:
            eps = self.store.episodes(self.target, limit=120)
        except Exception as e:  
            LOG.debug("情景候选失败: %r", e)
            return []
        out = []
        for e in eps:
            if str(e.get("status")) != "unfinished":
                continue
            a = _norm(e.get("follow_up") or "")
            if len(a) < 4:
                continue
            out.append({"id": f"ep:{e.get('id')}", "source": "episode", "anchor": a,
                        "ts": int(e.get("when_ts") or 0)})
        return out

    def _load_cards(self) -> list[dict]:
        if self._cards is not None:
            return self._cards
        self._cards = []
        try:
            import yaml
            base = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
            cands = []
            try:
                from bridge import persona_core as _pc
                cands.append(os.path.join(_pc.pack_root(), "chronicle", "memories.yaml"))
            except Exception:  
                pass
            
            try:
                from bridge import persona_core as _pc2
                if str(_pc2._pcfg().get("pack") or "private").lower() == "private":
                    cands.append(os.path.join(base, "private", "chronicle", "memories.yaml"))
            except Exception:  
                pass
            path = next((p for p in cands if os.path.exists(p)), "")
            if path:
                d = yaml.safe_load(open(path, encoding="utf-8")) or {}
                self._cards = list(d.get("cards") or [])
        except Exception as e:  
            LOG.debug("记忆卡加载失败: %r", e)
        return self._cards

    def _from_cards(self) -> list[dict]:
        if not self._on("cards"):
            return []
        out = []
        for c in self._load_cards():
            a = _norm(c.get("fact") or c.get("detail") or "")
            if len(a) < 6:
                continue
            
            if c.get("say") == "question":
                continue
            
            if str(c.get("privacy") or "shared").lower() not in ("shared", "public"):
                continue
            out.append({"id": f"mc:{c.get('id')}", "source": "card", "anchor": a,
                        "privacy": str(c.get("privacy") or "shared").lower()})
        return out

    def _from_context(self) -> list[dict]:
        if not (self._on("context") and self.store is not None):
            return []
        now = datetime.now()
        out = []
        wd = now.weekday()
        h = now.hour
        slot = ("凌晨" if h < 5 else "早上" if h < 9 else "上午" if h < 12 else
                "中午" if h < 14 else "下午" if h < 18 else "晚上" if h < 23 else "深夜")
        
        
        _tid = f"ctx:{self.target}:{slot}"
        out.append({"id": _tid, "source": "context",
                    "anchor": f"{slot}打个招呼"})
        if self.weather:
            out.append({"id": f"ctx:{self.target}:weather", "source": "context",
                        "anchor": f"今天{self.weather}"})
        out.append({"id": f"ctx:{self.target}:care", "source": "context",
                    "anchor": "今天过得怎么样"})
        
        
        out.append({"id": f"ctx:{self.target}:busy", "source": "context", "anchor": "在忙吗"})
        out.append({"id": f"ctx:{self.target}:smooth", "source": "context", "anchor": "今天顺利吗"})
        if 11 <= h < 14 or 17 <= h < 20:
            out.append({"id": f"ctx:{self.target}:meal", "source": "context", "anchor": "吃饭了没"})
        if wd >= 5:
            out.append({"id": f"ctx:{self.target}:weekend", "source": "context", "anchor": "周末"})
        if now.hour >= 23 or now.hour < 2:
            out.append({"id": f"ctx:{self.target}:late", "source": "context", "anchor": "这个点还没睡"})
        try:
            rec = self.store.recent_messages(self.target, limit=1)
            if rec:
                days = (time.time() - int(rec[0].get("ts") or 0)) / 86400
                if days >= 3:
                    out.append({"id": f"ctx:{self.target}:gap{int(days)}", "source": "context",
                                "anchor": f"好几天没聊"})
        except Exception as e:  
            LOG.debug("情境候选失败: %r", e)
        return out

    def _from_fresh(self) -> list[dict]:
        if not (self._on("fresh") and self.store is not None):
            return []
        try:
            eps = self.store.episodes(self.target, limit=20)
        except Exception:  
            return []
        cut = time.time() - 48 * 3600
        out = []
        for e in eps:
            if int(e.get("created_at") or 0) < cut:
                continue
            a = _norm(e.get("follow_up") or e.get("summary") or "")
            if len(a) < 4:
                continue
            out.append({"id": f"fresh:ep:{e.get('id')}", "source": "fresh", "anchor": a})
        return out

    
    def _from_hot(self) -> list[dict]:
        """实时热搜（百度榜），30 分钟缓存；只取标题，不抓正文。"""
        global _HOT_CACHE
        if not self._on("hot"):
            return []
        now = time.time()
        if _HOT_CACHE and now - _HOT_CACHE[0] < 1800:
            words = _HOT_CACHE[1]
        else:
            try:
                req = urllib.request.Request(
                    "https://top.baidu.com/board?tab=realtime",
                    headers={"User-Agent": "Mozilla/5.0"})
                
                with urllib.request.urlopen(req, timeout=6) as _resp:
                    raw = _resp.read(_HOT_MAX_BYTES + 1).decode("utf-8", "replace")
                if len(raw) > _HOT_MAX_BYTES:
                    LOG.debug("热搜响应超限，跳过")
                    return []
                words = [html_unescape(w) for w in re.findall(r'"word":"(.*?)"', raw)]
                
                words = [w for w in words if isinstance(w, str)
                         and 4 <= len(w) <= 32 and not _HOT_BLOCK.search(w)]
                _HOT_CACHE = (now, words[:10])
            except Exception as e:  
                LOG.debug("热搜获取失败: %r", e)
                return []
        return [{"id": f"hot:{hashlib.md5(w.encode()).hexdigest()[:10]}",
                 "source": "hot", "anchor": w} for w in words[:8]]

    def _from_moments(self) -> list[dict]:
        """本机缓存的朋友圈（wx-cli sns-feed），只读；空缓存直接跳过。"""
        if not self._on("moments"):
            return []
        exe = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                           "bin", "wx.exe")
        if not os.path.exists(exe):
            return []
        try:
            r = subprocess.run([exe, "sns-feed", "--limit", "10", "--json"],
                               capture_output=True, timeout=8,
                               cwd=os.path.dirname(exe))
            if r.returncode != 0:
                return []
            
            raw = r.stdout or b""
            if len(raw) > _MOM_MAX_BYTES:
                LOG.debug("朋友圈输出超限，跳过")
                return []
            rows = json.loads(raw.decode("utf-8", "replace") or "[]")
        except Exception as e:  
            LOG.debug("朋友圈读取失败: %r", e)
            return []
        if not isinstance(rows, list):       
            return []
        rows = rows[:_MOM_MAX_ROWS]
        out = []
        cut = time.time() - 48 * 3600
        for x in rows:
            try:                              
                if not isinstance(x, dict):
                    continue
                text = str(x.get("content") or "").strip()
                if len(text) < 6:
                    continue
                ts = x.get("create_time") or x.get("timestamp") or 0
                if ts and int(ts) < cut:
                    continue
                out.append({"id": "mom:" + hashlib.md5(text.encode()).hexdigest()[:10],
                            "source": "moments", "anchor": "朋友圈：" + text[:60],
                            "ts": int(ts or 0)})
            except Exception:  
                continue
        return out[:3]

    def candidates(self, limit: int = 0) -> list[dict]:
        """合并五源 → 账本过滤 → 按优先级排序（不做标签/字符串过滤，交给 proactive）。"""
        led = self._ledger()
        order = {"context": 0, "fresh": 1, "hot": 2, "moments": 3,
                 "card": 4, "episode": 5, "summary": 6}
        seen, out = set(), []
        for items in (self._from_context(), self._from_fresh(), self._from_hot(),
                      self._from_moments(), self._from_cards(),
                      self._from_episodes(), self._from_summary()):
            for it in items:
                if it["id"] in seen:
                    continue
                seen.add(it["id"])
                if self._blocked_by_ledger(it, led):
                    continue
                out.append(it)
        out.sort(key=lambda x: (order.get(x["source"], 9), -int(x.get("ts") or 0)))
        
        return out[:limit] if limit and limit > 0 else out

    def recent_sources(self, n: int = 5) -> list[str]:
        try:
            return [r.get("source") or "" for r in self.store.ledger_recent(n)]
        except Exception:  
            return []

    def card_share_ok(self, n: int = 6) -> bool:
        """"她自己的事"占比控制：最近 n 条里卡片话题不超过 1/3，且不能连着讲。"""
        srcs = [s for s in self.recent_sources(n) if s]
        if not srcs:
            return True
        if srcs[0] == "card":
            return False
        return srcs.count("card") / max(1, len(srcs)) < self.max_card_share

    def mark_asked(self, item: dict) -> None:
        try:
            self.store.ledger_mark(item["id"], item["source"], item.get("anchor") or "")
        except Exception as e:  
            LOG.debug("账本写入失败: %r", e)

    def mark_answered(self, topic_id: str) -> None:
        try:
            self.store.ledger_answered(topic_id)
        except Exception as e:  
            LOG.debug("账本回答标记失败: %r", e)

    def stats(self) -> dict:
        c = self.candidates(limit=100)
        by = {}
        for x in c:
            by[x["source"]] = by.get(x["source"], 0) + 1
        return {"total": len(c), "by_source": by}



_DATE = re.compile(r"(\d{4}[-/年]\d{1,2}[-/月]\d{1,2}日?|\d{1,2}月\d{1,2}日|\d{1,2}号)")
_NUM = re.compile(r"\d{2,}")
# CO-R12-005：结构化天气事实校验（字段/单位/日期/负号/小数/单位数）。
_TEMP_CLAIM = re.compile(
    r"(最高气温|最低气温|最高温度|最低温度|最高|最低|气温|温度)?\s*"
    r"(?<![\d.])(-?\d+(?:\.\d+)?)\s*(?:°C|℃|摄氏度|度(?![数值]))")
_PCT_CLAIM = re.compile(
    r"(降水概率|降雨概率|降水|湿度|相对湿度)?\s*(?<![\d.])(-?\d+(?:\.\d+)?)\s*%")
_WIND_CLAIM = re.compile(
    r"(?<![\d.])(-?\d+(?:\.\d+)?)\s*(?:km/h|公里/小时|km／h)", re.I)
_BAD_TEMP_UNIT = re.compile(r"(?<![\d.])(-?\d+(?:\.\d+)?)\s*(?:°F|℉)")


def _fnum(v):
    try:
        if v is None or isinstance(v, bool):
            return None
        f = float(v)
        if f != f or f in (float("inf"), float("-inf")):
            return None
        return round(f, 4)
    except (TypeError, ValueError):
        return None


def _empty_sets() -> dict:
    return {"temps": set(), "tmax": set(), "tmin": set(), "rain": set(),
            "humidity": set(), "pcts": set(), "winds": set(), "dates": set()}


def _facts_sets(facts: dict | None, anchor: str) -> dict:
    out = _empty_sets()
    a = str(anchor or "")
    for m in re.finditer(r"(-?\d+(?:\.\d+)?)\s*[~～\-至]\s*(-?\d+(?:\.\d+)?)\s*(?:°C|℃)",
                         a):
        lo, hi = _fnum(m.group(1)), _fnum(m.group(2))
        if lo is not None:
            out["tmin"].add(lo)
            out["temps"].add(lo)
        if hi is not None:
            out["tmax"].add(hi)
            out["temps"].add(hi)
    for m in re.finditer(r"(?<![\d.])(-?\d+(?:\.\d+)?)\s*(?:°C|℃)", a):
        v = _fnum(m.group(1))
        if v is not None:
            out["temps"].add(v)
    for m in re.finditer(r"(湿度|相对湿度)?\s*(\d+(?:\.\d+)?)\s*%", a):
        v = _fnum(m.group(2))
        if v is None:
            continue
        out["pcts"].add(v)
        if m.group(1):
            out["humidity"].add(v)
    for m in re.finditer(r"(降水概率|降水|降雨概率|降雨)?\s*(\d+(?:\.\d+)?)\s*%", a):
        v = _fnum(m.group(2))
        if v is None:
            continue
        out["pcts"].add(v)
        if m.group(1):
            out["rain"].add(v)
    for m in re.finditer(r"(\d+(?:\.\d+)?)\s*(?:km/h|公里/小时)", a, re.I):
        v = _fnum(m.group(1))
        if v is not None:
            out["winds"].add(v)
    for m in _DATE.finditer(a):
        out["dates"].add(m.group(1))

    if isinstance(facts, dict):
        def _add(dest, *keys):
            for k in keys:
                v = _fnum(facts.get(k))
                if v is not None:
                    dest.add(v)

        cur = _fnum(facts.get("temp_c") if "temp_c" in facts else
                    facts.get("temp", facts.get("temperature")))
        _add(out["temps"], "temp_c", "temp", "temperature")
        _add(out["tmin"], "temp_min_c", "tmin", "temp_min")
        _add(out["tmax"], "temp_max_c", "tmax", "temp_max")
        _add(out["temps"], "temp_min_c", "tmin", "temp_min")
        _add(out["temps"], "temp_max_c", "tmax", "temp_max")
        _add(out["rain"], "rain_prob_pct", "rain_prob", "rain_probability")
        _add(out["pcts"], "rain_prob_pct", "rain_prob", "rain_probability")
        _add(out["humidity"], "humidity_pct", "humidity")
        _add(out["pcts"], "humidity_pct", "humidity")
        _add(out["winds"], "wind_kmh", "wind", "wind_speed")
        d = str(facts.get("date_local") or facts.get("date") or "").strip()
        if d:
            out["dates"].add(d)
        _ = cur
    return out


def _canon_date(tok: str, ref_year: int, ref_month: int) -> tuple[int, int, int] | None:
    t = str(tok or "").strip()
    m = re.match(r"^(\d{4})[-/年](\d{1,2})[-/月](\d{1,2})日?$", t)
    if m:
        return int(m.group(1)), int(m.group(2)), int(m.group(3))
    m = re.match(r"^(\d{1,2})(?:[-/]|月)(\d{1,2})日?$", t)
    if m:
        return ref_year, int(m.group(1)), int(m.group(2))
    m = re.match(r"^(\d{1,2})号$", t)
    if m:
        return ref_year, ref_month, int(m.group(1))
    return None


def _allowed_dates(dates: set, facts: dict | None, now: int | None) -> tuple[set, int, int]:
    ref_year = time.localtime(now if now else time.time()).tm_year
    ref_month = time.localtime(now if now else time.time()).tm_mon
    raw = sorted(str(x) for x in dates if str(x or "").strip())
    if isinstance(facts, dict):
        d = str(facts.get("date_local") or facts.get("date") or "").strip()
        if d and d not in raw:
            raw.append(d)
    for tok in raw:
        c = _canon_date(tok, ref_year, ref_month)
        if c:
            ref_year, ref_month = c[0], c[1]
            break
    allowed = set()
    for tok in raw:
        c = _canon_date(tok, ref_year, ref_month)
        if c:
            allowed.add(c)
    return allowed, ref_year, ref_month


def draft_grounded(draft: str, anchor: str, *, facts: dict | None = None,
                   now: int | None = None) -> tuple[bool, str]:
    """草稿接地校验（v3.0.7 + CO-R12-005 结构化天气）。

    · 天气数值按字段/单位校验：温度 °C 必须等于取回天气的当前/最高/最低温度之一，
      “降雨概率/降水概率 %”只能对上降水概率字段，“湿度 %”只能对湿度，风速对上
      风速；负号、小数、单位数、错字段、错单位（含 °F）与错日期一律拦截；
    · 日期只能引用锚点/结构化事实里的日期；多位普通数字仍须出现在锚点文本中；
    · 校验失败返回稳定原因码，调用方据此写入审计并保持未发送。
    """
    d = str(draft or "")
    a = str(anchor or "")
    fs = _facts_sets(facts, a)
    # 1) 温度声明（含标签字段绑定）
    claim_spans = []
    for m in _TEMP_CLAIM.finditer(d):
        claim_spans.append((m.start(), m.end()))
        label, raw = (m.group(1) or ""), m.group(2)
        v = _fnum(raw)
        if v is None:
            return False, f"weather_temp_invalid:{raw}"
        if label.startswith("最高"):
            if not fs["tmax"] or v not in fs["tmax"]:
                return False, f"weather_temp_max_not_in_source:{raw}"
        elif label.startswith("最低"):
            if not fs["tmin"] or v not in fs["tmin"]:
                return False, f"weather_temp_min_not_in_source:{raw}"
        else:
            if not fs["temps"] or v not in fs["temps"]:
                return False, f"weather_temp_not_in_source:{raw}"
    for m in _BAD_TEMP_UNIT.finditer(d):
        return False, f"weather_temp_unit_unsupported:{m.group(1)}F"
    # 2) 百分比声明（降水概率 / 湿度字段绑定）
    for m in _PCT_CLAIM.finditer(d):
        claim_spans.append((m.start(), m.end()))
        label, raw = (m.group(1) or ""), m.group(2)
        v = _fnum(raw)
        if v is None or v < 0:
            return False, f"weather_percent_invalid:{raw}"
        if "湿" in label:
            if not fs["humidity"] or v not in fs["humidity"]:
                return False, f"weather_humidity_not_in_source:{raw}"
        elif ("降水" in label or "降雨" in label or "雨" in label):
            if not fs["rain"] or v not in fs["rain"]:
                return False, f"weather_rain_prob_not_in_source:{raw}"
        else:
            if v not in fs["pcts"]:
                return False, f"weather_percent_not_in_source:{raw}"
    # 3) 风速
    for m in _WIND_CLAIM.finditer(d):
        claim_spans.append((m.start(), m.end()))
        raw = m.group(1)
        v = _fnum(raw)
        if v is None or v < 0 or not fs["winds"] or v not in fs["winds"]:
            return False, f"weather_wind_not_in_source:{raw}"
    # 4) 日期
    allowed, ref_year, ref_month = _allowed_dates(fs["dates"], facts, now)
    raw_dates = [str(x) for x in fs["dates"] if str(x or "").strip()]
    for _dm in _DATE.finditer(d):
        claim_spans.append((_dm.start(), _dm.end()))
        m = _dm.group(1)
        if m in raw_dates or m in a:
            continue
        c = _canon_date(m, ref_year, ref_month)
        if c is None or not allowed or c not in allowed:
            return False, f"date_not_in_source:{m}"
    # 5) 其他多位数字必须出现在锚点里（原有约束）；已被天气/日期声明消费的片段除外
    chars = list(d)
    for _s, _e in claim_spans:
        for i in range(max(0, _s), min(len(chars), _e)):
            chars[i] = " "
    residual = "".join(chars)
    for m in _NUM.findall(residual):
        if m not in a:
            return False, f"num_not_in_anchor:{m}"
    return True, ""
