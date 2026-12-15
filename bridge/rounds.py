# -*- coding: utf-8 -*-
"""bridge.rounds — 按轮聚合（v2.7.0，用户 2026-10-21 方案）

需求（用户原话）：
    第一条消息到达后先等一段时间（按普通人再打约 20 字所需时间 + 常数）；
    期间若有新消息，并入本轮并继续等待；等待结束才处理本轮。
    处理回复期间又有新消息 → 并入下一轮，同样机制，如此往复。

设计：
  · 等待时长 = avg_chars / cps + constant，夹在 [min, max] 秒之间；
  · 每来一条新消息就重置计时（debounce），但整轮总时长不超过 max_total；
  · 每轮处理在**独立 worker 线程**里串行执行（同一会话不会并发回复，顺序不乱）；
  · 纯逻辑 + 可注入回调，便于自检（等待时间可被配置压到 0.2s）。
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import queue
import threading
import time

LOG = logging.getLogger("rounds")


def compute_wait(cfg: dict) -> float:
    """按配置计算等待秒数：avg_chars / cps + constant，并夹在 [min, max]。"""
    r = (cfg or {}).get("rounds", {}) or {}
    avg = float(r.get("avg_chars", 20))
    cps = max(0.1, float(r.get("cps", 3.0)))
    const = float(r.get("constant_seconds", 2.0))
    lo = float(r.get("min_seconds", 5.0))
    hi = float(r.get("max_seconds", 12.0))
    return max(lo, min(hi, avg / cps + const))


class RoundBuffer:
    """按会话聚合消息，等待窗口结束后交给 on_round 串行处理。"""

    def __init__(self, cfg: dict, on_round, persist_path: str = ""):
        r = (cfg or {}).get("rounds", {}) or {}
        self.enabled = bool(r.get("enabled", True))
        self.persist_path = str(persist_path or "").strip()
        
        self.pending_path = (os.path.join(os.path.dirname(self.persist_path),
                                          "rounds_pending.json")
                             if self.persist_path else "")
        self.recover_max_seconds = float(r.get("recover_max_seconds", 900))
        self.wait = compute_wait(cfg)
        
        self.group_wait = max(1.0, float(r.get("group_wait_seconds", 5.0)))
        self.max_total = float(r.get("max_total_seconds", 30.0))
        self.on_round = on_round
        self._states: dict[str, dict] = {}
        self._queues: dict[str, queue.Queue] = {}
        self._workers: dict[str, threading.Thread] = {}
        self._lock = threading.RLock()
        self._pending: dict[str, dict] = {}
        self._submitted: set[str] = set()
        self._restore()

    
    @staticmethod
    def _read_snapshot(path: str) -> dict:
        try:
            with open(path, encoding="utf-8") as f:
                data = json.load(f)
        except FileNotFoundError:
            return {}
        if not isinstance(data, dict):
            raise ValueError("轮次快照必须为对象")
        return data

    def _save(self, *, excluding: str | None = None, pending: dict | None = None) -> None:
        if not self.persist_path:
            return
        waiting = {cid: {"items": st["items"], "started": st["started"],
                         "to_name": st["to_name"]}
                   for cid, st in self._states.items() if cid != excluding and st["items"]}
        data = {"version": 1, "waiting": waiting,
                "pending": self._pending if pending is None else pending}
        self._pending_write(data)

    def _pending_write(self, data: dict) -> None:
        tmp = self.persist_path + ".tmp"
        os.makedirs(os.path.dirname(self.persist_path) or ".", exist_ok=True)
        
        
        last = None
        for attempt in range(3):
            try:
                with open(tmp, "w", encoding="utf-8") as f:
                    json.dump(data, f, ensure_ascii=False)
                    f.flush()
                    os.fsync(f.fileno())
                os.replace(tmp, self.persist_path)
                return
            except (OSError, ValueError) as e:  
                last = e
                if attempt < 2:
                    time.sleep(0.05 * (attempt + 1))
        raise last  

    def _restore(self) -> None:
        if not self.persist_path:
            return
        data = self._read_snapshot(self.persist_path)
        if data.get("version") == 1:
            waiting, pending = data["waiting"], data["pending"]
        else:
            
            if os.path.abspath(self.pending_path) != os.path.abspath(self.persist_path):
                data.update(self._read_snapshot(self.pending_path))
            waiting = {cid: st for cid, st in data.items() if "chat_id" not in st}
            pending = {rid: st for rid, st in data.items() if "chat_id" in st}
        now = time.time()
        for x in pending.values():
            if not x["items"] or now - float(x.get("ts") or now) > self.recover_max_seconds:
                continue
            cid = x["chat_id"]
            self._pending[self._round_id(cid, x["items"])] = x
        for cid, st in waiting.items():
            items = st["items"]
            started = float(st["started"])
            if not items or now - started > self.recover_max_seconds:
                continue
            rid = self._round_id(cid, items)
            if rid not in self._pending:
                self._states[cid] = {"items": items, "started": started, "timer": None,
                                     "to_name": st["to_name"], "wait": self.wait}
        with self._lock:
            
            if data and data.get("version") != 1:
                self._save()
            for x in self._pending.values():
                self._submit(x["chat_id"], x["to_name"], x["items"])
            for cid in self._states:
                self._schedule(cid, 1.0)

    @staticmethod
    def _round_id(chat_id: str, items: list[dict]) -> str:
        """忽略结轮元数据，用整批消息的身份求稳定编号。"""
        keys = [it.get("msg_key") or {k: v for k, v in it.items() if k != "_round"}
                for it in items]
        raw = json.dumps([chat_id, keys], sort_keys=True, ensure_ascii=False)
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()

    def _pending_put(self, rid: str, chat_id: str, to_name: str, items: list[dict]) -> None:
        pending = dict(self._pending)
        pending.setdefault(rid, {"chat_id": chat_id, "to_name": to_name,
                                 "items": items, "ts": time.time()})
        self._save(excluding=chat_id, pending=pending)
        self._pending = pending

    def _pending_done(self, rid: str) -> None:
        with self._lock:
            if rid in self._pending:
                pending = dict(self._pending)
                del pending[rid]
                
                self._pending = pending
                self._save(pending=pending)

    def _schedule(self, chat_id: str, delay: float) -> None:
        st = self._states[chat_id]
        if st["timer"] is not None:
            st["timer"].cancel()
        token = object()
        timer = threading.Timer(delay, self._flush, args=(chat_id, st["to_name"], token))
        st["timer"], st["token"] = timer, token
        timer.daemon = True
        timer.start()

    
    def add(self, chat_id: str, to_name: str, item: dict) -> None:
        if not self.enabled:
            now = time.time()
            item["_round"] = {"first_ts": item.get("ts") or now,
                              "flush_ts": now, "count": 1}
            self._submit(chat_id, to_name, [item])
            return
        with self._lock:
            st = self._states.get(chat_id)
            if st is None:
                st = {"items": [], "timer": None, "started": time.time()}
                self._states[chat_id] = st
            st["to_name"] = to_name
            st["items"].append(item)
            st["wait"] = self.group_wait if str(chat_id).endswith("@chatroom") else self.wait
            try:
                self._save()
            except (OSError, ValueError, TypeError) as e:
                LOG.warning("轮缓冲持久化失败，保留内存并重试: %r", e)
                self._schedule(chat_id, 1.0)
                return
            if time.time() - st["started"] >= self.max_total:
                self._flush(chat_id, to_name)
            else:
                self._schedule(chat_id, st["wait"])

    
    def _flush(self, chat_id: str, to_name: str, token=None) -> None:
        with self._lock:
            st = self._states.get(chat_id)
            if not st or (token is not None and token is not st.get("token")):
                return
            items = st["items"].copy()
            items[0] = {**items[0], "_round": {"first_ts": st["started"],
                                                "flush_ts": time.time(), "count": len(items)}}
            to_name = st["to_name"]
            try:
                rid = self._round_id(chat_id, items)
                self._pending_put(rid, chat_id, to_name, items)
            except (OSError, ValueError, TypeError) as e:
                LOG.warning("结轮持久化失败，保留旧缓冲且不入队: %r", e)
                self._schedule(chat_id, 1.0)
                return
            if st["timer"] is not None:
                st["timer"].cancel()
            del self._states[chat_id]
            LOG.info("结轮：%s 共 %d 条（等待 %.1fs）", chat_id, len(items), st["wait"])
            self._submit(chat_id, to_name, items)

    def _submit(self, chat_id: str, to_name: str, items: list[dict]) -> None:
        with self._lock:
            rid = self._round_id(chat_id, items)
            if rid in self._submitted:
                return
            q, _ = self._ensure_worker(chat_id)
            self._submitted.add(rid)
            q.put((to_name, items, rid))

    def _ensure_worker(self, chat_id: str):
        with self._lock:
            q = self._queues.get(chat_id)
            if q is None:
                q = queue.Queue()
                self._queues[chat_id] = q
                w = threading.Thread(target=self._work, args=(chat_id, q),
                                     name=f"rounds-{chat_id}", daemon=True)
                self._workers[chat_id] = w
                w.start()
            return q, self._workers.get(chat_id)

    def _work(self, chat_id: str, q: queue.Queue) -> None:
        while True:
            to_name, items, rid = q.get()
            completed = False
            retry = 0
            if isinstance(rid, tuple):  
                rid, retry = rid
            try:
                self.on_round(chat_id, to_name, items)
                completed = True
            except Exception as e:  
                LOG.warning("轮处理未确认完成（%s，保留待处理记录）: %r", chat_id, e)
            finally:
                with self._lock:
                    try:
                        if completed:
                            self._pending_done(rid)
                        elif retry < 2:
                            
                            
                            q.put((to_name, items, (rid, retry + 1)))
                    except (OSError, ValueError, TypeError) as e:
                        LOG.warning("轮处理确认写入失败（%s，保留待处理记录）: %r", chat_id, e)
                    finally:
                        self._submitted.discard(rid)
                        q.task_done()

    
    def pending(self, chat_id: str) -> int:
        with self._lock:
            st = self._states.get(chat_id)
            return len(st["items"]) if st else 0
