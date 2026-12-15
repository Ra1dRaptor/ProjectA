# -*- coding: utf-8 -*-
"""bridge.llm — 大模型客户端（OpenAI-compatible 直连）

设计要点：
  · 只用标准库 urllib（不引入 requests，节省内存 —— 本机可用内存仅 1.6GB）
  · 支持"思考开关"：deepseek-flash 是推理模型，聊天场景关闭思考可显著降延迟
  · 失败重试 + 超时保护
  · 提供 chat() 与 chat_json() 两个入口（后者用于"读空气"结构化决策）
"""
from __future__ import annotations

import ipaddress
import json
import logging
import os
import threading
import time
import urllib.error
import urllib.request
from typing import Any

LOG = logging.getLogger("llm")





_USAGE_LOCK = threading.Lock()
_USAGE_PATH = None


def _usage_path() -> str:
    global _USAGE_PATH
    if _USAGE_PATH is None:
        import os
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        _USAGE_PATH = os.path.join(root, "data", "llm_usage.json")
    return _USAGE_PATH


def _extract_cached(usage: dict) -> int:
    """从 usage 里取「缓存命中」的输入 token（兼容 DeepSeek / OpenAI 两种字段）。"""
    v = usage.get("prompt_cache_hit_tokens")
    if v is None:
        d = usage.get("prompt_tokens_details") or {}
        v = d.get("cached_tokens")
    if v is None:
        v = usage.get("cached_tokens")
    try:
        return max(0, int(v or 0))
    except Exception:  
        return 0


def _record_usage(model: str, usage: dict, cfg: dict | None = None) -> None:
    try:
        import json
        import os
        import time
        p = _usage_path()
        cached = _extract_cached(usage)
        with _USAGE_LOCK:
            data = {}
            if os.path.exists(p):
                with open(p, encoding="utf-8") as f:
                    data = json.load(f)
            day = data.setdefault(time.strftime("%Y-%m-%d"), {})
            day["calls"] = day.get("calls", 0) + 1
            for k, tgt in (("prompt_tokens", "prompt"),
                           ("completion_tokens", "completion"),
                           ("total_tokens", "total")):
                v = usage.get(k)
                if isinstance(v, (int, float)):
                    day[tgt] = day.get(tgt, 0) + int(v)
            if cached:
                day["cached"] = day.get("cached", 0) + cached
            day.setdefault("models", {})
            mkey = f"{model}_calls"
            day["models"][mkey] = day["models"].get(mkey, 0) + 1
            tmp = p + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False, indent=1)
            os.replace(tmp, p)
        
        from bridge import pricing
        pricing.record("chat", model, int(usage.get("prompt_tokens") or 0),
                       cached, int(usage.get("completion_tokens") or 0), cfg=cfg)
    except Exception as e:  
        LOG.debug("usage 记录失败（忽略）: %r", e)


class LLMError(RuntimeError):
    pass


class LLMDeadlineExceeded(LLMError):
    pass


def remaining_time(deadline: float) -> float:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise LLMDeadlineExceeded("LLM 请求超过截止时间")
    return remaining


class _NoRedirectPost(urllib.request.HTTPRedirectHandler):
    """★ F-191：默认拒绝 LLM 端点重定向。

    urllib 默认跟随 307/308 且保留 Authorization 头 —— base_url 若被投毒或
    服务端返回恶意 Location，Bearer Key 会外泄到任意主机。base_url 是配置写死
    的端点，正常不需要重定向；遇到重定向一律拒绝并提示修正 base_url（fail closed）。
    """
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise LLMError(
            "LLM 端点返回重定向（HTTP %s → %s），已拒绝跟随以防 API Key 外泄；"
            "请把 llm.base_url 直接配置为最终地址" % (code, newurl))


class LLMClient:
    def __init__(self, cfg: dict):
        
        self.cfg = cfg or {}
        c = (cfg or {}).get("llm", {}) or {}
        self.base_url = str(c.get("base_url", "")).rstrip("/")
        self.model = str(c.get("model", ""))
        self.api_key = str(c.get("api_key", ""))
        self.temperature = float(c.get("temperature", 0.85))
        self.max_tokens = int(c.get("max_tokens", 600))
        self.timeout = int(c.get("timeout_seconds", 60))
        self.thinking = str(c.get("thinking", "") or "").lower()
        
        
        
        
        self.keep_thinking = bool(c.get("keep_thinking", True))
        self.quality_floor = int(c.get("quality_floor", 600) or 600)
        self.max_retries = int(c.get("max_retries", 2))
        self._fallback = c.get("fallback") or {}
        self._allow_fallback = True
        self.last_usage: dict = {}
        
        
        self.last_truncated = False

        if not self.base_url or not self.model or not self.api_key:
            raise LLMError("llm 配置不完整：需要 base_url / model / api_key（可写在 config.secret.yaml）")

        
        
        
        
        self._check_transport(self.base_url)

        
        
        
        self.api_key_host = str(c.get("api_key_host", "") or "").strip().lower()
        if self.api_key_host:
            import urllib.parse as _up
            try:
                _h = (_up.urlsplit(self.base_url).hostname or "").lower()
            except Exception:  
                _h = ""
            if _h and _h != self.api_key_host:
                raise LLMError(
                    f"API Key 与 base_url 主机不匹配（key 绑定 {self.api_key_host}，当前 {_h}）："
                    "为防止密钥外送已拒绝使用，请在控制台重新填写 API Key")

    
    @staticmethod
    def _check_transport(url: str) -> None:
        """★ F-108：远程主机必须 HTTPS，本机回环允许 HTTP。

        判据：scheme 只能是 http/https；scheme 为 http 时主机必须属于回环
        （127.0.0.0/8、::1、localhost）。否则 Bearer Key 会被明文发送，直接拒绝启动。
        """
        import urllib.parse as _up
        try:
            pr = _up.urlsplit(str(url or ""))
        except Exception as e:  
            raise LLMError("llm.base_url 解析失败：%r" % (e,))
        scheme = (pr.scheme or "").lower()
        if scheme not in ("http", "https"):
            raise LLMError("llm.base_url 必须使用 http 或 https，当前 %r" % (scheme,))
        host = (pr.hostname or "").lower()
        if not host:
            raise LLMError("llm.base_url 缺少主机名")
        _loop = host in ("localhost", "::1")
        if not _loop:
            try:
                _loop = ipaddress.ip_address(host).is_loopback
            except ValueError:
                _loop = False
        if scheme == "http" and not _loop:
            raise LLMError(
                "llm.base_url 指向远程主机 %s 却使用 http：Bearer API Key 会被明文传输。"
                "请改为 https://；仅本机回环（127.0.0.1 / localhost / ::1）允许 http。"
                % host)

    def _endpoint(self) -> str:
        
        base = self.base_url
        if base.endswith("/chat/completions"):
            return base
        return f"{base}/chat/completions"

    def _payload(self, messages: list[dict], *, stream: bool = False,
                 max_tokens: int | None = None, temperature: float | None = None,
                 json_mode: bool = False, thinking: str | None = None) -> dict:
        
        try:
            if getattr(self, "keep_thinking", True) and str(thinking or "").lower() in (
                    "disabled", "off", "none"):
                thinking = None
            _fl = int(getattr(self, "quality_floor", 0) or 0)
            if _fl > 0 and max_tokens is not None:
                max_tokens = max(int(max_tokens), _fl)
            
            
            if _fl > 0 and json_mode:
                max_tokens = max(int(max_tokens or 0), _fl * 3)
        except Exception:  
            pass
        p: dict[str, Any] = {
            "model": self.model,
            "messages": messages,
            "max_tokens": int(max_tokens or self.max_tokens),
            "temperature": self.temperature if temperature is None else temperature,
            "stream": stream,
        }
        th = (self.thinking if thinking is None else str(thinking or "")).lower()
        if th:
            if th == "disabled":
                p["thinking"] = {"type": "disabled"}
            else:
                p["thinking"] = {"type": "enabled"}
                p["reasoning"] = {"effort": th}
        if json_mode:
            p["response_format"] = {"type": "json_object"}
        return p

    def _post(self, payload: dict, *, deadline: float | None = None) -> dict:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(
            self._endpoint(),
            data=data,
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {self.api_key}",
                "Accept": "application/json",
            },
            method="POST",
        )
        
        opener = urllib.request.build_opener(_NoRedirectPost)
        timeout = self.timeout if deadline is None else min(self.timeout, remaining_time(deadline))
        with opener.open(req, timeout=timeout) as resp:
            result = json.loads(resp.read().decode("utf-8", "replace"))
        if deadline is not None:
            remaining_time(deadline)
        return result

    
    def chat(self, messages: list[dict], *, max_tokens: int | None = None,
             temperature: float | None = None, thinking: str | None = None,
             deadline: float | None = None) -> str:
        """普通对话，返回正文文本。

        thinking: 按次覆盖推理开关（"disabled" 关闭）。用于"改写/抽取"这类
        不需要深度思考、且容易被 reasoning 吃光 token 的短调用（v3.0.1 / R-49）。
        """
        return self._chat_inner(messages, max_tokens=max_tokens,
                                temperature=temperature, thinking=thinking, deadline=deadline)

    def chat_tools(self, messages: list[dict], tools: list[dict], *,
                   max_tokens: int = 256, temperature: float = 0.0) -> dict:
        """带 function calling 的一次调用；返回 message dict（含 tool_calls）。"""
        p = self._payload(messages, max_tokens=max_tokens, temperature=temperature,
                          thinking="disabled")
        p["tools"] = tools
        p["tool_choice"] = "auto"
        d = self._post(p)
        return (d.get("choices") or [{}])[0].get("message") or {}

    
    
    
    _IMG_CACHE: dict[str, tuple] = {}
    _IMG_LOCK = threading.Lock()

    @classmethod
    def _image_data_url(cls, path: str) -> str:
        """★ v2.8.0：图片先降采样再编码（省 vision token）。

        实测聊天图片多为 2160×3840 / 3072×4096；缩到最长边 1280 后
        面积约降到 1/9，识别效果仍够用（截图文字也清晰）。
        动图取第一帧；透明图转 RGB（JPEG 不支持 alpha）。
        """
        import base64
        import io
        import mimetypes
        try:
            st = os.stat(path)
            sig = (int(st.st_mtime_ns), int(st.st_size))
        except OSError:
            sig = None
        if sig is not None:
            with cls._IMG_LOCK:
                hit = cls._IMG_CACHE.get(path)
            if hit and hit[0] == sig:
                return hit[1]
        try:
            from PIL import Image
            with Image.open(path) as im:
                if getattr(im, "is_animated", False):
                    im.seek(0)
                im = im.convert("RGB")
                if max(im.size) > 1280:
                    im.thumbnail((1280, 1280), Image.LANCZOS)
                buf = io.BytesIO()
                im.save(buf, "JPEG", quality=85, optimize=True)
            b64 = base64.b64encode(buf.getvalue()).decode("ascii")
            url = f"data:image/jpeg;base64,{b64}"
        except Exception:  
            
            
            _MAX_RAW = 20 * 1024 * 1024
            try:
                if os.path.getsize(path) > _MAX_RAW:
                    raise ValueError("图片过大，跳过兜底编码")
            except OSError:
                raise
            mt = mimetypes.guess_type(path)[0] or "image/jpeg"
            with open(path, "rb") as f:
                raw = f.read(_MAX_RAW + 1)
            if len(raw) > _MAX_RAW:
                raise ValueError("图片过大，跳过兜底编码")
            b64 = base64.b64encode(raw).decode("ascii")
            url = f"data:{mt};base64,{b64}"
        if sig is not None:
            with cls._IMG_LOCK:
                if len(cls._IMG_CACHE) >= 8:
                    cls._IMG_CACHE.pop(next(iter(cls._IMG_CACHE)), None)
                cls._IMG_CACHE[path] = (sig, url)
        return url

    def chat_with_images(self, text: str, image_paths: list[str], *,
                         system: str | None = None, max_tokens: int | None = None,
                         temperature: float | None = None) -> str:
        """带图片的对话（OpenAI 兼容 image_url 格式）。"""
        content: list[dict] = [{"type": "text", "text": text}]
        for p in image_paths:
            try:
                content.append({"type": "image_url",
                                "image_url": {"url": self._image_data_url(p)}})
            except Exception as e:  
                
                
                LOG.warning("图片读取失败，不发送路径: %s", type(e).__name__)
                content.append({"type": "text", "text": "（有一张图片没能读到）"})
        messages: list[dict] = []
        if system:
            messages.append({"role": "system", "content": system})
        messages.append({"role": "user", "content": content})
        return self._chat_inner(messages, max_tokens=max_tokens, temperature=temperature)

    def describe_image(self, path: str, question: str = "用一句话描述这张图片的内容") -> str:
        """图片理解。失败返回空串（调用方自行降级）。"""
        try:
            return self.chat_with_images(question, [path], max_tokens=300, temperature=0.3)
        except Exception as e:  
            LOG.warning("图片理解失败: %r", e)
            return ""

    
    
    _RETRYABLE_HTTP = {429, 500, 502, 503, 504}

    def _chat_inner(self, messages: list[dict], *, max_tokens: int | None = None,
                    temperature: float | None = None, thinking: str | None = None,
                    deadline: float | None = None) -> str:
        timing = {"deadline": deadline} if deadline is not None else {}
        try:
            return self._chat_primary(messages, max_tokens=max_tokens,
                                      temperature=temperature, thinking=thinking, **timing)
        except LLMDeadlineExceeded:
            raise
        except Exception as e:  
            if deadline is not None:
                remaining_time(deadline)
            fb = self._fallback or {}
            if not (self._allow_fallback and fb.get("enabled")
                    and fb.get("base_url") and fb.get("model") and fb.get("api_key")):
                raise
            LOG.warning("主模型失败（%s），切备用模型 %s", type(e).__name__, fb.get("model"))
            cfg2 = dict(self.cfg)
            cfg2["llm"] = {**self.cfg.get("llm", {}), **fb, "fallback": {"enabled": False}}
            c2 = LLMClient(cfg2)
            c2._allow_fallback = False
            text = c2.chat(messages, max_tokens=max_tokens,
                           temperature=temperature, thinking=thinking, **timing)
            if deadline is not None:
                remaining_time(deadline)
            
            
            self.last_usage = getattr(c2, "last_usage", {}) or {}
            self.last_truncated = bool(getattr(c2, "last_truncated", False))
            return text

    def _chat_primary(self, messages: list[dict], *, max_tokens: int | None = None,
                      temperature: float | None = None, thinking: str | None = None,
                      deadline: float | None = None) -> str:
        payload = self._payload(messages, max_tokens=max_tokens, temperature=temperature,
                                thinking=thinking)
        timing = {"deadline": deadline} if deadline is not None else {}
        if deadline is None:
            self.last_truncated = False
        truncated_retry = False
        last_err: Exception | None = None
        for attempt in range(self.max_retries + 1):
            try:
                if deadline is not None:
                    remaining_time(deadline)
                d = self._post(payload, **timing)
                if deadline is not None:
                    remaining_time(deadline)
                if "error" in d:
                    raise LLMError(str(d["error"])[:300])
                usage = d.get("usage") or {}
                self.last_usage = usage
                _record_usage(self.model, usage, self.cfg)   
                choice = (d.get("choices") or [{}])[0]
                msg = choice.get("message") or {}
                content = (msg.get("content") or "").strip()
                if not content:
                    
                    rc = msg.get("reasoning_content") or ""
                    raise LLMError(f"返回内容为空（reasoning 长度 {len(rc)}），可提高 max_tokens 或关闭 thinking")
                
                
                
                
                truncated = str(choice.get("finish_reason") or "").lower() == "length"
                if truncated:
                    if deadline is None:
                        self.last_truncated = True
                    cur_mt = int(payload.get("max_tokens") or 0)
                    LOG.warning("输出被 max_tokens 截断（model=%s max_tokens=%d 长度=%d）",
                                self.model, cur_mt, len(content))
                    if not truncated_retry and cur_mt > 0:
                        truncated_retry = True
                        payload = dict(payload, max_tokens=min(max(cur_mt * 2, cur_mt + 512), 8192))
                        continue
                return content
            except urllib.error.HTTPError as e:
                body = e.read().decode("utf-8", "replace")[:300]
                last_err = LLMError(f"HTTP {e.code}: {body}")
                if e.code not in self._RETRYABLE_HTTP:
                    break   
            except Exception as e:  
                last_err = e
            if attempt < self.max_retries:
                time.sleep(1.5 * (attempt + 1))
        raise LLMError(f"调用失败: {last_err!r}")

    def chat_json(self, messages: list[dict], *, max_tokens: int = 400,
                  temperature: float = 0.4,
                  thinking: str | None = "disabled") -> dict:
        """要求模型返回 JSON（用于"读空气"决策）。容错解析。

        ★ v2.3.1：降级调用纪律——仅在「json_mode 不被支持(HTTP 400)」或
        「网络类瞬态错误」时才降级为普通 chat() 重调一次；鉴权/端点错误
        (401/403/404) 立即抛出。原实现对一切失败都盲目重调，最坏 1+3 次
        LLM 调用（token×4，审核 3.4③/P2-14 同族）。"""
        payload = self._payload(messages, max_tokens=max_tokens,
                                temperature=temperature, json_mode=True,
                                thinking=thinking)   
        raw: str | None = None
        try:
            d = self._post(payload)
            if "error" in d:
                raise LLMError(str(d["error"])[:300])
            _record_usage(self.model, d.get("usage") or {}, self.cfg)   
            raw = (d["choices"][0]["message"].get("content") or "").strip()
        except urllib.error.HTTPError as e:
            if e.code in (401, 403, 404):
                raise LLMError(f"HTTP {e.code}: 鉴权/端点错误，不降级重试") from e
            
            try:
                raw = self.chat(messages, max_tokens=max_tokens, thinking=thinking, temperature=temperature)
            except Exception as e2:  
                raise LLMError(f"chat_json 调用失败: {e!r} / 降级亦失败: {e2!r}") from e2
        except LLMError:
            raise
        except Exception as e:  
            
            try:
                raw = self.chat(messages, max_tokens=max_tokens, thinking=thinking, temperature=temperature)
            except Exception as e2:  
                raise LLMError(f"chat_json 调用失败: {e!r} / 降级亦失败: {e2!r}") from e2

        def _parse(text: str):
            t = str(text or "")
            if t.startswith("```"):
                t = t.strip("`")
                if t.lower().startswith("json"):
                    t = t[4:]
            a, b = t.find("{"), t.rfind("}")
            if a >= 0 and b > a:
                t = t[a:b + 1]
            return json.loads(t)

        try:
            return _parse(raw)
        except Exception as e:  
            
            
            LOG.warning("chat_json 解析失败，加大预算重试: %r | 原文=%r", e, raw[:120])
            try:
                
                
                
                budget = max(int(max_tokens or 0) * 2, 8192)
                try:
                    raw2 = self.chat(messages, max_tokens=budget,
                                     thinking=thinking, temperature=temperature)
                except Exception:  
                    raw2 = ""
                if not str(raw2 or "").strip() and str(thinking).lower() != "disabled":
                    LOG.warning("长 JSON 空返回，改关思考重取一次（budget=%d）", budget)
                    raw2 = self.chat(messages, max_tokens=budget,
                                     thinking="disabled", temperature=temperature)
                return _parse(raw2)
            except Exception as e2:  
                LOG.warning("chat_json 重试仍失败: %r | 原文=%r", e2, str(raw)[:200])
                return {"_parse_error": True, "_raw": str(raw)[:500]}

    def ping(self) -> dict:
        """连通性自检。"""
        t0 = time.time()
        text = self.chat([{"role": "user", "content": "只回复两个字：连通"}], max_tokens=60)
        return {"ok": True, "reply": text, "latency_ms": int((time.time() - t0) * 1000)}


if __name__ == "__main__":
    import os
    import sys
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    logging.basicConfig(level=logging.INFO)
    from bridge.reader import load_config
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    cfg = load_config(os.path.join(root, "config.yaml"))
    c = LLMClient(cfg)
    print("model   :", c.model)
    print("endpoint:", c._endpoint())
    print("thinking:", c.thinking or "(默认)")
    print("ping    :", c.ping())
