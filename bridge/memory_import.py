# -*- coding: utf-8 -*-
"""bridge.memory_import — 可选导入本机历史（v4.4.2）

默认：新装助手只从安装时刻开始记忆；
本模块：让用户在控制台**显式选择**某个好友/群，把该会话在本机微信里的旧历史
纳入记忆（设置 memory_start / group_memory_start 后重建）。

边界：
  · 只读 messages 表，不删任何消息；
  · 群聊最多 365 天；好友按 chat_memory 的既有上限；
  · 后台线程跑，控制台可查状态；
  · 导入前必须由用户确认。
"""
from __future__ import annotations

import threading
import time
from types import SimpleNamespace

_JOBS: dict[str, dict] = {}
_JOBS_LOCK = threading.Lock()  


def _is_group(cid: str) -> bool:
    return str(cid or "").endswith("@chatroom")


def _cfg_chats(cfg: dict) -> list[dict]:
    out = []
    for c in ((cfg.get("wechat") or {}).get("contacts") or []):
        if c.get("is_group"):
            continue
        out.append({"id": str(c.get("wxid") or ""), "name": str(c.get("name") or ""),
                    "kind": "好友"})
    for g in (((cfg.get("wechat") or {}).get("groups") or {}).get("allow") or []):
        out.append({"id": str(g.get("chatroom") or ""), "name": str(g.get("name") or ""),
                    "kind": "群"})
    return [x for x in out if x["id"]]


def options(store, cfg: dict) -> list[dict]:
    out = []
    for c in _cfg_chats(cfg):
        with store._lock:
            r = store.conn.execute(
                "SELECT COUNT(*) n, MIN(ts) a, MAX(ts) b FROM messages"
                " WHERE chat_id=? AND dup_of IS NULL", (c["id"],)).fetchone()
        c = dict(c)
        c["messages"] = int(r["n"] or 0)
        c["first_ts"] = int(r["a"] or 0)
        c["last_ts"] = int(r["b"] or 0)
        c["time_range"] = (
            time.strftime("%Y-%m-%d", time.localtime(c["first_ts"])) + " ~ " +
            time.strftime("%Y-%m-%d", time.localtime(c["last_ts"])))
        out.append(c)
    return out


def preview(store, chat_id: str, from_ts: int = 0) -> dict:
    cid = str(chat_id or "")
    if not cid:
        raise ValueError("缺少 chat_id")
    with store._lock:
        r = store.conn.execute(
            "SELECT COUNT(*) n, MIN(ts) a, MAX(ts) b FROM messages"
            " WHERE chat_id=? AND dup_of IS NULL AND ts>=?", (cid, int(from_ts or 0))).fetchone()
    return {"chat_id": cid, "from_ts": int(from_ts or 0),
            "messages": int(r["n"] or 0),
            "first_ts": int(r["a"] or 0), "last_ts": int(r["b"] or 0),
            "is_group": _is_group(cid)}


def _set_start(store, chat_id: str, from_ts: int) -> None:
    key = (f"group_memory_start:{chat_id}" if _is_group(chat_id)
           else f"memory_start:{chat_id}")
    
    
    _ts = int(from_ts or 0)
    store.set_state(key, {"ts": _ts, "all": _ts == 0})


def start_import(store, llm, chat_id: str, from_ts: int = 0) -> dict:
    cid = str(chat_id or "")
    if not cid:
        raise ValueError("缺少 chat_id")
    with _JOBS_LOCK:
        if (_JOBS.get(cid) or {}).get("state") == "running":
            return {"ok": True, "started": False, "reason": "已在导入中"}
        
        
        try:
            _set_start(store, cid, from_ts)
        except Exception:
            raise  
        _JOBS[cid] = {"state": "running", "started": time.strftime("%H:%M:%S"),
                      "from_ts": int(from_ts or 0)}

    def worker():
        try:
            if _is_group(cid):
                from bridge import group_memory as gm
                gm.ensure(store)
                r = gm.rebuild(store, llm, cid, days=365)
            else:
                from bridge import chat_memory as cm
                r = cm.rebuild(store, SimpleNamespace(llm=llm), cid)
            
            if isinstance(r, dict) and r.get("ok") is False:
                raise RuntimeError(str(r.get("error") or "重建返回失败")[:240])
            _JOBS[cid] = {"state": "done", "finished": time.strftime("%H:%M:%S"),
                          "result": r}
        except Exception as e:  
            _JOBS[cid] = {"state": "error", "error": repr(e)[:240]}

    threading.Thread(target=worker, daemon=True).start()
    return {"ok": True, "started": True, "chat_id": cid, "from_ts": int(from_ts or 0)}


def status(chat_id: str) -> dict:
    return dict(_JOBS.get(str(chat_id or "")) or {"state": "idle"})
