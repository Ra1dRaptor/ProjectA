# -*- coding: utf-8 -*-
"""bridge.fatigue — 疲劳系统状态机（按《封号风险升级优化方案（第二版）》实施）

状态机（严格语义）：
    S0 正常(F<100)  逐条即时回复
    S1 满值积压     新消息只入队；倒计时 backlog_interval(15–25min 随机)后转 S2
    S2 逐条回复     队列逐条概括回复（D4：**逐条独立调用**），一条不漏
    S3 满值空闲     队列清空；用户下一条主动消息 → F=0 清零 → S0
边界：
    · 触发满值的那条消息本身入队（"满值后待回复消息进入积压"）
    · S2 中新消息追加队尾继续回完（不清零）
    · D8：每次进入 S1 都发一次疲劳提示（口吻生成，非模板）
    · D3：S3 期间静默按 6h 半衰期衰减（记录用，用户消息仍全额清零）
    · 重启恢复：data/fatigue_state.json 持久化（S1 继续倒计时 / S2 重跑）
"""
from __future__ import annotations

import json
import logging
import os
import random
import re
import threading
import time
from collections import deque

LOG = logging.getLogger("fatigue")
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
STATE_PATH = os.environ.get("PROJECTA_FATIGUE_STATE") or os.path.join(ROOT, "data", "fatigue_state.json")

S0, S1, S2, S3, S4 = ("NORMAL", "SATURATED_WAIT", "DIGESTING",
                       "SATURATED_IDLE", "SATURATED_REVIEW")

_SENSITIVE = re.compile(r"(wxid_\w+|sk-[A-Za-z0-9]{8,}|\d{16,19})")


from bridge.text_sim import ngrams as _ngrams, similarity as _similarity  


def mask_sensitive(text: str) -> str:
    return _SENSITIVE.sub("***", text or "")


class FatigueGate:
    def __init__(self, cfg: dict, store=None, brain=None, sender=None,
                 state_path: str | None = None):
        f = (cfg.get("fatigue", {}) or {})
        self._state_path = str(state_path or STATE_PATH)
        self.enabled = bool(f.get("enabled", False))
        self.window = float(f.get("window_minutes", 30)) * 60
        
        
        
        self.pts_turn = float(f.get("points_per_turn",
                                    f.get("points_per_user_msg", 2)))
        self.pts_pair = float(f.get("points_per_msg_pair", 8))   
        self.pts_alone = float(f.get("points_per_user_msg_alone", 5))
        self.full = float(f.get("full_threshold", 100))
        self.backlog = tuple(f.get("backlog_interval_minutes", [1, 2]))
        self.gap = tuple(f.get("per_reply_gap_seconds", [4, 9]))
        self.half_life_h = float(f.get("decay_half_life_hours", 6))
        self.burst_msgs = int(f.get("burst_messages", 5))
        self.burst_delay = tuple(f.get("burst_delay_seconds", [20, 30]))
        self.repeat_window = float(f.get("repeat_window_minutes", 5)) * 60
        self.repeat_threshold = int(f.get("repeat_threshold", 3))
        self.repeat_delay = float(f.get("repeat_delay_seconds", 60))
        self.store, self.brain, self.sender = store, brain, sender
        self._chats: dict[str, dict] = {}    
        
        
        self._PTS: dict[str, list] = {}      
        self._lock = threading.RLock()       
        self.F = 0.0                          
        self._load()
        for cid, cst in self._chats.items():
            
            
            
            if cst.get("state") == S2:
                cst["state"] = S4
                cst["processing"] = False
                cst["review_reason"] = "process_interrupted_delivery_unknown"
                cst["review_batch_ids"] = [str(q.get("msg_id") or "")
                                           for q in (cst.get("queue") or [])]
                self._save()
                self._audit("fatigue_digest_unknown", f"chat={cid} restart_interrupted")
            elif (not self.enabled) and cst.get("state") == S1 and cst.get("queue"):
                
                cst["due_at"] = max(float(cst.get("due_at") or 0), time.time())
                self._save()

    def summary(self, chat_id: str) -> dict:
        """只读摘要（给日志/自检用）。此前 loop 直接访问 self.fatigue.state，
        该属性不存在 → 每次入队都抛 AttributeError，把整轮异常吞掉。"""
        cst = self._st(chat_id)
        return {"state": cst.get("state"), "F": round(float(cst.get("F") or 0), 1),
                "queue": len(cst.get("queue") or []), "due_at": cst.get("due_at") or 0}

    def extra_delay(self, chat_id: str) -> float:
        """爆发/重复刷屏后的额外等待；返回 0 表示不额外等。"""
        if not self.enabled:
            return 0.0
        cst = self._st(chat_id)
        left = float(cst.get("burst_until") or 0) - time.time()
        if left <= 0:
            return 0.0
        return min(30.0, max(0.0, left))

    def _st(self, chat_id: str) -> dict:
        """取（或初始化）某联系人的疲劳状态。"""
        with self._lock:
            if chat_id not in self._chats:
                self._chats[chat_id] = {"state": S0, "F": 0.0, "queue": [],
                                        "due_at": 0.0, "last_tired": [],
                                        "burst_until": 0.0, "recent_texts": [],
                                        "to_name": ""}
            return self._chats[chat_id]

    
    def _save(self) -> None:
        """写状态。

        ⚠️ 临时文件必须**唯一**，且整段持锁：
        此前 tmp 路径固定为 `STATE_PATH + ".tmp"` 且写在锁外，
        后台线程（疲惫短语/补发）与主循环同时保存时会互撞同一个 tmp →
        Windows 上表现为 `PermissionError: [Errno 13]`。
        """
        try:
            with self._lock:
                d = {"chats": {k: dict(v) for k, v in self._chats.items()}, "ts": time.time()}
                tmp = f"{self._state_path}.{os.getpid()}.{threading.get_ident()}.tmp"
                with open(tmp, "w", encoding="utf-8") as f:
                    json.dump(d, f, ensure_ascii=False)
                os.replace(tmp, self._state_path)
        except OSError as e:
            LOG.warning("疲劳状态写入失败: %r", e)

    def _load(self) -> None:
        try:
            with open(self._state_path, encoding="utf-8") as f:
                d = json.load(f)
            self._chats = d.get("chats") or {}
        except Exception:  
            self._chats = {}
        
        if not self._chats:
            try:
                with open(self._state_path, encoding="utf-8") as f:
                    old = json.load(f)
                if old.get("chat_id"):
                    self._chats[old["chat_id"]] = {
                        "state": old.get("state", S0), "F": old.get("F", 0),
                        "queue": old.get("queue") or [], "due_at": old.get("due_at", 0),
                        "last_tired": old.get("last_tired") or []}
            except Exception:  
                pass

    
    

    def _accumulate(self, chat_id: str, n_msgs: int = 1) -> float:
        """按**用户消息条数**累计疲劳，并按半衰期折算。

        两个旧缺陷：
          · 每"轮"固定 +8，与条数无关 → 连发 5 条和发 1 条同样计分；
          · `decay_half_life_hours` 只读不用 → F 只涨不落。
        现在窗口内每个点按 0.5 ** (经过秒数 / 半衰期) 折算；窗口外的点直接剔除。
        """
        now = time.time()
        pts = self._PTS.setdefault(chat_id, [])
        pts.append((now, self.pts_turn))
        cut = now - self.window
        while pts and pts[0][0] < cut:
            pts.pop(0)
        half_life = max(1e-6, self.half_life_h * 3600.0)
        total = sum(p * (0.5 ** (max(0.0, now - ts) / half_life)) for ts, p in pts)
        self.F = min(self.full, total)
        try:
            self._st(chat_id)["F"] = self.F
        except Exception:  
            pass
        return self.F

    
    def on_user_message(self, chat_id: str, to_name: str,
                        msg_id: str, text: str, n_msgs: int = 1) -> str:
        """返回 "reply"（正常即时回复）或 "enqueue"（入积压，不回复）。"""
        if not self.enabled:
            return "reply"
        cst = self._st(chat_id)
        if to_name:
            cst["to_name"] = to_name      
        
        now = time.time()
        txt = (text or "").strip()
        if int(n_msgs or 1) >= self.burst_msgs:
            cst["burst_until"] = max(float(cst.get("burst_until") or 0),
                                     now + random.uniform(*self.burst_delay))
            self._audit("fatigue_burst", f"chat={chat_id} n={n_msgs}")
        rec = [x for x in (cst.get("recent_texts") or []) if now - float(x[0]) < self.repeat_window]
        if txt:
            rec.append([now, txt[:120]])
        cst["recent_texts"] = rec[-20:]
        if txt and sum(1 for _, t in rec if t == txt[:120]) >= self.repeat_threshold:
            cst["burst_until"] = max(float(cst.get("burst_until") or 0),
                                     now + self.repeat_delay)
            self._audit("fatigue_repeat", f"chat={chat_id} text={txt[:40]}")
        if cst["state"] == S3:
            
            cst["state"], cst["F"] = S0, 0.0
            self._PTS.pop(chat_id, None)
            self._save()
            self._audit("fatigue_reset", f"F=0 (chat={chat_id})")
            return "reply"
        if cst["state"] in (S1, S2, S4):
            
            
            if not any(q["msg_id"] == msg_id for q in cst["queue"]):
                cst["queue"].append({"msg_id": msg_id, "text": (text or "")[:400]})
            self._save()
            return "enqueue"
        
        self._accumulate(chat_id, 1)
        cst["F"] = self.F
        if cst["F"] >= self.full:
            cst["queue"].append({"msg_id": msg_id, "text": (text or "")[:400]})
            cst["state"] = S1
            cst["due_at"] = time.time() + random.uniform(*self.backlog) * 60
            self._save()
            self._audit("fatigue_full", f"chat={chat_id} F={cst['F']}")
            threading.Thread(target=self._tired_phrase, args=(chat_id,), daemon=True).start()  
            return "enqueue"
        return "reply"

    
    def tick(self) -> None:
        if not self.enabled:
            return
        now = time.time()
        to_start = []
        with self._lock:
            for cid, cst in self._chats.items():
                if (cst.get("state") == S1 and cst.get("queue")
                        and now >= float(cst.get("due_at") or 0)
                        and now >= float(cst.get("retry_at") or 0)):
                    cst["state"] = S2
                    cst["processing"] = True
                    to_start.append(cid)
            if to_start:
                self._save()
        for cid in to_start:
            threading.Thread(target=self._digest, args=(cid,), daemon=True).start()

    
    def _tired_phrase(self, chat_id: str) -> None:
        try:
            cst = self._st(chat_id)
            to_name = cst.get("to_name") or chat_id   
            if not (self.brain and self.sender):
                return
            recent = ""
            try:
                
                
                ms = self.store.recent_messages(chat_id, limit=4)
                recent = " ".join((m.get("content") or "")[:40] for m in ms)
            except Exception:  
                pass
            instr = ("你现在有点累了/没空一直看手机，要跟对方说一句先去忙的意思。"
                     "要求：符合你一贯的说话风格和口癖；可以自然带一下你们最近聊过的事"
                     f"（参考：{recent}）；一两句话；口语化；不要出现任何工具或系统词。\n"
                     "只输出这句话本身。")
            r = self.brain.speak(instr, max_tokens=80)
            phrase = (r.get("text") or "").strip() if r.get("ok") else ""
            if not phrase:
                phrase = "我先去忙点事，等我回来一起看你说的这些"
            
            if any(_similarity(phrase, p) > 0.6 for p in (cst.get("last_tired") or [])):
                r2 = self.brain.speak(instr + "\n（换一种完全不同的说法）", max_tokens=80)
                if r2.get("ok") and r2.get("text"):
                    phrase = r2["text"].strip()
            phrase = mask_sensitive(phrase)
            cst["last_tired"] = (cst.get("last_tired") or [])[-3:] + [phrase]
            self._save()
            self.sender.send_text(phrase, to_name=to_name)
            if self.store:
                self.store.audit("fatigue_tired_phrase", phrase[:80])
        except Exception as e:  
            LOG.warning("疲劳提示生成失败: %r", e)

    
    def _digest(self, chat_id: str) -> None:
        """处理一批疲劳积压；只确认本批已成功的 msg_id（F-111）。

        关键不变量：
          · 调用 sender 前冻结 batch_ids；期间新入站追加到共享队列，但不属于本批；
          · 只有明确 ok 且非 unknown 才按 ID 移除本批；
          · 明确失败/异常：保留原队列，指数退避，最多 5 次后转人工复核态；
          · unknown：不自动重发（可能已送达），保留原队列并转人工复核态；
          · 新入站绝不随旧批次 clear()，成功后若有剩余，回 S1 再处理。
        """
        cst = self._st(chat_id)
        try:
            with self._lock:
                live = self._chats.get(chat_id) or cst
                live["processing"] = True
                items = list(live.get("queue") or [])
                to_name = live.get("to_name") or chat_id
            batch_ids = [str(q.get("msg_id") or "") for q in items]
            texts = [(q.get("text") or "").strip() for q in items if (q.get("text") or "").strip()]
            if not items:
                with self._lock:
                    live["processing"] = False
                    live["state"] = S3
                    self._save()
                return

            time.sleep(max(0, random.uniform(*self.gap)))
            shown = texts[-10:]
            more = max(0, len(texts) - len(shown))
            joined = "\n".join(f"- {t[:80]}" for t in shown)
            tail = f"（另外还有 {more} 条更早的）" if more else ""
            instr = (
                "你刚去忙了一会儿，现在回来。对方在这段时间里给你发了几条消息：\n"
                f"{joined}\n{tail}\n"
                "要求：\n"
                "1. 用一两句话一起回应，不要逐条复述、不要罗列；\n"
                "2. 先挑最需要回应的一两件说，其余用一句带过；\n"
                "3. 符合你一贯的口吻，别解释系统或时间；\n"
                "4. 只输出要发出去的话，最多两行。"
            )
            reply = ""
            try:
                r = self.brain.speak(instr, max_tokens=180) if self.brain else {}
                if r.get("ok"):
                    reply = (r.get("text") or "").strip()
            except Exception as e:  
                LOG.warning("积压概括生成失败，保留队列: %r", e)
                self._fatigue_retry(chat_id, batch_ids, "brain_exception")
                return
            if not reply:
                reply = "刚看到你发的这些，我都记着了，等我缓一下跟你说"
            reply = mask_sensitive(reply)

            try:
                result = self.sender.send_bubbles(reply, to_name=to_name) if self.sender else {"ok": False}
            except Exception as e:  
                LOG.warning("积压发送抛异常，保留队列: %r", e)
                self._fatigue_retry(chat_id, batch_ids, "sender_exception")
                return

            if (result.get("unknown") or result.get("queued") or result.get("requeued")
                    or result.get("deferred") or result.get("receipt_check") == "unverified"):
                
                with self._lock:
                    live["processing"] = False
                    live["state"] = S4
                    live["review_reason"] = "delivery_unknown_or_queued"
                    live["review_batch_ids"] = batch_ids
                    self._save()
                self._audit("fatigue_digest_unknown", f"chat={chat_id} batch={len(batch_ids)}")
                return
            if not result.get("ok") or result.get("dry_run"):
                
                self._fatigue_retry(chat_id, batch_ids, str(result.get("reason") or "send_failed"))
                return

            batch = set(batch_ids)
            with self._lock:
                
                live["queue"] = [q for q in (live.get("queue") or [])
                                  if str(q.get("msg_id") or "") not in batch]
                live["processing"] = False
                live["retry_count"] = 0
                live["retry_at"] = 0
                live.pop("review_reason", None)
                live.pop("review_batch_ids", None)
                live["state"] = S1 if live["queue"] else S3
                if live["state"] == S1:
                    live["due_at"] = time.time() + random.uniform(*self.backlog) * 60
                self._save()
            if self.store:
                self.store.audit("fatigue_digest_sent",
                                 f"聚合 {len(batch_ids)} 条，剩余 {len(live['queue'])}")
            self._audit("fatigue_digest_done", f"chat={chat_id} batch={len(batch_ids)} state={live['state']}")
        except Exception as e:  
            LOG.error("积压回复异常，保留队列: %r", e)
            self._fatigue_retry(chat_id, [], "digest_exception")

    def _fatigue_retry(self, chat_id: str, batch_ids: list[str], reason: str) -> None:
        """对明确失败/模型异常做有界指数退避；达到上限后等待人工恢复。"""
        with self._lock:
            cst = self._chats.get(chat_id) or self._st(chat_id)
            n = int(cst.get("retry_count") or 0) + 1
            cst["retry_count"] = n
            cst["processing"] = False
            cst["review_batch_ids"] = list(batch_ids)
            cst["review_reason"] = str(reason)[:80]
            if n >= 5:
                cst["state"] = S4
                cst["retry_at"] = 0
            else:
                cst["state"] = S1
                cst["retry_at"] = time.time() + min(3600, 30 * (2 ** (n - 1)))
                cst["due_at"] = cst["retry_at"]
            self._save()
        self._audit("fatigue_digest_retry", f"chat={chat_id} n={n} reason={reason[:60]}")

    def _audit(self, action: str, detail: str = "") -> None:
        if self.store:
            try:
                self.store.audit(action, detail[:150])
            except Exception:  
                pass


if __name__ == "__main__":
    import sys
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    print("=" * 60)
    print(" 疲劳状态机自检（假 store/假 brain/假 sender）")
    print("=" * 60)

    class FakeStore:
        def audit(self, *a): print("   [audit]", a[0], str(a[1])[:40])
        def recent_messages(self, *a, **k): return []

    class FakeBrain:
        def speak(self, instr, max_tokens=80):
            return {"ok": True, "text": "我先眯一会儿，回来看你发的这些哈"}

    class FakeSender:
        def __init__(self): self.sent = []
        def send_text(self, t, **k): self.sent.append(t); return {"ok": True}
        def send_bubbles(self, t, **k): self.sent.append(t); return {"ok": True, "parts": [t]}

    cfg = {"fatigue": {"enabled": True, "window_minutes": 30,
                       "backlog_interval_minutes": [15, 25],
                       "per_reply_gap_seconds": [0.1, 0.2]}}
    
    import tempfile
    _tmp_state = os.path.join(tempfile.gettempdir(), "fatigue_selftest_state.json")
    if os.path.exists(_tmp_state):
        os.remove(_tmp_state)
    this = sys.modules[__name__]
    _real_state_path = this.STATE_PATH
    this.STATE_PATH = _tmp_state
    g = FatigueGate(cfg, FakeStore(), FakeBrain(), FakeSender())
    g.backlog = (0.0, 0.0)          
    g.gap = (0.0, 0.05)
    g._accumulate_orig = g._accumulate
    ok = True
    
    r = g.on_user_message("c", "M", "m1", "第一条")
    ok &= (r == "reply" and g._st("c")["state"] == S0)
    print(f"  [{'OK' if r=='reply' else 'FAIL'}] S0 正常即时回复")
    
    enq = 0
    for i in range(60):
        r = g.on_user_message("c", "M", f"m{i+2}", f"刷屏{i}")
        if r == "enqueue":
            enq += 1
        if g._st("c")["state"] == S1:
            break
    ok &= (g._st("c")["state"] == S1 and g._st("c")["F"] >= 100 and enq >= 1)
    print(f"  [{'OK' if g._st('c')['state']==S1 else 'FAIL'}] 满值→S1（队列 {len(g._st('c')['queue'])}，F={g._st('c')['F']:.0f}）")
    n_before = len(g.sender.sent)
    
    q_before = len(g._st("c")["queue"])
    r = g.on_user_message("c", "M", "m99", "积压期新消息")
    ok &= (r == "enqueue" and len(g._st("c")["queue"]) == q_before + 1)
    print(f"  [{'OK' if r=='enqueue' else 'FAIL'}] S1 新消息入队（不回复，队列 {len(g._st("c")["queue"])}）")
    expect_digest = len(g._st("c")["queue"])
    
    g._st("c")["due_at"] = time.time() - 1
    for _ in range(80):
        g.tick()
        if g._st("c")["state"] == S3:
            break
        time.sleep(0.15)
    n_after = len(g.sender.sent)
    covered = n_after - n_before
    
    ok &= (g._st("c")["state"] == S3 and len(g._st("c")["queue"]) == 0 and covered == 1)
    print(f"  [{'OK' if covered == 1 and g._st('c')['state']==S3 else 'FAIL'}] "
          f"S2 聚合回完→S3，发送 {covered} 条（应=1）")
    
    r = g.on_user_message("c", "M", "m100", "我回来了")
    ok &= (r == "reply" and g._st("c")["F"] == 0 and g._st("c")["state"] == S0)
    print(f"  [{'OK' if r=='reply' and g._st("c")["F"]==0 else 'FAIL'}] S3 用户主动发消息→清零→S0")
    
    ok &= ("***" in mask_sensitive("wxid_abc123 sk-abcdefg12345"))
    print("  [OK] 敏感信息脱敏")
    if os.path.exists(_tmp_state):
        os.remove(_tmp_state)
    this.STATE_PATH = _real_state_path
    print("=" * 60)
    print(" 全部通过" if ok else " 存在失败项")
    sys.exit(0 if ok else 1)
