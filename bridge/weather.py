# -*- coding: utf-8 -*-
"""bridge.weather — 天气接入（Open-Meteo，免密钥）

选型理由（对比后结论）：
  · **Open-Meteo**：完全免费、**无需注册与 API Key**、全球覆盖、无需备案域名
  · 和风天气：需注册 + Key，免费额度有限
  · OpenWeather：需 Key，中文支持一般
  → 对"一键部署到任意电脑"这个目标，免密钥是决定性的。

数据来源：https://open-meteo.com （开放数据，CC-BY 4.0）
"""
from __future__ import annotations

import json
import logging
import time
import urllib.parse
import urllib.request

LOG = logging.getLogger("weather")

GEO_URL = "https://geocoding-api.open-meteo.com/v1/search"
WX_URL = "https://api.open-meteo.com/v1/forecast"


WMO = {
    0: "晴", 1: "晴间多云", 2: "多云", 3: "阴",
    45: "有雾", 48: "冻雾",
    51: "小毛毛雨", 53: "毛毛雨", 55: "大毛毛雨",
    56: "冻毛毛雨", 57: "强冻毛毛雨",
    61: "小雨", 63: "中雨", 65: "大雨",
    66: "冻雨", 67: "强冻雨",
    71: "小雪", 73: "中雪", 75: "大雪", 77: "米雪",
    80: "阵雨", 81: "强阵雨", 82: "暴雨",
    85: "小阵雪", 86: "大阵雪",
    95: "雷阵雨", 96: "雷阵雨伴小冰雹", 99: "雷阵雨伴大冰雹",
}








_WX_FAIL_TTL = 300
_WX_429_TTL = 1800      
_WX_429_MAX = 21600
_wx_429_state: dict[str, tuple[float, int]] = {}
_WX_OK_TTL = 3600


_GEO_TIMEOUT = 3
_WX_TIMEOUT = 3
_WX_CACHE2: dict[str, tuple[float, dict | None]] = {}
_GEO_CACHE: dict[str, tuple[float, dict | None]] = {}


def _get(url: str, timeout: int = 10) -> dict:
    req = urllib.request.Request(url, headers={"User-Agent": "ProjectA/1.0"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8", "replace"))


_WX_COOLDOWN: dict[str, float] = {}     


def _prune_cache(cache: dict, now: float | None = None, ttl: float = 86400,
                 cap: int = 256) -> None:
    """★ F-044：城市缓存/冷却表加过期清理与全局上限，防止无界增长。"""
    now = now if now is not None else time.time()
    for k in [k for k, v in cache.items()
              if (v[0] if isinstance(v, tuple) else v) < now - ttl]:
        cache.pop(k, None)
    while len(cache) > cap:
        cache.pop(next(iter(cache)))


def _in_cooldown(city: str) -> bool:
    until = _WX_COOLDOWN.get(city) or 0.0
    return time.time() < until


def weather_cooldown_left(city: str) -> float:
    return max(0.0, (_WX_COOLDOWN.get(city) or 0.0) - time.time())


def _mark_429(city: str) -> int:
    _n = min(int(_WX_429_STATE_N.get(city, 0)) + 1, 8)
    _WX_429_STATE_N[city] = _n
    _cool = min(_WX_429_MAX, _WX_429_TTL * (2 ** (_n - 1)))
    _prune_cache(_WX_COOLDOWN)
    _WX_COOLDOWN[city] = time.time() + _cool
    return _cool


_WX_429_STATE_N: dict[str, int] = {}


def geocode(city: str) -> dict | None:
    """城市名 → 经纬度。429 冷却期内直接返回 None。"""
    if _in_cooldown(city):
        return None
    if not city:
        return None
    _g = _GEO_CACHE.get(city)
    if _g:
        _ttl = _WX_OK_TTL if _g[1] else _WX_FAIL_TTL
        if time.time() - _g[0] < _ttl:
            return _g[1]
    q = urllib.parse.urlencode({"name": city, "count": 1, "language": "zh", "format": "json"})
    try:
        d = _get(f"{GEO_URL}?{q}", timeout=_GEO_TIMEOUT)
        res = (d.get("results") or [])
        if not res:
            
            
            LOG.warning("地理编码无结果：%r（城市名可能不在地理库）", city)
            _prune_cache(_GEO_CACHE)
            _GEO_CACHE[city] = (time.time(), None)
            return None
        r0 = res[0]
        _loc = {"name": r0.get("name"), "admin": r0.get("admin1"),
                "lat": r0.get("latitude"), "lon": r0.get("longitude")}
        
        _WX_429_STATE_N.pop(city, None)
        _WX_COOLDOWN.pop(city, None)
        _prune_cache(_GEO_CACHE)
        _GEO_CACHE[city] = (time.time(), _loc)
        return _loc
    except Exception as e:  
        if "429" in str(e) or "Too Many Requests" in str(e):
            LOG.warning("地理编码 429 %r（冷却 %ds，连续第 %d 次）",
                        city, _mark_429(city), _WX_429_STATE_N.get(city, 0))
        else:
            LOG.warning("地理编码失败 %r: %r", city, e)
        _prune_cache(_GEO_CACHE)
        _GEO_CACHE[city] = (time.time(), None)
        return None


def fetch(city: str) -> dict | None:
    """取当前天气 + 今日温度区间。失败返回 None（**不编造**）。"""
    if _in_cooldown(city):
        LOG.warning("天气 %r 处于 429 冷却期（剩 %ds），本次不请求",
                    city, int(weather_cooldown_left(city)))
        return None
    _now = time.time()
    _hit = _WX_CACHE2.get(city)
    if _hit:
        _ttl = _WX_OK_TTL if _hit[1] else _WX_FAIL_TTL
        if _now - _hit[0] < _ttl:
            return _hit[1]
    loc = geocode(city)
    if not loc:
        return None
    q = urllib.parse.urlencode({
        "latitude": loc["lat"], "longitude": loc["lon"],
        "current": "temperature_2m,relative_humidity_2m,weather_code,wind_speed_10m",
        "daily": "temperature_2m_max,temperature_2m_min,precipitation_probability_max",
        "timezone": "auto", "forecast_days": 1,
    })
    try:
        d = _get(f"{WX_URL}?{q}", timeout=_WX_TIMEOUT)
    except Exception as e:  
        _is429 = "429" in str(e) or "Too Many Requests" in str(e)
        if _is429:
            
            
            _last, _n = _wx_429_state.get(city, (0.0, 0))
            _n = min(_n + 1, 8)
            _cool = min(_WX_429_MAX, _WX_429_TTL * (2 ** (_n - 1)))
            _wx_429_state[city] = (_now, _n)
            _prune_cache(_WX_CACHE2)
            _WX_CACHE2[city] = (_now + _cool - _WX_FAIL_TTL, None)   
            LOG.warning("天气获取失败 %r: %r（429 冷却 %ds，连续第 %d 次）", city, e, _cool, _n)
        else:
            LOG.warning("天气获取失败 %r: %r", city, e)
            _prune_cache(_WX_CACHE2)
            _WX_CACHE2[city] = (_now, None)
        return None
    cur = d.get("current") or {}
    daily = d.get("daily") or {}
    code = cur.get("weather_code")
    _out = {
        "city": loc.get("name"),
        "desc": WMO.get(code, f"未知({code})"),
        "temp": cur.get("temperature_2m"),
        "humidity": cur.get("relative_humidity_2m"),
        "wind": cur.get("wind_speed_10m"),
        "tmax": (daily.get("temperature_2m_max") or [None])[0],
        "tmin": (daily.get("temperature_2m_min") or [None])[0],
        "rain_prob": (daily.get("precipitation_probability_max") or [None])[0],
        "date_local": (daily.get("time") or [None])[0],
    }
    
    _wx_429_state.pop(city, None)
    _WX_COOLDOWN.pop(city, None)
    _prune_cache(_WX_CACHE2)
    _WX_CACHE2[city] = (_now, _out)
    return _out


def to_text(w: dict | None) -> str | None:
    """转成一句自然语言，供模型生成问候时引用。"""
    if not w:
        return None
    parts = [f"{w['city']} {w['desc']} {w['temp']}°C"]
    if w.get("tmax") is not None and w.get("tmin") is not None:
        parts.append(f"今日 {w['tmin']}~{w['tmax']}°C")
    if w.get("rain_prob") is not None and w["rain_prob"] >= 40:
        parts.append(f"降水概率 {w['rain_prob']}%")
    if w.get("wind") is not None and w["wind"] >= 25:
        parts.append(f"风大（{w['wind']}km/h）")
    return "，".join(parts)





_WX_CACHE: dict[str, tuple[float, str]] = {}
_WX_FACTS: dict[str, tuple[float, dict]] = {}
_WX_TTL = 1800


def facts_from_w(w: dict | None) -> dict | None:
    """结构化天气事实（CO-R12-005）：地点/日期/温度/降水/湿度/风速带明确字段与单位。"""
    if not isinstance(w, dict):
        return None

    def _num(v):
        try:
            if v is None or isinstance(v, bool):
                return None
            f = float(v)
            return f if f == f and f not in (float("inf"), float("-inf")) else None
        except (TypeError, ValueError):
            return None

    city = str(w.get("city") or "").strip()
    if not city:
        return None
    date_local = str(w.get("date_local") or "").strip() or time.strftime("%Y-%m-%d")
    return {
        "city": city,
        "desc": str(w.get("desc") or "").strip(),
        "date_local": date_local,
        "temp_c": _num(w.get("temp")),
        "temp_min_c": _num(w.get("tmin")),
        "temp_max_c": _num(w.get("tmax")),
        "humidity_pct": _num(w.get("humidity")),
        "rain_prob_pct": _num(w.get("rain_prob")),
        "wind_kmh": _num(w.get("wind")),
        "units": {"temp": "°C", "pct": "%", "wind": "km/h"},
    }


def for_config(cfg: dict) -> str | None:
    """按配置取天气文本（带 30 分钟缓存）。未启用或未设城市则返回 None。"""
    w = (cfg.get("weather", {}) or {})
    if not w.get("enabled"):
        return None
    city = w.get("city") or ""
    now = time.time()
    hit = _WX_CACHE.get(city)
    if hit and now - hit[0] < _WX_TTL:
        return hit[1]
    raw = fetch(city)
    txt = to_text(raw)
    if txt:
        _WX_CACHE[city] = (now, txt)
        fac = facts_from_w(raw)
        if fac:
            _WX_FACTS[city] = (now, fac)
    return txt


def facts_for_config(cfg: dict) -> dict | None:
    """与 for_config 同缓存的结构化天气事实；未启用/取不到返回 None。"""
    w = (cfg.get("weather", {}) or {})
    if not w.get("enabled"):
        return None
    city = w.get("city") or ""
    now = time.time()
    hit = _WX_FACTS.get(city)
    if hit and now - hit[0] < _WX_TTL:
        return dict(hit[1])
    txt = for_config(cfg)
    if not txt:
        return None
    hit = _WX_FACTS.get(city)
    if hit and now - hit[0] < _WX_TTL:
        return dict(hit[1])
    raw = fetch(city)
    fac = facts_from_w(raw)
    if fac:
        _WX_FACTS[city] = (now, fac)
        return dict(fac)
    return None


if __name__ == "__main__":
    import os
    import sys
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    logging.basicConfig(level=logging.INFO)
    for city in ("北京", "Shanghai"):
        w = fetch(city)
        print(f"{city}: {json.dumps(w, ensure_ascii=False)}")
        print(f"   -> {to_text(w)}")
