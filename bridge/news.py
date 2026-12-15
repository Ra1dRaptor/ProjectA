# -*- coding: utf-8 -*-
"""从固定公开新闻源收集可回读的标题、原链接和页面发布时间。"""
from __future__ import annotations

import datetime as _dt
import json
import logging
import re
import threading
import time
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor, wait
from html.parser import HTMLParser

LOG = logging.getLogger("news")
BEIJING = _dt.timezone(_dt.timedelta(hours=8))
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36")
MAX_BYTES = 3 * 1024 * 1024
_SOURCES = (
    ("中国新闻网", "https://www.chinanews.com.cn/"),
    ("央视新闻", "https://news.cctv.com/"),
)
SOURCES = _SOURCES
_HOSTS = {name: urllib.parse.urlsplit(url).hostname for name, url in _SOURCES}
_CHANNEL_HINT = (
    ("/gn/", "国内"), ("/gj/", "国际"), ("/world/", "国际"),
    ("/cj/", "财经"), ("/finance/", "财经"), ("/sh/", "社会"),
    ("/ty/", "体育"), ("/sports/", "体育"), ("/yl/", "文娱"),
    ("/kj/", "科技"), ("/tech/", "科技"), ("/mil", "军事"),
)
_DATE_IN_PATH = re.compile(r"/(\d{4})/(\d{2})[-/](\d{2})/")
_SKIP_URL = ("/tp/", "/photo/", "/gallery/", "/video/", "/live/")
_SKIP_TITLE = ("画报", "图集", "组图", "海报", "直播", "专题片", "纪录片", "微视频")
_PUB_MARKS = {
    "article:published_time", "og:published_time", "og:release_date", "pubdate", "publishdate",
    "publishtime", "publish_time", "publication_date", "datepublished", "dc.date.issued",
    "article:published", "pubtime_baidu", "publish-time", "pub-time", "left-time",
}
_PUB_PATTERN = re.compile(
    r"(?<!\d)(\d{4})[-/.年](\d{1,2})[-/.月](\d{1,2})日?[T\s]+"
    r"(\d{1,2}):(\d{2})(?::(\d{2})(?:[.,]\d+)?)?\s*(Z|[+-]\d{2}:?\d{2})?(?!\d)", re.I,
)


def _allowed(url: str, name: str) -> bool:
    try:
        p = urllib.parse.urlsplit(url)
        return (p.scheme == "https" and p.hostname == _HOSTS.get(name)
                and p.netloc.lower() in (p.hostname, f"{p.hostname}:443"))
    except ValueError:
        return False


class _SourceRedirect(urllib.request.HTTPRedirectHandler):
    def __init__(self, name: str):
        self.name = name

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not _allowed(newurl, self.name):
            raise ValueError("重定向离开新闻源")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _read_html(name: str, url: str, *, article: bool = False) -> str:
    if not _allowed(url, name):
        raise ValueError("链接不属于已配置新闻源")
    req = urllib.request.Request(url, headers={
        "User-Agent": UA, "Accept-Language": "zh-CN,zh;q=0.9"})
    opener = urllib.request.build_opener(_SourceRedirect(name))
    with opener.open(req, timeout=6) as response:
        final = response.geturl()
        if not _allowed(final, name) or (article and
                urllib.parse.urlsplit(final).path != urllib.parse.urlsplit(url).path):
            raise ValueError("新闻页重定向至其他页面")
        raw = response.read(MAX_BYTES + 1)
        if len(raw) > MAX_BYTES:
            raise ValueError("新闻网页超出大小限制")
        return raw.decode(response.headers.get_content_charset() or "utf-8", "replace")


class _Anchors(HTMLParser):
    def __init__(self):
        super().__init__()
        self.rows = []
        self.link = None
        self.parts = []

    def handle_starttag(self, tag, attrs):
        if tag == "a":
            self.handle_endtag("a")
            self.link = dict(attrs)

    def handle_data(self, data):
        if self.link is not None:
            self.parts.append(data)

    def handle_endtag(self, tag):
        if tag == "a" and self.link is not None:
            title = " ".join((self.link.get("title") or "").split())
            if len(title) < 6:
                title = " ".join("".join(self.parts).split())
            if len(title) >= 6 and self.link.get("href"):
                self.rows.append((self.link["href"], title))
            self.link, self.parts = None, []


class _Publication(HTMLParser):
    def __init__(self):
        super().__init__()
        self.structured = []
        self.visible = []
        self.captures = []

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        marks = set(" ".join(a.get(k) or "" for k in
                             ("property", "name", "itemprop", "id", "class")).lower().split())
        marker = not _PUB_MARKS.isdisjoint(marks)
        value = a.get("content") or a.get("datetime")
        if marker and value:
            self.structured.append(value)
        if tag in ("script", "time", "span", "div", "p"):
            for capture in self.captures:
                if capture[0] == tag:
                    capture[2] += 1
            if tag == "script" and (a.get("type") or "").lower() == "application/ld+json":
                self.captures.append([tag, "json", 1, []])
            elif tag != "script" and (marker or "info" in marks or "time" in marks):
                self.captures.append([tag, "published" if marker else "info", 1, []])

    def handle_data(self, data):
        for capture in self.captures:
            capture[3].append(data)

    def handle_endtag(self, tag):
        for capture in self.captures[:]:
            if capture[0] != tag:
                continue
            capture[2] -= 1
            if capture[2]:
                continue
            self.captures.remove(capture)
            _, kind, _, parts = capture
            text = " ".join("".join(parts).split())
            if kind == "json":
                try:
                    pending = [json.loads(text)]
                except (ValueError, RecursionError):
                    continue
                while pending:
                    node = pending.pop()
                    if isinstance(node, list):
                        pending.extend(node)
                    elif isinstance(node, dict):
                        types = node.get("@type")
                        types = types if isinstance(types, list) else [types]
                        if any(str(t).rsplit("/", 1)[-1] in ("NewsArticle", "Article", "ReportageNewsArticle")
                               for t in types) and isinstance(node.get("datePublished"), str):
                            self.structured.append(node["datePublished"])
                        if "@graph" in node:
                            pending.append(node["@graph"])
            elif kind == "published" or re.search(r"发布(?:时间)?\s*[：:]|来源\s*[：:]", text):
                self.visible.append(text)


def _published_at(html: str) -> _dt.datetime | None:
    p = _Publication()
    p.feed(html)
    p.close()
    times = set()
    for text in p.structured + p.visible:
        for match in _PUB_PATTERN.finditer(text):
            year, month, day, hour, minute, second, tz = match.groups()
            zone = BEIJING
            try:
                if tz:
                    zone = _dt.timezone.utc
                    if tz.upper() != "Z":
                        sign = -1 if tz[0] == "-" else 1
                        hours, minutes = tz[1:].replace(":", "")[:2], tz[-2:]
                        if int(hours) >= 24 or int(minutes) >= 60:
                            continue
                        zone = _dt.timezone(sign * _dt.timedelta(hours=int(hours), minutes=int(minutes)))
                stamp = _dt.datetime(int(year), int(month), int(day), int(hour), int(minute),
                                     int(second or 0), tzinfo=zone).astimezone(BEIJING)
            except (ValueError, OverflowError):
                continue
            times.add(stamp.replace(second=0, microsecond=0))
    return next(iter(times)) if len(times) == 1 else None


def _channel_of(path: str, context: str) -> str:
    for seg, label in _CHANNEL_HINT:
        if seg in path:
            return label
    for label in ("国内", "国际", "财经", "社会", "体育", "文娱", "科技", "军事"):
        if context.strip("[【】] \t") == label:
            return label
    return "综合"





_FAILURE_COOLDOWN = 30 * 60
_HEADLINES_BUDGET = 20
_fail_until: dict[str, float] = {}
_inflight: dict[str, object] = {}
_source_lock = threading.Lock()
_source_pool = ThreadPoolExecutor(max_workers=len(_SOURCES), thread_name_prefix="news-source")


def _clear_inflight(name, future):
    with _source_lock:
        if _inflight.get(name) is future:
            _inflight.pop(name, None)


def _collect_source(name, url, oldest, newest, topic, deadline):
    if time.monotonic() >= deadline:
        return []
    page = _Anchors()
    try:
        page.feed(_read_html(name, url))
        page.close()
    except Exception as exc:  
        with _source_lock:
            _fail_until[name] = time.monotonic() + _FAILURE_COOLDOWN
        LOG.info("新闻源 %s 首页不可用：%s（%d s 内不再重试）",
                 name, type(exc).__name__, _FAILURE_COOLDOWN)
        return []
    rows = []
    _verify_source(name, url, page, oldest, newest, topic, deadline, rows)
    return rows


def _start_source(name, url, max_age_hours, topic, day, now, deadline):
    if not _allowed(url, name):
        return None
    oldest = (now - _dt.timedelta(hours=max_age_hours) if day is None
              else _dt.datetime.combine(day, _dt.time.min, tzinfo=BEIJING))
    newest = now if day is None else min(now, _dt.datetime.combine(day, _dt.time(23, 59), tzinfo=BEIJING))
    if newest < oldest:
        return None
    with _source_lock:
        tick = time.monotonic()
        if tick >= deadline or _fail_until.get(name, tick) > tick:
            return None
        running = _inflight.get(name)
        if running is not None and not running.done():
            return running                     
        _fail_until.pop(name, None)
        try:
            future = _source_pool.submit(_collect_source, name, url, oldest, newest, topic, deadline)
        except RuntimeError:
            return None
        _inflight[name] = future
    future.add_done_callback(lambda f: _clear_inflight(name, f))
    return future


def _verify_source(name, url, page, oldest, newest, topic, deadline, rows):

    seen = set()
    candidates = []
    for href, title in page.rows:
        try:
            link = urllib.parse.urljoin(url, href)
            link = urllib.parse.urldefrag(link).url
            path = urllib.parse.urlsplit(link).path
        except ValueError:
            continue
        if (not _allowed(link, name) or link in seen or any(c.isspace() for c in link)
                or not path.lower().endswith((".html", ".shtml", ".htm"))
                or "index." in path.rsplit("/", 1)[-1].lower()
                or any(x in path for x in _SKIP_URL) or any(x in title for x in _SKIP_TITLE)):
            continue
        channel = _channel_of(path, "")
        if topic and topic != channel and topic.casefold() not in title.casefold():
            continue
        hint = _DATE_IN_PATH.search(path)
        if hint:
            try:
                path_day = _dt.date(*map(int, hint.groups()))
            except ValueError:
                continue
            if not oldest.date() <= path_day <= newest.date():
                continue
        seen.add(link)
        candidates.append((link, title, channel))

    def verify(candidate):
        if time.monotonic() >= deadline:
            return
        link, title, channel = candidate
        try:
            stamp = _published_at(_read_html(name, link, article=True))
        except Exception as exc:  
            LOG.debug("新闻源 %s 详情读取失败：%s", name, type(exc).__name__)
            return None
        if stamp is None or not oldest <= stamp <= newest:
            return None
        if time.monotonic() < deadline:
            with _source_lock:
                rows.append({"title": title, "url": link, "date": stamp.date().isoformat(),
                             "time": stamp.strftime("%H:%M"), "channel": channel, "source": name})

    
    if candidates and time.monotonic() < deadline:
        with ThreadPoolExecutor(max_workers=8) as pool:
            list(pool.map(verify, candidates[:24]))


def _get_sources(sources, max_age_hours, topic, day, now):
    deadline = time.monotonic() + _HEADLINES_BUDGET
    now = _dt.datetime.now(BEIJING) if now is None else (
        now.astimezone(BEIJING) if now.tzinfo else now.replace(tzinfo=BEIJING))
    now = now.replace(second=0, microsecond=0)
    futures = [_start_source(name, url, max_age_hours, topic, day, now, deadline)
               for name, url in sources]
    pending = [f for f in futures if f is not None]
    done, _ = wait(pending, timeout=max(0, deadline - time.monotonic()))
    buckets = []
    for future in futures:
        rows = []
        if future is not None and future in done:
            try:
                rows = future.result() or []
            except Exception as exc:  
                LOG.warning("新闻源处理失败：%s", type(exc).__name__)
        buckets.append(sorted(rows, key=lambda row: (row["date"], row["time"]), reverse=True))
    return buckets


def fetch_source(name: str, url: str, *, max_age_hours: int = 36,
                 topic: str = "", day: _dt.date | None = None,
                 now: _dt.datetime | None = None) -> list[dict]:
    """只返回详情页可确认到分钟且在北京时间查询窗内的新闻。"""
    return _get_sources([(name, url)], max_age_hours, topic, day, now)[0]


def headlines(*, per_source: int = 12, max_age_hours: int = 36, topic: str = "",
              day: _dt.date | None = None, now: _dt.datetime | None = None) -> list[dict]:
    """按来源交替合并；指定 day 时查询该北京时间自然日。"""
    buckets = [rows[:per_source] for rows in _get_sources(SOURCES, max_age_hours, topic, day, now)]
    seen = set()
    out = []
    for i in range(max(map(len, buckets), default=0)):
        for bucket in buckets:
            if i < len(bucket) and bucket[i]["title"] not in seen:
                seen.add(bucket[i]["title"])
                out.append(bucket[i])
    return out


def render_headlines(rows: list[dict], *, limit: int = 6, weather: str | None = None,
                     links: bool = True) -> str:
    """生成完整的对外文本。weather=None 表示未请求，空字符串表示未取得。

    links=False 时不输出 URL（2026-12-03 用户明确要求"下次不要给我链接了"，
    但当时的实现没有这个开关，导致 12-03 19:30、12-04 07:30 仍带链接）。
    """
    if not rows or limit <= 0:
        parts = ["这次没能核实所查时段内的新闻。"]
    else:
        parts = ["新闻（发布时间为北京时间）"]
        for i, row in enumerate(rows[:limit], 1):
            _head = (f"{i}. [{row["channel"]}] {row["title"]}"
                     f"\n{row["source"]}｜{row["date"]} {row["time"]}")
            parts.append(_head + (f"\n{row["url"]}" if links else ""))
    if weather is not None:
        parts.append(f"天气：{weather}" if weather else "这次没取到天气数据。")
    return "\n\n".join(parts)
