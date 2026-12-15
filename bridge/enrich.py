# -*- coding: utf-8 -*-
"""bridge/enrich.py — 非文字内容入库即转写（2026-12-09）

背景（用户要求）：群友 A 发图、群友 B @ 助手问图里的事，助手读不到；
且旧链接/附件一旦无法重新抓取，记忆里就什么也不剩。

做法：**入库时就把内容转成文字**，写回 messages.content（并同步全文索引），
于是历史、召回、群摘要都能搜到；原文件丢失也不影响回忆。

原则：
- 只描述看得到的：主体、动作、场景、图上文字；不推测关系与背景。
- 失败就说失败，不编（返回空串，由调用方决定是否记"[未取到]"）。

F-042（持久任务 + 固定活 worker）：
- 任务状态存进现有 SQLite Store 的 enrich_tasks 表（bridge/media_queue.py），
  唯一键 (chat_id, msg_key, asset_version)；同键重复投递只保留一项。
- 进程级固定最多 3 个实际活 worker（线程不随消息增长），待处理上限 64；
  超限请求以 rejected 落库（可回读、可人工 retry_task），不静默丢失。
- 重启后 running 任务回收为 pending；消息/会话被删除后，旧任务不再写回正文。
- 语音继续由 loop 的 _voice_text 主入口转写一次，这里直接跳过。
"""

from __future__ import annotations

import hashlib
import logging
import os
import queue
import re
import threading
import time

from bridge import media_queue as _mq
from bridge import media as _media

LOG = logging.getLogger("enrich")  


_MAX_CONCURRENT = 3
_MAX_QUEUE = _mq.MAX_PENDING


_WORKERS: list[dict] = []
_WORKERS_LOCK = threading.RLock()
_WAKE = threading.Condition()
_RUNTIME: dict[int, dict] = {}       
_RECOVERED: set[str] = set()         
_SPAWN_SEQ = 0


def _register_runtime(store, llm=None, cfg=None) -> None:
    if store is None:
        return
    k = id(store)
    with _WORKERS_LOCK:
        ctx = _RUNTIME.get(k)
        if ctx is None:
            ctx = {"store": store, "llm": llm, "cfg": cfg}
            _RUNTIME[k] = ctx
        else:
            if llm is not None:
                ctx["llm"] = llm
            if cfg is not None:
                ctx["cfg"] = cfg
            ctx["store"] = store


def live_workers() -> int:
    """当前实际活着的 worker 线程数（≤ _MAX_CONCURRENT）。"""
    with _WORKERS_LOCK:
        return sum(1 for w in _WORKERS if w["thread"].is_alive())


def _prune_dead_locked() -> None:
    _WORKERS[:] = [w for w in _WORKERS if w["thread"].is_alive()]


def _spawn_worker(stop_ev: threading.Event) -> threading.Thread:
    """创建并启动一个 worker 线程；启动失败直接抛给 ensure_workers 处理。"""
    global _SPAWN_SEQ
    with _WORKERS_LOCK:
        _SPAWN_SEQ += 1
        idx = _SPAWN_SEQ
    t = threading.Thread(target=_worker_loop, args=(stop_ev,),
                         name="enrich-worker-%d" % idx, daemon=True)
    t.start()
    return t


def ensure_workers(store=None, llm=None, cfg=None) -> bool:
    """确保最多 3 个实际活 worker。启动第 N 个失败不会重复加满/超限。"""
    if store is not None:
        _register_runtime(store, llm, cfg)
        try:
            _path = str(getattr(store, "path", "") or id(store))
        except Exception:  
            _path = str(id(store))
        with _WORKERS_LOCK:
            if _path not in _RECOVERED:
                _mq.recover(store)
                _RECOVERED.add(_path)
    with _WORKERS_LOCK:
        _prune_dead_locked()
        while len(_WORKERS) < _MAX_CONCURRENT:
            stop_ev = threading.Event()
            try:
                t = _spawn_worker(stop_ev)
            except Exception as exc:  
                LOG.warning("转写 worker 启动失败: %r", exc)
                break
            _WORKERS.append({"thread": t, "stop": stop_ev, "name": t.name})
        return any(w["thread"].is_alive() for w in _WORKERS)



_ensure_workers = ensure_workers


def recover_tasks(store) -> int:
    """显式回收 running 任务（重启恢复入口）。"""
    n = _mq.recover(store)
    if n:
        with _WORKERS_LOCK:
            _path = str(getattr(store, "path", "") or id(store))
            _RECOVERED.add(_path)
        _notify()
    return n


def _notify() -> None:
    with _WAKE:
        _WAKE.notify_all()


def _worker_loop(stop_ev: threading.Event) -> None:
    owner = threading.current_thread().name
    while not stop_ev.is_set():
        worked = False
        with _WORKERS_LOCK:
            ctxs = list(_RUNTIME.values())
        for ctx in ctxs:
            store = ctx.get("store")
            if store is None:
                continue
            try:
                task = _mq.claim_next(store, owner)
            except Exception as exc:  
                LOG.debug("转写任务领用异常: %r", exc)
                task = {}
            if task:
                worked = True
                try:
                    _run_task(ctx, task, owner)
                except Exception as exc:  
                    LOG.warning("转写任务执行异常: %r", exc)
                break
        if not worked:
            with _WAKE:
                _WAKE.wait(0.05)


def wait_idle(store, timeout: float = 5.0) -> bool:
    """测试/收尾用：等待该库没有 pending/running 任务。"""
    deadline = time.time() + max(0.0, float(timeout))
    while True:
        try:
            rows = _mq.list_tasks(store)
            busy = [r for r in rows if r.get("status") in ("pending", "running")]
        except Exception:  
            busy = []
        if not busy:
            return True
        if time.time() >= deadline:
            return False
        time.sleep(0.02)


def _reset_for_tests() -> None:
    """停止并清空进程内 worker（仅回归/合成测试模拟进程重启时用）。"""
    with _WORKERS_LOCK:
        ws = list(_WORKERS)
        _WORKERS.clear()
        _RUNTIME.clear()
        _RECOVERED.clear()
    for w in ws:
        try:
            w["stop"].set()
        except Exception:  
            pass
    for w in ws:
        try:
            w["thread"].join(timeout=0.5)
        except Exception:  
            pass



TYPE_LABELS = {"image": "图片", "emoji": "表情", "video": "视频",
               "file": "文件", "link": "链接", "voice": "语音", "url": "链接"}


def mark(kind: str, *, failed: bool = False) -> str:
    """返回该类型的标准注入标记，如 【图片内容】 / 【视频内容·未能看到】。"""
    label = TYPE_LABELS.get(str(kind or "").strip().lower(), "附件")
    return "【%s内容%s】" % (label, "·未能看到" if failed else "")


_PROMPT_IMAGE = (
    "客观转写这张图：①画面主体是什么（人/动物/物品，能判断品种或颜色就说）；"
    "②在做什么动作；③场景；④图上可见的文字，逐字列出。"
    "只写看得到的，不要推测背景故事、人物关系或没出现的名字。"
    "如果画面模糊到无法判断，就直接说看不清。"
)
_PROMPT_FILE = (
    "下面是一份文件的文本节选，请用一两句话概括它是什么文件、讲什么。"
    "只依据给出的文字，不要补充。"
)


def describe_image(llm, path: str, max_tokens: int = 480) -> str:
    """视觉转写。

    2026-12-09 实测：max_tokens 太小且开思考时，模型把预算花在 reasoning 上，
    content 为空（LLMError：返回内容为空）。这里关思考，并保留一次加大预算的重试。
    """
    if not path or not os.path.exists(path):
        return ""
    
    
    for _mt in (max(1200, max_tokens), max(2400, max_tokens * 2)):
        kw = {"max_tokens": _mt, "temperature": 0.1}
        try:
            txt = llm.chat_with_images(_PROMPT_IMAGE, [path], **kw) or ""
        except Exception:  
            txt = ""
        txt = re.sub(r"\s+", " ", str(txt)).strip()
        if txt:
            return txt[:400]
    return ""


def describe_file(path: str, max_chars: int = 1200) -> str:
    """文本类文件取开头做摘要素材；二进制只给名字与大小。"""
    if not path or not os.path.exists(path):
        return ""
    name = os.path.basename(path)
    size = os.path.getsize(path)
    low = path.lower()
    if low.endswith((".txt", ".md", ".csv", ".json", ".log", ".yaml", ".yml", ".py")):
        try:
            with open(path, encoding="utf-8", errors="replace") as f:
                head = f.read(max_chars)
        except Exception:  
            head = ""
        if head.strip():
            return ("文件 %s（%d 字节）：%s" % (name, size,
                                              re.sub(r"\s+", " ", head).strip()[:600]))
    return "文件 %s（%d 字节，二进制/不可直读）" % (name, size)


def describe_link(url: str, llm=None, card_summary: str = "") -> str:
    """链接转写：正文摘要优先，失败退回标题/卡片摘要。"""
    try:
        from bridge import linkread as _lr
        res = _lr.read(url, card_summary=card_summary or "", allow_browser=False)
    except Exception:  
        return ""
    if res.get("ok") and res.get("body"):
        return "链接正文节选：" + re.sub(r"\s+", " ", str(res["body"]))[:600]
    if res.get("meta_title"):
        return "链接标题：%s（正文未取到）" % str(res["meta_title"])[:120]
    if card_summary:
        return "卡片摘要：%s" % str(card_summary)[:300]
    return ""


def enrich_image(llm, path: str) -> str:
    d = describe_image(llm, path)
    return (mark("image") + d) if d else ""


def enrich_file(path: str) -> str:
    d = describe_file(path)
    return (mark("file") + d) if d else ""


def enrich_link(url: str, llm=None, card_summary: str = "") -> str:
    d = describe_link(url, llm, card_summary)
    return (mark("link") + d) if d else ""


def find_url(text: str) -> str:
    m = re.search(r"https?://[^\s\"'<>]+", str(text or ""))
    if not m:
        return ""
    return m.group(0).replace("&amp;", "&")


def _message_row(store, msg_key: str) -> dict:
    try:
        with store._lock:
            r = store.conn.execute(
                "SELECT id, chat_id FROM messages WHERE msg_key=? LIMIT 1",
                (str(msg_key),)).fetchone()
        return dict(r) if r is not None else {}
    except Exception:  
        return {}


def _task_alive(store, task: dict) -> bool:
    """任务对应的消息行仍在且会话/行号一致（会话删除后旧任务不能写回）。"""
    row = _message_row(store, str(task.get("msg_key") or ""))
    if not row:
        return False
    if str(task.get("chat_id") or "") and str(row.get("chat_id") or "") != str(task.get("chat_id")):
        return False
    rid = int(task.get("msg_row_id") or 0)
    if rid and int(row.get("id") or 0) != rid:
        return False
    return True


def _transcribe(ctx: dict, task: dict) -> tuple[str, dict | None]:
    """按任务参数转写。返回 (写回正文文本, 媒体证据状态补丁或 None)。"""
    store, llm, cfg = ctx.get("store"), ctx.get("llm"), ctx.get("cfg")
    kind = str(task.get("kind") or "")
    path = str(task.get("path") or "")
    url = str(task.get("url") or "")
    summary = str(task.get("summary") or "")
    state: dict | None = None
    text = ""
    if kind == "emoji" and path:
        _d = describe_image(llm, path) if llm else ""
        text = (mark("emoji") + _d) if _d else ""
    elif kind == "image" and path:
        _d = describe_image(llm, path) if llm else ""
        text = (mark("image") + _d) if _d else ""
        _is_thumb = "_thumb" in os.path.basename(path)
        state = {"kind": "video" if _is_thumb else "image", "path": path,
                 "asset_id": _media.asset_identity(path),
                 "asset_version": _media.asset_version(path),
                 "status": "thumb_only" if _is_thumb else ("done" if _d else "failed")}
        if _is_thumb:
            state["thumb"] = path
    elif kind == "video" and path:
        
        try:
            from bridge.media import MediaHandler
            _cfg = dict(cfg or (store.cfg if hasattr(store, "cfg") else {}))
            _cfg["media"] = dict(_cfg.get("media") or {})
            _cfg["media"]["delete_after_read"] = False
            _h = MediaHandler(_cfg, store=store)
            _ev = _h._video_evidence(path)
            _parts = _ev.get("parts") or []
            _v = "；".join(_parts)
            text = (mark("video") + _v) if _v else ""
            state = {"kind": "video", "path": path, "status": _ev.get("status") or "failed",
                     "frames": _ev.get("frames") or "", "audio_text": _ev.get("audio_text") or "",
                     "audio_note": _ev.get("audio_note") or "",
                     "asset_id": _ev.get("asset_id") or "",
                     "asset_version": _ev.get("asset_version") or "",
                     "error": _ev.get("error") or ""}
        except Exception as _ve:  
            LOG.debug("视频转写失败: %r", _ve)
            text = ""
            state = {"kind": "video", "path": path, "status": "failed",
                     "error": repr(_ve)[:120]}
    elif kind == "video":
        state = {"kind": "video", "path": path, "status": "missing",
                 "error": "missing_path"}
    elif kind == "file" and path:
        text = enrich_file(path)
    elif url:
        text = enrich_link(url, llm, summary)
    return text, state


def _run_task(ctx: dict, task: dict, owner: str) -> None:
    store = ctx.get("store")
    tid = int(task.get("id") or 0)
    msg_key = str(task.get("msg_key") or "")
    chat_id = str(task.get("chat_id") or "")
    kind = str(task.get("kind") or "") or ("url" if task.get("url") else "")
    if store is None:
        return
    try:
        if not _task_alive(store, task):
            _mq.finish_task(store, tid, owner, "cancelled", error="message_missing")
            try:
                store.audit("enrich_cancelled", "%s %s" % (kind or "-", msg_key[:40]))
            except Exception:  
                pass
            return
        text, state = _transcribe(ctx, task)
        
        if not _task_alive(store, task) or not _mq.owned(store, tid, owner):
            _mq.finish_task(store, tid, owner, "cancelled", error="stale_or_deleted")
            try:
                store.audit("enrich_cancelled", "%s %s" % (kind or "-", msg_key[:40]))
            except Exception:  
                pass
            return
        if state:
            state = dict(state)
            state.update({"chat_id": chat_id, "msg_key": msg_key})
            _media.record_media_state(store, chat_id, msg_key, state)
        if text:
            ok = store.append_content(msg_key, text)
            if ok:
                _mq.finish_task(store, tid, owner, "done", result=text[:200])
                try:
                    store.audit("enrich_ok", "%s %s" % (kind or "url", msg_key[:40]))
                except Exception:  
                    pass
            else:
                
                alive = _task_alive(store, task)
                _mq.finish_task(store, tid, owner,
                                "empty" if alive else "cancelled",
                                error="" if alive else "message_missing")
        else:
            LOG.warning("转写为空：kind=%s key=%s", kind, msg_key[:30])
            try:
                store.append_content(msg_key, mark(kind, failed=True), fts=False)
            except Exception:  
                pass
            _mq.finish_task(store, tid, owner, "empty", error="empty_transcript")
            try:
                store.audit("enrich_empty", "%s %s" % (kind or "url", msg_key[:40]))
            except Exception:  
                pass
    except Exception as e:  
        LOG.warning("转写异常：kind=%s err=%r", kind, e)
        try:
            _mq.finish_task(store, tid, owner, "error", error=repr(e)[:300])
        except Exception:  
            pass
        try:
            store.audit("enrich_error", "%s %r" % (msg_key[:30], e))
        except Exception:  
            pass


def enqueue(store, llm, msg_key: str, *, kind: str = "", path: str = "",
            url: str = "", summary: str = "", cfg: dict | None = None,
            chat_id: str = "", asset_version: str = "", asset_id: str = "",
            media_status: str = "", msg_row_id: int = 0) -> dict:
    """后台把非文字内容转写成文字并写回库（持久任务，不阻塞回复）。"""
    key = str(msg_key or "").strip()
    if not key or store is None:
        return {"id": 0, "status": "invalid", "duplicate": False, "error": "empty_key"}
    
    
    if str(kind or "").lower() == "voice":
        return {"id": 0, "status": "skipped_voice", "duplicate": False, "error": ""}

    row = _message_row(store, key)
    if not chat_id:
        chat_id = str(row.get("chat_id") or "")
    if not msg_row_id:
        msg_row_id = int(row.get("id") or 0)
    av = str(asset_version or "")
    if not av:
        if path:
            av = _media.asset_version(path, asset_id) or (
                "path:" + hashlib.md5(str(path).encode("utf-8", "replace")).hexdigest()[:10])
        elif url:
            av = "url:" + hashlib.md5(str(url).encode("utf-8", "replace")).hexdigest()[:10]
        else:
            av = "none"
    _register_runtime(store, llm, cfg)
    
    res = _mq.enqueue_task(
        store, chat_id=chat_id, msg_key=key, asset_version=av, msg_row_id=msg_row_id,
        kind=str(kind or ""), path=str(path or ""), url=str(url or ""),
        summary=str(summary or ""), max_pending=_MAX_QUEUE)
    if res.get("status") == "rejected":
        try:
            store.audit("enrich_queue_full", "%s queue=%d" % (key[:40], _MAX_QUEUE))
        except Exception:  
            pass
        return res
    if res.get("status") in ("pending", "running", "done"):
        
        _ms = str(media_status or "")
        if _ms == "thumb_only":
            _media.record_media_state(store, chat_id, key, {
                "kind": "video", "status": "thumb_only", "thumb": str(path or ""),
                "asset_id": str(asset_id or (_media.asset_identity(path) if path else "")),
                "asset_version": str(av or "")})
        elif _ms == "failed":
            _media.record_media_state(store, chat_id, key, {
                "kind": str(kind or ""), "status": "failed", "error": "download_failed"})
        if not ensure_workers(store, llm, cfg):
            try:
                store.audit("enrich_worker_unavailable", key[:40])
            except Exception:  
                pass
        else:
            _notify()
    return res


def retry_task(store, *, task_id: int | None = None, chat_id: str | None = None,
               msg_key: str | None = None, llm=None, cfg: dict | None = None) -> dict:
    """人工重试被拒绝/失败的任务（仍受 64 待处理上限约束）。"""
    if store is None:
        return {"ok": False, "status": "invalid", "error": "no_store"}
    res = _mq.retry_task(store, task_id=task_id, chat_id=chat_id, msg_key=msg_key,
                         max_pending=_MAX_QUEUE)
    if res.get("ok"):
        _register_runtime(store, llm, cfg)
        if not ensure_workers(store, llm, cfg):
            try:
                store.audit("enrich_worker_unavailable", str(msg_key or task_id)[:40])
            except Exception:  
                pass
        else:
            _notify()
    return res
