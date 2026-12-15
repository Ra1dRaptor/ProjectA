# -*- coding: utf-8 -*-
"""bridge.delivery_kit.diag — 一键诊断包（D2 / CO-R8-006 / TG-09）。

产出 zip 只含**结构化字段、原因码与计数**：
  · 不含聊天正文、原始日志文本、api_key、config.secret.yaml、数据库文件；
  · 不含用户目录原路径、URL userinfo/路径/查询串、wxid/群 ID/手机号/邮箱；
  · 提供 `preview()` 内容预览（同一净化摘要）与 `build()` 保存到本机 data/diag；
  · 附 `FEEDBACK_TEMPLATE.md` 自愿提交反馈模板。
"""
from __future__ import annotations

import hashlib
import json
import os
import platform
import re
import sqlite3
import sys
import time
import zipfile
from urllib.parse import urlsplit

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
_SAFE_TOKEN = re.compile(r"^[A-Za-z0-9_.:-]{1,80}$")
_SAFE_ACTION = re.compile(r"^[a-z][a-z0-9_]{1,60}$")
_SAFE_LOGNAME = re.compile(r"^[A-Za-z0-9_.-]{1,80}$")
_TS_RE = re.compile(r"^(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})")


def _redact(s: str) -> str:
    """只用于配置标量等受控短字符串；日志正文不进入诊断包。"""
    t = str(s or "")
    try:
        home = os.path.expanduser("~")
        if home:
            t = t.replace(home, "<user>")
    except Exception:  
        pass
    t = t.replace(ROOT, "<APP>")
    t = re.sub(r"[A-Za-z]:\\Users\\[^\\\s]+", "<user>", t, flags=re.I)
    t = re.sub(r"\bwxid_[A-Za-z0-9_\-]+", "wxid_***", t)
    t = re.sub(r"\b\d{5,}@chatroom\b", "***@chatroom", t)
    t = re.sub(r"\b1[3-9]\d{9}\b", "1**********", t)
    t = re.sub(r"sk-[A-Za-z0-9_\-]{8,}", "sk-***", t)
    t = re.sub(r"\b[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}\b", "***@***", t)
    t = re.sub(r"https?://\S+", "<url>", t, flags=re.I)
    return t


def _safe_scalar(v):
    if v is None or isinstance(v, (bool, int, float)):
        return v
    if isinstance(v, str):
        return _redact(v)[:200]
    if isinstance(v, (list, tuple)):
        out = []
        for x in v[:20]:
            if isinstance(x, (str, int, float, bool)) or x is None:
                out.append(_redact(x)[:120] if isinstance(x, str) else x)
        return out
    return None


def _safe_url(raw: str) -> str:
    """仅保留 scheme://host[:port]；丢弃 userinfo、路径、查询串、片段。"""
    try:
        u = urlsplit(str(raw or ""))
        host = u.hostname or ""
        if not u.scheme or not host:
            return ""
        port = u.port
        return f"{u.scheme}://{host}" + (f":{port}" if port else "")
    except Exception:  
        return ""


def _config_summary() -> dict:
    from bridge.reader import load_config
    cfg = load_config(os.path.join(ROOT, "config.yaml")) or {}
    out = {}
    for sec in ("persona", "brain", "memory", "guard", "business", "proactive",
                "humanize", "reader", "storage", "update"):
        v = cfg.get(sec)
        if isinstance(v, dict):
            keep = {}
            for k, x in v.items():
                if any(w in str(k).lower() for w in ("key", "secret", "token", "phrase", "password")):
                    continue
                if isinstance(x, (str, int, float, bool)) or x is None:
                    keep[str(k)] = _safe_scalar(x)
                elif isinstance(x, (list, tuple)):
                    keep[str(k)] = _safe_scalar(x)
            out[sec] = keep
    llm = cfg.get("llm") or {}
    out["llm"] = {
        "model": _safe_scalar(llm.get("model")) if isinstance(llm.get("model"), str) else "",
        "max_tokens": llm.get("max_tokens") if isinstance(llm.get("max_tokens"), int) else None,
        "timeout": llm.get("timeout") if isinstance(llm.get("timeout"), (int, float)) else None,
        "base_url": _safe_url(str(llm.get("base_url") or "")),
        "api_key_set": bool(llm.get("api_key")),
    }
    return out


def _db_stats() -> dict:
    from bridge.reader import load_config
    cfg = load_config(os.path.join(ROOT, "config.yaml")) or {}
    rel = str(((cfg.get("storage") or {}).get("db_path")) or "data/bridge.db")
    p = rel if os.path.isabs(rel) else os.path.join(ROOT, rel)
    try:
        inside = os.path.commonpath([os.path.abspath(p), os.path.abspath(ROOT)]) == os.path.abspath(ROOT)
    except Exception:  
        inside = False
    out = {"file": os.path.basename(p), "in_app_dir": bool(inside),
           "exists": os.path.exists(p)}
    if not out["exists"]:
        return out
    out["bytes"] = os.path.getsize(p)
    try:
        con = sqlite3.connect("file:%s?mode=ro" % p.replace("\\", "/"), uri=True, timeout=5)
        out["quick_check"] = con.execute("pragma quick_check").fetchone()[0]
        for t in ("messages", "audit", "episodes", "bindings", "kb", "goals",
                  "reminders", "group_reminders", "outbox_queue", "local_outbox_review"):
            try:
                out[t] = int(con.execute(f"select count(*) from {t}").fetchone()[0])
            except Exception:  
                continue
        con.close()
    except Exception as e:  
        out["error_code"] = type(e).__name__
    return out


def _log_summary() -> dict:
    """日志只统计计数与时间，不保留任何日志行/正文/路径。"""
    d = os.path.join(ROOT, "logs")
    files = []
    if os.path.isdir(d):
        names = sorted([f for f in os.listdir(d) if f.endswith(".log")], key=lambda x: (
            os.path.getmtime(os.path.join(d, x)), x))[-5:]
        for f in names:
            p = os.path.join(d, f)
            try:
                raw = open(p, encoding="utf-8", errors="replace").read()
            except Exception:  
                continue
            lines = raw.splitlines()
            last = ""
            for ln in lines:
                if re.search(r"\b(ERROR|CRITICAL|WARNING|Traceback)\b", ln):
                    m = _TS_RE.match(ln)
                    if m:
                        last = m.group(1)
            files.append({
                "file": f if _SAFE_LOGNAME.match(f) else "log",
                "bytes": os.path.getsize(p) if os.path.exists(p) else len(raw.encode("utf-8")),
                "lines": len(lines),
                "error_count": len(re.findall(r"\b(ERROR|CRITICAL)\b", raw)),
                "warning_count": len(re.findall(r"\bWARNING\b", raw)),
                "traceback_count": raw.count("Traceback (most recent call last)"),
                "last_problem_at": last,
            })
    return {"files": files}


def _audit_summary() -> list[dict]:
    from bridge.reader import load_config
    cfg = load_config(os.path.join(ROOT, "config.yaml")) or {}
    rel = str(((cfg.get("storage") or {}).get("db_path")) or "data/bridge.db")
    p = rel if os.path.isabs(rel) else os.path.join(ROOT, rel)
    if not os.path.exists(p):
        return []
    try:
        con = sqlite3.connect("file:%s?mode=ro" % p.replace("\\", "/"), uri=True, timeout=5)
        since = int(time.time()) - 86400
        rows = con.execute(
            "SELECT action, count(*) FROM audit WHERE ts>=? GROUP BY action "
            "ORDER BY count(*) DESC LIMIT 25", (since,)).fetchall()
        con.close()
    except Exception:  
        return []
    out = []
    for act, n in rows:
        a = str(act or "")
        if _SAFE_ACTION.match(a):
            out.append({"action": a, "count": int(n or 0)})
    return out


def _runlog_summary() -> dict:
    """只保留安全数值/枚举字段；丢弃正文、标识与任意长字符串。"""
    d = os.path.join(ROOT, "logs")
    if not os.path.isdir(d):
        return {}
    names = sorted([f for f in os.listdir(d) if f.startswith("runlog_") and f.endswith(".jsonl")])
    for f in reversed(names[-3:]):
        try:
            rows = [ln for ln in open(os.path.join(d, f), encoding="utf-8", errors="replace") if ln.strip()]
            if not rows:
                continue
            data = json.loads(rows[-1])
            if not isinstance(data, dict):
                continue
            out = {}
            for k, v in data.items():
                ks = str(k)
                if isinstance(v, bool) or (isinstance(v, (int, float)) and not isinstance(v, bool)):
                    if re.match(r"^[a-z][a-z0-9_]{0,30}$", ks):
                        out[ks] = v
                elif isinstance(v, str) and ks in ("mode", "status", "engine", "event") \
                        and _SAFE_TOKEN.match(v):
                    out[ks] = v
            return out
        except Exception:  
            continue
    return {}


def _doctor_summary() -> dict:
    try:
        from bridge.delivery_kit import doctor
        dr = doctor.run(network=False) or {}
    except Exception as e:  
        return {"ok": False, "reason_code": "doctor_" + type(e).__name__, "items": []}
    items = []
    for it in (dr.get("items") or [])[:60]:
        iid = str(it.get("id") or "")
        st = str(it.get("status") or "")
        if not _SAFE_TOKEN.match(iid) or st not in ("ok", "warn", "fail"):
            continue
        items.append({"id": iid, "status": st,
                      "reason_code": f"{iid}_{st}" if st != "ok" else "ok"})
    return {"ok": bool(dr.get("ok")), "items": items}


def _env_info() -> dict:
    info = {
        "python": sys.version.split()[0],
        "platform": platform.platform(),
        "machine": platform.machine(),
        "frozen": bool(getattr(sys, "frozen", False)),
        "generated_at": time.strftime("%Y%m%d_%H%M"),
    }
    try:
        import psutil
        info["cpu_count"] = psutil.cpu_count()
        info["memory_gb"] = round(psutil.virtual_memory().total / (1 << 30), 1)
    except Exception:  
        pass
    return info


def _version() -> str:
    try:
        from bridge.delivery_kit import doctor
        v = doctor.run(network=False).get("version")
        return _redact(str(v or ""))[:40]
    except Exception:  
        return ""


def _payload() -> dict:
    return {
        "version": _version(),
        "env": _env_info(),
        "doctor": _doctor_summary(),
        "config": _config_summary(),
        "db": _db_stats(),
        "logs": _log_summary(),
        "audit_actions_24h": _audit_summary(),
        "runlog": _runlog_summary(),
    }


_README = (
    "ProjectA 诊断包（净化版）\n"
    "========================\n"
    "内容：结构化摘要（环境/版本/体检原因码/配置净化摘要/数据库计数/日志计数/审计动作计数）。\n"
    "不包含：聊天正文、原始日志行、api_key、config.secret.yaml、数据库文件、\n"
    "        wxid/群 ID/手机号/邮箱、用户目录原路径、URL 凭据/路径/查询串。\n"
    "使用前可先在控制台预览 summary.json；确认无误后再自愿提交。\n"
)

_FEEDBACK = """# ProjectA 试用反馈模板（自愿提交）

- 试用版本 / 诊断包生成时间：
- 运行环境（Windows 版本、缩放、显示器、是否使用代理/离线）：
- 问题发生时间与操作步骤（1/2/3）：
- 期望结果：
- 实际结果（只写现象，不要粘贴聊天正文或密钥）：
- 是否出现错发/重复发送/崩溃/数据损坏：
- 已采取的处理（重启/回退/恢复备份）：
- 是否同意将本诊断包与服务日志提供给开发者排查：是 / 否（默认否；仅在你确认后提交）

提醒：提交前请检查诊断包内容；不要附 config.secret.yaml、api_key 或聊天记录截图原图。
"""


def _members() -> dict[str, bytes]:
    payload = _payload()
    readme = _README + "\n诊断摘要预览：\n" + json.dumps(
        {"version": payload["version"], "db": payload["db"], "logs": payload["logs"]},
        ensure_ascii=False, indent=2) + "\n"
    return {
        "FEEDBACK_TEMPLATE.md": _FEEDBACK.encode("utf-8"),
        "README.txt": readme.encode("utf-8"),
        "summary.json": json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8"),
    }


def _scan_leaks(members: dict[str, bytes]) -> list[str]:
    flags = []
    pats = [re.compile(re.escape(ROOT)),
            re.compile(r"\bwxid_[A-Za-z0-9_\-]{4,}"),
            re.compile(r"\b\d{5,}@chatroom\b"),
            re.compile(r"sk-[A-Za-z0-9_\-]{8,}"),
            re.compile(r"[A-Za-z]:\\Users\\[^\\\s]+")]
    for name, data in members.items():
        try:
            txt = data.decode("utf-8", "replace")
        except Exception:  
            continue
        for pat in pats:
            if pat.search(txt):
                flags.append(f"{name}:{pat.pattern[:30]}")
    return flags


def preview() -> dict:
    """内容预览：与 build() 同源的净化摘要与成员清单，不写文件。"""
    members = _members()
    return {"ok": True, "members": [
        {"name": n, "bytes": len(b), "sha256": hashlib.sha256(b).hexdigest()}
        for n, b in sorted(members.items())],
        "payload": json.loads(members["summary.json"].decode("utf-8"))}


def build(out_dir: str = "") -> dict:
    ts = time.strftime("%Y%m%d_%H%M")
    out_dir = out_dir or os.path.join(ROOT, "data", "diag")
    os.makedirs(out_dir, exist_ok=True)
    zpath = os.path.join(out_dir, f"ProjectA_diag_{ts}.zip")
    members = _members()
    leaks = _scan_leaks(members)
    if leaks:
        return {"ok": False, "error_code": "leak_scan_failed", "flags": leaks[:5]}
    with zipfile.ZipFile(zpath, "w", zipfile.ZIP_DEFLATED) as z:
        for name in sorted(members):
            z.writestr(name, members[name])
    with zipfile.ZipFile(zpath) as z:
        names = z.namelist()
    return {"ok": True, "path": zpath, "name": os.path.basename(zpath),
            "bytes": os.path.getsize(zpath),
            "members": [{"name": n, "bytes": len(members[n]),
                         "sha256": hashlib.sha256(members[n]).hexdigest()}
                        for n in names],
            "leaks": 0}


if __name__ == "__main__":
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:  
        pass
    print(build())
