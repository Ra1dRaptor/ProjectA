# -*- coding: utf-8 -*-
"""bridge.outbound_guard — 出站敏感闸（D8，v2.6.0）

用户规则（2026-10-20）：
  · **只拦软件/代码层面的密钥与凭据**（API Key、私钥、token、env/yaml 赋值、密码值）；
  · **不拦截任何用户个人信息**（身份证、银行卡、手机号等一律放行）；
  · 开关可控，默认 block 模式。

入口：`bridge/sender.py` 的 send_text / send_bubbles / _deliver / send_file。
审计：outbound_blocked / outbound_masked / outbound_audit（只记规则与长度，不落原文）。
"""
from __future__ import annotations

import re



RULES = [
    
    
    ("private_key", re.compile(
        r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z ]*PRIVATE KEY-----"
        r"|-----BEGIN [A-Z ]*PRIVATE KEY-----"), "block", 0),
    
    
    ("anthropic_key", re.compile(
        r"(?<![A-Za-z0-9])sk-ant-[A-Za-z0-9_\-]{20,}(?![A-Za-z0-9_\-])"), "block", 0),
    ("openai_key", re.compile(
        r"(?<![A-Za-z0-9])sk-[A-Za-z0-9_\-]{20,}(?![A-Za-z0-9_\-])"), "block", 0),
    ("github_token", re.compile(
        r"(?<![A-Za-z0-9])gh[pousr]_[A-Za-z0-9]{20,}(?![A-Za-z0-9])"), "block", 0),
    ("aws_key", re.compile(
        r"(?<![A-Za-z0-9])(?:AKIA|ASIA)[0-9A-Z]{16}(?![A-Za-z0-9])"), "block", 0),
    
    ("aliyun_key", re.compile(
        r"(?<![A-Za-z0-9])(?:LTAI|AKID)[A-Za-z0-9]{12,}(?![A-Za-z0-9])"), "block", 0),
    ("gitlab_token", re.compile(
        r"(?<![A-Za-z0-9])glpat-[A-Za-z0-9_\-]{20,}(?![A-Za-z0-9_\-])"), "block", 0),
    ("jwt", re.compile(
        r"(?<![A-Za-z0-9])eyJ[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}"),
     "mask", 0),
    ("slack_token", re.compile(
        r"(?<![A-Za-z0-9])xox[baprs]-[A-Za-z0-9\-]{10,}(?![A-Za-z0-9])"), "block", 0),
    ("google_key", re.compile(
        r"(?<![A-Za-z0-9])AIza[0-9A-Za-z_\-]{30,}(?![A-Za-z0-9_\-])"), "block", 0),
    ("hf_token", re.compile(
        r"(?<![A-Za-z0-9])hf_[A-Za-z0-9]{20,}(?![A-Za-z0-9])"), "block", 0),
    ("env_assign", re.compile(
        r"(?i)(?<![A-Za-z0-9_])([A-Z0-9_]*(?:API_KEY|APIKEY|SECRET|TOKEN|PASSWORD|ACCESS_KEY)[A-Z0-9_]*)"
        r"\s*=\s*([^\s\"']{8,})"), "block", 2),
    ("yaml_assign", re.compile(
        r"(?i)(?<![A-Za-z0-9_])(api[_-]?key|apikey|secret|token|password|passwd|access[_-]?key)"
        r"\s*[:=]\s*[\"']?([A-Za-z0-9\-._~+/]{12,})[\"']?"), "block", 2),
    ("cn_password", re.compile(
        r"密码\s*(?:是|为|[:：])\s*([^\s，。！？；]{4,})"), "block", 1),
    ("bearer_token", re.compile(
        r"\bBearer\s+([A-Za-z0-9\-._~+/]{24,}=*)"), "mask", 1),
    
    ("config_path", re.compile(
        r"(?i)(config\.secret\.ya?ml|\.env\b|id_rsa|id_ed25519|credentials\.json)"),
     "audit", 0),
    ("long_hex", re.compile(
        r"\b[0-9a-fA-F]{32,}\b"), "audit", 0),
]



_PERSONAL_INFO = re.compile(
    r"(\b\d{17}[\dXx]\b|\b(?:\d[ -]?){16,19}\b|\b1[3-9]\d{9}\b)")


def _mask_value(value: str, keep: int = 4) -> str:
    v = value or ""
    if len(v) <= keep + 2:
        return "*" * len(v)
    return v[:keep] + "*" * (len(v) - keep - 2) + v[-2:]



SENSITIVE_FILE_NAMES = (
    "config.secret.yaml", "config.override.yaml", ".env", "id_rsa",
    "id_ed25519", "credentials.json", "cookies.txt",
)


def is_sensitive_file(path: str) -> bool:
    """文件名是否属于凭据类（发文件前检查）。"""
    import os
    base = os.path.basename(str(path or "")).lower()
    return any(name.lower() == base for name in SENSITIVE_FILE_NAMES)


MAX_SCAN_BYTES = 20 * 1024 * 1024     


def extract_text(path: str) -> tuple[str, str]:
    """尽力把文件内容抽成文本。返回 (文本, 说明)。

    抽不出来（二进制/加密/超大）不算失败：返回空串 + 原因，由调用方记审计后放行。
    """
    import os
    p = str(path or "")
    if not p or not os.path.exists(p):
        return "", "文件不存在"
    try:
        if os.path.getsize(p) > MAX_SCAN_BYTES:
            return "", "超过扫描上限"
    except OSError:
        return "", "读不了大小"
    try:
        from bridge.docread import extract_text as _doc_extract  
    except Exception:  
        _doc_extract = None
    if _doc_extract:
        try:
            txt = _doc_extract(p, max_chars=MAX_SCAN_BYTES) or ""
            if txt:
                return txt, "ok"
        except Exception as e:  
            return "", f"抽取异常:{type(e).__name__}"
    
    try:
        with open(p, encoding="utf-8", errors="ignore") as f:
            return f.read(MAX_SCAN_BYTES), "ok-plain"
    except Exception as e:  
        return "", f"读取失败:{type(e).__name__}"


def scan_file(path: str, cfg: dict | None = None) -> dict:
    """★ v3.0.3（出站闸 v2）：扫描**文件内容**里的密钥。

    背景：v2.6.0 只按文件名拦（config.secret.yaml / .env / 私钥），
    docx/zip 里夹带 API Key 仍然能发出去。

    返回 {"action": "pass|block|audit", "rule": ..., "why": ...}
    """
    cfg = cfg or {}
    if not bool(cfg.get("enabled", True)):
        return {"action": "pass", "rule": "", "why": "guard-disabled"}
    if not bool(cfg.get("scan_file_content", True)):
        return {"action": "pass", "rule": "", "why": "file-scan-off"}
    text, why = extract_text(path)
    if not text:
        
        
        import os as _os
        if _os.path.splitext(str(path))[1].lower() in (".png", ".jpg", ".jpeg", ".gif", ".bmp", ".webp"):
            return {"action": "block", "rule": "file_content:image_unscannable", "why": why}
        return {"action": "audit", "rule": "unscannable", "why": why}
    res = scan(text, cfg)
    if res.get("action") == "block":
        return {"action": "block", "rule": f"file_content:{res.get('rule')}", "why": why}
    if res.get("action") == "mask":
        return {"action": "block", "rule": f"file_content:{res.get('rule')}", "why": why}
    return {"action": "pass", "rule": "", "why": why}


def scan(text: str, cfg: dict | None = None) -> dict:
    """扫描一段外发文本。

    返回 {"action": "pass|mask|block", "rule": 规则ID|"", "clean": 处理后的文本}
    """
    cfg = cfg or {}
    if not bool(cfg.get("enabled", True)):
        return {"action": "pass", "rule": "", "clean": text}
    allow = cfg.get("allow_patterns") or []
    for pat in allow:
        try:
            if pat and re.search(pat, text or ""):
                return {"action": "pass", "rule": "allowlisted", "clean": text}
        except re.error:
            continue
    mode = str(cfg.get("mode") or "block").lower()
    keep = int(cfg.get("mask_keep", 4))

    clean = text or ""
    hits: list[tuple[str, str, int]] = []   
    for rid, rx, level, group in RULES:
        for m in rx.finditer(text or ""):
            
            seg = m.group(0)
            if _PERSONAL_INFO.fullmatch(seg.strip()):
                continue
            hits.append((rid, level, m.start()))
            break   
    if not hits:
        return {"action": "pass", "rule": "", "clean": text}

    rule_ids = [h[0] for h in hits]
    hard = [h for h in hits if h[1] == "block"]
    soft = [h for h in hits if h[1] == "mask"]
    
    if mode == "audit" or (not hard and not soft):
        return {"action": "pass", "rule": ",".join(rule_ids), "clean": text}

    if hard and mode == "block":
        return {"action": "block", "rule": ",".join(rule_ids), "clean": text}

    
    
    
    for rid, rx, level, group in RULES:
        if level not in ("block", "mask"):
            continue

        def _rep(m, _g=group):
            g = _g if 0 < _g <= (m.lastindex or 0) else 0
            seg = m.group(g) if g else m.group(0)
            masked = _mask_value(seg, keep)
            if g:
                s, e = m.span(g)
                whole = m.group(0)
                off = s - m.start()
                return whole[:off] + masked + whole[off + len(seg):]
            return masked
        clean = rx.sub(_rep, clean)
    return {"action": "mask", "rule": ",".join(rule_ids), "clean": clean}

def reply_block_reason(text: str, *, taboo_tokens: set[str],
                       sources: int = 0, weather: str = "") -> str:
    """Return an audit event for a draft that must stay out of the sender."""
    from bridge.taboo import find_leak

    if find_leak(text, taboo_tokens):
        return "taboo_reply_blocked"
    for number in re.findall(r"\[S(\d+)\]", text):
        try:
            valid = 1 <= int(number) <= sources
        except ValueError:
            valid = False
        if not valid:
            return "unsourced_citation_blocked"
    if "零下" in text and "零下" not in weather:
        return "unsourced_weather_blocked"
    return ""




TECH_WORDS = (
    "占位符", "缓存", "加载失败", "加载中", "系统提示", "接口", "参数错误",
    "日志", "报错", "错误码", "XML", "aeskey", "msg_type", "media_path",
    "多模态", "模型", "token", "prompt", "上下文", "数据库", "服务器",
)


def tech_leak(text: str) -> str:
    """返回命中的技术词（空串表示干净）。供发送前硬拦 + 自检断言。"""
    s = str(text or "")
    for w in TECH_WORDS:
        if w in s:
            return w
    return ""
