# -*- coding: utf-8 -*-
"""bridge/linkread.py — 各 App 分享链接的统一读取（第五次审核整改版）

对应审核项：
- **P1-05 字段分离**：正文 body、站点元数据 meta_title/meta_desc、消息自带卡片摘要
  card_summary、失败原因 error 各自独立。失败绝不再挂"链接正文"标签；摘要按**消息**
  注入，不写入 URL 缓存，避免同 URL 不同摘要互相串用。
- **P1-06 目的地校验**：链接读取逐跳校验 URL 与 DNS，连接只使用该跳校验过的地址。
- **域名限速**：同域名每分钟最多 2 次（公众号高频抓取会返回"环境异常，完成验证"）。
- **缓存分档**：成功 30 分钟，失败 30 秒。
- **浏览器开关唯一入口**：`allow_browser=False` 时绝不启动浏览器。
"""

from __future__ import annotations

import gzip
import html
import http.client
import ipaddress
import json
import re
import socket
import ssl
import time
import urllib.error
import urllib.parse

MOBILE_UA = ("Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) "
             "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 "
             "Mobile/15E148 Safari/604.1")
DESKTOP_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/124.0 Safari/537.36")

_OK_TTL = 1800
_BAD_TTL = 30
_MAX_BYTES = 400000
_TIMEOUT = 8
_RATE_WINDOW = 60
_PER_DOMAIN_LIMIT = 2

_CACHE: dict[str, tuple[float, dict]] = {}
_DOMAIN_HITS: dict[str, list[float]] = {}

_BLOCKED_NETS = [ipaddress.ip_network(n) for n in (
    "0.0.0.0/8", "10.0.0.0/8", "127.0.0.0/8", "169.254.0.0/16",
    "172.16.0.0/12", "192.168.0.0/16", "100.64.0.0/10",
    "::1/128", "fc00::/7", "fe80::/10",
)]
_BLOCKED_HOSTS = {"localhost", "metadata.google.internal", "metadata.tencentyun.com"}


def _resolve_checked(host: str) -> list[str]:
    """解析主机并校验所有地址；DNS 失败或命中内网即抛错（★ F-015a fail closed）。

    返回已校验的 IP 列表，供连接器只向这些地址建立连接。
    """
    try:
        infos = socket.getaddrinfo(host, None)
    except Exception as e:  
        
        
        raise ValueError("DNS 解析失败，拒绝请求：%r" % (e,))
    ips: list[str] = []
    for info in infos:
        ip_txt = str(info[4][0])
        try:
            ip = ipaddress.ip_address(ip_txt)
        except Exception:  
            continue
        
        
        cands = [ip]
        mapped = getattr(ip, "ipv4_mapped", None)
        if mapped is not None:
            cands.append(mapped)
        for cand in cands:
            for net in _BLOCKED_NETS:
                if cand.version == net.version and cand in net:
                    raise ValueError("解析到内网/保留地址，拒绝请求：%s" % ip_txt)
        if ip_txt not in ips:
            ips.append(ip_txt)
    if not ips:
        raise ValueError("DNS 未返回可用地址，拒绝请求")
    return ips


class _PinnedHTTPConnection(http.client.HTTPConnection):
    """只连接本次校验过的 IP，Host 头仍使用域名。"""

    def __init__(self, host, ip, port, timeout):
        super().__init__(host, port, timeout=timeout)
        self._ip = ip

    def connect(self):
        self.sock = socket.create_connection((self._ip, self.port), self.timeout)


class _PinnedHTTPSConnection(http.client.HTTPSConnection):
    def __init__(self, host, ip, port, timeout, context):
        super().__init__(host, port, timeout=timeout, context=context)
        self._ip = ip

    def connect(self):
        sock = socket.create_connection((self._ip, self.port), self.timeout)
        self.sock = self._context.wrap_socket(sock, server_hostname=self.host)


_MAX_HOPS = 5


def safe_url(url: str) -> tuple[str, str]:
    """返回 (规范化 URL, 拒绝原因)。原因非空 → 不得发起请求。"""
    u = str(url or "").strip()
    if not u:
        return "", "空链接"
    try:
        pr = urllib.parse.urlparse(u)
    except Exception:  
        return "", "URL 解析失败"
    if pr.scheme not in ("http", "https"):
        return "", "仅允许 http/https"
    host = (pr.hostname or "").lower()
    if not host:
        return "", "缺少主机名"
    if host in _BLOCKED_HOSTS or host.endswith(".local") or host.endswith(".internal"):
        return "", "目标是本机/内网地址"
    if pr.port and pr.port not in (80, 443):
        return "", "端口不在 80/443"
    try:
        _resolve_checked(host)
    except ValueError as e:
        return "", str(e)
    return u, ""


def _rate_ok(url: str) -> bool:
    host = (urllib.parse.urlparse(url).hostname or "").lower()
    now = time.time()
    hits = [t for t in _DOMAIN_HITS.get(host, []) if now - t < _RATE_WINDOW]
    if len(hits) >= _PER_DOMAIN_LIMIT:
        _DOMAIN_HITS[host] = hits
        return False
    hits.append(now)
    _DOMAIN_HITS[host] = hits
    return True


def _http(url: str, *, ua: str = MOBILE_UA, timeout: int = _TIMEOUT) -> tuple[str, str]:
    """取回文本：**逐跳**校验目标（★ F-015），连接地址绑定已校验 IP（★ F-015a）。

    原实现用 urllib 默认行为自动跟随重定向，**先把响应体读完**才检查终址 ——
    公网链接跳私网时，请求已经抵达内网目标并读走了响应。现在：
      · 禁用自动跟随，30x 由本函数逐跳处理，每跳先 safe_url 再发请求；
      · 每次连接前解析并校验全部地址，连接窗口内 getaddrinfo 被固定为这些 IP
        （防 DNS rebinding：校验时公网、连接时内网）；
      · 响应体分块读取并在硬上限处中止，不先全量读入再比大小。
    """
    ssl_ctx = ssl.create_default_context()
    cur = str(url or "").strip()
    raw = b""
    enc = ""
    ctype = ""
    final = ""
    for _hop in range(_MAX_HOPS):
        ok_url, why = safe_url(cur)
        if why:
            raise ValueError(why)
        pr = urllib.parse.urlparse(ok_url)
        host = (pr.hostname or "").lower()
        port = pr.port or (443 if pr.scheme == "https" else 80)
        ips = _resolve_checked(host)
        path = pr.path or "/"
        if pr.query:
            path += "?" + pr.query
        headers = {"User-Agent": ua, "Accept-Language": "zh-CN,zh;q=0.9", "Connection": "close"}
        conn = None
        last_exc = None
        for ip in ips:
            conn = (_PinnedHTTPSConnection(host, ip, port, timeout, ssl_ctx)
                    if pr.scheme == "https" else _PinnedHTTPConnection(host, ip, port, timeout))
            try:
                conn.request("GET", path, headers=headers)
                resp = conn.getresponse()
                break
            except (OSError, http.client.HTTPException) as exc:
                last_exc = exc
                conn.close()
                conn = None
        if conn is None:
            raise urllib.error.URLError("连接失败：%s" % type(last_exc).__name__)
        try:
            code = resp.status
            if code in (301, 302, 303, 307, 308):
                loc = str(resp.getheader("Location") or "")
                if not loc:
                    raise ValueError("重定向缺少 Location")
                nxt = urllib.parse.urljoin(ok_url, loc)
                _, why_next = safe_url(nxt)
                if why_next:
                    raise ValueError("跳转到不安全地址：" + why_next)
                cur = nxt
                continue
            
            buf = bytearray()
            while len(buf) < _MAX_BYTES:
                chunk = resp.read(min(65536, _MAX_BYTES - len(buf)))
                if not chunk:
                    break
                buf.extend(chunk)
            raw = bytes(buf)
            enc = str(resp.getheader("Content-Encoding") or "").lower()
            ctype = str(resp.getheader("Content-Type") or "")
            final = cur
            break
        finally:
            conn.close()
    else:
        raise ValueError("重定向次数过多（>%d）" % _MAX_HOPS)

    if "gzip" in enc and raw:
        
        try:
            import io
            with gzip.GzipFile(fileobj=io.BytesIO(raw)) as _gz:
                raw = _gz.read(_MAX_BYTES * 4)
        except Exception:  
            pass
    cs = ""
    m = re.search(r"charset=([\w-]+)", ctype, re.I)
    if m:
        cs = m.group(1).lower()
    if not cs:
        m = re.search(rb"charset=[\"']?([\w-]+)", raw[:4000], re.I)
        if m:
            cs = m.group(1).decode("ascii", "ignore").lower()
    for c in ([cs] if cs else []) + ["utf-8", "gb18030"]:
        try:
            return final, raw.decode(c, "strict")
        except Exception:  
            continue
    return final, raw.decode("utf-8", "ignore")


def _visible(txt: str) -> str:
    txt = re.sub(r"<script[\s\S]*?</script>", " ", txt)
    txt = re.sub(r"<style[\s\S]*?</style>", " ", txt)
    txt = re.sub(r"<[^>]+>", " ", txt)
    txt = html.unescape(txt)
    txt = re.sub(r"[\u200b-\u200f\u202a-\u202e\ufeff]", "", txt)
    return re.sub(r"\s+", " ", txt).strip()


def _title(txt: str) -> str:
    m = re.search(r"<title[^>]*>(.*?)</title>", txt, re.S)
    return html.unescape(re.sub(r"\s+", " ", m.group(1))).strip() if m else ""


def _json(url: str) -> dict:
    _, txt = _http(url)
    return json.loads(txt)


def _result(**kw) -> dict:
    base = {"ok": False, "body": "", "meta_title": "", "meta_desc": "",
            "card_summary": "", "how": "", "error": ""}
    base.update(kw)
    return base


def _bilibili(url: str) -> tuple[str, str]:
    bv = ""
    if "b23.tv" in url or "bili2233" in url:
        final, _ = _http(url)
        m = re.search(r"(BV[0-9A-Za-z]{10})", final)
        bv = m.group(1) if m else ""
    else:
        m = re.search(r"(BV[0-9A-Za-z]{10})", url)
        bv = m.group(1) if m else ""
    if not bv:
        raise ValueError("未能解析 BV 号")
    d = _json("https://api.bilibili.com/x/web-interface/view?bvid=" + bv)
    data = (d or {}).get("data") or {}
    if not data:
        raise ValueError("接口无数据")
    return ("标题：%s  UP：%s  简介：%s" % (
        data.get("title") or "",
        (data.get("owner") or {}).get("name") or "",
        str(data.get("desc") or "")[:400])), "bilibili-api"


def _netease(url: str) -> tuple[str, str]:
    m = re.search(r"songId=(\d+)", url) or re.search(r"[?&]id=(\d+)", url)
    if not m:
        raise ValueError("无 songId")
    sid = m.group(1)
    d = _json("https://music.163.com/api/song/detail/?id=%s&ids=[%s]" % (sid, sid))
    songs = (d or {}).get("songs") or []
    if not songs:
        raise ValueError("接口无歌曲")
    s = songs[0]
    return ("歌曲：%s  歌手：%s  专辑：%s" % (
        s.get("name") or "",
        "/".join(a.get("name", "") for a in (s.get("artists") or [])),
        (s.get("album") or {}).get("name") or "")), "netease-api"


def _weibo(url: str) -> tuple[str, str]:
    nums = re.findall(r"/(\d{8,})", url)
    if not nums:
        raise ValueError("无 mid")
    mid = nums[-1]
    _, txt = _http("https://m.weibo.cn/detail/" + mid)
    vis = _visible(txt)
    if len(vis) < 120:   
        raise ValueError("移动页被拦或内容过短")
    return vis[:1800], "weibo-mobile"


def _page(url: str, min_len: int = 120) -> tuple[str, str]:
    _, txt = _http(url, ua=MOBILE_UA)
    vis, t = _visible(txt), _title(txt)
    if len(vis) < min_len:
        _, txt2 = _http(url, ua=DESKTOP_UA)
        if len(_visible(txt2)) > len(vis):
            vis, t = _visible(txt2), _title(txt2) or t
    if any(x in vis for x in ("环境异常", "完成验证", "Sina Visitor System",
                              "开启JavaScript", "without JavaScript")):
        raise ValueError("站点限流或需要 JS")
    if len(vis) < min_len:
        raise ValueError("内容过短")
    return ((t + " " if t else "") + vis)[:1800], "http"


ROUTES = (
    ("b23.tv", _bilibili), ("bili2233", _bilibili), ("bilibili.com", _bilibili),
    ("y.music.163.com", _netease), ("music.163.com", _netease),
    ("weibo.com", _weibo), ("weibo.cn", _weibo),
    ("y.qq.com", _page), ("jd.com", _page), ("xunlei", _page),
)
_HARD = (
    ("xiaohongshu.com", "站点要求 App 内打开（web 版需 xsec_token）"),
    ("yangkeduo.com", "商品页由 JS 渲染并带风控，服务端无正文"),
)


def _route(url: str):
    for key, fn in ROUTES:
        if key in url:
            return fn, ""
    for key, why in _HARD:
        if key in url:
            return None, why
    return _page, ""


def read(url: str, *, browser=None, card_summary: str = "",
         legacy=None, allow_browser: bool = True, force: bool = False) -> dict:
    """读取一条链接，字段分离返回（详设计说明）。"""
    u, why = safe_url(url)
    if why:
        return _result(error="链接被拒绝：" + why, card_summary=card_summary)

    hit = _CACHE.get(u)
    if hit and not force:
        ts, cached = hit
        ttl = _OK_TTL if cached.get("body") else _BAD_TTL
        if time.time() - ts < ttl:
            out = dict(cached)
            out["card_summary"] = card_summary
            return out

    if not _rate_ok(u):
        return _result(error="该域名请求过密（每分钟上限 %d），稍后重试" % _PER_DOMAIN_LIMIT,
                       card_summary=card_summary)

    body, how, err = "", "", ""
    fn, hard_why = _route(u)
    if fn is None:
        err = hard_why
    else:
        try:
            body, how = fn(u)
        except ValueError as e:
            err = str(e)
        except urllib.error.URLError as e:
            err = "网络错误：%s" % type(e).__name__
        except Exception as e:  
            err = "异常：%s" % type(e).__name__

    if not body and legacy is not None and not hard_why:
        try:
            _t, _b = legacy(u, limit=1800)
            _b = re.sub(r"\s+", " ", _b or "").strip()
            if len(_b) >= 150:
                body, how, err = _b[:1800], "legacy", ""
        except Exception:  
            pass

    if not body and browser is not None and allow_browser and not hard_why:
        try:
            t, b = browser(u, limit=1800)
            b = _visible(b or "")
            if len(b) >= 150:
                body, how, err = ((str(t or "") + " " + b)[:1800]), "browser", ""
        except Exception as e:  
            err = (err + " / 浏览器兜底失败:%s" % type(e).__name__).strip(" /")

    res = _result(ok=bool(body), body=body, how=how,
                  error="" if body else (err or "未取到"),
                  card_summary=card_summary)
    if not body:
        try:
            _, txt = _http(u)
            res["meta_title"] = _title(txt)[:120]
        except Exception:  
            pass
    _CACHE[u] = (time.time(), res)
    if len(_CACHE) > 128:
        _CACHE.pop(next(iter(_CACHE)))
    return res
