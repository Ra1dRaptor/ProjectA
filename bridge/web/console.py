# -*- coding: utf-8 -*-
"""ProjectA 本机控制台（v3.1.0）

设计约束
--------
* 只用标准库（http.server / hmac / sqlite3 / json），不新增依赖——本机可用内存约 1.6GB。
* 只监听 127.0.0.1，默认端口 625。
* 鉴权：本机访问码 → HMAC 签名会话 Cookie（HttpOnly / SameSite=Strict）→ 非 GET 需 CSRF 头。
* 边界：Host 白名单、Origin 比对、请求体上限、安全响应头、登录 10 次/60s 限速。
* 数据：SQLite 只读打开；设置仅允许白名单键（paused / proactive / dry_run）。
* 不启动助手、不发消息、不改微信——控制台只观察与改开关。

启动：
    python -m bridge.web.console [--port 625] [--code 自定义访问码]
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import sqlite3
import subprocess
import sys
import threading
import time
from contextlib import closing
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

import yaml

from bridge import paths
from bridge.reader import load_config
from bridge.web import schema

ROOT = str(paths.ROOT)
DATA = os.path.join(ROOT, "data")



_MAINTENANCE_MUTEX_NAME = "Local\\ProjectA_Console_Maintenance"
class MaintenanceBusy(RuntimeError):
    """另一个恢复/升级/回滚/重启操作仍持有全局维护锁（跨进程）。"""


class _ProcessMutex:
    """命名 mutex 上下文管理；同线程重入由 Windows mutex 语义保证。

    ★ F-218：句柄归实例所有。模块级 _MAINTENANCE_HANDLE 会让交错请求
      关闭别人持有的句柄，并清空另一个上下文的状态。
    """
    def __init__(self):
        self._handle = None

    def __enter__(self):
        try:
            import win32event
            h = win32event.CreateMutex(None, False, _MAINTENANCE_MUTEX_NAME)
            rc = win32event.WaitForSingleObject(h, 0)
            if rc not in (0, 128):  
                win32event.CloseHandle(h)
                raise MaintenanceBusy("已有维护操作正在执行（跨进程），请稍后再试")
            self._handle = h  
        except MaintenanceBusy:
            raise
        except Exception as e:  
            raise MaintenanceBusy("维护互斥不可用，拒绝执行：%r" % (e,))
        return self

    def __exit__(self, *exc):
        h, self._handle = self._handle, None
        try:
            if h is not None:
                import win32event
                win32event.ReleaseMutex(h)
                win32event.CloseHandle(h)
        except Exception:  
            pass
        return False


def _maintenance_call(fn, *args, **kwargs):
    """以跨进程互斥覆盖完整维护函数生命周期，包括停服、替换与恢复服务。"""
    with _ProcessMutex():
        return fn(*args, **kwargs)

STATIC = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static")
DB_PATH = os.path.join(DATA, "bridge.db")
STATE_PATH = os.path.join(DATA, "state.json")
ACCESS_PATH = os.path.join(DATA, "console.access")
KEY_PATH = os.path.join(DATA, "console.key")
OVERRIDE = os.path.join(ROOT, "config.override.yaml")
MAX_BODY = 512 * 1024
LOG = logging.getLogger("console")
SESSION_TTL = 24 * 3600

_LOGIN_HITS: dict[str, list[float]] = {}
_LOGIN_LOCK = threading.Lock()
_WRITE_LOCK = threading.RLock()  



def _atomic_write(path: str, text: str) -> None:
    
    if os.path.abspath(path) == os.path.abspath(OVERRIDE) and os.path.exists(path):
        try:
            from bridge.delivery_kit import config_history as _ch
            _ch.snapshot("console")
        except Exception:  
            pass
    
    
    import tempfile
    with _WRITE_LOCK:
        fd, tmp = tempfile.mkstemp(prefix=os.path.basename(path) + ".",
                                   suffix=".tmp", dir=os.path.dirname(path) or ".")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(text)
            os.replace(tmp, path)
        finally:
            if os.path.exists(tmp):
                try:
                    os.remove(tmp)
                except OSError:
                    pass


def _read_json(path: str, default):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception:  
        return default


def _version() -> str:
    try:
        for line in open(os.path.join(ROOT, "VERSION.txt"), encoding="utf-8"):
            if line.startswith("version"):
                return line.split("=", 1)[1].strip()
    except Exception:  
        pass
    return "?"


def _db() -> sqlite3.Connection:
    conn = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True, timeout=3)
    conn.row_factory = sqlite3.Row
    return conn


def _q(sql: str, args: tuple = ()) -> list[dict]:
    
    
    with closing(_db()) as c:
        return [dict(r) for r in c.execute(sql, args).fetchall()]


def _one(sql: str, args: tuple = ()) -> dict:
    rows = _q(sql, args)
    return rows[0] if rows else {}


def _mask_key(v: str) -> str:
    return "已配置（不显示）" if v else "未配置"



def _load_or_create(path: str, factory) -> str:
    if os.path.exists(path):
        try:
            v = open(path, encoding="utf-8").read().strip()
            if v:
                return v
        except Exception:  
            pass
    v = factory()
    os.makedirs(os.path.dirname(path), exist_ok=True)
    _atomic_write(path, v)
    try:
        os.chmod(path, 0o600)
    except Exception:  
        pass
    return v


def access_code() -> str:
    return _load_or_create(ACCESS_PATH, lambda: "-".join(
        secrets.token_hex(2) for _ in range(3)))


def secret_key() -> bytes:
    return _load_or_create(KEY_PATH, lambda: secrets.token_hex(32)).encode()


def issue_session() -> str:
    ts = str(int(time.time()))
    nonce = secrets.token_urlsafe(12)
    body = f"{ts}.{nonce}"
    sig = hmac.new(secret_key(), body.encode(), hashlib.sha256).hexdigest()
    return base64.urlsafe_b64encode(f"{body}.{sig}".encode()).decode()


def valid_session(token: str) -> bool:
    try:
        raw = base64.urlsafe_b64decode(token.encode()).decode()
        ts, nonce, sig = raw.split(".", 2)
        
        _age = time.time() - int(ts)
        if _age > SESSION_TTL or _age < -60:
            return False
        want = hmac.new(secret_key(), f"{ts}.{nonce}".encode(), hashlib.sha256).hexdigest()
        return hmac.compare_digest(want, sig)
    except Exception:  
        return False


def login_allowed(ip: str) -> bool:
    """旧导入名兼容：保留父包的只读限速检查语义（HTTP 登录走 login_check 原子路径）。"""
    now = time.time()
    with _LOGIN_LOCK:
        hits = [t for t in _LOGIN_HITS.get(ip, []) if now - t < 60]
        _LOGIN_HITS[ip] = hits
        return len(hits) < 10


def note_login_fail(ip: str) -> None:
    """旧导入名兼容：记录一次失败尝试。"""
    with _LOGIN_LOCK:
        _LOGIN_HITS.setdefault(ip, []).append(time.time())


def login_check(ip: str, code: str) -> tuple[bool, bool]:
    """F-024：一次加锁完成「节流检查 + 密码校验 + 失败记账」。

    返回 (throttled, ok)。原实现 check 与 note 两次加锁，并发请求可在
    check 通过后共同抵达密码比较，从而绕过 10 次/分钟阈值。
    """
    now = time.time()
    with _LOGIN_LOCK:
        hits = [t for t in _LOGIN_HITS.get(ip, []) if now - t < 60]
        _LOGIN_HITS[ip] = hits
        if len(hits) >= 10:
            return True, False
        ok = hmac.compare_digest(str(code or "").strip(), access_code())
        if not ok:
            hits.append(now)
        return False, ok



def _contacts(cfg: dict) -> list[dict]:
    w = cfg.get("wechat") or {}
    rows = w.get("contacts") or []
    if not rows and w.get("target_wxid"):
        rows = [{"wxid": w.get("target_wxid"), "name": w.get("send_name") or "默认会话",
                 "mode": "full"}]
    bind = (cfg.get("persona") or {}).get("bindings") or {}
    default_profile = (cfg.get("persona") or {}).get("default_profile") or ""
    return [{"wxid": c.get("wxid"), "name": c.get("name"), "mode": c.get("mode"),
             "relation": c.get("relation"),
             
             "mode_type": str(c.get("mode_type") or "chat"),
             "proactive": bool(c.get("proactive", False)),
             
             "v4_memory_mode": str(c.get("v4_memory_mode") or ""),
             "profile": bind.get(str(c.get("wxid") or "")) or bind.get("default") or default_profile}
            for c in rows]


def api_agents() -> dict:
    """只读探针：返回三个适配器是否配置/启用，不启动任何任务。"""
    cfg = load_config(os.path.join(ROOT, "config.yaml"))
    a = cfg.get("agent") or {}
    out = {"selected": str(a.get("selected") or "workbuddy"), "enabled": bool(a.get("enabled", True)),
           "adapters": []}
    for name, mod, cls in (("workbuddy", "bridge.agent", "AgentRunner"),
                           ("codex", "bridge.agent_codex", "CodexRunner"),
                           ("dsh", "bridge.agent_dsh", "DshRunner")):
        try:
            m = __import__(mod, fromlist=[cls])
            runner = getattr(m, cls)(cfg, None)
            try:
                detail = str(getattr(runner, "describe")() or "")
            except Exception:  
                detail = ""
            out["adapters"].append({"name": name,
                                    "configured": bool(getattr(runner, "enabled", False)),
                                    "detail": detail})
        except Exception as e:  
            out["adapters"].append({"name": name, "configured": False, "error": repr(e)[:80]})
    return out


def api_status() -> dict:
    cfg = load_config(os.path.join(ROOT, "config.yaml"))
    llm = cfg.get("llm") or {}
    hb = _read_json(os.path.join(DATA, "heartbeat.json"), {})
    age = int(time.time() - int(hb.get("ts") or 0)) if hb.get("ts") else None
    state = _read_json(STATE_PATH, {"paused": False, "debug": False})
    counts = {
        "messages": (_one("SELECT COUNT(*) n FROM messages WHERE dup_of IS NULL") or {}).get("n", 0),
        "tasks": (_one("SELECT COUNT(*) n FROM tasks") or {}).get("n", 0),
        "proactive": (_one("SELECT COUNT(*) n FROM proactive_log") or {}).get("n", 0),
        "outbox": (_one("SELECT COUNT(*) n FROM outbox_queue") or {}).get("n", 0),
        "reminders": (_one("SELECT COUNT(*) n FROM reminders WHERE status='pending'") or {}).get("n", 0),
        "memories": (_one("SELECT COUNT(*) n FROM memory_snapshots") or {}).get("n", 0),
    }
    return {
        "version": _version(),
        "target": str(((cfg.get("wechat") or {}).get("target_wxid")) or ""),
        "heartbeat": {"ts": hb.get("ts"), "age": age, "pid": hb.get("pid")},
        "running": bool(age is not None and 0 <= age < 120),
        "paused": bool(state.get("paused")),
        "debug": bool(state.get("debug")),
        "counts": counts,
        "model": {"name": llm.get("model"), "base_url": llm.get("base_url"),
                  "key": _mask_key(str(llm.get("api_key") or ""))},
        "contacts": _contacts(cfg),
        "groups": (cfg.get("wechat", {}).get("groups") or {}).get("allow") or [],
        "agent": {"enabled": bool((cfg.get("agent") or {}).get("enabled")),
                  "selected": (cfg.get("agent") or {}).get("selected") or "workbuddy"},
        "persona": {"engine": (cfg.get("persona") or {}).get("engine"),
                    "pack": (cfg.get("persona") or {}).get("pack"),
                    "mode": (cfg.get("relation") or {}).get("mode")},
        "proactive": {"enabled": bool((cfg.get("proactive") or {}).get("enabled")),
                      "max_per_day": (cfg.get("proactive") or {}).get("max_per_day")},
        "recent_errors": [dict(r,
                               action=_cn_action(r.get("action") or ""),
                               raw_action=r.get("action") or "",
                               detail=_human_detail(r.get("detail") or ""),
                               time=time.strftime("%m-%d %H:%M",
                                                  time.localtime(int(r.get("ts") or 0))))
                          for r in _q("SELECT action, substr(detail,1,140) detail, ts FROM audit "
                                      "WHERE action LIKE '%error%' OR action LIKE '%fail%' "
                                      "OR action LIKE 'task_denied%' OR action LIKE '%suppressed%' "
                                      "ORDER BY id DESC LIMIT 5")],
        "sender": {"dry_run": bool((cfg.get("sender") or {}).get("dry_run"))},
    }


def api_messages(limit: int = 60, chat: str = "") -> list[dict]:
    limit = max(1, min(int(limit), 600))
    if chat:
        rows = _q("SELECT id,chat_id,sender,direction,msg_type,content,ts FROM messages "
                  "WHERE dup_of IS NULL AND chat_id=? ORDER BY ts DESC LIMIT ?", (chat, limit))
    else:
        rows = _q("SELECT id,chat_id,sender,direction,msg_type,content,ts FROM messages "
                  "WHERE dup_of IS NULL ORDER BY ts DESC LIMIT ?", (limit,))
    for r in rows:
        r["time"] = time.strftime("%m-%d %H:%M:%S", time.localtime(int(r.get("ts") or 0)))
    
    
    
    rows.reverse()
    return rows


def api_tasks(limit: int = 40) -> list[dict]:
    rows = _q("SELECT id,chat_id,title,status,created_at,last_active_at FROM tasks "
              "ORDER BY COALESCE(last_active_at,created_at) DESC LIMIT ?", (max(1, min(limit, 200)),))
    for r in rows:
        r["time"] = time.strftime("%m-%d %H:%M", time.localtime(int(r.get("last_active_at") or r.get("created_at") or 0)))
    return rows


def api_outbox_review(limit: int = 40) -> dict:
    """待人工复核的未确认/乱序出站（F-061）。

    `local_outbox_review` 由 `finish_outbox` 在非 sent 终态时写入，但此前控制台
    没有任何读取/处理入口 —— 审核报告指出"留待人工复核"实际上没人能复核。
    """
    st = _store()
    try:
        lim = max(1, min(500, int(limit)))
    except Exception:  
        lim = 40
    with st._lock:
        rows = st.conn.execute(
            "SELECT msg_id, chat_id, content, state, created_at, reason, send_id, seq"
            " FROM local_outbox_review ORDER BY created_at DESC LIMIT ?", (lim,)).fetchall()
        
        legacy_ids = [str(r["msg_id"]) for r in rows if not str(r["reason"] or "")]
        reason_map = {}
        if legacy_ids:
            try:
                for r in st.conn.execute(
                        "SELECT detail FROM audit WHERE action='send_review_hold'"
                        " ORDER BY id DESC LIMIT 300").fetchall():
                    detail = str(r[0] or "")
                    parts = detail.split(" ", 2)
                    if parts and parts[0]:
                        _why = parts[-1] if len(parts) > 1 else ""
                        if _why.startswith("reason="):
                            _why = _why[7:]
                        reason_map.setdefault(parts[0], _why)
            except Exception:  
                reason_map = {}
    return {"ok": True, "items": [
        {"msg_id": r["msg_id"], "chat_id": r["chat_id"],
         "content": str(r["content"])[:200], "state": r["state"],
         "reason": str(r["reason"] or reason_map.get(str(r["msg_id"]), "")),
         "send_id": str(r["send_id"] or ""), "seq": int(r["seq"] or 0),
         "created_at": int(r["created_at"])} for r in rows]}


def dismiss_outbox_review(msg_id: str) -> dict:
    """人工核对后移出复核列表（不重发、不改历史账）。"""
    mid = str(msg_id or "").strip()
    if not mid:
        raise ValueError("缺少 msg_id")
    st = _store()
    
    
    with st._lock:
        try:
            cur = st.conn.execute("DELETE FROM local_outbox_review WHERE msg_id=?", (mid,))
            n = int(cur.rowcount or 0)
            
            action = "outbox_review_noop" if n == 0 else "outbox_review_dismissed"
            st.conn.execute("INSERT INTO audit(action,detail,ts) VALUES(?,?,?)",
                            (action, mid[:80], int(time.time())))
            st.conn.commit()
        except Exception as exc:  
            st.conn.rollback()
            raise ValueError("处置失败，已回滚：%s" % type(exc).__name__) from exc
    return {"ok": bool(n), "msg_id": mid}


def api_outbox(limit: int = 40) -> list[dict]:
    rows = _q("SELECT id,to_name,substr(content,1,200) content,attempts,next_try_at,created_at,last_error "
              "FROM outbox_queue ORDER BY id DESC LIMIT ?", (max(1, min(limit, 200)),))
    for r in rows:
        r["time"] = time.strftime("%m-%d %H:%M", time.localtime(int(r.get("created_at") or 0)))
    return rows


def service_action(action: str) -> dict:
    return _maintenance_call(_service_action_unlocked, action)


def _service_action_unlocked(action: str) -> dict:
    from bridge.web import service_ctl
    a = str(action or "").lower()
    if a == "stop":
        
        
        r = service_ctl.stop_service(ROOT, timeout=5.0)
        return {"ok": bool(r.get("ok")), "action": a, "detail": str(r.get("detail") or "")[:500],
                "state": r.get("state"), "still_alive": r.get("still_alive") or [],
                "stop_exit_code": r.get("stop_exit_code"), "killed": r.get("killed", 0)}
    if a == "start":
        
        r = service_ctl.start_service(ROOT, timeout=30.0)
        return {"ok": bool(r.get("ok")), "action": a, "detail": str(r.get("detail") or "")[:500],
                "state": r.get("state"), "start_exit_code": r.get("start_exit_code"),
                "ready": bool(r.get("ready")), "readiness": r.get("readiness")}
    raise ValueError("只支持 stop / start")


def export_chat(chat_id: str) -> dict:
    """导出该会话的消息、绑定、长期记忆（JSON）。"""
    cid = str(chat_id or "")
    if not cid:
        raise ValueError("缺少 chat_id")
    from bridge import business as b
    from bridge import chat_memory as cm
    rows = _q("SELECT direction,sender,content,msg_type,ts FROM messages "
              "WHERE chat_id=? AND dup_of IS NULL ORDER BY ts ASC", (cid,))
    for r in rows:
        r["time"] = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(int(r.get("ts") or 0)))
    return {"chat_id": cid, "exported_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            "messages": rows, "binding": b.get_binding(_store(), cid),
            "memory": cm.load(_store(), cid)}


def delete_chat(chat_id: str, confirm: str) -> dict:
    """删除该会话的消息/绑定/长期记忆。不可逆，必须 confirm=DELETE。

    ★ v4.0.2（审核 P1-13/A18）：补齐派生数据。原来只删 9 张表，FTS 索引行、
      成长目标/打卡、情绪/关系/暂停等状态键、话题账本都留在库里——
      "删了"却还能搜到、重加同一会话还会继承旧情绪与暂停状态。
    """
    cid = str(chat_id or "")
    if not cid or confirm != "DELETE":
        raise ValueError("需要 chat_id 且 confirm=DELETE")
    from bridge import chat_memory as cm
    cm.ensure(_store())
    with sqlite3.connect(DB_PATH, timeout=5) as c:
        
        ep_ids: list[int] = []
        try:
            ep_ids = [int(r[0]) for r in
                      c.execute("SELECT id FROM episodes WHERE chat_id=?", (cid,)).fetchall()]
        except Exception:  
            ep_ids = []
        n1 = c.execute("DELETE FROM messages WHERE chat_id=?", (cid,)).rowcount
        n2 = c.execute("DELETE FROM bindings WHERE chat_id=?", (cid,)).rowcount
        n3 = c.execute("DELETE FROM chat_digest WHERE chat_id=?", (cid,)).rowcount
        n4 = c.execute("DELETE FROM memory_snapshots WHERE chat_id=?", (cid,)).rowcount
        counts = {"messages": n1, "bindings": n2, "digests": n3, "snapshots": n4}
        
        
        
        for t in ("outbox_queue", "proactive_log", "reminders", "episodes",
                  "tasks", "reviews", "group_digest", "group_reminders",
                  "memory_events", "memory_months", "owner_reports"):
            try:
                counts[t] = c.execute(f"DELETE FROM {t} WHERE chat_id=?", (cid,)).rowcount
            except Exception:  
                pass
        
        try:
            counts["fts"] = c.execute("DELETE FROM messages_fts WHERE chat_id=?",
                                      (cid,)).rowcount
        except Exception:  
            pass
        
        try:
            counts["checkins"] = c.execute(
                "DELETE FROM checkins WHERE goal_id IN (SELECT id FROM goals WHERE chat_id=?)",
                (cid,)).rowcount
            counts["goals"] = c.execute("DELETE FROM goals WHERE chat_id=?",
                                        (cid,)).rowcount
        except Exception:  
            pass
        
        
        def _esc(s: str) -> str:
            return str(s).replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")

        _cid = _esc(cid)
        try:
            counts["state"] = c.execute(
                "DELETE FROM state_kv WHERE key LIKE '%:' || ? ESCAPE '\\'", (_cid,)).rowcount
            counts["followup_state"] = c.execute(
                "DELETE FROM state_kv WHERE key LIKE 'followup:' || ? || ':%' ESCAPE '\\'",
                (_cid,)).rowcount
            
            
            
            for _pat in ("rp:" + _cid + ":%", "rp:ctx:" + _cid,
                         "rp:alter:" + _cid, "rp:residue:" + _cid):
                counts["rp_state"] = counts.get("rp_state", 0) + c.execute(
                    "DELETE FROM state_kv WHERE key LIKE ? ESCAPE '\\'", (_pat,)).rowcount
        except Exception:  
            pass
        
        if ep_ids:
            try:
                keys = [f"ep:{i}" for i in ep_ids] + [f"fresh:ep:{i}" for i in ep_ids]
                _m2 = ",".join("?" for _ in keys)
                counts["topic_ledger"] = c.execute(
                    f"DELETE FROM topic_ledger WHERE topic_id IN ({_m2})", keys).rowcount
            except Exception:  
                pass
        c.commit()
    
    
    
    
    
    
    _v4_errs: list[str] = []
    try:
        from bridge import persona_v4_store as _v4purge
        from bridge import persona_core as _pcp
        _profs = []
        try:
            _cur = _pcp.profile_for(cid)
            if _cur:
                _profs.append(_cur)
        except Exception:  
            pass
        try:
            for _p in _v4purge.profiles_for_chat(_store(), cid):
                if _p not in _profs:
                    _profs.append(_p)
        except Exception as e:  
            _v4_errs.append("profiles:" + repr(e)[:120])
        for _p in _profs:
            try:
                _v4 = _v4purge.purge_chat(_store(), _p, cid)
            except Exception as e:  
                _v4_errs.append(f"{_p}:" + repr(e)[:120])
                continue
            for k in ("conversation_events", "character_state", "memory_index",
                      "msg_scope", "character_events_correction"):
                if int(_v4.get(k) or 0):
                    counts[f"v4_{_p}_{k}"] = int(_v4.get(k) or 0)
            if _v4.get("errors"):
                _v4_errs.extend(str(x) for x in _v4["errors"])
    except Exception as e:  
        _v4_errs.append(repr(e)[:160])
    if _v4_errs:
        counts["v4_errors"] = _v4_errs
    detail = " ".join(f"{k}={v}" for k, v in counts.items() if v)
    _store().audit("chat_data_deleted", f"{cid} {detail}")
    
    counts["ok"] = not _v4_errs
    counts["partial"] = bool(_v4_errs)
    if _v4_errs:
        counts["error"] = "部分派生数据未清干净（可重试删除）：" + "; ".join(_v4_errs[:3])
    counts["chat_id"] = cid
    return counts


def api_unknown(limit: int = 50) -> list[dict]:
    
    
    rows = _q("SELECT ts,action,detail FROM audit "
              "WHERE action IN ('send_unknown','send_unknown_manual','send_giveup') "
              "ORDER BY id DESC LIMIT ?",
              (max(1, min(int(limit), 100)),))
    for r in rows:
        r["time"] = time.strftime("%m-%d %H:%M", time.localtime(int(r.get("ts") or 0)))
    return rows




_BRIEF_KEYS = frozenset("""
id queue status state count dur ms attempts ttl age scope profile kind mode
limit offset days ok err reason code cost tokens chars round batch
failed skipped dropped sent retry delay
""".split())
_BRIEF_TOKEN = re.compile(r"^([A-Za-z_][A-Za-z0-9_]{0,23})=([A-Za-z0-9_.:\-/+]{1,40})$")


def _audit_brief(detail: str) -> str:
    """无原文的审计摘要（v6.5.4 / P2-04）。

    默认视图只保留 `key=value` 结构信息（id/status/count/dur 等），
    **不显示自由文本**——短句原话也算原文，截图分享时会泄露对话内容。
    想看原文把「显示原文」打开（前端带 full=1）。
    """
    keep = []
    for tok in str(detail or "").split():
        m = _BRIEF_TOKEN.match(tok)
        if not m:
            continue
        if m.group(1).lower() not in _BRIEF_KEYS:
            continue
        keep.append(tok)
    return " ".join(keep[:8]) if keep else "（已隐藏内容，点「显示原文」查看）"


def api_audit(limit: int = 50, full: bool = False) -> list[dict]:
    rows = _q("SELECT ts,action,detail FROM audit ORDER BY id DESC LIMIT ?",
              (max(1, min(int(limit), 200)),))
    for r in rows:
        r["raw_action"] = r.get("action")
        r["action"] = _cn_action(r.get("action") or "")
        _d = r.get("detail") or ""
        r["detail"] = _human_detail(_d, limit=140) if full else _audit_brief(_d)
        r["time"] = time.strftime("%m-%d %H:%M", time.localtime(int(r.get("ts") or 0)))
    return rows


def api_followups(hours: int = 72) -> list[dict]:
    from bridge import business as b
    cfg = load_config(os.path.join(ROOT, "config.yaml"))
    return b.followups_due(_store(), cfg, within_hours=max(1, min(int(hours), 720)))


def kb_update(data: dict) -> dict:
    from bridge import business as b
    kid = int(data.get("id") or 0)
    title = str(data.get("title") or "").strip()
    content = str(data.get("content") or "").strip()
    if not kid or not title or not content:
        raise ValueError("id/标题/内容都要填")
    
    if "tags" in data:
        tags = str(data.get("tags") or "")
    else:
        cur = next((x for x in b.list_kb(_store(), "") if int(x.get("id") or 0) == kid), None)
        tags = str((cur or {}).get("tags") or "")
    return {"ok": b.update_kb(_store(), kid, title, content, tags)}


def _biz_scope(scope: str = "") -> str:
    """知识库范围：没填就继承 business.default_scope（v5.1.0 修 P1-B3）。

    单店统一配置时，老板在控制台新增知识条目往往不填 scope；旧实现存进 ""，
    而接客时按 default_scope 查 → 永远查不到，表现为"加了知识库还是每句转人工"。
    """
    s = str(scope or "").strip()
    if s:
        return s
    try:
        cfg = load_config(os.path.join(ROOT, "config.yaml"))
        return str((cfg.get("business") or {}).get("default_scope") or "").strip()
    except Exception:  
        return ""


def api_kb(scope: str = "") -> list[dict]:
    from bridge import business as b
    return b.list_kb(_store(), _biz_scope(scope))


def kb_add(data: dict) -> dict:
    from bridge import business as b
    title = str(data.get("title") or "").strip()
    content = str(data.get("content") or "").strip()
    if not title or not content:
        raise ValueError("标题和内容都要填")
    kid = b.add_kb(_store(), _biz_scope(str(data.get("scope") or "")), title, content,
                   str(data.get("tags") or ""))
    return {"ok": True, "id": kid}


def kb_delete(kid) -> dict:
    from bridge import business as b
    return {"ok": b.delete_kb(_store(), int(kid))}


def api_binding(chat_id: str) -> dict:
    from bridge import business as b
    return b.get_binding(_store(), str(chat_id or ""))


def binding_set(data: dict) -> dict:
    from bridge import business as b
    cid = str(data.get("chat_id") or "").strip()
    if not cid:
        raise ValueError("缺少 chat_id")
    fields = data.get("fields") or {}
    if not isinstance(fields, dict):
        raise ValueError("fields 必须是对象")
    
    
    kw = {}
    for k in ("room", "checkin", "checkout"):
        if data.get(k) is not None:
            kw[k] = str(data.get(k) or "")
    if data.get("guests") is not None:
        try:
            kw["guests"] = int(data.get("guests") or 0)
        except (TypeError, ValueError):
            kw["guests"] = 0
    return b.set_binding(_store(), cid, fields=fields,
                         scope=_biz_scope(str(data.get("scope") or "")),
                         guest_name=str(data.get("guest_name") or ""),
                         note=str(data.get("note") or ""), **kw)


def api_handoffs(limit: int = 30) -> list[dict]:
    from bridge import business as b
    rows = _q("SELECT ts,detail FROM audit WHERE action='handoff' ORDER BY id DESC LIMIT ?",
              (max(1, min(int(limit), 100)),))
    for r in rows:
        cid = str(r.get("detail") or "").split(" ")[0]
        r["chat_id"] = cid
        r["paused"] = b.paused(_store(), cid) if cid else False
        r["time"] = time.strftime("%m-%d %H:%M", time.localtime(int(r.get("ts") or 0)))
    return rows


def resume_handoff(chat_id: str) -> dict:
    from bridge import business as b
    cid = str(chat_id or "")
    if not cid:
        raise ValueError("缺少 chat_id")
    b.resume(_store(), cid)
    _store().audit("handoff_resumed", cid)
    return {"ok": True, "chat_id": cid}


def api_backups() -> list[dict]:
    d = os.path.join(ROOT, "backup")
    out = []
    if os.path.isdir(d):
        for f in sorted(os.listdir(d), reverse=True):
            fp = os.path.join(d, f)
            if f.startswith("db_") and os.path.isdir(fp) and os.path.exists(os.path.join(fp, "bridge.db")):
                sz = os.path.getsize(os.path.join(fp, "bridge.db"))
            elif f.startswith("db_") and f.endswith(".db"):
                sz = os.path.getsize(fp)
            else:
                continue
            out.append({"file": f, "size": sz,
                        "time": time.strftime("%m-%d %H:%M",
                                              time.localtime(os.path.getmtime(fp)))})
    return out[:30]


def restore_backup(name: str) -> dict:
    return _maintenance_call(_restore_backup_unlocked, name)


def _apply_db_files(src: str, db_path: str) -> None:
    """数据库文件替换的叶子动作：清旧 WAL/SHM 后原子换入。只在确认停服后调用。"""
    import shutil
    d = os.path.dirname(db_path) or "."
    staged = os.path.join(d, ".db_restore_" + secrets.token_hex(6) + ".tmp")
    shutil.copy2(src, staged)
    try:
        for suf in ("-wal", "-shm"):
            try:
                os.remove(db_path + suf)
            except FileNotFoundError:
                pass
        os.replace(staged, db_path)
    finally:
        if os.path.exists(staged):
            try:
                os.remove(staged)
            except OSError:
                pass


def _restore_backup_unlocked(name: str) -> dict:
    """停服 -> 备份当前库 -> 覆盖 -> 重启。危险操作，前端需二次确认。

    ★ F-076：数据库替换只消费 service_ctl 的确定停止结果（state=stopped 且停服
      成功）。检测未知、停服失败或仍有存活进程时直接中止，叶子动作次数为零。
    """
    from bridge.web import service_ctl
    f = os.path.basename(str(name or ""))
    src = os.path.join(ROOT, "backup", f)
    if f.startswith("db_") and os.path.isdir(src):
        cand = os.path.join(src, "bridge.db")
        if os.path.exists(cand):
            src = cand
    if not (f.startswith("db_") and os.path.isfile(src)):
        raise ValueError("备份不存在")
    os.makedirs(os.path.join(ROOT, "backup"), exist_ok=True)
    safe = os.path.join(ROOT, "backup",
                        "db_before_restore_" + time.strftime("%Y%m%d_%H%M%S") + ".db")
    stopped = service_ctl.stop_service(ROOT, timeout=12.0)
    if not (stopped.get("ok") and stopped.get("state") == service_ctl.STOPPED):
        raise RuntimeError(
            "服务未确认停止，已中止恢复且未动数据库：%s" % (stopped.get("detail") or stopped.get("state")))
    
    
    try:
        with closing(sqlite3.connect(DB_PATH, timeout=5)) as _s, closing(sqlite3.connect(safe)) as _d:
            _s.backup(_d)          
    except Exception as exc:  
        service_ctl.start_service(ROOT, timeout=30.0)
        raise ValueError("恢复前安全备份失败，已中止恢复：%s" % type(exc).__name__) from exc
    ok, msg = False, ""
    try:
        _apply_db_files(src, DB_PATH)
        with closing(sqlite3.connect(DB_PATH, timeout=5)) as _c:
            chk = _c.execute("pragma quick_check").fetchone()[0]
        if chk != "ok":
            raise RuntimeError(f"恢复库 quick_check={chk}")
        ok = True
    except Exception as e:  
        msg = f"恢复失败：{e}; 已尝试回滚安全副本"
        try:
            _apply_db_files(safe, DB_PATH)
        except Exception:  
            pass
        try:
            _store().audit("restore_failed", f"{f} {e!r}"[:200])
        except Exception:  
            pass
    started = service_ctl.start_service(ROOT, timeout=30.0)
    ok2 = bool(started.get("ok"))
    ok = ok and ok2
    msg = "；".join(part for part in (
        msg, f"启动退出码={started.get('start_exit_code')}",
        f"就绪={started.get('readiness')}", str(started.get("detail") or "")) if part)
    return {"ok": ok, "restored": f, "safety": os.path.basename(safe),
            "stop_exit_code": stopped.get("stop_exit_code"),
            "start_exit_code": started.get("start_exit_code"),
            "ready": bool(started.get("ready")), "readiness": started.get("readiness"),
            "detail": msg[:500]}


def api_updates() -> dict:
    d = os.path.join(ROOT, "dist")
    out = []
    if os.path.isdir(d):
        for f in sorted(os.listdir(d), reverse=True):
            if f.endswith(".zip"):
                fp = os.path.join(d, f)
                out.append({"file": f, "size": os.path.getsize(fp),
                            "time": time.strftime("%m-%d %H:%M",
                                                  time.localtime(os.path.getmtime(fp)))})
    ver = ""
    try:
        import re as _re
        raw = open(os.path.join(ROOT, "VERSION.txt"), encoding="utf-8").read()
        m = _re.search(r"version\s*=\s*([0-9.]+)", raw)
        ver = m.group(1) if m else raw.strip().splitlines()[0][:20]
    except Exception:  
        pass
    return {"version": ver, "packages": out[:20]}


def _authorized_test_targets(cfg: dict) -> list[tuple[str, str]]:
    """配置中已授权的联系人/群/主会话（去重，不含未配置的任意名字）。"""
    w = cfg.get("wechat") or {}
    rows: list[tuple[str, str]] = []

    def _add(name, wid):
        n, c = str(name or "").strip(), str(wid or "").strip()
        if n and c and n != c:
            rows.append((n, c))

    _add(w.get("send_name") or w.get("target_display"), w.get("target_wxid"))
    for c in (w.get("contacts") or []):
        _add(c.get("name"), c.get("wxid"))
    groups = w.get("groups") or {}
    if bool(groups.get("enabled")):
        for g in (groups.get("allow") or []):
            _add(g.get("name") or g.get("alias"), g.get("chatroom") or g.get("wxid"))
    out, seen = [], set()
    for n, c in rows:
        if (n, c) in seen:
            continue
        seen.add((n, c))
        out.append((n, c))
    return out


def resolve_test_target(cfg: dict, target: str) -> tuple[str, str]:
    """TG-04：试发目标只允许配置内的唯一授权对象。

    显式 target 必须是已授权名称/会话 ID 且唯一；省略 target 时只取唯一授权主会话
    （wechat.target_wxid）或唯一授权对象。缺目标/重名/未授权/空配置一律抛 ValueError，
    调用方零入队。
    """
    req = str(target or "").strip()
    entries = _authorized_test_targets(cfg)
    if not entries:
        raise ValueError("未配置已授权的联系人或主会话，不能试发")
    if req:
        exact = [(n, c) for n, c in entries if n == req]
        if not exact:
            exact = [(n, c) for n, c in entries if c == req]
        if not exact:
            raise ValueError("试发目标未在已授权联系人/群/主会话中")
        if len({c for _, c in exact}) > 1 or len({n for n, _ in exact}) > 1:
            raise ValueError("试发目标重名或有多个候选，请先在联系人配置中区分")
        return exact[0]
    w = cfg.get("wechat") or {}
    primary = str(w.get("target_wxid") or "").strip()
    if primary:
        hits = [(n, c) for n, c in entries if c == primary]
        if len(hits) > 1:
            raise ValueError("主会话显示名重名，无法确定试发目标")
        if len(hits) == 1:
            return hits[0]
    if len(entries) == 1:
        return entries[0]
    raise ValueError("未指定试发目标，且没有唯一授权主会话")


def test_send(text: str, target: str) -> dict:
    """把一条测试消息放入待发队列，由主进程发送（TG-04）。"""
    t = str(text or "").strip()
    if not 1 <= len(t) <= 200:
        raise ValueError("测试内容需 1–200 字")
    cfg = load_config(os.path.join(ROOT, "config.yaml"))
    name, chat_id = resolve_test_target(cfg, str(target or ""))
    now = int(time.time())
    mid = f"test:{now}:{os.urandom(3).hex()}"
    from bridge.store import Store
    from bridge import persona_v4_store as _p4s
    st = Store(DB_PATH)
    try:
        if bool(((cfg.get("sender") or {}).get("dry_run", True))):
            
            with st._lock, st.conn:
                st.conn.execute(
                    "INSERT INTO outbox_delivery(msg_id,queue_id,chat_id,state,message_row_id,updated_at) "
                    "VALUES(?,?,?,?,?,?) ON CONFLICT(msg_id) DO UPDATE SET state=excluded.state,"
                    "chat_id=excluded.chat_id,updated_at=excluded.updated_at",
                    (mid, 0, chat_id, "dry_run", 0, now))
            st.audit("test_send_dry_run", f"to={name} id={mid}")
            return {"ok": True, "dry_run": True, "queued": False, "status": "dry_run",
                    "to": name, "chat_id": chat_id, "id": mid}
        origin = _p4s.message_origin(st, chat_id, cfg) if chat_id else {}
        if not origin or not origin.get("chat_id"):
            raise ValueError("试发归属未确认（请检查联系人与人格绑定）")
        if not st.queue_outbox(mid, name, t, delay=0, error="",
                               chat_id=chat_id, origin=origin):
            raise ValueError("测试消息入队失败（目标/归属未确认）")
    finally:
        st.close()
    return {"ok": True, "queued": True, "to": name, "chat_id": chat_id, "id": mid}


def test_send_status(mid: str) -> dict:
    """测试消息结果：queued / sent / blocked / draft-left / unknown / dry_run / failed。"""
    mid = str(mid or "").strip()
    if not mid:
        raise ValueError("缺少 id")
    with sqlite3.connect(DB_PATH, timeout=5) as c:
        c.row_factory = sqlite3.Row
        row = c.execute("SELECT * FROM outbox_queue WHERE msg_id=?", (mid,)).fetchone()
        if row:
            return {"ok": True, "status": "queued", "to": row["to_name"],
                    "attempts": int(row["attempts"] or 0),
                    "error": row["last_error"] or "",
                    "next_try": int(row["next_try_at"] or 0)}
        try:
            d = c.execute("SELECT state,chat_id,updated_at FROM outbox_delivery "
                          "WHERE msg_id=? ORDER BY updated_at DESC LIMIT 1", (mid,)).fetchone()
        except sqlite3.OperationalError:   
            d = None
        try:
            rv = c.execute("SELECT state,reason FROM local_outbox_review WHERE msg_id=?",
                           (mid,)).fetchone()
        except sqlite3.OperationalError:
            rv = None
        rv_state = str(rv["state"] or "") if rv else ""
        rv_reason = str(rv["reason"] or "") if rv else ""
        if d:
            st = str(d["state"] or "")
            base_to = d["chat_id"] or ""
            if st == "sent":
                return {"ok": True, "status": "sent", "to": base_to}
            if st == "dry_run":
                return {"ok": True, "status": "dry_run", "to": base_to, "error": "dry_run"}
            if rv_state in ("blocked", "draft-left", "unknown", "review") or st in (
                    "blocked", "unknown", "draft-left"):
                state = rv_state or st
                why = rv_reason or ("发送前校验未通过" if state == "blocked" else
                                    ("已提交但回执未知，请人工核对" if state == "unknown" else
                                     "已留草稿待核对"))
                return {"ok": True, "status": state, "to": base_to,
                        "error": why[:200], "reason": why[:200]}
            if st in ("giveup", "expired", "scope_changed", "out_of_order"):
                return {"ok": True, "status": "failed", "to": base_to, "error": st}
        if rv:
            return {"ok": True, "status": rv_state or "unknown", "to": "",
                    "error": rv_reason[:200], "reason": rv_reason[:200]}
        m = c.execute("SELECT ts FROM messages WHERE msg_key=? AND dup_of IS NULL",
                      (mid,)).fetchone()
        if m:
            return {"ok": True, "status": "sent", "ts": int(m["ts"] or 0)}
        a = c.execute("SELECT action,detail FROM audit WHERE detail LIKE ? "
                      "ORDER BY id DESC LIMIT 1", (f"%{mid}%",)).fetchone()
        if a:
            if str(a["action"]) in ("send_giveup", "send_expired", "send_unknown_manual"):
                return {"ok": True, "status": "failed", "error": str(a["detail"])[:200]}
        return {"ok": True, "status": "unknown"}


def outbox_action(rid, action: str) -> dict:
    """待发队列：重试（清零退避）或取消（删除）。"""
    try:
        i = int(rid)
    except (TypeError, ValueError):
        raise ValueError("记录 id 无效") from None
    with sqlite3.connect(DB_PATH, timeout=5) as c:
        if action == "retry":
            cur = c.execute("UPDATE outbox_queue SET next_try_at=0, attempts=0, "
                            "last_error='' WHERE id=?", (i,))
        elif action == "cancel":
            cur = c.execute("DELETE FROM outbox_queue WHERE id=?", (i,))
        else:
            raise ValueError("只支持 retry / cancel")
        c.commit()
        if cur.rowcount == 0:
            raise ValueError("记录不存在")
    return {"ok": True, "id": i, "action": action}


def api_reminders(limit: int = 60, chat_id: str = "") -> list[dict]:
    if chat_id:
        rows = _q("SELECT id,chat_id,due_ts,text,status,sent_ts FROM reminders "
                  "WHERE chat_id=? ORDER BY due_ts DESC LIMIT ?",
                  (str(chat_id), max(1, min(limit, 200))))
    else:
        rows = _q("SELECT id,chat_id,due_ts,text,status,sent_ts FROM reminders "
                  "ORDER BY due_ts DESC LIMIT ?", (max(1, min(limit, 200)),))
    now = int(time.time())
    _st_cn = {"pending": "待发", "sent": "已发送", "cancelled": "已取消",
              "failed": "发送失败", "queued": "排队中"}
    for r in rows:
        due = int(r.get("due_ts") or 0)
        r["due"] = time.strftime("%m-%d %H:%M", time.localtime(due))
        r["status_cn"] = _st_cn.get(str(r.get("status") or ""), str(r.get("status") or ""))
        r["overdue"] = r.get("status") == "pending" and due < now
        r["late"] = f"{int((now - due) / 60)} 分钟" if r["overdue"] else ""
    return rows


def _ensure_group_reminders() -> None:
    with sqlite3.connect(DB_PATH, timeout=5) as c:
        c.execute("""CREATE TABLE IF NOT EXISTS group_reminders(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            chat_id TEXT NOT NULL,
            time_hm TEXT NOT NULL,
            text TEXT NOT NULL,
            enabled INTEGER DEFAULT 1,
            last_sent_day TEXT DEFAULT '',
            created_ts INTEGER NOT NULL)""")
        c.execute("CREATE INDEX IF NOT EXISTS idx_group_reminders_due ON group_reminders(enabled,time_hm)")
        c.commit()


def _allowed_group_chat(chat_id: str) -> str:
    cfg = load_config(os.path.join(ROOT, "config.yaml"))
    groups = ((cfg.get("wechat") or {}).get("groups") or {}).get("allow") or []
    allowed = {str(x.get("chatroom") or x.get("wxid") or "") for x in groups}
    cid = str(chat_id or "").strip()
    if not cid.endswith("@chatroom") or cid not in allowed:
        raise ValueError("只允许给配置里的群设置每日提醒")
    return cid


def api_group_reminders(chat_id: str = "") -> list[dict]:
    
    
    try:
        with closing(_db()) as _c:
            if not _c.execute("SELECT 1 FROM sqlite_master WHERE type='table' "
                              "AND name='group_reminders'").fetchone():
                return []
    except Exception:
        return []
    rows = _q("SELECT id,chat_id,time_hm,text,enabled,last_sent_day,created_ts"
              " FROM group_reminders "
              + ("WHERE chat_id=? " if chat_id else "")
              + "ORDER BY time_hm,id", ((str(chat_id),) if chat_id else ()))
    for r in rows:
        r["last_sent_day"] = str(r.get("last_sent_day") or "")
    return rows


def init_group_reminders() -> dict:
    """显式初始化群提醒表（POST 专用，幂等）。"""
    _ensure_group_reminders()
    return {"ok": True}


def add_group_reminder(chat_id: str, time_hm: str, text: str) -> dict:
    cid = _allowed_group_chat(chat_id)
    hm = str(time_hm or "").strip()
    if not re.match(r"^(?:[01]\d|2[0-3]):[0-5]\d$", hm):
        raise ValueError("时间格式必须是 HH:MM")
    t = str(text or "").strip()
    if not 1 <= len(t) <= 200:
        raise ValueError("提醒内容需 1–200 字")
    _ensure_group_reminders()
    with sqlite3.connect(DB_PATH, timeout=5) as c:
        cur = c.execute("INSERT INTO group_reminders(chat_id,time_hm,text,enabled,last_sent_day,created_ts)"
                        " VALUES(?,?,?,1,'',?)", (cid, hm, t, int(time.time())))
        c.commit()
        return {"ok": True, "id": cur.lastrowid}


def delete_group_reminder(rid) -> dict:
    _ensure_group_reminders()
    with sqlite3.connect(DB_PATH, timeout=5) as c:
        cur = c.execute("DELETE FROM group_reminders WHERE id=?", (int(rid),))
        c.commit()
        if cur.rowcount == 0:
            raise ValueError("没有这条群每日提醒")
    return {"ok": True}


def api_proactive(limit: int = 20) -> list[dict]:
    rows = _q("SELECT id,trigger,substr(content,1,200) content,sent_at,status FROM proactive_log "
              "ORDER BY id DESC LIMIT ?", (max(1, min(limit, 100)),))
    for r in rows:
        r["time"] = time.strftime("%m-%d %H:%M", time.localtime(int(r.get("sent_at") or 0)))
    return rows


def api_persona(profile: str = "") -> dict:
    from bridge import persona_core as _pc
    cfg = load_config(os.path.join(ROOT, "config.yaml"))
    p = (cfg.get("persona") or {})
    profile = profile or str(p.get("default_profile") or "")
    base = _pc.input_dir(profile)
    info = {}
    for name in ("persona.yaml",):
        fp = os.path.join(base, name)
        if os.path.exists(fp):
            try:
                d = yaml.safe_load(open(fp, encoding="utf-8")) or {}
                info = {
                    "name": (d.get("identity") or {}).get("name"),
                    "age": (d.get("identity") or {}).get("age"),
                    "description": (d.get("identity") or {}).get("description"),
                    "catchphrases": (d.get("language") or {}).get("catchphrases") or [],
                }
            except Exception:  
                pass
    
    pack = str(p.get("pack") or "private")
    try:
        build = _pc.build_dir(profile)
    except Exception:  
        build = p.get("build_dir") or os.path.join(
            ROOT, "private" if pack == "private" else "persona", "build")
        build = build if os.path.isabs(build) else os.path.join(ROOT, build)
    arts = []
    if os.path.isdir(build):
        for fn in sorted(os.listdir(build)):
            if fn.startswith("system.") and fn.endswith(".md"):
                fp = os.path.join(build, fn)
                arts.append({"file": fn, "chars": os.path.getsize(fp),
                             "time": time.strftime("%m-%d %H:%M", time.localtime(os.path.getmtime(fp)))})
    snaps = _q("SELECT id,ts,reason,source_count FROM memory_snapshots ORDER BY id DESC LIMIT 8")
    for s in snaps:
        s["time"] = time.strftime("%m-%d %H:%M", time.localtime(int(s.get("ts") or 0)))
    return {"profile": info, "profile_id": profile, "artifacts": arts, "snapshots": snaps,
            "pack": p.get("pack"), "engine": p.get("engine")}


def api_connections() -> dict:
    cfg = load_config(os.path.join(ROOT, "config.yaml"))
    llm = cfg.get("llm") or {}
    ag = cfg.get("agent") or {}
    return {
        "llm": {"model": llm.get("model"), "base_url": llm.get("base_url"),
                "key": _mask_key(str(llm.get("api_key") or "")),
                "timeout": llm.get("timeout_seconds")},
        "agent": {"enabled": bool(ag.get("enabled")), "selected": ag.get("selected") or "workbuddy",
                  "model": ag.get("model"), "max_concurrent": ag.get("max_concurrent"),
                  "timeout": ag.get("timeout_seconds")},
        "wechat": {"contacts": _contacts(cfg),
                   "reader": (cfg.get("reader") or {}).get("engine")},
        "research": cfg.get("research") or {"enabled": False},
    }


def api_settings() -> dict:
    cfg = load_config(os.path.join(ROOT, "config.yaml"))
    sec = cfg.get("security") or {}
    return {
        "paused": bool(_read_json(STATE_PATH, {}).get("paused")),
        "proactive": bool((cfg.get("proactive") or {}).get("enabled")),
        "dry_run": bool((cfg.get("sender") or {}).get("dry_run")),
        
        "confirm_phrase_set": bool(sec.get("confirm_phrase_hash") or sec.get("confirm_phrase")),
    }


_WEAK_PHRASES = {"projecta", "确认", "执行", "ok", "好", "是的", "确定", "12345678"}


def _validate_phrase(p: str) -> str:
    """返回错误信息；空字符串表示通过。"""
    if not (8 <= len(p) <= 40):
        return "执行词长度需 8–40 个字符"
    if p.lower() in _WEAK_PHRASES:
        return "这个词太弱，换一个"
    if "projectatask" in p.lower() or "执行任务" in p:
        return "执行词不能包含任务前缀"
    kinds = sum(bool(re.search(pat, p)) for pat in (r"[\u4e00-\u9fff]", r"[A-Za-z]", r"[0-9]"))
    if kinds < 2:
        return "至少包含中文 / 字母 / 数字中的两类"
    return ""


def set_setting(key: str, value) -> dict:
    if key == "paused":
        value = schema.coerce_bool(value)
        d = _read_json(STATE_PATH, {"paused": False, "debug": False})
        d["paused"] = value
        _atomic_write(STATE_PATH, json.dumps(d, ensure_ascii=False, indent=2))
        return {"ok": True, "key": key, "value": value}
    if key in ("proactive", "dry_run"):
        value = schema.coerce_bool(value)
        
        d = _override()
        if key == "proactive":
            d.setdefault("proactive", {})["enabled"] = value
        else:
            d.setdefault("sender", {})["dry_run"] = value
        _atomic_write(OVERRIDE, yaml.safe_dump(d, allow_unicode=True, sort_keys=False))
        return {"ok": True, "key": key, "value": value}
    if key == "confirm_phrase":
        phrase = str(value or "").strip()
        err = _validate_phrase(phrase)
        if err:
            raise ValueError(err)
        salt = secrets.token_hex(16)
        digest = hashlib.pbkdf2_hmac("sha256", phrase.encode("utf-8"),
                                     bytes.fromhex(salt), 120_000).hex()
        d = _override()
        sec = d.setdefault("security", {})
        sec["confirm_phrase"] = ""          
        sec["confirm_phrase_hash"] = digest
        sec["confirm_phrase_salt"] = salt
        _atomic_write(OVERRIDE, yaml.safe_dump(d, allow_unicode=True, sort_keys=False))
        
        pending = os.path.join(DATA, "pending_task.json")
        if os.path.exists(pending):
            try:
                os.remove(pending)
            except OSError:
                pass
        return {"ok": True, "key": key, "value": "已设置"}
    raise ValueError("不允许的设置项")



def _override() -> dict:
    """读 config.override.yaml。

    ★ v4.0.2（审核 P1-15）：解析失败**必须抛错**，不能返回 {}——
      否则下一次保存会以空配置为基底写回，把用户所有设置覆盖掉。
    """
    if not os.path.exists(OVERRIDE):
        return {}
    try:
        d = yaml.safe_load(open(OVERRIDE, encoding="utf-8"))
    except Exception as e:  
        raise ValueError(f"config.override.yaml 解析失败，已拒绝写入以免覆盖：{e}") from e
    if d is None:
        return {}
    if not isinstance(d, dict):
        raise ValueError("config.override.yaml 不是键值结构，已拒绝写入")
    return d


def api_config() -> dict:
    cfg = load_config(os.path.join(ROOT, "config.yaml"))
    fields = []
    for f in schema.FIELDS:
        v = schema.get_path(cfg, f["path"])
        if f["type"] == "secret":
            v = "已配置" if v else ""
        fields.append({**f, "value": v})
    return {"groups": schema.GROUPS, "fields": fields}






_INTAKE_KEYS = ("key", "label", "question", "required")
_FOLLOW_KEYS = ("name", "base_field", "offset_hours", "template")


def api_business_rules() -> dict:
    """读取商家结构化规则（含 config.yaml 与 override 合并后的真实生效值）。"""
    cfg = load_config(os.path.join(ROOT, "config.yaml"))
    biz = cfg.get("business") or {}
    return {
        "intake": list((biz.get("intake") or {}).get("fields") or []),
        "followups": list(biz.get("followups") or []),
        "field_labels": dict(biz.get("field_labels") or {}),
        "default_scope": str(biz.get("default_scope") or ""),
    }


def _validate_rule_rows(rows, kind: str) -> list[dict]:
    if not isinstance(rows, list):
        raise ValueError(f"{kind} 必须是列表")
    if len(rows) > 50:
        raise ValueError(f"{kind} 最多 50 条")
    out = []
    for i, r in enumerate(rows, 1):
        if not isinstance(r, dict):
            raise ValueError(f"{kind} 第 {i} 条不是对象")
        if kind == "intake":
            k = str(r.get("key") or "").strip()
            if not k:
                raise ValueError(f"资料字段第 {i} 条缺 key（字段名）")
            label = str(r.get("label") or k)[:40]
            
            out.append({"key": k[:40], "label": label,
                        "question": str(r.get("question") or f"请补充{label}")[:80],
                        "required": bool(r.get("required", True))})
        else:
            name = str(r.get("name") or "").strip()
            base = str(r.get("base_field") or "").strip()
            if not name or not base:
                raise ValueError(f"跟进规则第 {i} 条缺 name 或 base_field")
            try:
                off = int(r.get("offset_hours") or 0)
            except (TypeError, ValueError):
                raise ValueError(f"跟进规则第 {i} 条 offset_hours 不是整数") from None
            if not -168 <= off <= 168:
                raise ValueError(f"跟进规则第 {i} 条 offset_hours 需在 -168~168")
            out.append({"name": name[:40], "base_field": base[:40],
                        "offset_hours": off,
                        "template": str(r.get("template") or "")[:300]})
    return out


def save_business_rules(data: dict) -> dict:
    """保存资料收集字段 / 跟进规则。只写这两个白名单键，不动其他配置。"""
    kind = str(data.get("kind") or "").strip()
    if kind not in ("intake", "followups"):
        raise ValueError("kind 只能是 intake 或 followups")
    rows = _validate_rule_rows(data.get("rows"), kind)
    d = _override()
    biz = d.get("business")
    if not isinstance(biz, dict):
        biz = {}
        d["business"] = biz
    if kind == "intake":
        it = biz.get("intake")
        if not isinstance(it, dict):
            it = {}
            biz["intake"] = it
        it["fields"] = rows
    else:
        biz["followups"] = rows
    _atomic_write(OVERRIDE, yaml.safe_dump(d, allow_unicode=True, sort_keys=False))
    return {"ok": True, "kind": kind, "count": len(rows), "restart": True}


def api_groups() -> dict:
    """群白名单只读视图（v4.8.0 起可编辑）。"""
    cfg = load_config(os.path.join(ROOT, "config.yaml"))
    return {"enabled": bool((cfg.get("wechat", {}).get("groups") or {}).get("enabled")),
            "allow": list((cfg.get("wechat", {}).get("groups") or {}).get("allow") or [])}


def save_groups(data: dict) -> dict:
    """保存群白名单；逐项校验，禁止把非白名单结构写进去。"""
    rows = data.get("allow")
    if not isinstance(rows, list):
        raise ValueError("allow 必须是列表")
    if len(rows) > 30:
        raise ValueError("群白名单最多 30 个")
    out = []
    for i, g in enumerate(rows, 1):
        if not isinstance(g, dict):
            raise ValueError(f"第 {i} 个群不是对象")
        cr = str(g.get("chatroom") or "").strip()
        if not cr:
            raise ValueError(f"第 {i} 个群缺 chatroom")
        names = g.get("mention_names") or []
        if not isinstance(names, list):
            raise ValueError(f"第 {i} 个群 mention_names 必须是列表")
        mode = str(g.get("reply_mode") or "mention_only").strip()
        if mode not in ("mention_only", "keywords", "auto"):
            raise ValueError(f"第 {i} 个群 reply_mode 不合法")
        try:
            lim = int(g.get("max_replies_per_hour") or 10)
        except (TypeError, ValueError):
            raise ValueError(f"第 {i} 个群每小时上限不是整数") from None
        if not 1 <= lim <= 60:
            raise ValueError(f"第 {i} 个群每小时上限需 1~60")
        
        kind = str(g.get("kind") or "chat").strip().lower()
        if kind not in ("chat", "business"):
            raise ValueError(f"第 {i} 个群 kind 只能是 chat / business")
        item = {"chatroom": cr[:80], "name": str(g.get("name") or cr)[:40],
                "mention_names": [str(x)[:40] for x in names][:10],
                "reply_mode": mode, "max_replies_per_hour": lim,
                "owner_name": str(g.get("owner_name") or "")[:40],
                "owner_public": [str(x)[:60] for x in (g.get("owner_public") or [])][:10]}
        if kind == "business":
            item["kind"] = "business"
            _bs = str(g.get("business_scope") or "").strip()[:60]
            if _bs:
                item["business_scope"] = _bs
        if isinstance(g.get("keywords"), list):
            item["keywords"] = [str(x)[:40] for x in g["keywords"]][:20]
        out.append(item)
    d = _override()
    wx = d.get("wechat")
    if not isinstance(wx, dict):
        wx = {}
        d["wechat"] = wx
    gr = wx.get("groups")
    if not isinstance(gr, dict):
        gr = {}
        wx["groups"] = gr
    gr["allow"] = out
    if "enabled" in data:
        gr["enabled"] = bool(data["enabled"])
    _atomic_write(OVERRIDE, yaml.safe_dump(d, allow_unicode=True, sort_keys=False))
    return {"ok": True, "count": len(out), "restart": True}


def _host_of(url: str) -> str:
    import urllib.parse
    try:
        return (urllib.parse.urlsplit(str(url or "")).hostname or "").lower()
    except Exception:  
        return ""


def _current_base_url() -> str:
    try:
        return str((load_config(os.path.join(ROOT, "config.yaml")).get("llm") or {})
                   .get("base_url") or "")
    except Exception:  
        return ""


def _validate_base_url(url: str) -> str:
    """校验 llm.base_url，返回空串表示通过。

    ★ v4.0.2（审核 P1-16）：原实现白名单键直接写，可把 base_url 指向任意地址，
      配合已存的 api_key 形成"把密钥送到我的服务器"。规则：
        ① 只允许 http/https；
        ② http 只允许指向本机/内网（供本地模型），公网一律要求 https；
        ③ 禁止在 URL 里带用户名密码。
    说明：审核原文建议"私网也拒绝"，但本项目要支持本机 Ollama 这类本地模型，
    因此对私网 http 放行并给出提示——这是有意偏离，已写入 CHANGELOG。
    """
    import ipaddress
    import urllib.parse
    s = str(url or "").strip()
    if not s:
        return ""
    try:
        p = urllib.parse.urlsplit(s)
    except Exception:  
        return "地址无法解析"
    if (p.scheme or "").lower() not in ("http", "https"):
        return "只允许 http/https"
    if p.username or p.password:
        return "地址里不能带用户名密码"
    host = (p.hostname or "").strip().lower()
    if not host:
        return "缺少主机名"
    if (p.scheme or "").lower() == "https":
        return ""
    try:
        ip = ipaddress.ip_address(host)
        if ip.is_loopback or ip.is_private:
            return ""
    except ValueError:
        if host in ("localhost", "localhost.localdomain") or host.endswith(".local"):
            return ""
    return "公网地址必须用 https（本机/内网可用 http）"


def save_config(path: str, value) -> dict:
    f = schema.BY_PATH.get(path)
    if not f:
        raise ValueError("不允许修改这个配置项")
    if f["type"] == "secret" and not str(value or "").strip():
        return {"ok": True, "path": path, "value": "未修改", "restart": False}
    
    
    try:
        val = schema.coerce(f, value)
    except ValueError as _ce:
        raise ValueError(f"{f.get('label') or path}：{_ce}") from None
    _key_cleared = False
    if path == "llm.base_url":
        err = _validate_base_url(str(val or ""))
        if err:
            raise ValueError(f"base_url 不合规：{err}")
        
        _old_host = _host_of(_current_base_url())
        _new_host = _host_of(str(val or ""))
        _bound = _host_of(str((_override().get("llm") or {}).get("api_key_host") or ""))
        if _new_host != (_bound or _old_host):
            _cleared = False
            secret_path = os.path.join(ROOT, "config.secret.yaml")
            if os.path.exists(secret_path):
                
                try:
                    _raw_secret = open(secret_path, encoding="utf-8").read()
                    _sd = yaml.safe_load(_raw_secret)
                except Exception as exc:  
                    raise ValueError("密钥文件解析失败，拒绝修改：%s" % type(exc).__name__) from exc
                if _sd is None:
                    _sd = {}
                if not isinstance(_sd, dict):
                    raise ValueError("密钥文件根类型错误，拒绝修改")
                if ((_sd.get("llm") or {}).get("api_key") or ""):
                    schema.set_path(_sd, "llm.api_key", "")
                    _atomic_write(secret_path,
                                  yaml.safe_dump(_sd, allow_unicode=True, sort_keys=False))
                    _cleared = True
            _ov = _override()
            schema.set_path(_ov, "llm.api_key_host", _new_host)
            _atomic_write(OVERRIDE, yaml.safe_dump(_ov, allow_unicode=True, sort_keys=False))
            
            if _cleared:
                _key_cleared = True

    if path == "llm.api_key":
        
        _ov = _override()
        schema.set_path(_ov, "llm.api_key_host", _host_of(_current_base_url()))
        _atomic_write(OVERRIDE, yaml.safe_dump(_ov, allow_unicode=True, sort_keys=False))
    if path == "llm.api_key":
        secret_path = os.path.join(ROOT, "config.secret.yaml")
        d = {}
        if os.path.exists(secret_path):
            
            try:
                d = yaml.safe_load(open(secret_path, encoding="utf-8")) or {}
            except Exception as exc:  
                raise ValueError("密钥文件解析失败，拒绝写入：%s" % type(exc).__name__) from exc
            if not isinstance(d, dict):
                raise ValueError("密钥文件根类型错误，拒绝写入")
        schema.set_path(d, "llm.api_key", val)
        _atomic_write(secret_path, yaml.safe_dump(d, allow_unicode=True, sort_keys=False))
        try:
            os.chmod(secret_path, 0o600)
        except Exception:  
            pass
        return {"ok": True, "path": path, "value": "已更新", "restart": True}
    d = _override()
    schema.set_path(d, path, val)
    _atomic_write(OVERRIDE, yaml.safe_dump(d, allow_unicode=True, sort_keys=False))
    res = {"ok": True, "path": path, "value": val, "restart": bool(f.get("restart", True))}
    if _key_cleared:
        res["key_cleared"] = True
        res["warning"] = "base_url 主机已变更，原 API Key 已清空；请重新填写 Key"
    return res


def api_v4(profile: str = "") -> dict:
    """V4 记忆装配状态（引擎/模式/预算/历史源）。"""
    from bridge import persona_v4 as v4
    cfg = load_config(os.path.join(ROOT, "config.yaml"))
    p = cfg.get("persona") or {}
    prof = profile or str(p.get("default_profile") or "")
    st = v4.status(prof)
    out = []
    for c in _contacts(cfg):
        cid = str(c.get("wxid") or "")
        out.append({"wxid": cid, "name": c.get("name") or cid,
                    "mode_type": c.get("mode_type") or "chat",
                    "memory_mode": v4.memory_mode(cid, mode_type=c.get("mode_type") or "chat"),
                    "override": str(c.get("v4_memory_mode") or "")})
    st["contacts"] = out
    st["profile"] = prof
    try:
        _st = _store()
        st["recent_judge"] = [dict(r) for r in _st.conn.execute(
            "SELECT ts,detail FROM audit WHERE action='v4_judge' ORDER BY id DESC LIMIT 5").fetchall()]
    except Exception:  
        st["recent_judge"] = []
    try:
        from bridge import persona_v4_store as _v4s
        st["ledger"] = _v4s.counts_all(_store(), prof)
    except Exception:  
        st["ledger"] = {}
    try:
        _sh = v4.shadow_stats(5)
        st["shadow_count"] = int(_sh.get("count") or 0)
        st["shadow_file"] = _sh.get("file") or ""
        st["shadow_recent"] = _sh.get("rows") or []
    except Exception:  
        st["shadow_recent"] = []
    
    
    
    try:
        from bridge import persona_core as _pc_disp
        st["engine"] = vc = _pc_disp.engine("")
    except Exception:  
        st["engine"] = vc = str(p.get("engine") or "legacy")
    st["engine_overrides"] = dict(p.get("engine_overrides") or {})
    st["v3_available"] = True
    st["budget_fields"] = schema.V4_BUDGETS
    
    try:
        from bridge import persona_core as _pc_bind
        st["bindings"] = _pc_bind.binding_report(cfg, store=None, log=False)
    except Exception as exc:  
        st["bindings"] = {"ok": False, "error": type(exc).__name__, "invalid": [], "entries": []}
    
    try:
        from bridge import shared_memory as _sm
        st["daily_memory"] = _sm.daily_status(_store(), "", cfg=cfg) if os.path.isfile(DB_PATH) else {
            "enabled": False, "status": "disabled", "label": "未启用", "shared": {}, "chats": {}}
    except Exception as exc:  
        st["daily_memory"] = {"enabled": False, "status": "unavailable", "label": "不可用",
                              "error": type(exc).__name__, "shared": {}, "chats": {}}
    return st


def api_v4_core(profile: str = "") -> dict:
    """读取已保存的 V4 核心和账本，不初始化或升级 schema。"""
    from bridge import persona_v4 as v4
    c = load_config(os.path.join(ROOT, "config.yaml"))
    prof = profile or str((c.get("persona") or {}).get("default_profile") or "")
    active = {}
    versions = []
    counts = {"core_versions": 0, "character_events": 0, "conversation_events": 0}
    if os.path.isfile(DB_PATH):
        with closing(_db()) as conn:
            conn.execute("BEGIN")
            tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if "character_core" in tables:
                versions = [{"version": int(r["version"]), "hash": str(r["hash"] or ""),
                             "time": int(r["time"] or 0)} for r in conn.execute(
                    "SELECT version,core_hash AS hash,created_at AS time FROM character_core "
                    "WHERE profile=? ORDER BY version", (prof,))]
                counts["core_versions"] = len(versions)
            if "state_kv" in tables:
                row = conn.execute("SELECT value FROM state_kv WHERE key=?",
                                   ("v4:core:active:" + prof,)).fetchone()
                if row:
                    try:
                        active = json.loads(row[0] or "{}")
                    except (ValueError, TypeError):
                        pass
            if "character_events" in tables:
                counts["character_events"] = conn.execute(
                    "SELECT COUNT(*) FROM character_events WHERE profile=?", (prof,)).fetchone()[0]
            if "conversation_events" in tables:
                counts["conversation_events"] = conn.execute(
                    "SELECT COUNT(*) FROM conversation_events WHERE profile=? AND chat_id=''",
                    (prof,)).fetchone()[0]
    current = versions[-1] if versions else {}
    if isinstance(active, dict) and active.get("version"):
        current = next((row for row in versions if row["version"] == active["version"]), current)
    core = {"profile": prof, "version": current.get("version", 0),
            "hash": current.get("hash", ""), "changed": False}
    return {"ok": True, "core": core, "versions": versions, "world": v4.read_world(prof),
            "counts": counts, "docs": v4.status(prof).get("docs")}


def init_v4_core(profile: str = "") -> dict:
    """显式初始化 V4 文档（POST 专用，幂等）。"""
    from bridge import persona_v4_store as v4s
    c = load_config(os.path.join(ROOT, "config.yaml"))
    prof = profile or str((c.get("persona") or {}).get("default_profile") or "")
    st = _store()
    with closing(st.conn):
        core = v4s.core(st, prof)
        return {"ok": True, "seeded": v4s.seed_docs(st, prof), "version": core["version"]}


def api_v4_core_activate(profile: str, version: int) -> dict:
    from bridge import persona_v4_store as v4s
    c = load_config(os.path.join(ROOT, "config.yaml"))
    prof = profile or str((c.get("persona") or {}).get("default_profile") or "")
    r = v4s.activate_core(_store(), prof, int(version))
    r["profile"] = prof
    return r


def api_v4_export() -> dict:
    import subprocess
    out = os.path.join(ROOT, "data", f"v4_backup_{time.strftime('%Y%m%d_%H%M%S')}.json")
    r = subprocess.run([sys.executable, os.path.join(ROOT, "tools", "v4_migrate.py"),
                        "export", "--out", out], capture_output=True, text=True,
                       encoding="utf-8", errors="replace", timeout=120)
    if r.returncode != 0:
        raise ValueError((r.stderr or r.stdout or "导出失败")[-500:])
    return {"ok": True, "out": out, "bytes": os.path.getsize(out) if os.path.exists(out) else 0}


def api_v4_import(path: str, profile: str = "") -> dict:
    """导入 V4 备份，并**回读校验**（不信子进程自报的条数）。

    校验三件事：① 导入后能读到 Character Core；② 账本条数不减；
    ③ 自报导入条数 ≤ 账本实际总条数。任何一条不过即 ok=False 并列出问题。
    """
    import json as _json
    import subprocess
    from bridge import persona_v4_store as v4s
    p = str(path or "").strip()
    
    _root = os.path.realpath(ROOT)
    _rp = os.path.realpath(p)
    if not (_rp.startswith(os.path.join(_root, "backup") + os.sep)
            or _rp.startswith(os.path.join(_root, "dist") + os.sep)):
        raise ValueError("只能导入项目内 backup/ 或 dist/ 目录中的备份")
    if not os.path.isfile(p):
        raise ValueError("备份文件不存在")
    c = load_config(os.path.join(ROOT, "config.yaml"))
    prof = profile or str((c.get("persona") or {}).get("default_profile") or "")
    st = _store()

    def _snap() -> dict:
        core: dict = {}
        try:
            core = v4s.core(st, prof) or {}
        except Exception:  
            core = {}
        try:
            cnt = v4s.counts_all(st, prof) or {}
        except Exception:  
            cnt = {}
        return {"profile": prof,
                "core_version": int(core.get("version") or 0),
                "core_hash": str(core.get("hash") or ""),
                "core_versions": int(cnt.get("core_versions") or 0),
                "character_events": int(cnt.get("character_events") or 0),
                "conversation_events": int(cnt.get("conversation_events") or 0),
                "chat_count": int(cnt.get("chat_count") or 0)}

    before = _snap()
    r = subprocess.run([sys.executable, os.path.join(ROOT, "tools", "v4_migrate.py"),
                        "import", "--in", p, "--confirm", "IMPORT"],
                       capture_output=True, text=True, encoding="utf-8",
                       errors="replace", timeout=120)
    if r.returncode != 0:
        raise ValueError((r.stderr or r.stdout or "导入失败")[-500:])
    out = (r.stdout or "").strip()
    imported = 0
    try:
        imported = int((_json.loads(out.splitlines()[-1]) or {}).get("imported") or 0)
    except Exception:  
        imported = 0
    after = _snap()
    problems: list[str] = []
    if after["core_version"] <= 0 and after["core_versions"] <= 0:
        problems.append("导入后读不到 Character Core（备份可能不含核心，或 profile 不匹配）")
    if after["character_events"] < before["character_events"]:
        problems.append("角色账本条数变少：%d → %d"
                        % (before["character_events"], after["character_events"]))
    if after["conversation_events"] < before["conversation_events"]:
        problems.append("对话账本条数变少：%d → %d"
                        % (before["conversation_events"], after["conversation_events"]))
    _total = after["character_events"] + after["conversation_events"]
    if imported and _total <= 0:
        problems.append("自报导入 %d 条，但账本仍是空的（写入未生效）" % imported)
    if _total and _total < imported and after["chat_count"] <= 0:
        problems.append("导入 %d 条但没有任何会话归属（chat_id 缺失）" % imported)
    return {"ok": not problems, "imported": imported, "before": before,
            "after": after, "problems": problems, "out": out[-2000:]}





_ACTION_CN = {
    "send_file_failed": "文件发送失败",
    "send_failed": "发送失败",
    "media_error": "媒体处理失败",
    "input_error": "键鼠输入失败",
    "recv": "收到消息",
    "send": "已发送",
    "brain_error": "生成失败",
    "media_download": "媒体已下载",
    "group_media_cached": "群媒体已缓存",
    "memory_month_set": "月度记忆已写",
    "memory_events_append": "记忆事件追加",
    "chat_memory_update": "会话记忆更新",
    "sysmsg_skip": "系统消息跳过",
    "stop_word": "命中熔断词",
    "v4_budget": "上下文已削减",
    "v4_overflow": "上下文超限已拦截",
    "v4_correction": "更正已入账",
    "v4_ledger_fallback": "账本为空回退旧表",
    "v4_docs_dropped": "角色历史被临时剥离",
    "v4_judge": "保真裁判",
    "biz_silent": "商家关停已静默",
    "offline_promise_fixed": "到场承诺已改写",
}

_ERR_PATTERNS = (
    (("setforegroundwindow",), "窗口抢占焦点失败（微信可能被其他窗口挡住）"),
    (("内容类型不是图片", "application/octet-stream"), "收到的文件不是图片格式"),
    (("timeout", "timed out", "超时"), "操作超时"),
    (("no such file", "filenotfound"), "文件不存在"),
    (("拒绝访问", "access is denied", "permission"), "没有权限"),
    (("database is locked",), "数据库被占用"),
)


def _human_detail(detail: str, limit: int = 120) -> str:
    """把技术栈原文/原始 XML 换成一句人话；不认识的原样保留（截断）。"""
    s = str(detail or "")
    low = s.lower()
    for keys, cn in _ERR_PATTERNS:
        if any(k in low for k in keys):
            return cn
    if "<msg" in low or "<?xml" in low or "aeskey" in low:
        return "微信原始消息体（原文已归档，未在此展开）"
    if "traceback (most recent call last)" in low:
        return "内部异常（详细堆栈见日志）"
    return s[:limit]


def _cn_action(name: str) -> str:
    key = str(name or "").strip()
    return _ACTION_CN.get(key, key)


def api_cost(days: int = 30) -> dict:
    """成本 / 用量（★ v6.4.1 补齐：此前只有微信 debug 命令能看，控制台无入口）。"""
    from bridge import pricing
    d = max(1, min(int(days or 30), 365))
    s = pricing.summary(d)
    by = s.get("by_kind") or {}
    kinds = []
    names = {"chat": "聊天", "task": "后台任务"}
    for k, v in by.items():
        pro = int(v.get("prompt") or 0)
        cac = int(v.get("cached") or 0)
        kinds.append({"key": k, "name": names.get(k, k),
                      "calls": int(v.get("calls") or 0),
                      "prompt": pro, "cached": cac,
                      "miss": int(v.get("miss") or 0),
                      "completion": int(v.get("completion") or 0),
                      "hit_rate": (cac / pro) if pro else 0.0,
                      "cost": float(v.get("cost") or 0),
                      "cost_text": pricing.fmt(v.get("cost") or 0),
                      "avg_cost": (float(v.get("cost") or 0) / int(v.get("calls") or 1))
                      if v.get("calls") else 0.0})
    kinds.sort(key=lambda x: -x["cost"])
    return {"ok": True, "days": d, "rows": int(s.get("rows") or 0),
            "today_cost": float(s.get("today_cost") or 0),
            "today_text": pricing.fmt(s.get("today_cost") or 0),
            "total_cost": float(s.get("total_cost") or 0),
            "total_text": pricing.fmt(s.get("total_cost") or 0),
            "kinds": kinds}


def api_v4_bootstrap(data: dict) -> dict:
    """一键把 v4 的数据层跑起来：模板 / 索引 / canon 草稿。

    ★ v6.4.2：v4 的账本/canon/场景/索引此前"机制在但零使用"，用户装上后
    看到的是空页面。这里给一个显式入口，一次把该有的数据补上：
      · 场景模板：空库写 3 条通用骨架（不绑人物）
      · 记忆索引：把账本里未索引的事件补齐
      · canon 草稿：可选，调一次模型把 bio 抽成事件草稿（**不自动入账**）
    """
    from bridge import persona_v4_store as v4s
    st = _store()
    c = load_config(os.path.join(ROOT, "config.yaml"))
    prof = str(data.get("profile") or (c.get("persona") or {}).get("default_profile") or "")
    out = {"ok": True, "profile": prof}
    out["templates"] = v4s.ensure_default_scene_templates(st)
    try:
        out["index"] = v4s.index_events(st, prof)
    except Exception as e:  
        out["index"] = {"error": str(e)[:120]}
    try:
        out["docs"] = v4s.refresh_ledger_docs(st, prof)
    except Exception as e:  
        out["docs"] = {"error": str(e)[:120]}
    if bool(data.get("canon")):
        try:
            from tools import canon_extract as ce
            out["canon_draft"] = ce.extract(prof, c)
        except Exception as e:  
            out["canon_error"] = str(e)[:200]
    out["counts"] = v4s.counts_all(st, prof)
    return out


def api_v4_world(profile: str = "") -> dict:
    from bridge import persona_v4 as v4
    c = load_config(os.path.join(ROOT, "config.yaml"))
    prof = profile or str((c.get("persona") or {}).get("default_profile") or "")
    return {"ok": True, "profile": prof, "world": v4.read_world(prof)}


def save_v4_world(data: dict) -> dict:
    from bridge import persona_core as pc
    c = load_config(os.path.join(ROOT, "config.yaml"))
    prof = str(data.get("profile") or (c.get("persona") or {}).get("default_profile") or "")
    w = data.get("world")
    if not isinstance(w, dict):
        raise ValueError("world 必须是对象")
    import yaml
    p = os.path.join(pc.input_dir(prof), "world.yaml")
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "w", encoding="utf-8") as f:
        yaml.safe_dump(w, f, allow_unicode=True, sort_keys=False, width=200)
    return {"ok": True, "profile": prof, "path": p}


def api_v4_compile(profile: str = "") -> dict:
    import subprocess
    c = load_config(os.path.join(ROOT, "config.yaml"))
    prof = profile or str((c.get("persona") or {}).get("default_profile") or "")
    try:
        r = subprocess.run([sys.executable, os.path.join(ROOT, "tools", "persona_v4_compile.py"),
                            "--profile", prof], capture_output=True, text=True,
                           encoding="utf-8", errors="replace", timeout=120)
        if r.returncode != 0:
            raise ValueError((r.stderr or r.stdout or "编译失败")[-500:])
        out = (r.stdout or "").strip().splitlines()[-1] if r.stdout else ""
        return {"ok": True, "profile": prof, "out": out}
    except Exception as e:  
        raise ValueError(f"V4 编译失败：{e}") from None


def _canon_profile_path(profile: str, *, must_exist: bool = False) -> tuple[str, str]:
    """校验 profile 白名单与 canon 路径 containment（F-097）。

    profile 只能是配置 `persona.profiles` 中登记的键；路径 resolve 后必须落在
    ROOT/private/profiles/<profile> 之下。校验在子进程/文件访问前完成。
    """
    import re
    from pathlib import Path as _Path
    c = load_config(os.path.join(ROOT, "config.yaml"))
    persona_cfg = c.get("persona") or {}
    profiles = persona_cfg.get("profiles") or {}
    if isinstance(profiles, dict):
        allowed = {str(k) for k in profiles}
    elif isinstance(profiles, list):
        allowed = {str(x.get("id") or x.get("key") or "") for x in profiles if isinstance(x, dict)}
    else:
        allowed = set()
    prof = str(profile or persona_cfg.get("default_profile") or "").strip()
    if not prof or prof not in allowed:
        raise ValueError("profile 不在配置白名单中")
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,80}", prof):
        raise ValueError("profile 格式非法")
    base = (_Path(ROOT) / "private" / "profiles").resolve()
    target_dir = (base / prof).resolve()
    if target_dir.parent != base:
        raise ValueError("profile 路径越界")
    draft = (target_dir / "canon_draft.yaml").resolve()
    if draft.parent != target_dir:
        raise ValueError("canon 草稿路径越界")
    if must_exist and not draft.is_file():
        raise ValueError("canon 草稿不存在")
    return prof, str(draft)


def api_v4_canon(profile: str = "") -> dict:
    """从 bio/memory/timeline 抽取 canon 草稿（人工确认后才可入账本）。"""
    import subprocess
    prof, out = _canon_profile_path(profile, must_exist=False)
    try:
        r = subprocess.run([sys.executable, os.path.join(ROOT, "tools", "canon_extract.py"),
                            "--profile", prof, "--out", out],
                           capture_output=True, text=True, encoding="utf-8",
                           errors="replace", timeout=300)
        if r.returncode != 0:
            raise ValueError((r.stderr or r.stdout or "抽取失败")[-500:])
        return {"ok": True, "profile": prof, "out": out,
                "chars": os.path.getsize(out) if os.path.exists(out) else 0}
    except Exception as e:  
        raise ValueError(f"canon 抽取失败：{e}") from None


def api_v4_canon_apply(profile: str = "") -> dict:
    from bridge import persona_v4_store as v4s
    prof, path = _canon_profile_path(profile, must_exist=True)
    return v4s.import_canon(_store(), prof, path)


def _store_readonly():
    from bridge.store import Store
    return Store(DB_PATH, readonly=True)


def _v4_ledger_read(conn, prof: str, chat_id: str, scope: str) -> tuple[dict, list[dict]]:
    """只读查询账本计数与最近事件；缺表按空返回，不建表不迁移。"""
    tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    counts = {"core_versions": 0, "character_events": 0, "conversation_events": 0}
    recent: list[dict] = []
    if "character_core" in tables:
        counts["core_versions"] = int(conn.execute(
            "SELECT COUNT(*) FROM character_core WHERE profile=?", (prof,)).fetchone()[0] or 0)
    if "character_events" in tables:
        counts["character_events"] = int(conn.execute(
            "SELECT COUNT(*) FROM character_events WHERE profile=?", (prof,)).fetchone()[0] or 0)
    if "conversation_events" in tables:
        counts["conversation_events"] = int(conn.execute(
            "SELECT COUNT(*) FROM conversation_events WHERE profile=? AND chat_id=?",
            (prof, chat_id)).fetchone()[0] or 0)
        if chat_id != "chat":
            recent = [dict(r) for r in conn.execute(
                "SELECT id,ts,role AS kind,scope AS title,msg_key AS source FROM conversation_events"
                " WHERE profile=? AND chat_id=? AND scope=? ORDER BY ts DESC LIMIT ?",
                (prof, chat_id, scope, 20))]
    if chat_id == "chat" and "character_events" in tables:
        recent = [dict(r) for r in conn.execute(
            "SELECT id,ts,kind,title,source FROM character_events WHERE profile=?"
            " ORDER BY id DESC LIMIT ?", (prof, 20))]
    return counts, recent


def api_v4_ledger(chat_id: str, profile: str = "", scope: str = "") -> dict:
    """只读回读某会话的对话账本（不建库、不迁移、不 sync/reconcile）。

    ★ v6.5.2（P0-01）：按当前配置解析真实 scope。
    ★ F-008：GET 只读；同步与校正由 POST /api/v4/ledger/sync 显式完成。
    """
    from bridge import persona_v4_store as v4s
    from bridge import persona_core as pc
    c = load_config(os.path.join(ROOT, "config.yaml"))
    prof = profile or pc.profile_for(chat_id)
    counts: dict = {"core_versions": 0, "character_events": 0, "conversation_events": 0}
    recent: list[dict] = []
    st = None
    try:
        if os.path.isfile(DB_PATH):
            st = _store_readonly()
            real_scope = str(scope or "").strip() or v4s.resolve_scope(st, chat_id, c)
            counts, recent = _v4_ledger_read(st.conn, prof, chat_id, real_scope)
        else:
            real_scope = str(scope or "").strip() or v4s.resolve_scope(None, chat_id, c)
    finally:
        if st is not None:
            st.conn.close()
    return {"ok": True, "chat_id": chat_id, "profile": prof, "scope": real_scope,
            "counts": counts, "recent": recent}


def sync_v4_ledger(chat_id: str, profile: str = "", scope: str = "") -> dict:
    """显式同步并校正会话账本（POST 专用）。"""
    from bridge import persona_v4_store as v4s
    from bridge import persona_core as pc
    c = load_config(os.path.join(ROOT, "config.yaml"))
    prof = profile or pc.profile_for(chat_id)
    st = _store()
    real_scope = str(scope or "").strip() or v4s.resolve_scope(st, chat_id, c)
    n = v4s.sync_chat(st, prof, chat_id, 20000, scope=real_scope, assign_unknown=True)
    rec = v4s.reconcile_chat(st, prof, chat_id)
    return {"ok": True, "chat_id": chat_id, "profile": prof, "scope": real_scope,
            "synced": n, "reconcile": rec}


def api_v4_core_diff(profile: str, v1: int, v2: int) -> dict:
    from bridge import persona_v4_store as v4s
    c = load_config(os.path.join(ROOT, "config.yaml"))
    prof = profile or str((c.get("persona") or {}).get("default_profile") or "")
    return {"ok": True, "diff": v4s.core_diff(_store(), prof, int(v1), int(v2))}


def api_v4_scene(chat_id: str) -> dict:
    from bridge import persona_v4_store as v4s
    return {"ok": True, "chat_id": chat_id, "scene": v4s.get_scene(_store(), chat_id)}


def save_v4_scene(data: dict) -> dict:
    from bridge import persona_v4_store as v4s
    cid = str(data.get("chat_id") or "").strip()
    if not cid:
        raise ValueError("缺少 chat_id")
    out = v4s.set_scene(_store(), cid, data.get("scene") if isinstance(data.get("scene"), dict) else data)
    return {"ok": True, "chat_id": cid, "scene": out}



def api_v4_scene_templates() -> dict:
    from bridge import persona_v4_store as v4s
    return {"ok": True, "templates": v4s.list_scene_templates(_store())}


def save_v4_scene_template(data: dict) -> dict:
    from bridge import persona_v4_store as v4s
    name = str(data.get("name") or "").strip()
    tpl = data.get("template") if isinstance(data.get("template"), dict) else data
    out = v4s.save_scene_template(_store(), name, tpl)
    return {"ok": True, "template": out,
            "templates": v4s.list_scene_templates(_store())}


def delete_v4_scene_template(data: dict) -> dict:
    from bridge import persona_v4_store as v4s
    name = str(data.get("name") or "").strip()
    if not name:
        raise ValueError("缺少模板名")
    gone = v4s.delete_scene_template(_store(), name)
    return {"ok": True, "deleted": gone,
            "templates": v4s.list_scene_templates(_store())}


def apply_v4_scene_template(data: dict) -> dict:
    """把模板套到某会话；返回套用后的场景（工作台立即回显）。"""
    from bridge import persona_v4_store as v4s
    cid = str(data.get("chat_id") or "").strip()
    name = str(data.get("name") or "").strip()
    if not cid:
        raise ValueError("缺少 chat_id")
    if not name:
        raise ValueError("缺少模板名")
    out = v4s.apply_scene_template(_store(), cid, name,
                                   reset=bool(data.get("reset", True)))
    return {"ok": True, "chat_id": cid, "scene": out}


def save_v4(data: dict) -> dict:
    """保存 V4 引擎/记忆模式/预算。v3 始终可切回。"""
    
    
    engine = str(data.get("engine") or "").strip().lower()
    if engine and engine not in ("v3", "v4", "legacy"):
        raise ValueError("引擎只能是 v3 / v4 / legacy")
    mode = str(data.get("memory_mode") or "").strip().lower()
    if mode and mode not in ("full", "compact"):
        raise ValueError("记忆模式只能是 full / compact")
    
    budget_data = dict(data)
    for key, alias in (("persona_history_max_chars", "full_docs_chars"),
                       ("chat_full_max_chars", "full_history_chars")):
        if key not in budget_data and alias in budget_data:
            budget_data[key] = budget_data[alias]
    budget = schema.v4_budget_values(budget_data)
    d = _override()
    if engine:
        d.setdefault("persona", {})["engine"] = engine
    
    if "engine_overrides" in data:
        raw = data["engine_overrides"]
        if not isinstance(raw, dict):
            raise ValueError("engine_overrides 必须是 {chat_id: v3|v4} 对象")
        clean = {}
        for k, v in raw.items():
            kk = str(k or "").strip()
            vv = str(v or "").strip().lower()
            if not kk:
                continue
            if vv not in ("v3", "v4", "legacy"):
                raise ValueError(f"engine_overrides[{kk}] 只能是 v3 / v4 / legacy")
            clean[kk] = vv
        d.setdefault("persona", {})["engine_overrides"] = clean
    v = d.setdefault("v4", {})
    if mode:
        v["memory_mode"] = mode
    if data.get("judge_enabled") is not None:
        v["judge_enabled"] = schema.coerce_bool(data.get("judge_enabled"))
    if data.get("judge_mode") is not None:
        x = str(data.get("judge_mode") or "").strip().lower()
        if x not in ("audit", "rewrite"):
            raise ValueError("judge_mode 只能是 audit / rewrite")
        v["judge_mode"] = x
    for k in ("group_persona_mode", "business_persona_mode"):
        if data.get(k) is not None:
            x = str(data.get(k) or "").strip().lower()
            if x not in ("public", "full"):
                raise ValueError(f"{k} 只能是 public / full")
            v[k] = x
    for k in ("group_memory_mode", "business_memory_mode"):
        if data.get(k) is not None:
            x = str(data.get(k) or "").strip().lower()
            if x not in ("full", "compact"):
                raise ValueError(f"{k} 只能是 full / compact")
            v[k] = x
    
    if data.get("shadow_enabled") is not None:
        v["shadow_enabled"] = schema.coerce_bool(data.get("shadow_enabled"))
    if data.get("shadow_chats") is not None:
        v["shadow_chats"] = str(data.get("shadow_chats") or "").strip()[:600]
    if data.get("shadow_max_turns") is not None:
        try:
            v["shadow_max_turns"] = max(0, min(10000, int(data["shadow_max_turns"])))
        except (TypeError, ValueError):
            raise ValueError("shadow_max_turns 需要整数")
    v.update(budget)
    from bridge import persona_v4 as _v4
    limit = _v4.input_limit_chars()
    if limit:
        current = _v4._cfg()
        persona_key = "persona_history_max_chars"
        persona_chars = budget.get(persona_key, current[persona_key])
        errors = {}
        for key in ("chat_full_max_chars", "chat_memory_chars"):
            if persona_chars + budget.get(key, current[key]) > limit:
                errors[key] = f"与人格历史合计不能超过模型输入上限 {limit:,} 字。"
        if errors:
            errors[persona_key] = f"与所标记的聊天预算合计不能超过 {limit:,} 字。"
            raise schema.V4BudgetError(errors)
    _atomic_write(OVERRIDE, yaml.safe_dump(d, allow_unicode=True, sort_keys=False))
    _signal_reload()
    try:
        from bridge import persona_core as _pc
        _pc.reload()
    except Exception:  
        pass
    applied = {k: v[k] for k in (*schema.V4_BUDGETS, "shadow_max_turns") if k in v}
    return {"ok": True, "engine": engine, "memory_mode": mode or v.get("memory_mode"),
            "shadow_enabled": bool(v.get("shadow_enabled")),
            "applied": applied, "clamped": []}


def api_v4_shadow(limit: int = 100) -> dict:
    """影子对比记录（只读）：条数 + 最近 N 条。"""
    from bridge import persona_v4 as v4
    d = v4.shadow_stats(int(limit or 100))
    return {"ok": True, **d}


def api_personas() -> dict:
    from bridge import persona_core as pc
    cfg = load_config(os.path.join(ROOT, "config.yaml"))
    p = cfg.get("persona") or {}
    out = []
    for name, meta in (p.get("profiles") or {}).items():
        out.append({"id": name, "label": (meta.get("label") or name),
                    "status": meta.get("status") or "active",
                    "allowed_chats": list(meta.get("allowed_chats") or [])})
    bind = p.get("bindings") or {}
    objects = []
    try:
        for c in _contacts(cfg):
            cid = str(c.get("wxid") or "")
            objects.append({"id": cid, "name": c.get("name") or cid, "kind": "私聊",
                            "profile": pc.profile_for(cid),
                            "bound": str(bind.get(cid) or "")})
        for g in (((cfg.get("wechat") or {}).get("groups") or {}).get("allow") or []):
            cid = str(g.get("chatroom") or g.get("wxid") or "")
            if cid:
                objects.append({"id": cid, "name": g.get("name") or cid, "kind": "群聊",
                                "profile": pc.profile_for(cid),
                                "bound": str(bind.get(cid) or "")})
    except Exception:  
        objects = []
    return {"profiles": out, "default": p.get("default_profile") or "",
            "bindings": bind, "objects": objects}


def save_persona_binding(chat_id: str, profile: str) -> dict:
    """按对象保存独立人格。写 override 的 persona.bindings，下一轮生效。"""
    from bridge import persona_core as pc
    cid = str(chat_id or "").strip()
    name = str(profile or "").strip()
    if not cid:
        raise ValueError("缺少 chat_id")
    cfg = load_config(os.path.join(ROOT, "config.yaml"))
    profiles = (cfg.get("persona") or {}).get("profiles") or {}
    if name not in profiles:
        raise ValueError(f"未知道人格档案：{name}")
    allowed = [str(x) for x in (profiles.get(name) or {}).get("allowed_chats") or []]
    if allowed and cid not in allowed:
        raise ValueError(f"档案「{profiles[name].get('label') or name}」只允许绑定指定会话")
    d = _override()
    pd = d.setdefault("persona", {})
    pd.setdefault("bindings", {})[cid] = name
    _atomic_write(OVERRIDE, yaml.safe_dump(d, allow_unicode=True, sort_keys=False))
    try:
        pc.reload()
    except Exception:  
        pass
    try:
        _store().audit("persona_binding", f"{cid} -> {name}")
    except Exception:  
        pass
    return {"ok": True, "chat_id": cid, "profile": name,
            "current": pc.profile_for(cid)}


def api_contacts() -> list[dict]:
    from bridge import persona_core as _pc
    cfg = load_config(os.path.join(ROOT, "config.yaml"))
    rows = _contacts(cfg)
    for c in rows:
        try:
            c["profile"] = _pc.profile_for(str(c.get("wxid") or ""))
        except Exception:  
            c["profile"] = ""
        try:
            _v4 = (cfg.get("v4") or {}).get("memory_mode") or "full"
            c["v4_memory_mode"] = str(c.get("v4_memory_mode") or _v4)
        except Exception:  
            c["v4_memory_mode"] = "full"
        
        try:
            _ov = ((cfg.get("persona") or {}).get("engine_overrides") or {})
            c["v4_engine"] = str(_ov.get(str(c.get("wxid") or "")) or "")
        except Exception:  
            c["v4_engine"] = ""
    return rows


def _periods_for_profile(profile: str) -> list[dict]:
    """取某个档案的可用故事分期（读 build/report.json）。"""
    from bridge import persona_core as pc
    from bridge.persona_core import story as _story
    bd = ""
    try:
        bd = pc.build_dir(profile)
    except Exception:  
        return []
    for cand in (bd, os.path.dirname(bd), pc.pack_root()):
        if not cand:
            continue
        if os.path.exists(os.path.join(cand, "report.json")) or \
                os.path.exists(os.path.join(cand, "build", "report.json")):
            try:
                return _story.periods(cand)
            except Exception:  
                return []
    return []


def api_modes(store=None, cfg=None) -> dict:
    """三种模式的当前状态与可选项（v5.0.0）。

    用户要求：模式切换必须在**控制台**提供明确可操作的选项，不放聊天消息里。
    这里返回每个会话的模式、当前故事分期/角色实例，以及各自可选项。

    ★ v5.1.0：加 store/cfg 两个可选入参，供自检注入内存库/临时配置，
      不再为了跑一次 GET 去连生产库。
    """
    from bridge import persona_core as pc
    from bridge.persona_core import story as _story
    from bridge.persona_core import alter as _alter
    cfg = cfg or load_config(os.path.join(ROOT, "config.yaml"))
    st = store if store is not None else _store()
    rows = []
    for c in _contacts(cfg):
        cid = str(c.get("wxid") or "")
        prof = str(c.get("profile") or "")
        ctx = {"period": "", "run": "main"}
        cur_alter = ""
        try:
            ctx = _story.get_context(st, cid)
            cur_alter = _alter.current(st, cid)
        except Exception:  
            pass
        try:
            persona = (yaml.safe_load(open(
                os.path.join(pc.input_dir(prof), "persona.yaml"), encoding="utf-8")) or {})
        except Exception:  
            persona = {}
        rows.append({
            "wxid": cid, "name": c.get("name"),
            "mode_type": str(c.get("mode_type") or "chat"),
            "profile": prof,
            "period": str(ctx.get("period") or ""),
            "run": str(ctx.get("run") or "main"),
            "alter": cur_alter,
            "periods": [{"id": x.get("id"), "label": x.get("label") or x.get("id")}
                        for x in _periods_for_profile(prof)],
            "alters": [{"id": a.get("id"), "label": a.get("label") or a.get("name") or a.get("id")}
                       for a in _alter.load(persona)],
        })
    return {"contacts": rows,
            "mode_types": [["chat", "聊天（好友）"],
                           ["roleplay", "角色扮演"],
                           ["business", "商家"]]}


def _signal_reload() -> None:
    """通知运行中的 loop 重新读 config.override（模式/人格/联系人改动）。"""
    try:
        os.makedirs(DATA, exist_ok=True)
        open(os.path.join(DATA, "reload.flag"), "w", encoding="utf-8").write(str(time.time()))
    except Exception:  
        pass


def save_mode(data: dict) -> dict:
    """保存一个会话的模式（chat/roleplay/business）+ 角色分期/实例。

    只改这一个会话的字段，不碰其他联系人；写 config.override.yaml。
    """
    from bridge import persona_core as pc
    from bridge.persona_core import story as _story
    from bridge.persona_core import alter as _alter
    cid = str(data.get("chat_id") or "").strip()
    mt = str(data.get("mode_type") or "").strip().lower()
    if not cid:
        raise ValueError("缺少 chat_id")
    if mt not in ("chat", "roleplay", "business"):
        raise ValueError("模式只能是 chat / roleplay / business")

    cfg = load_config(os.path.join(ROOT, "config.yaml"))
    if mt == "business":
        _biz = cfg.get("business") or {}
        _role = _biz.get("role") or {}
        if not bool(_biz.get("enabled")):
            raise ValueError("商家模式总开关未开：设置 → 商家 → 商家模式")
        if not (str(_role.get("shop_name") or "").strip()
                or str(_role.get("staff_title") or "").strip()):
            raise ValueError("商家身份未配置：先在「商家」页填店名/职务，再切商家模式")
    raw = list(((cfg.get("wechat") or {}).get("contacts") or []))
    if not any(str(c.get("wxid") or "") == cid for c in raw):
        raise ValueError(f"没有这个会话：{cid}")
    out = []
    for c in raw:
        c2 = dict(c)
        if str(c2.get("wxid") or "") == cid:
            if mt == "chat":
                c2.pop("mode_type", None)      
            else:
                c2["mode_type"] = mt
        out.append(c2)

    
    

    
    
    
    try:
        from bridge import persona_v4_store as _v4fs
        _fprof = pc.resolve_profile(cid)
        if _fprof:
            _fold = _v4fs.resolve_scope(_store(), cid, cfg)
            _v4fs.sync_chat(_store(), _fprof, cid, scope=_fold, assign_unknown=True)
    except Exception as _fe:  
        LOG.warning("切模式前落账失败（继续切换）: %r", _fe)

    
    _pending_story = None
    if mt == "roleplay":
        prof = ""
        try:
            prof = pc.resolve_profile(cid)
        except Exception:  
            prof = ""
        period = str(data.get("period") or "").strip()
        run = str(data.get("run") or "main").strip() or "main"
        if period:
            ids = {x.get("id") for x in _periods_for_profile(prof)}
            if ids and period not in ids:
                raise ValueError(f"分期不存在：{period}")
        
        _pending_story = (period, run)

    
    if "alter" in data:
        prof2 = ""
        try:
            prof2 = pc.resolve_profile(cid)
        except Exception:  
            prof2 = ""
        try:
            persona = (yaml.safe_load(open(
                os.path.join(pc.input_dir(prof2), "persona.yaml"), encoding="utf-8")) or {})
        except Exception:  
            persona = {}
        r = _alter.set_current(_store(), cid, str(data.get("alter") or ""), persona)
        if not r.get("ok"):
            raise ValueError(r.get("reason") or "人格实例切换失败")

    
    if _pending_story:
        _p, _r = _pending_story
        _story.set_context(_store(), cid, period=_p, run=_r)

    
    d = _override()
    d.setdefault("wechat", {})["contacts"] = out
    _atomic_write(OVERRIDE, yaml.safe_dump(d, allow_unicode=True, sort_keys=False))
    _signal_reload()

    return {"ok": True, "chat_id": cid, "mode_type": mt,
            "restart": False,   
            "note": "模式按会话即时生效；角色分期改动下一轮生效"}


MAX_CONTACTS = 10          


def save_contacts(items) -> dict:
    if not isinstance(items, list) or not items:
        raise ValueError("至少保留一个联系人")
    
    
    if len(items) > MAX_CONTACTS:
        raise ValueError(f"联系人最多 {MAX_CONTACTS} 个，当前提交了 {len(items)} 个；"
                         "请先删掉多余的再保存（不会丢弃已有列表）")
    cfg = load_config(os.path.join(ROOT, "config.yaml"))
    old = {str(c.get("wxid") or ""): c for c in ((cfg.get("wechat") or {}).get("contacts") or [])}
    known_profiles = set(((cfg.get("persona") or {}).get("profiles") or {}).keys())
    out = []
    bindings = {}
    eng_ov: dict = {}
    for it in items:
        if not isinstance(it, dict):
            raise ValueError("联系人格式错误")
        wxid = str(it.get("wxid") or "").strip()
        name = str(it.get("name") or "").strip()
        mode = str(it.get("mode") or "chat_only").strip()
        rel = str(it.get("relation") or "friend").strip()
        if not wxid or not name:
            raise ValueError("wxid 和备注名都不能为空")
        if mode not in ("full", "chat_only"):
            raise ValueError("模式只能是 full 或 chat_only")
        prev = old.get(wxid) or {}
        item = {"wxid": wxid, "name": name, "mode": mode, "relation": rel}
        _vm = str(it.get("v4_memory_mode") or prev.get("v4_memory_mode") or "").strip().lower()
        if _vm in ("full", "compact"):
            item["v4_memory_mode"] = _vm
        _mt = str(it.get("mode_type") or prev.get("mode_type") or "chat").strip().lower()
        if _mt not in ("chat", "roleplay", "business"):
            _mt = "chat"
        if _mt != "chat":
            item["mode_type"] = _mt
        
        if "proactive" in it:
            item["proactive"] = it["proactive"] is True
        elif prev.get("proactive") is not None:
            item["proactive"] = prev.get("proactive") is True
        
        _ve = str(it.get("v4_engine") or "").strip().lower()
        if _ve in ("v3", "v4", "legacy"):
            eng_ov[wxid] = _ve
        prof = str(it.get("profile") or "").strip()
        if prof:
            if known_profiles and prof not in known_profiles:
                raise ValueError(f"未知人格 profile：{prof}")
            pc = (cfg.get("persona") or {}).get("profiles", {}).get(prof) or {}
            allowed = [str(x) for x in (pc.get("allowed_chats") or [])]
            if allowed and wxid not in allowed:
                raise ValueError(f"人格 {prof} 只允许绑定指定会话")
            bindings[wxid] = prof
        out.append(item)
    d = _override()
    d.setdefault("wechat", {})["contacts"] = out
    
    
    
    try:
        import yaml as _y
        _base = _y.safe_load(open(os.path.join(ROOT, "config.yaml"),
                                  encoding="utf-8")) or {}
        _bw = [str(c.get("wxid") or "") for c in
               ((_base.get("wechat") or {}).get("contacts") or [])]
        _keep = {str(x.get("wxid") or "") for x in out}
        d["wechat"]["contact_deletes"] = [w for w in _bw if w and w not in _keep]
    except Exception:  
        pass
    if bindings:
        pd = d.setdefault("persona", {})
        b = pd.setdefault("bindings", {})
        b.update(bindings)
    
    pd = d.setdefault("persona", {})
    pd["engine_overrides"] = eng_ov
    _atomic_write(OVERRIDE, yaml.safe_dump(d, allow_unicode=True, sort_keys=False))
    _signal_reload()
    return {"ok": True, "count": len(out), "engine_overrides": eng_ov}


_LOG_BLOCK = 64 * 1024
_LOG_BLOCKS = 16
_LOG_LINE_LIMIT = 8 * 1024
_LOG_TRUNC = "[行首已截断] "


def _decode_tail(raw: bytes, cut_head: bool) -> str:
    """尾部字节解码；从字符中间截断时先去掉续字节，避免行首多出替换符。"""
    if cut_head:
        i = 0
        while i < len(raw) and 0x80 <= raw[i] <= 0xBF:
            i += 1
        raw = raw[i:]
    return raw.decode("utf-8", errors="replace")


def _read_log_tail(f, limit: int) -> list[str]:
    """从文件尾部倒读：块数/字节有上限，单行限长，坏编码替换不抛错。"""
    limit = max(1, int(limit))
    end = f.seek(0, os.SEEK_END)
    pos, newlines, chunks = end, 0, []
    for _ in range(_LOG_BLOCKS):
        if pos == 0 or newlines > limit:
            break
        size = min(_LOG_BLOCK, pos)
        pos -= size
        f.seek(pos)
        chunk = f.read(size)
        if len(chunk) != size:
            raise OSError("读取时日志长度变化，请重试")
        chunks.append(chunk)
        newlines += chunk.count(b"\n")
    if not chunks:
        return []
    data = b"".join(reversed(chunks))
    cut_head = False
    if pos > 0:
        f.seek(pos - 1)
        prev = f.read(1)
        if prev == b"\r" and data[:1] == b"\n":
            data = data[1:]          
        elif prev not in (b"\n", b"\r"):
            cut_head = True
    rows = re.split(rb"\r\n|\n|\r", data)
    if cut_head and rows and rows[0] == b"":
        rows.pop(0)                  
        cut_head = False
    if rows[-1] == b"":
        rows.pop()
    first = max(0, len(rows) - limit)
    result = []
    for index in range(first, len(rows)):
        row = rows[index]
        if (index == 0 and cut_head) or len(row) > _LOG_LINE_LIMIT:
            result.append(_LOG_TRUNC + _decode_tail(row[-_LOG_LINE_LIMIT:], True))
        else:
            result.append(row.decode("utf-8", errors="replace"))
    return result


def api_logs(lines: int = 150, *, delivery: bool = False) -> dict:
    logs = os.path.join(ROOT, "logs")
    files = sorted((f for f in os.listdir(logs)
                    if (delivery or f.startswith("loop_")) and f.endswith(".log")),
                   reverse=True) if os.path.isdir(logs) else []
    if not files:
        return {"ok": True, "text": ""} if delivery else {"file": "", "lines": []}
    try:
        with open(os.path.join(logs, files[0]), "rb") as f:
            tail = _read_log_tail(f, max(1 if delivery else 10, min(lines, 500)))
    except OSError as e:
        if delivery:
            return {"ok": False, "error": repr(e)}
        return {"file": files[0], "lines": [f"读取失败：{e!r}"]}
    if delivery:
        return {"ok": True, "file": files[0], "text": "\n".join(tail)}
    return {"file": files[0], "lines": tail}


def add_reminder(text: str, due_ts, chat_id: str = "") -> dict:
    t = str(text or "").strip()
    if not 1 <= len(t) <= 200:
        raise ValueError("提醒内容需 1–200 字")
    try:
        ts = int(due_ts)
    except (TypeError, ValueError):
        raise ValueError("到期时间无效") from None
    if ts < int(time.time()) - 60:
        raise ValueError("到期时间已经过去了")
    cfg = load_config(os.path.join(ROOT, "config.yaml"))
    target = str(chat_id or "").strip()
    if target:
        groups = ((cfg.get("wechat") or {}).get("groups") or {}).get("allow") or []
        allowed = {str(x.get("chatroom") or x.get("wxid") or "") for x in groups}
        if not target.endswith("@chatroom") or target not in allowed:
            raise ValueError("只允许给配置里的群设置提醒")
        chat = target
    else:
        contacts = _contacts(cfg)
        chat = contacts[0]["wxid"] if contacts else str((cfg.get("wechat") or {}).get("target_wxid") or "")
    if not chat:
        raise ValueError("还没有配置联系人")
    with sqlite3.connect(DB_PATH, timeout=5) as c:
        cur = c.execute("INSERT INTO reminders(chat_id,due_ts,text,created_ts,status) VALUES(?,?,?,?,?)",
                        (chat, ts, t, int(time.time()), "pending"))
        c.commit()
        return {"ok": True, "id": cur.lastrowid}


def cancel_reminder(rid) -> dict:
    with sqlite3.connect(DB_PATH, timeout=5) as c:
        cur = c.execute("UPDATE reminders SET status='cancelled' WHERE id=? AND status='pending'", (int(rid),))
        c.commit()
        if cur.rowcount == 0:
            raise ValueError("没有可取消的待发提醒")
    return {"ok": True}


def run_action(name: str) -> dict:
    cmds = {
        
        
        
        "compile": [sys.executable, os.path.join(ROOT, "tools", "build_profiles.py")],
        "backup": [sys.executable, os.path.join(ROOT, "tools", "backup_db.py")],
        "export": [sys.executable, os.path.join(ROOT, "tools", "export_archive.py")],
        "healthcheck": [sys.executable, os.path.join(ROOT, "tools", "supervisor.py"), "--check"],
    }
    if name not in cmds:
        raise ValueError("不支持的操作")
    try:
        r = subprocess.run(cmds[name], cwd=ROOT, capture_output=True, text=True,
                           encoding="utf-8", errors="replace", timeout=300)
    except subprocess.TimeoutExpired:
        raise ValueError("执行超时（300 秒）") from None
    tail = ((r.stdout or "") + (r.stderr or "")).strip().splitlines()[-14:]
    return {"ok": r.returncode == 0, "code": r.returncode, "tail": tail}


def _heartbeat_pid(root: str) -> int:
    try:
        d = json.load(open(os.path.join(root, "data", "heartbeat.json"),
                           encoding="utf-8"))
        return int(d.get("pid") or 0)
    except Exception:  
        return 0


def restart_service() -> dict:
    return _maintenance_call(_restart_service_unlocked)


def _restart_service_unlocked() -> dict:
    """停任务 → 杀掉本项目的旧进程（不碰控制台自己）→ 再起任务。

    ★ v6.5.7：先走**协作式重启**——写一个停止标志，loop 自己退出、守护拉起
      新进程。这样即使 loop 以管理员权限运行（普通权限的控制台杀不掉，实测
      "拒绝访问"），也能重启。等 10 秒看心跳 pid 是否换了；换了就直接返回。
    """
    root = os.path.abspath(ROOT)
    me = os.getpid()
    _hb0 = _heartbeat_pid(root)
    try:
        with open(os.path.join(root, "data", "loop_stop.flag"), "w",
                  encoding="utf-8") as _f:
            _f.write(str(int(time.time())))
    except Exception:  
        pass
    
    time.sleep(18)
    _hb1 = _heartbeat_pid(root)
    if _hb0 and _hb1 and _hb1 != _hb0:
        return {"ok": True, "killed": 0,
                "detail": "已通过停止标志重启（新进程已接手）"}
    try:
        subprocess.run(["powershell", "-NoProfile", "-Command",
                        "Stop-ScheduledTask -TaskName 'ProjectA_Service' -ErrorAction SilentlyContinue"],
                       capture_output=True, timeout=30)
    except Exception:  
        pass
    killed = 0
    try:
        import psutil
        for p in psutil.process_iter(["pid", "cmdline", "cwd"]):
            if p.info["pid"] == me:
                continue
            cmd = " ".join(p.info.get("cmdline") or [])
            cwd = p.info.get("cwd") or ""
            if "bridge.web.console" in cmd:
                continue
            
            if cwd == root and ("supervisor.py" in cmd or "run_bridge" in cmd
                                or "loop.py" in cmd or "bridge.loop" in cmd):
                try:
                    p.kill()
                    killed += 1
                except Exception:  
                    pass
    except Exception:  
        pass
    time.sleep(2)
    try:
        subprocess.run(["powershell", "-NoProfile", "-Command",
                        "Start-ScheduledTask -TaskName 'ProjectA_Service'"],
                       capture_output=True, timeout=30)
    except Exception as e:  
        return {"ok": False, "detail": f"启动失败：{e!r}", "killed": killed}
    return {"ok": True, "killed": killed, "detail": "已重启，约 30 秒后恢复"}



def _persona_dir(profile: str = "") -> str:
    """当前档案的材料目录。★ v6.2.0：必须按 profile 取，
    旧实现固定读 persona.input_dir，编辑任何对象都落到同一个目录。"""
    from bridge import persona_core as _pc
    cfg = load_config(os.path.join(ROOT, "config.yaml"))
    meta = (cfg.get("persona") or {}).get("profiles") or {}
    if not profile:
        profile = str((cfg.get("persona") or {}).get("default_profile") or "")
    if profile and profile not in meta:
        raise ValueError(f"未知人格档案：{profile}")
    try:
        return _pc.input_dir(profile)
    except Exception:  
        p = cfg.get("persona") or {}
        rel = str(p.get("input_dir") or (
            "private/input" if str(p.get("pack")) == "private" else "persona/input"))
        return rel if os.path.isabs(rel) else os.path.join(ROOT, rel)


def api_persona_edit(profile: str = "") -> dict:
    d = _persona_dir(profile)
    py = os.path.join(d, "persona.yaml")
    try:
        p = yaml.safe_load(open(py, encoding="utf-8")) or {}
    except Exception:  
        p = {}
    ident, per = p.get("identity") or {}, p.get("personality") or {}
    val, lang, bnd = p.get("values") or {}, p.get("language") or {}, p.get("boundaries") or {}
    bio = os.path.join(d, "bio.md")
    cor = os.path.join(d, "corpus.yaml")
    return {
        "profile": profile,
        "name": ident.get("name") or "", "preferred_name": ident.get("preferred_name") or "",
        "age": str(ident.get("age") or ""), "gender": ident.get("gender") or "",
        "occupation": ident.get("occupation") or "",
        "traits": per.get("traits") or [], "flaws": per.get("flaws") or [],
        "never_do": val.get("never_do") or [], "catchphrases": lang.get("catchphrases") or [],
        "never_say": bnd.get("never_say") or [],
        "sentence_length": lang.get("sentence_length") or "",
        "has_bio": os.path.exists(bio), "bio_chars": os.path.getsize(bio) if os.path.exists(bio) else 0,
        "has_corpus": os.path.exists(cor), "corpus_chars": os.path.getsize(cor) if os.path.exists(cor) else 0,
        "dir": d,
    }


def _clean_list(v, limit=24):
    if isinstance(v, str):
        v = [x.strip() for x in v.replace("，", "\n").splitlines() if x.strip()]
    if not isinstance(v, list):
        raise ValueError("列表格式错误")
    out = [str(x).strip()[:160] for x in v if str(x).strip()][:limit]
    return out


def save_persona_edit(data: dict) -> dict:
    name = str(data.get("name") or "").strip()
    if not 1 <= len(name) <= 40:
        raise ValueError("名字需 1–40 字")
    profile = str(data.get("profile") or "")
    d = _persona_dir(profile)
    py = os.path.join(d, "persona.yaml")
    try:
        p = yaml.safe_load(open(py, encoding="utf-8")) or {}
    except Exception:  
        p = {}
    if os.path.exists(py):
        bak = py + ".bak_" + time.strftime("%Y%m%d_%H%M%S")
        try:
            import shutil
            shutil.copy2(py, bak)
        except Exception:  
            pass
    ident = p.setdefault("identity", {})
    ident["name"] = name
    ident["preferred_name"] = str(data.get("preferred_name") or name).strip()[:40]
    ident["age"] = str(data.get("age") or "").strip()[:40]
    ident["gender"] = str(data.get("gender") or "").strip()[:20]
    ident["occupation"] = str(data.get("occupation") or "").strip()[:200]
    per = p.setdefault("personality", {})
    per["traits"] = _clean_list(data.get("traits"))
    per["flaws"] = _clean_list(data.get("flaws"))
    val = p.setdefault("values", {})
    val["never_do"] = _clean_list(data.get("never_do"))
    lang = p.setdefault("language", {})
    lang["catchphrases"] = _clean_list(data.get("catchphrases"), 12)
    lang["sentence_length"] = str(data.get("sentence_length") or "").strip()[:120]
    bnd = p.setdefault("boundaries", {})
    bnd["never_say"] = _clean_list(data.get("never_say"))
    _atomic_write(py, yaml.safe_dump(p, allow_unicode=True, sort_keys=False, width=200))
    return {"ok": True, "dir": d}


def api_persona_autodraft(profile: str = "") -> dict:
    """从现有材料规则式起草人格（★ v4.2.0 C1，预览，不落盘）。

    只返回字段与 YAML 预览；用户确认后走现有 `save_persona_edit` 保存。
    不调模型、不花 token；材料不足时明确报错。
    """
    d = _persona_dir(profile)
    try:
        sys.path.insert(0, os.path.join(ROOT, "tools"))
        import persona_autodraft as ad
        text, info = ad.draft(d)
    except Exception as e:  
        raise ValueError(f"起草失败（材料不足？）：{e}") from None
    try:
        p = yaml.safe_load(text) or {}
    except Exception:  
        p = {}
    ident, per = p.get("identity") or {}, p.get("personality") or {}
    val, lang, bnd = p.get("values") or {}, p.get("language") or {}, p.get("boundaries") or {}
    return {
        "ok": True,
        "fields": {
            "name": ident.get("name") or "",
            "preferred_name": ident.get("preferred_name") or "",
            "age": str(ident.get("age") or ""),
            "gender": ident.get("gender") or "",
            "occupation": ident.get("occupation") or "",
            "traits": per.get("traits") or [],
            "flaws": per.get("flaws") or [],
            "never_do": val.get("never_do") or [],
            "catchphrases": lang.get("catchphrases") or [],
            "never_say": bnd.get("never_say") or [],
            "sentence_length": lang.get("sentence_length") or "",
        },
        "yaml": text[:20000],
        "info": info,
    }


def _sha256_file(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _zip_version(path: str) -> str:
    import zipfile
    try:
        with zipfile.ZipFile(path) as z:
            name = next((n for n in z.namelist() if n.replace("\\", "/").endswith("VERSION.txt")), "")
            if not name:
                raise ValueError("升级包缺少 VERSION.txt")
            text = z.read(name).decode("utf-8", "replace")
        m = re.search(r"(?m)^version\s*=\s*([0-9]+\.[0-9]+\.[0-9]+)\s*$", text)
        if not m:
            raise ValueError("升级包 VERSION.txt 版本号不合法")
        return m.group(1)
    except ValueError:
        raise
    except Exception as exc:
        raise ValueError(f"升级包无法读取：{type(exc).__name__}") from None


def _upgrade_input(file: str) -> dict:
    """停服前校验可信外部摘要并固定已核输入（CO-R10-007）。

    必须同时存在同目录同名 `.sha256`（由可信发布清单提供）且内容与实际文件一致；
    通过后复制到 `.upgrade_tmp/pinned/` 并对副本再次核对摘要，避免停服后文件被替换。
    """
    import shutil as _shutil
    fn = os.path.basename(str(file or ""))
    fp = os.path.join(ROOT, "dist", fn)
    if not re.match(r"^ProjectA_v[0-9.]+.*\.zip$", fn) or not os.path.isfile(fp):
        raise ValueError("升级包不存在或文件名不合法")
    side = fp + ".sha256"
    if not os.path.isfile(side):
        raise ValueError("缺少同名校验文件 .sha256；请从可信发布清单取得摘要后再升级")
    try:
        parts = open(side, encoding="utf-8").read().split()
    except OSError:
        parts = []
    expected = str(parts[0] if parts else "").strip().lower()
    if not re.fullmatch(r"[0-9a-f]{64}", expected):
        raise ValueError("同名校验文件 .sha256 格式无效，拒绝升级")
    actual = _sha256_file(fp)
    if actual != expected:
        raise ValueError(f"升级包摘要与 .sha256 不符，拒绝升级（期望 {expected}，实际 {actual}）")
    version = _zip_version(fp)
    pin_dir = os.path.join(ROOT, ".upgrade_tmp", "pinned")
    os.makedirs(pin_dir, exist_ok=True)
    pinned = os.path.join(pin_dir, f"ProjectA_v{version}_{actual[:16]}.zip")
    if not os.path.isfile(pinned) or _sha256_file(pinned) != actual:
        tmp = pinned + ".tmp"
        _shutil.copyfile(fp, tmp)
        if _sha256_file(tmp) != actual:
            try:
                os.remove(tmp)
            except OSError:
                pass
            raise ValueError("固定升级输入副本校验失败，拒绝升级")
        os.replace(tmp, pinned)
    return {"file": fn, "source": fp, "pinned": pinned, "sha256": actual, "version": version}


def _console_http_ready(expected_version: str) -> dict:
    """核对本机控制台 HTTP 与 HTML 摘要（当前入口仍可从磁盘提供新版页面）。"""
    import urllib.request
    ports = []
    try:
        ptxt = open(os.path.join(DATA, "console.port"), encoding="utf-8").read().strip()
        if ptxt.isdigit():
            ports.append(int(ptxt))
    except OSError:
        pass
    ports += [625, 626, 627]
    seen = set()
    static_path = os.path.join(ROOT, "bridge", "web", "static", "index.html")
    try:
        static = open(static_path, "rb").read()
    except OSError:
        static = b""
    last = {"ok": False, "reason": "console_unreachable"}
    for port in ports:
        if port in seen:
            continue
        seen.add(port)
        alive = _console_alive(port)
        if not alive:
            continue
        ver = str(alive.get("version") or "")
        if ver and ver != expected_version:
            last = {"ok": False, "reason": "console_version_mismatch", "port": port, "version": ver}
            continue
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=3) as r:
                body = r.read()
                status = r.status
        except Exception as exc:
            last = {"ok": False, "reason": "console_http_failed", "port": port,
                    "error": type(exc).__name__}
            continue
        html_ok = bool(static) and hashlib.sha256(body).hexdigest() == hashlib.sha256(static).hexdigest()
        if status == 200 and html_ok:
            return {"ok": True, "port": port, "status": status, "version": ver,
                    "html_matches_static": True}
        last = {"ok": False, "reason": "console_html_mismatch", "port": port, "status": status}
    return last


def _runtime_ready(expected_version: str, *, since: float = 0.0, old_pid: int | None = None) -> dict:
    """升级/回滚后的真就绪检查：心跳、PID、版本、控制台 HTTP/HTML、数据库可用。"""
    conds: dict = {}
    hb = _read_json(os.path.join(DATA, "heartbeat.json"), {})
    try:
        pid = int(hb.get("pid") or 0)
        ts = int(hb.get("ts") or 0)
    except (TypeError, ValueError):
        pid, ts = 0, 0
    now = int(time.time())
    conds["heartbeat_fresh"] = bool(pid and ts >= int(since) and 0 <= now - ts <= 120)
    conds["pid_alive_changed"] = bool(pid and (old_pid is None or pid != old_pid))
    ver = _version()
    conds["version_match"] = bool(expected_version) and ver == expected_version
    try:
        with closing(sqlite3.connect(DB_PATH, timeout=3)) as con:
            row = con.execute("PRAGMA quick_check").fetchone()
        conds["db_ok"] = bool(row and str(row[0]).lower() == "ok")
    except Exception:
        conds["db_ok"] = False
    ch = _console_http_ready(expected_version)
    conds["console_http_ok"] = bool(ch.get("ok"))
    conds["console_html_ok"] = bool(ch.get("html_matches_static"))
    return {"ok": all(conds.values()), "conds": conds, "heartbeat": {"pid": pid, "ts": ts},
            "version": ver, "console": ch}


def _service_start_and_ready(expected_version: str, *, since: float = 0.0,
                             old_pid: int | None = None, timeout: float = 30.0) -> dict:
    from bridge.web import service_ctl
    started = service_ctl.start_service(ROOT, timeout=timeout)
    if not started.get("ok"):
        return {"ok": False, "start": started, "ready": {"ok": False, "conds": {"start_ok": False}}}
    ready = _runtime_ready(expected_version, since=since, old_pid=old_pid)
    return {"ok": bool(ready.get("ok")), "start": started, "ready": ready}


def upgrade_check(file: str) -> dict:
    """预览升级会替换哪些文件（★ v4.2.0 C5，不执行）；先校验可信 sidecar 摘要。"""
    meta = _upgrade_input(file)
    r = subprocess.run([sys.executable, os.path.join(ROOT, "tools", "update.py"),
                        "--from", meta["pinned"], "--sha256", meta["sha256"], "--check"],
                       capture_output=True, text=True, encoding="utf-8",
                       errors="replace", timeout=120)
    return {"ok": r.returncode == 0, "file": meta["file"], "sha256": meta["sha256"],
            "target_version": meta["version"],
            "output": ((r.stdout or "") + (r.stderr or ""))[-6000:]}


def upgrade_run(file: str, confirm: str) -> dict:
    return _maintenance_call(_upgrade_run_unlocked, file, confirm)


def _upgrade_run_unlocked(file: str, confirm: str) -> dict:
    """执行升级：摘要校验固定输入 → 停服 → update.py → 真就绪检查/失败回滚。

    CO-R10-007：停服前校验 `.sha256` 并固定副本；更新后以心跳/PID/版本/
    控制台 HTTP+HTML/数据库为就绪条件；文件已提交但未就绪时执行 --rollback
    恢复旧文件并拉起旧版本，保留 config/数据/待核对。
    """
    if str(confirm or "").strip() != "UPGRADE":
        raise ValueError("确认词不对（需要 UPGRADE）")
    meta = _upgrade_input(file)
    fn, pinned, sha = meta["file"], meta["pinned"], meta["sha256"]
    target_v = meta["version"]
    old_v = _version()
    from bridge.web import service_ctl
    pre = subprocess.run([sys.executable, os.path.join(ROOT, "tools", "update.py"),
                          "--from", pinned, "--sha256", sha, "--check"],
                         capture_output=True, text=True, encoding="utf-8",
                         errors="replace", timeout=120)
    if pre.returncode != 0:
        return {"ok": False, "file": fn, "stage": "precheck", "rolled_back": False,
                "ready": False, "start": False,
                "output": ((pre.stdout or "") + (pre.stderr or ""))[-6000:]}
    old_hb = _read_json(os.path.join(DATA, "heartbeat.json"), {})
    try:
        old_pid = int(old_hb.get("pid") or 0) or None
    except (TypeError, ValueError):
        old_pid = None
    stopped = service_ctl.stop_service(ROOT, timeout=12)
    left = stopped.get("still_alive") or []
    killed_loop = killed_wx = 0
    ok_stop = bool(stopped.get("ok"))
    if not ok_stop or left:
        killed_loop = service_ctl.kill_loop(ROOT)
        killed_wx = service_ctl.kill_wx(ROOT)
        try:
            left = service_ctl.wait_dead(ROOT, timeout=10)
        except Exception:
            left = left or ["unknown"]
    if left:
        back = service_ctl.start_service(ROOT, timeout=30)
        return {"ok": False, "file": fn, "stage": "stop", "stop": ok_stop,
                "rolled_back": False, "start": bool(back.get("ok")),
                "left": left, "killed_loop": killed_loop, "killed_wx": killed_wx,
                "output": "升级中止：仍有进程存活，未替换任何文件（已尝试重新启动服务）。"}
    since = time.time()
    r = subprocess.run([sys.executable, os.path.join(ROOT, "tools", "update.py"),
                        "--from", pinned, "--sha256", sha],
                       capture_output=True, text=True, encoding="utf-8",
                       errors="replace", timeout=300)
    out = ((r.stdout or "") + (r.stderr or ""))[-6000:]
    if r.returncode != 0:
        back = _service_start_and_ready(old_v, since=since, old_pid=old_pid, timeout=30)
        return {"ok": False, "file": fn, "stage": "apply", "stop": ok_stop,
                "start": bool(back.get("ok")), "ready": bool(back.get("ok")),
                "rolled_back": False, "failure": "update_failed",
                "killed_loop": killed_loop, "killed_wx": killed_wx,
                "readiness": back.get("ready"), "output": out}
    applied = _service_start_and_ready(target_v, since=since, old_pid=old_pid, timeout=30)
    if applied.get("ok"):
        return {"ok": True, "file": fn, "stage": "ready", "stop": ok_stop,
                "start": True, "ready": True, "rolled_back": False,
                "sha256": sha, "version": target_v,
                "readiness": applied.get("ready"),
                "killed_loop": killed_loop, "killed_wx": killed_wx,
                "output": out}
    # 文件已提交但未就绪：停掉半就绪服务 → 事务回滚旧文件 → 拉起旧版本
    failure_reason = "readiness_failed"
    try:
        service_ctl.stop_service(ROOT, timeout=12)
        rem = service_ctl.wait_dead(ROOT, timeout=10)
        if rem:
            service_ctl.kill_loop(ROOT)
            service_ctl.kill_wx(ROOT)
            service_ctl.wait_dead(ROOT, timeout=10)
    except Exception:
        pass
    rb = subprocess.run([sys.executable, os.path.join(ROOT, "tools", "update.py"), "--rollback"],
                        capture_output=True, text=True, encoding="utf-8",
                        errors="replace", timeout=300)
    rb_out = ((rb.stdout or "") + (rb.stderr or ""))[-3000:]
    rolled_back = rb.returncode == 0
    back = _service_start_and_ready(old_v, since=time.time(), old_pid=None, timeout=30) if rolled_back else {"ok": False}
    return {"ok": False, "file": fn, "stage": "readiness", "stop": ok_stop,
            "start": bool(back.get("ok")), "ready": False,
            "rolled_back": rolled_back, "rollback_ok": bool(rolled_back and back.get("ok")),
            "failure": failure_reason, "version_expected": target_v,
            "readiness": applied.get("ready"),
            "rollback_readiness": back.get("ready"),
            "killed_loop": killed_loop, "killed_wx": killed_wx,
            "output": out + "\n--- rollback ---\n" + rb_out}

def api_versions() -> dict:
    """可回滚版本清单（只列 dist/ 下的标准包，按版本倒序）。"""
    import glob as _g
    out = []
    for p in sorted(_g.glob(os.path.join(ROOT, "dist", "ProjectA_v*_*.zip"))):
        fn = os.path.basename(p)
        if "_pure" in fn:
            continue
        m = re.search(r"_v([\d.]+)_", fn)
        out.append({"file": fn, "version": m.group(1) if m else "",
                    "bytes": os.path.getsize(p),
                    "mtime": int(os.path.getmtime(p))})
    out.sort(key=lambda x: x["mtime"], reverse=True)
    return {"versions": out[:30]}


def rollback_run(version: str, confirm: str) -> dict:
    return _maintenance_call(_rollback_run_unlocked, version, confirm)


def _rollback_run_unlocked(version: str, confirm: str) -> dict:
    """控制台回滚入口（v4.8.0 补齐，CO-R10-007 增加就绪复核）。

    与 upgrade_run 同一套安全模式：确认词 → 停服 → 清残留 → update.py
    --rollback-to → 启动并复核就绪；任何一步失败都把服务拉回来。
    """
    if str(confirm or "").strip() != "ROLLBACK":
        raise ValueError("确认词不对（需要 ROLLBACK）")
    v = str(version or "").strip()
    if not re.match(r"^\d+\.\d+\.\d+$", v):
        raise ValueError("版本号格式不对（例 4.7.0）")
    from bridge.web import service_ctl
    stopped = service_ctl.stop_service(ROOT, timeout=12)
    ok_stop = bool(stopped.get("ok"))
    left = stopped.get("still_alive") or []
    killed_loop = killed_wx = 0
    if not ok_stop or left:
        killed_loop = service_ctl.kill_loop(ROOT)
        killed_wx = service_ctl.kill_wx(ROOT)
        try:
            left = service_ctl.wait_dead(ROOT, timeout=10)
        except Exception:
            left = left or ["unknown"]
    if left:
        back = service_ctl.start_service(ROOT, timeout=30)
        return {"ok": False, "version": v, "stop": ok_stop, "start": bool(back.get("ok")),
                "ready": False, "left": left,
                "output": "回滚中止：仍有进程存活，未替换任何文件（已尝试重新启动服务）。"}
    since = time.time()
    r = subprocess.run([sys.executable, os.path.join(ROOT, "tools", "update.py"),
                        "--rollback-to", v],
                       capture_output=True, text=True, encoding="utf-8",
                       errors="replace", timeout=300)
    out = ((r.stdout or "") + (r.stderr or ""))[-6000:]
    if r.returncode != 0:
        back = service_ctl.start_service(ROOT, timeout=30)
        return {"ok": False, "version": v, "stage": "apply", "stop": ok_stop,
                "start": bool(back.get("ok")), "ready": False,
                "killed_loop": killed_loop, "killed_wx": killed_wx, "output": out}
    ready = _service_start_and_ready(v, since=since, old_pid=None, timeout=30)
    return {"ok": bool(ready.get("ok")), "version": v, "stage": "ready" if ready.get("ok") else "readiness",
            "stop": ok_stop, "start": bool(ready.get("start", {}).get("ok", False)),
            "ready": bool(ready.get("ok")), "readiness": ready.get("ready"),
            "killed_loop": killed_loop, "killed_wx": killed_wx, "output": out}

def api_material(kind: str, profile: str = "") -> dict:
    d = _persona_dir(profile)
    fn = {"bio": "bio.md", "corpus": "corpus.yaml"}.get(kind)
    if not fn:
        raise ValueError("只支持 bio / corpus")
    fp = os.path.join(d, fn)
    if not os.path.exists(fp):
        return {"kind": kind, "text": "", "exists": False}
    try:
        txt = open(fp, encoding="utf-8", errors="replace").read()
    except Exception as e:  
        raise ValueError(f"读取失败：{e!r}") from None
    return {"kind": kind, "text": txt[:300_000], "exists": True, "chars": len(txt)}


def save_material(kind: str, text: str, profile: str = "") -> dict:
    d = _persona_dir(profile)
    text = str(text or "")
    if kind == "bio":
        if len(text) > 300_000:
            raise ValueError("传记太长了（上限 30 万字符）")
        _atomic_write(os.path.join(d, "bio.md"), text)
        return {"ok": True, "chars": len(text)}
    if kind == "corpus":
        try:
            yaml.safe_load(text or "[]")
        except Exception as e:  
            raise ValueError(f"语料不是合法 YAML：{e}") from None
        _atomic_write(os.path.join(d, "corpus.yaml"), text)
        return {"ok": True, "chars": len(text)}
    raise ValueError("只支持 bio / corpus")



def _llm_brain():
    from types import SimpleNamespace
    from bridge.llm import LLMClient
    return SimpleNamespace(llm=LLMClient(load_config(os.path.join(ROOT, "config.yaml"))))


def api_memory(chat_id: str) -> dict:
    from bridge import chat_memory as cm
    cid = str(chat_id or "")
    if not cid:
        raise ValueError("缺少 chat_id")
    st = _store()
    return {"chat_id": cid, "digest": cm.load(st, cid),
            "stats": cm.stats(st, cid), "snapshots": cm.snapshots(st, cid),
            "history_timeline": cm.history_timeline(st, cid)}


def api_memory_import_options() -> dict:
    from bridge import memory_import as mi
    options = mi.options(_store(), load_config(os.path.join(ROOT, "config.yaml")))
    for option in options:
        if not option["messages"]:
            option["time_range"] = None
    return {"options": options}


def api_memory_import_preview(chat_id: str, from_ts: int = 0) -> dict:
    from bridge import memory_import as mi
    return mi.preview(_store(), chat_id, int(from_ts or 0))


def memory_import_start(chat_id: str, from_ts: int = 0) -> dict:
    from bridge import memory_import as mi
    return mi.start_import(_store(), _llm_brain().llm, chat_id, int(from_ts or 0))


def memory_import_status(chat_id: str) -> dict:
    from bridge import memory_import as mi
    return mi.status(chat_id)


def api_group_memory(chat_id: str, days: int = 365, limit: int = 365) -> dict:
    from bridge import group_memory as gm
    cid = str(chat_id or "")
    if not cid:
        raise ValueError("缺少 chat_id")
    return gm.summary(_store(), cid, days=max(1, int(days)), limit=max(1, int(limit)))


def group_memory_update(chat_id: str) -> dict:
    from bridge import group_memory as gm
    cid = str(chat_id or "")
    if not cid:
        raise ValueError("缺少 chat_id")
    return gm.update(_store(), _llm_brain(), cid)


_GM_JOBS: dict[str, dict] = {}


def group_memory_rebuild(chat_id: str, days: int = 365) -> dict:
    import threading
    cid = str(chat_id or "")
    if not cid:
        raise ValueError("缺少 chat_id")
    if (_GM_JOBS.get(cid) or {}).get("state") == "running":
        return {"ok": True, "started": False, "reason": "已在整理中"}
    _GM_JOBS[cid] = {"state": "running", "started": time.strftime("%H:%M:%S")}

    def worker():
        from bridge import group_memory as gm
        try:
            gm.rebuild(_store(), _llm_brain(), cid, days=max(1, int(days)))
            _GM_JOBS[cid] = {"state": "done", "finished": time.strftime("%H:%M:%S")}
        except Exception as e:  
            _GM_JOBS[cid] = {"state": "error", "error": repr(e)[:200]}

    threading.Thread(target=worker, daemon=True).start()
    return {"ok": True, "started": True}

def memory_update(chat_id: str, *, force: bool = True) -> dict:
    """控制台「更新记忆」。

    ★ v4.0.4：force=True —— 这是用户显式点击的动作，不能因为"新消息少于 4 条"
      就返回 skipped 让页面看起来毫无变化。只有真的没有新消息才跳过。
    """
    from bridge import chat_memory as cm
    cid = str(chat_id or "")
    if not cid:
        raise ValueError("缺少 chat_id")
    r = cm.update(_store(), _llm_brain(), cid, force=force)
    return r


_MEM_JOBS: dict[str, dict] = {}
_MEM_JOBS_LOCK = threading.Lock()  


def memory_job(chat_id: str) -> dict:
    return dict(_MEM_JOBS.get(str(chat_id or "")) or {"state": "idle"})


def memory_rebuild(chat_id: str) -> dict:
    import threading
    cid = str(chat_id or "")
    if not cid:
        raise ValueError("缺少 chat_id")
    with _MEM_JOBS_LOCK:
        if (_MEM_JOBS.get(cid) or {}).get("state") == "running":
            return {"ok": True, "started": False, "reason": "已在整理中"}
        _MEM_JOBS[cid] = {"state": "running", "started": time.strftime("%H:%M:%S")}

    def worker():
        from bridge import chat_memory as cm
        try:
            r = cm.rebuild(_store(), _llm_brain(), cid)
            
            
            if isinstance(r, dict) and r.get("ok") is False:
                raise RuntimeError(str(r.get("error") or "重建返回失败")[:200])
            _MEM_JOBS[cid] = {"state": "done", "finished": time.strftime("%H:%M:%S")}
        except Exception as e:  
            _MEM_JOBS[cid] = {"state": "error", "error": repr(e)[:200]}
            _store().audit("chat_memory_rebuild_failed", f"{cid} {e!r}"[:200])

    threading.Thread(target=worker, daemon=True).start()
    return {"ok": True, "started": True, "chat_id": cid}


def _store():
    from bridge.store import Store
    return Store(DB_PATH)



def api_growth() -> dict:
    goals = _q("SELECT * FROM goals ORDER BY active DESC, id DESC") if _table("goals") else []
    checks = _q("SELECT goal_id,status,ts FROM checkins WHERE ts>? ORDER BY ts DESC",
                (int(time.time()) - 28 * 86400,)) if _table("checkins") else []
    reviews = _q("SELECT * FROM reviews ORDER BY id DESC LIMIT 8") if _table("reviews") else []
    for g in goals:
        g["done7"] = sum(1 for c in checks if c["goal_id"] == g["id"]
                         and c["status"] == "done" and c["ts"] > time.time() - 7 * 86400)
        g["all7"] = sum(1 for c in checks if c["goal_id"] == g["id"]
                        and c["ts"] > time.time() - 7 * 86400)
    return {"goals": goals, "checkins": checks, "reviews": reviews}


def _table(name: str) -> bool:
    try:
        return bool(_one("SELECT name FROM sqlite_master WHERE type='table' AND name=?", (name,)))
    except Exception:  
        return False


def archive_goal(gid) -> dict:
    try:
        with sqlite3.connect(DB_PATH, timeout=5) as c:
            cur = c.execute("UPDATE goals SET active=0, archived_at=? WHERE id=?",
                            (int(time.time()), int(gid)))
            c.commit()
            if cur.rowcount == 0:
                raise ValueError("目标不存在")
    except sqlite3.OperationalError as e:
        raise ValueError(f"目标库不可用：{e}") from None
    return {"ok": True}



def api_onboarding() -> dict:
    cfg = load_config(os.path.join(ROOT, "config.yaml"))
    llm = cfg.get("llm") or {}
    contacts = _contacts(cfg)
    hb = _read_json(os.path.join(DATA, "heartbeat.json"), {})
    age = int(time.time() - int(hb.get("ts") or 0)) if hb.get("ts") else None
    pack = str((cfg.get("persona") or {}).get("pack") or "private")
    build = os.path.join(ROOT, "private" if pack == "private" else "persona", "build")
    arts = [f for f in os.listdir(build) if f.startswith("system.") and f.endswith(".md")] \
        if os.path.isdir(build) else []
    sec = cfg.get("security") or {}
    bk = os.path.join(ROOT, "backup")
    has_bk = os.path.isdir(bk) and any(x.startswith("db_") for x in os.listdir(bk))
    items = [
        {"key": "llm", "label": "模型已配置",
         "ok": bool(llm.get("api_key") and llm.get("model") and llm.get("base_url")),
         "hint": "设置 → 模型与接口：填 Key、模型名、接口地址"},
        {"key": "contact", "label": "已配置聊天对象",
         "ok": bool(contacts and contacts[0].get("wxid") not in ("", "wxid_placeholder")),
         "hint": "设置 → 联系人：填对方 wxid 和备注名"},
        {"key": "persona", "label": "人格已编译",
         "ok": bool(arts),
         "hint": "人格 → 填基本信息 → 点「保存并编译」"},
        {"key": "phrase", "label": "任务执行词已设置",
         "ok": bool(sec.get("confirm_phrase_hash") or sec.get("confirm_phrase")),
         "hint": "设置 → 任务执行词：设一个只有你知道的词"},
        {"key": "service", "label": "助手正在运行",
         "ok": bool(age is not None and 0 <= age < 120),
         "hint": "双击 run_bridge.bat，或在设置→维护里点「重启助手」"},
        {"key": "backup", "label": "已有数据库备份",
         "ok": bool(has_bk),
         "hint": "设置 → 维护 → 备份数据库"},
    ]
    try:
        from bridge import privacy as _priv
        pstate = _priv.state(cfg)
    except Exception:  
        pstate = {"ok": True, "required": False, "doc_version": "", "consent_version": ""}
    try:
        _tname, _tcid = resolve_test_target(cfg, "")
        tgt_state = {"ok": True, "name": _tname, "chat_id": _tcid}
    except Exception as _te:  
        tgt_state = {"ok": False, "reason": str(_te)}
    try:
        _auth_targets = [{"name": n, "chat_id": c} for n, c in _authorized_test_targets(cfg)]
    except Exception:  
        _auth_targets = []
    import platform as _plat
    _pyfile = os.path.join(DATA, "python_exe.txt")
    _recorded = ""
    try:
        if os.path.exists(_pyfile):
            _recorded = open(_pyfile, encoding="utf-8").read().strip().splitlines()[0].strip()
    except Exception:  
        _recorded = ""
    _win = {"ok": False, "error": "not_checked"}
    try:
        from bridge.input_sender import find_wechat_window as _fww
        _h, _r = _fww()
        _win = {"ok": bool(_h), "hwnd": int(_h or 0)}
    except Exception as _we:  
        _win = {"ok": False, "error": type(_we).__name__}
    _llm_ok = bool(llm.get("api_key") and llm.get("model") and llm.get("base_url"))
    from bridge import send_policy as _sp
    _ch_state = _sp.channel_state(cfg, dry_run=bool((cfg.get("sender") or {}).get("dry_run", True)))
    _ch = _ch_state["send_channel"]
    _dry = bool((cfg.get("sender") or {}).get("dry_run", True))
    _bindings = ((cfg.get("persona") or {}).get("bindings") or {})
    if not pstate.get("ok", True) and not any(x.get("key") == "privacy" for x in items):
        items.append({"key": "privacy", "label": "已确认隐私与试用说明",
                      "ok": False, "hint": "维护 → 阅读 docs/隐私与试用说明.md 后点「确认隐私与试用说明」"})
    if not tgt_state.get("ok") and not any(x.get("key") == "test_target" for x in items):
        items.append({"key": "test_target", "label": "已确定试发目标",
                      "ok": False, "hint": tgt_state.get("reason") or "设置唯一授权主会话或联系人"})
    details = {
        "llm": {"ok": _llm_ok, "model": str(llm.get("model") or ""),
                "base_url_host": str(llm.get("base_url") or "")[:80],
                "missing": [k for k in ("base_url", "model", "api_key") if not llm.get(k)],
                "hint": "" if _llm_ok else "设置 → 模型与接口：填写接口地址、模型名、API Key"},
        "wechat_window": _win,
        "channel": _ch_state,
        "authorized_contacts": _auth_targets,
        "test_target": tgt_state,
        "persona": {"pack": pack, "engine": str((cfg.get("persona") or {}).get("engine") or ""),
                    "default_profile": str((cfg.get("persona") or {}).get("default_profile") or ""),
                    "bindings": _bindings,
                    "profiles_ready": bool(arts),
                    "hint": "" if arts else "人格 → 绑定公开人格并编译"},
        "privacy": pstate,
        "interpreter": {"console": sys.executable, "version": _plat.python_version(),
                        "recorded": _recorded,
                        "consistent": (not _recorded) or
                        os.path.realpath(_recorded).lower() == os.path.realpath(sys.executable).lower(),
                        "hint": "" if ((not _recorded) or
                                       os.path.realpath(_recorded).lower() == os.path.realpath(sys.executable).lower())
                        else "安装/服务/控制台解释器不一致：用安装时的解释器启动控制台"},
    }
    return {"items": items, "ready": all(x["ok"] for x in items), "details": details}


def grant_privacy_consent() -> dict:
    """用户确认当前隐私与试用说明版本（写 config.override.yaml，保留其它配置）。

    CO-R10-003：记录当前内置版本、确认时间与来源事件；重启后按落盘配置复核。
    """
    from bridge import privacy as _priv
    d = _override()
    rec = _priv.grant(d)
    schema.set_path(d, "privacy.doc_version", rec["doc_version"])
    schema.set_path(d, "privacy.consent_version", rec["consent_version"])
    schema.set_path(d, "privacy.consent_at", rec["consent_at"])
    _atomic_write(OVERRIDE, yaml.safe_dump(d, allow_unicode=True, sort_keys=False))
    event = {"at": int(time.time()), "time": time.strftime("%Y-%m-%d %H:%M:%S"),
             "source": "console", "action": "privacy_consent",
             "doc_version": rec["doc_version"], "consent_version": rec["consent_version"],
             "consent_at": rec["consent_at"]}
    try:
        led = os.path.join(DATA, "privacy_consent.jsonl")
        os.makedirs(DATA, exist_ok=True)
        with open(led, "a", encoding="utf-8") as f:
            f.write(json.dumps(event, ensure_ascii=False) + "\n")
    except OSError:
        pass
    try:
        from bridge.delivery_kit import config_history as _ch
        _ch.snapshot("privacy_consent")
    except Exception:
        pass
    cfg = load_config(os.path.join(ROOT, "config.yaml"))
    return {"ok": True, "privacy": _priv.state(cfg), "event": event}


def llm_test() -> dict:
    cfg = load_config(os.path.join(ROOT, "config.yaml"))
    llm = cfg.get("llm") or {}
    if not (llm.get("api_key") and llm.get("model") and llm.get("base_url")):
        raise ValueError("模型配置不完整（Key / 模型名 / 接口地址）")
    from bridge.llm import LLMClient
    t0 = time.time()
    try:
        txt = LLMClient(cfg).chat([{"role": "user", "content": "只回复两个字母：ok"}],
                                  max_tokens=8, thinking="disabled")
    except Exception as e:  
        raise ValueError(f"调用失败：{type(e).__name__}: {str(e)[:120]}") from None
    return {"ok": True, "ms": int((time.time() - t0) * 1000), "reply": str(txt)[:40]}



class Handler(BaseHTTPRequestHandler):
    server_version = "ProjectAConsole/3.1"
    sys_version = ""

    def log_message(self, fmt, *args):  
        return

    
    def _send(self, code: int, body: bytes, ctype: str = "application/json; charset=utf-8",
              extra: dict | None = None):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Content-Security-Policy",
                         "default-src 'self'; script-src 'self' 'unsafe-inline'; "
                         "style-src 'self' 'unsafe-inline'; img-src 'self' data:; "
                         "connect-src 'self'; frame-ancestors 'none'; base-uri 'none'")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _json(self, code: int, obj, extra: dict | None = None):
        
        
        
        try:
            body = json.dumps(obj, ensure_ascii=False, allow_nan=False).encode("utf-8")
        except ValueError as e:
            body = json.dumps({"detail": "响应含非法数值（NaN/Inf），请检查配置"[:200],
                               "error": str(e)[:200]}, ensure_ascii=False).encode("utf-8")
            code = 500
        self._send(code, body, extra=extra)

    def _err(self, code: int, msg: str):
        self._json(code, {"detail": msg})

    
    def _host_ok(self) -> bool:
        host = (self.headers.get("Host") or "").split(":")[0]
        return host in ("127.0.0.1", "localhost", "::1")

    def _origin_ok(self) -> bool:
        origin = self.headers.get("Origin")
        if not origin:
            return True
        host = (self.headers.get("Host") or "").strip()
        return origin.rstrip("/") in (f"http://{host}", f"https://{host}")

    def _session_ok(self) -> bool:
        cookie = self.headers.get("Cookie") or ""
        m = re.search(r"projecta_session=([^;]+)", cookie)
        return bool(m and valid_session(m.group(1)))

    def _csrf_ok(self) -> bool:
        cookie = self.headers.get("Cookie") or ""
        m = re.search(r"projecta_session=([^;]+)", cookie)
        return bool(m and hmac.compare_digest(self.headers.get("x-csrf", ""), m.group(1)))

    def _body(self) -> dict:
        n = int(self.headers.get("Content-Length") or 0)
        if n > MAX_BODY:
            raise ValueError("请求过大")
        raw = self.rfile.read(n) if n else b"{}"
        return json.loads(raw.decode("utf-8") or "{}")

    
    def do_GET(self):  
        try:
            return self._do_GET()
        except Exception as e:  
            LOG.exception("console GET failed: %r", e)
            return self._err(500, "内部错误")

    def _do_GET(self):
        if not self._host_ok():
            return self._err(HTTPStatus.FORBIDDEN, "只允许本机访问")
        u = urlparse(self.path)
        if u.path in ("/", "/index.html"):
            return self._static("index.html", "text/html; charset=utf-8")
        if u.path.startswith("/static/"):
            name = os.path.basename(u.path)
            ctype = "application/javascript; charset=utf-8" if name.endswith(".js") else \
                    "text/css; charset=utf-8" if name.endswith(".css") else "application/octet-stream"
            return self._static(name, ctype)
        if u.path == "/health":
            
            
            return self._json(200, {"ok": True, "app": "projecta-console",
                                    "pid": os.getpid(), "version": _version()})
        if not u.path.startswith("/api/"):
            return self._err(404, "not found")
        if u.path == "/api/session":
            if not self._session_ok():
                return self._err(401, "未登录")
            return self._json(200, {"csrf": self._cookie_token()})
        
        if not self._session_ok():
            return self._err(401, "请先输入访问码")
        qs = parse_qs(u.query)
        try:
            if u.path == "/api/agents":
                return self._json(200, api_agents())
            if u.path == "/api/status":
                return self._json(200, api_status())
            if u.path == "/api/messages":
                return self._json(200, api_messages(
                    int((qs.get("limit") or ["60"])[0]), (qs.get("chat") or [""])[0]))
            if u.path == "/api/tasks":
                return self._json(200, api_tasks(int((qs.get("limit") or ["40"])[0])))
            if u.path == "/api/outbox":
                return self._json(200, api_outbox(int((qs.get("limit") or ["40"])[0])))
            if u.path == "/api/outbox_review":
                return self._json(200, api_outbox_review(
                    int((qs.get("limit") or ["40"])[0])))
            if u.path == "/api/reminders":
                return self._json(200, api_reminders(
                    int((qs.get("limit") or ["60"])[0]),
                    (qs.get("chat_id") or [""])[0]))
            if u.path == "/api/group_reminders":
                return self._json(200, api_group_reminders((qs.get("chat_id") or [""])[0]))
            if u.path == "/api/v4":
                return self._json(200, api_v4(str((qs.get("profile") or [""])[0])))
            if u.path == "/api/v4/world":
                return self._json(200, api_v4_world(
                    str((qs.get("profile") or [""])[0])))
            if u.path == "/api/v4/core":
                return self._json(200, api_v4_core(str((qs.get("profile") or [""])[0])))
            if u.path == "/api/v4/shadow":
                return self._json(200, api_v4_shadow(
                    int((qs.get("limit") or ["100"])[0] or 100)))
            if u.path == "/api/v4/ledger":
                return self._json(200, api_v4_ledger(
                    str((qs.get("chat_id") or [""])[0]),
                    str((qs.get("profile") or [""])[0])))
            if u.path == "/api/v4/scene":
                return self._json(200, api_v4_scene(str((qs.get("chat_id") or [""])[0])))
            if u.path == "/api/v4/scene/templates":
                return self._json(200, api_v4_scene_templates())
            if u.path == "/api/persona":
                return self._json(200, api_persona(str((qs.get("profile") or [""])[0])))
            if u.path == "/api/persona/edit":
                return self._json(200, api_persona_edit(
                    str((qs.get("profile") or [""])[0])))
            if u.path == "/api/persona/autodraft":
                try:
                    return self._json(200, api_persona_autodraft(
                        str((qs.get("profile") or [""])[0])))
                except ValueError as e:
                    return self._err(400, str(e))
            if u.path == "/api/persona/material":
                try:
                    return self._json(200, api_material(
                        str((qs.get("kind") or [""])[0]),
                        str((qs.get("profile") or [""])[0])))
                except ValueError as e:
                    return self._err(400, str(e))
            if u.path == "/api/onboarding":
                return self._json(200, api_onboarding())
            if u.path == "/api/privacy/status":
                from bridge import privacy as _priv
                return self._json(200, _priv.state(
                    load_config(os.path.join(ROOT, "config.yaml"))))
            if u.path == "/api/delivery":
                from bridge.web import delivery_api as _da
                op = (qs.get("op") or [""])[0]
                try:
                    if op == "doctor":
                        return self._json(200, _da.doctor())
                    if op == "capacity":
                        return self._json(200, _da.capacity())
                    if op == "config_history":
                        return self._json(200, {"items": _da.config_versions()})
                    if op == "update_status":
                        return self._json(200, _da.update_status())
                    if op == "industry_list":
                        return self._json(200, {"items": _da.industry_list()})
                    if op == "industry_preview":
                        return self._json(200, _da.industry_preview((qs.get("id") or [""])[0]))
                    if op == "logs":
                        return self._json(200, _da.logs_tail(int((qs.get("lines") or ["200"])[0])))
                    if op == "system":
                        return self._json(200, _da.system_stats())
                    if op == "dbcheck":
                        return self._json(200, _da.db_check())
                    if op == "test_status":
                        return self._json(200, test_send_status(
                            str((qs.get("id") or [""])[0])))
                    if op == "selfheal":
                        return self._json(200, _da.selfheal_diagnose())
                    return self._err(400, f"未知 op：{op}")
                except Exception as e:  
                    return self._err(400, str(e))
            if u.path == "/api/delivery/diag/file":
                name = os.path.basename((qs.get("name") or [""])[0])
                fp = os.path.join(ROOT, "data", "diag", name)
                if not re.match(r"^ProjectA_diag_[0-9_]+\.zip$", name) or not os.path.exists(fp):
                    return self._err(404, "诊断包不存在")
                return self._send(200, open(fp, "rb").read(), "application/zip",
                                  {"Content-Disposition": f'attachment; filename="{name}"'})
            if u.path == "/api/backups":
                return self._json(200, api_backups())
            if u.path == "/api/updates":
                return self._json(200, api_updates())
            if u.path == "/api/export":
                try:
                    return self._json(200, export_chat(str((qs.get("chat_id") or [""])[0])))
                except ValueError as e:
                    return self._err(400, str(e))
            if u.path == "/api/unknown":
                return self._json(200, api_unknown())
            if u.path == "/api/audit":
                _full = str((qs.get("full") or ["0"])[0]).lower() in ("1", "true", "yes")
                return self._json(200, api_audit(full=_full))
            if u.path == "/api/followups":
                return self._json(200, api_followups(int((qs.get("hours") or ["72"])[0])))
            if u.path == "/api/kb":
                return self._json(200, api_kb(str((qs.get("scope") or [""])[0])))
            if u.path == "/api/binding":
                return self._json(200, api_binding(str((qs.get("chat_id") or [""])[0])))
            if u.path == "/api/business/rules":
                return self._json(200, api_business_rules())
            if u.path == "/api/groups":
                return self._json(200, api_groups())
            if u.path == "/api/versions":
                return self._json(200, api_versions())
            if u.path == "/api/handoffs":
                return self._json(200, api_handoffs())
            if u.path == "/api/memory/status":
                return self._json(200, memory_job(str((qs.get("chat_id") or [""])[0])))
            if u.path == "/api/memory":
                try:
                    return self._json(200, api_memory(str((qs.get("chat_id") or [""])[0])))
                except ValueError as e:
                    return self._err(400, str(e))
            if u.path == "/api/memory_import/options":
                return self._json(200, api_memory_import_options())
            if u.path == "/api/memory_import/preview":
                try:
                    return self._json(200, api_memory_import_preview(
                        str((qs.get("chat_id") or [""])[0]),
                        int((qs.get("from_ts") or ["0"])[0])))
                except ValueError as e:
                    return self._err(400, str(e))
            if u.path == "/api/memory_import/status":
                return self._json(200, memory_import_status(str((qs.get("chat_id") or [""])[0])))
            if u.path == "/api/group_memory":
                try:
                    return self._json(200, api_group_memory(
                        str((qs.get("chat_id") or [""])[0]),
                        int((qs.get("days") or ["365"])[0]),
                        int((qs.get("limit") or ["365"])[0])))
                except ValueError as e:
                    return self._err(400, str(e))
            if u.path == "/api/growth":
                return self._json(200, api_growth())
            if u.path == "/api/proactive":
                return self._json(200, api_proactive(int((qs.get("limit") or ["20"])[0])))
            if u.path == "/api/connections":
                return self._json(200, api_connections())
            if u.path == "/api/settings":
                return self._json(200, api_settings())
            if u.path == "/api/config":
                return self._json(200, api_config())
            if u.path == "/api/personas":
                return self._json(200, api_personas())
            if u.path == "/api/contacts":
                return self._json(200, api_contacts())
            if u.path == "/api/modes":
                return self._json(200, api_modes())
            if u.path == "/api/cost":
                return self._json(200, api_cost(
                    int((qs.get("days") or ["30"])[0] or 30)))
            if u.path == "/api/logs":
                return self._json(200, api_logs(int((qs.get("lines") or ["150"])[0])))
        except Exception as e:  
            return self._err(500, f"读取失败：{type(e).__name__}")
        return self._err(404, "not found")

    def do_POST(self):  
        try:
            return self._do_POST()
        except MaintenanceBusy as e:
            
            LOG.warning("维护操作争用（409）: %r", e)
            return self._err(HTTPStatus.CONFLICT, str(e))
        except Exception as e:  
            LOG.exception("console POST failed: %r", e)
            return self._err(500, "内部错误")

    def _do_POST(self):
        if not self._host_ok():
            return self._err(HTTPStatus.FORBIDDEN, "只允许本机访问")
        if not self._origin_ok():
            return self._err(HTTPStatus.FORBIDDEN, "请求来源不匹配")
        u = urlparse(self.path)
        if u.path == "/api/session":
            ip = self.client_address[0]
            try:
                data = self._body()
            except Exception:  
                return self._err(400, "请求格式错误")
            throttled, ok = login_check(ip, str(data.get("code") or ""))
            if throttled:
                return self._err(429, "尝试过多，请一分钟后重试")
            if not ok:
                return self._err(401, "访问码不正确")
            token = issue_session()
            return self._json(200, {"csrf": token},
                              extra={"Set-Cookie": f"projecta_session={token}; HttpOnly; "
                                                  f"SameSite=Strict; Path=/; Max-Age={SESSION_TTL}"})
        if not self._session_ok():
            return self._err(401, "请先输入访问码")
        if not self._csrf_ok():
            return self._err(403, "操作验证失效，请刷新页面")
        if u.path == "/api/delivery":
            from bridge.web import delivery_api as _da
            try:
                d = self._body()
                op = str(d.get("op") or "")
                if op == "backup":
                    return self._json(200, _da.backup_now())
                if op == "diag_preview":
                    return self._json(200, _da.diag_preview())
                if op == "diag":
                    return self._json(200, _da.diag_bundle())
                if op == "export":
                    
                    
                    from bridge.delivery_kit.export import validate_days
                    return self._json(200, _da.export_messages(
                        str(d.get("chat_id") or ""),
                        validate_days(d["days"] if "days" in d else 30),
                        str(d.get("fmt") or "md")))
                if op == "update_check":
                    return self._json(200, _da.update_check())
                if op == "update_download":
                    return self._json(200, _da.update_download())
                if op == "update_apply":
                    return self._json(200, _da.update_apply(
                        str(d.get("file") or ""), str(d.get("confirm") or "")))
                if op == "config_diff":
                    return self._json(200, _da.config_diff(str(d.get("name") or "")))
                if op == "config_restore":
                    return self._json(200, _da.config_restore(
                        str(d.get("name") or ""), str(d.get("confirm") or "")))
                if op == "retention_plan":
                    return self._json(200, _da.retention_plan(int(d.get("days") or 90)))
                if op == "retention_apply":
                    return self._json(200, _da.retention_apply(
                        int(d.get("days") or 90), str(d.get("confirm") or "")))
                if op == "persona_export":
                    return self._json(200, _da.persona_export(str(d.get("profile") or "")))
                if op == "persona_validate":
                    return self._json(200, _da.persona_validate(str(d.get("path") or "")))
                if op == "persona_import":
                    return self._json(200, _da.persona_import(
                        str(d.get("path") or ""), bool(d.get("force")), bool(d.get("build", True))))
                if op == "persona_rebuild":
                    return self._json(200, _da.public_rebuild())
                if op == "industry_apply":
                    return self._json(200, _da.industry_apply(
                        str(d.get("id") or ""), str(d.get("confirm") or "")))
                if op == "kb_import":
                    return self._json(200, _da.kb_import(
                        str(d.get("path") or ""), str(d.get("scope") or "")))
                if op == "db_backup":
                    return self._json(200, _da.db_backup())
                if op == "db_vacuum":
                    return self._json(200, _da.db_vacuum())
                if op == "selfheal_repair":
                    return self._json(200, _da.selfheal_repair(str(d.get("action") or "")))
                return self._err(400, f"未知 op：{op}")
            except ValueError as e:
                return self._err(400, str(e))
            except Exception as e:  
                return self._err(500, str(e))
        if u.path == "/api/config":
            try:
                data = self._body()
                return self._json(200, save_config(str(data.get("path") or ""), data.get("value")))
            except ValueError as e:
                return self._err(400, str(e))
        if u.path == "/api/modes":
            try:
                return self._json(200, save_mode(self._body()))
            except ValueError as e:
                return self._err(400, str(e))
        if u.path == "/api/contacts":
            try:
                data = self._body()
                return self._json(200, save_contacts(data.get("contacts")))
            except ValueError as e:
                return self._err(400, str(e))
        if u.path == "/api/reminders":
            try:
                data = self._body()
                return self._json(200, add_reminder(
                    data.get("text"), data.get("due_ts"), data.get("chat_id") or ""))
            except ValueError as e:
                return self._err(400, str(e))
        if u.path == "/api/reminders/cancel":
            try:
                data = self._body()
                return self._json(200, cancel_reminder(data.get("id")))
            except ValueError as e:
                return self._err(400, str(e))
        if u.path == "/api/outbox_review/dismiss":
            try:
                data = self._body()
                return self._json(200, dismiss_outbox_review(data.get("msg_id")))
            except ValueError as e:
                return self._err(400, str(e))
        if u.path == "/api/group_reminders/init":
            return self._json(200, init_group_reminders())
        if u.path == "/api/group_reminders":
            try:
                data = self._body()
                return self._json(200, add_group_reminder(
                    data.get("chat_id"), data.get("time_hm"), data.get("text")))
            except ValueError as e:
                return self._err(400, str(e))
        if u.path == "/api/group_reminders/delete":
            try:
                data = self._body()
                return self._json(200, delete_group_reminder(data.get("id")))
            except ValueError as e:
                return self._err(400, str(e))
        if u.path == "/api/v4":
            try:
                return self._json(200, save_v4(self._body()))
            except schema.V4BudgetError as e:
                return self._json(400, {"detail": str(e), "fields": e.fields})
            except ValueError as e:
                return self._err(400, str(e))
        if u.path == "/api/v4/import":
            try:
                data = self._body()
                if str(data.get("confirm") or "") != "IMPORT":
                    raise ValueError("需要 confirm=IMPORT")
                return self._json(200, api_v4_import(str(data.get("path") or ""),
                                                     str(data.get("profile") or "")))
            except ValueError as e:
                return self._err(400, str(e))
        if u.path == "/api/v4/export":
            try:
                return self._json(200, api_v4_export())
            except ValueError as e:
                return self._err(400, str(e))
        if u.path == "/api/v4/world":
            try:
                data = self._body()
                return self._json(200, save_v4_world(data))
            except ValueError as e:
                return self._err(400, str(e))
        if u.path == "/api/v4/compile":
            try:
                data = self._body()
                return self._json(200, api_v4_compile(str(data.get("profile") or "")))
            except ValueError as e:
                return self._err(400, str(e))
        if u.path == "/api/v4/core/diff":
            try:
                data = self._body()
                return self._json(200, api_v4_core_diff(
                    str(data.get("profile") or ""), int(data.get("v1") or 0),
                    int(data.get("v2") or 0)))
            except (ValueError, TypeError) as e:
                return self._err(400, str(e))
        if u.path == "/api/v4/core/init":
            try:
                data = self._body()
                return self._json(200, init_v4_core(str(data.get("profile") or "")))
            except ValueError as e:
                return self._err(400, str(e))
        if u.path == "/api/v4/ledger/sync":
            try:
                data = self._body()
                return self._json(200, sync_v4_ledger(
                    str(data.get("chat_id") or ""), str(data.get("profile") or ""),
                    str(data.get("scope") or "")))
            except ValueError as e:
                return self._err(400, str(e))
        if u.path == "/api/v4/core/activate":
            try:
                data = self._body()
                return self._json(200, api_v4_core_activate(
                    str(data.get("profile") or ""), int(data.get("version") or 0)))
            except (ValueError, TypeError) as e:
                return self._err(400, str(e))
        if u.path == "/api/v4/canon":
            try:
                data = self._body()
                return self._json(200, api_v4_canon(str(data.get("profile") or "")))
            except ValueError as e:
                return self._err(400, str(e))
        if u.path == "/api/v4/canon/apply":
            try:
                data = self._body()
                return self._json(200, api_v4_canon_apply(str(data.get("profile") or "")))
            except ValueError as e:
                return self._err(400, str(e))
        if u.path == "/api/v4/scene":
            try:
                return self._json(200, save_v4_scene(self._body()))
            except ValueError as e:
                return self._err(400, str(e))
        if u.path == "/api/v4/scene/template":
            try:
                return self._json(200, save_v4_scene_template(self._body()))
            except ValueError as e:
                return self._err(400, str(e))
        if u.path == "/api/v4/scene/template/delete":
            try:
                return self._json(200, delete_v4_scene_template(self._body()))
            except ValueError as e:
                return self._err(400, str(e))
        if u.path == "/api/v4/bootstrap":
            try:
                return self._json(200, api_v4_bootstrap(self._body()))
            except ValueError as e:
                return self._err(400, str(e))
        if u.path == "/api/v4/scene/template/apply":
            try:
                return self._json(200, apply_v4_scene_template(self._body()))
            except ValueError as e:
                return self._err(400, str(e))
        if u.path == "/api/persona/binding":
            try:
                data = self._body()
                return self._json(200, save_persona_binding(
                    str(data.get("chat_id") or ""), str(data.get("profile") or "")))
            except ValueError as e:
                return self._err(400, str(e))
        if u.path == "/api/persona/edit":
            try:
                data = self._body()
                return self._json(200, save_persona_edit(data))
            except ValueError as e:
                return self._err(400, str(e))
        if u.path == "/api/kb":
            try:
                return self._json(200, kb_add(self._body()))
            except ValueError as e:
                return self._err(400, str(e))
        if u.path == "/api/kb/update":
            try:
                return self._json(200, kb_update(self._body()))
            except ValueError as e:
                return self._err(400, str(e))
        if u.path == "/api/kb/delete":
            try:
                data = self._body()
                return self._json(200, kb_delete(data.get("id")))
            except ValueError as e:
                return self._err(400, str(e))
        if u.path == "/api/binding":
            try:
                return self._json(200, binding_set(self._body()))
            except ValueError as e:
                return self._err(400, str(e))
        if u.path == "/api/handoff/resume":
            try:
                return self._json(200, resume_handoff(str(self._body().get("chat_id") or "")))
            except ValueError as e:
                return self._err(400, str(e))
        if u.path == "/api/delete":
            try:
                data = self._body()
                return self._json(200, delete_chat(str(data.get("chat_id") or ""),
                                                  str(data.get("confirm") or "")))
            except ValueError as e:
                return self._err(400, str(e))
        if u.path == "/api/service":
            try:
                data = self._body()
                return self._json(200, service_action(str(data.get("action") or "")))
            except ValueError as e:
                return self._err(400, str(e))
        if u.path == "/api/backup/restore":
            try:
                data = self._body()
                if str(data.get("confirm") or "") != "RESTORE":
                    raise ValueError("需要 confirm=RESTORE")
                return self._json(200, restore_backup(str(data.get("file") or "")))
            except (ValueError, RuntimeError) as e:
                
                return self._err(400, str(e))
        if u.path == "/api/test_send":
            try:
                data = self._body()
                return self._json(200, test_send(data.get("text"), data.get("target")))
            except ValueError as e:
                return self._err(400, str(e))
        if u.path == "/api/privacy/consent":
            try:
                return self._json(200, grant_privacy_consent())
            except Exception as e:  
                return self._err(400, str(e))
        if u.path == "/api/outbox/action":
            try:
                data = self._body()
                return self._json(200, outbox_action(data.get("id"), str(data.get("action") or "")))
            except ValueError as e:
                return self._err(400, str(e))
        if u.path == "/api/upgrade/check":
            try:
                data = self._body()
                return self._json(200, upgrade_check(str(data.get("file") or "")))
            except ValueError as e:
                return self._err(400, str(e))
        if u.path == "/api/upgrade":
            try:
                data = self._body()
                return self._json(200, upgrade_run(str(data.get("file") or ""),
                                                   str(data.get("confirm") or "")))
            except ValueError as e:
                return self._err(400, str(e))
        if u.path == "/api/rollback":
            try:
                data = self._body()
                return self._json(200, rollback_run(str(data.get("version") or ""),
                                                    str(data.get("confirm") or "")))
            except ValueError as e:
                return self._err(400, str(e))
        if u.path == "/api/business/rules":
            try:
                return self._json(200, save_business_rules(self._body()))
            except ValueError as e:
                return self._err(400, str(e))
        if u.path == "/api/groups":
            try:
                return self._json(200, save_groups(self._body()))
            except ValueError as e:
                return self._err(400, str(e))
        if u.path == "/api/memory/update":
            try:
                data = self._body()
                return self._json(200, memory_update(str(data.get("chat_id") or "")))
            except ValueError as e:
                return self._err(400, str(e))
        if u.path == "/api/memory_import":
            try:
                data = self._body()
                return self._json(200, memory_import_start(
                    str(data.get("chat_id") or ""), int(data.get("from_ts") or 0)))
            except ValueError as e:
                return self._err(400, str(e))
        if u.path == "/api/group_memory/update":
            try:
                data = self._body()
                return self._json(200, group_memory_update(str(data.get("chat_id") or "")))
            except ValueError as e:
                return self._err(400, str(e))
        if u.path == "/api/group_memory/rebuild":
            try:
                data = self._body()
                return self._json(200, group_memory_rebuild(
                    str(data.get("chat_id") or ""), int(data.get("days") or 365)))
            except ValueError as e:
                return self._err(400, str(e))
        if u.path == "/api/memory/rebuild":
            try:
                data = self._body()
                return self._json(200, memory_rebuild(str(data.get("chat_id") or "")))
            except ValueError as e:
                return self._err(400, str(e))
        if u.path == "/api/growth/archive":
            try:
                data = self._body()
                return self._json(200, archive_goal(data.get("id")))
            except ValueError as e:
                return self._err(400, str(e))
        if u.path == "/api/persona/material":
            try:
                data = self._body()
                return self._json(200, save_material(
                    str(data.get("kind") or ""), data.get("text"),
                    str(data.get("profile") or "")))
            except ValueError as e:
                return self._err(400, str(e))
        if u.path == "/api/llm/test":
            try:
                return self._json(200, llm_test())
            except ValueError as e:
                return self._err(400, str(e))
        if u.path == "/api/action":
            try:
                data = self._body()
                name = str(data.get("name") or "")
                if name == "restart":
                    return self._json(200, restart_service())
                return self._json(200, run_action(name))
            except ValueError as e:
                return self._err(400, str(e))
        if u.path == "/api/settings":
            try:
                data = self._body()
                out = set_setting(str(data.get("key") or ""), data.get("value"))
                return self._json(200, out)
            except ValueError as e:
                return self._err(400, str(e))
            except Exception as e:  
                return self._err(500, f"写入失败：{type(e).__name__}")
        return self._err(404, "not found")

    
    def _static(self, name: str, ctype: str):
        fp = os.path.join(STATIC, name)
        if not os.path.isfile(fp):
            return self._err(404, "not found")
        with open(fp, "rb") as f:
            body = f.read()
        self._send(200, body, ctype)

    def _cookie_token(self) -> str:
        cookie = self.headers.get("Cookie") or ""
        m = re.search(r"projecta_session=([^;]+)", cookie)
        return m.group(1) if m else ""


class ConsoleServer(ThreadingHTTPServer):
    """Windows 下必须关掉 SO_REUSEADDR，否则端口被占也能"绑成功"，检测形同虚设。"""
    allow_reuse_address = False
    daemon_threads = True


def _console_alive(port: int) -> dict | None:
    """探测某个端口上是不是本项目的控制台；是则返回健康信息。"""
    import urllib.request
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{int(port)}/health",
                                    timeout=1.5) as r:
            d = json.loads(r.read().decode("utf-8") or "{}")
        return d if d.get("app") == "projecta-console" else None
    except Exception:  
        return None


def serve(port: int = 625, code: str | None = None, open_browser: bool = False) -> None:
    
    try:
        import sys
        sys.stdout.reconfigure(line_buffering=True)
    except Exception:  
        pass
    if code:
        _atomic_write(ACCESS_PATH, code)
    
    try:
        _ensure_group_reminders()
    except Exception:  
        pass
    paths.ensure_dirs()
    key = access_code()
    
    
    
    for cand in (port, port + 1, port + 2):
        alive = _console_alive(cand)
        if alive:
            url = f"http://127.0.0.1:{cand}"
            print(f"控制台已在运行：{url}（pid {alive.get('pid')}，不再启动第二个）")
            print("   要重启请先关掉那个窗口，或结束该进程后重新启动。")
            if open_browser:
                try:
                    import webbrowser as _wb
                    _wb.open(url)
                except Exception:  
                    pass
            return
    
    httpd = None
    want = port
    for cand in (port, port + 1, port + 2):
        try:
            httpd = ConsoleServer(("127.0.0.1", cand), Handler)
            port = cand
            break
        except OSError as e:
            print(f"⚠️ 端口 {cand} 被占用：{e}")
    if httpd is None:
        print("❌ 625–627 都被占用，无法启动控制台。")
        print("   请先关掉占用端口的程序，或用 --port 指定其它端口。")
        raise SystemExit(1)
    if port != want:
        print(f"（{want} 被占用，已自动改用 {port}）")
    try:
        _atomic_write(os.path.join(DATA, "console.port"), str(port))
    except Exception:  
        pass
    print("=" * 58)
    print(f" ProjectA 控制台  http://127.0.0.1:{port}")
    print(f" 访问码：{key}")
    print(f" （已写入 {ACCESS_PATH}，可随时改文件后重启）")
    print("=" * 58)
    if open_browser:
        try:
            import threading as _th, webbrowser as _wb, time as _t
            _th.Timer(1.0, lambda: _wb.open(f"http://127.0.0.1:{port}")).start()
        except Exception:  
            pass
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\n已停止。")
    finally:
        
        
        try:
            fp = os.path.join(DATA, "console.port")
            if os.path.exists(fp) and open(fp, encoding="utf-8").read().strip() == str(port):
                os.remove(fp)
        except Exception:  
            pass
        try:
            httpd.server_close()
        except Exception:  
            pass


if __name__ == "__main__":
    try:
        from bridge.delivery_kit import crashhook
        crashhook.install()
    except Exception:  
        pass
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=625)
    ap.add_argument("--code", default=None)
    ap.add_argument("--open", action="store_true", help="启动后自动打开浏览器")
    a = ap.parse_args()
    serve(a.port, a.code, a.open)
