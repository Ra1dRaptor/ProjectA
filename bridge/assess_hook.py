# -*- coding: utf-8 -*-
"""bridge/assess_hook.py — 把影响评估器挂到"一轮结束"的钩子上（S3.5）

为什么不直接写进 loop.py：loop.py 有 850 行红线（v2.5.0 D9-3），
钩子相关逻辑单独放，loop 里只留一行调用。

行为：
  · `assessor.mode=off`    → 直接返回，不花一分钱；
  · `mode=shadow`          → 后台线程评估、**只落盘**，不写状态；
  · `mode=apply`           → 命中后调 `state_engine.on_event(trigger_id)`（幅度与夹取仍归引擎）；
  · 评估在**发送之后**执行（A-06），不占回复延迟。
"""
from __future__ import annotations

import threading
import time

import logging

LOG = logging.getLogger("assess_hook")



_SEM = threading.BoundedSemaphore(4)


def _blocks(loop, chat_id: str) -> dict:
    """组装评估器要看的上下文（按 §6.16.3 的预算，取不到就给空串）。

    ★ v5.0.0（修 P0-3）：原来固定用 `pc.core(chat_id)`（默认 profile、friend 模式）
      与 `loop.state_engine`（好友状态块）。后果：
        · 角色模式评估时拿好友人设 + 好友状态 → 评估维度对不上；
        · 多档案时（allowed_chats 指定的 profile）拿错人格的 trigger 表。
      现在：profile 按会话解析；mode/period 按会话模式走；状态块走 RelationRuntime。
    """
    from bridge import persona_core as pc

    _prof = ""
    try:
        _prof = pc.resolve_profile(chat_id)
    except Exception:  
        _prof = ""
    _is_v4 = False
    try:
        _is_v4 = (pc.engine(chat_id) == "v4")
    except Exception:  
        _is_v4 = False

    
    
    
    _origin = None
    if _is_v4:
        try:
            from bridge.store import current_processing_origin as _cpo_o
            from bridge import persona_v4_store as _v4s_o
            _origin = _cpo_o(chat_id) or _v4s_o.message_origin(
                loop.store, chat_id, getattr(loop, "cfg", {}) or {},
                profile=_prof)
        except Exception:  
            _origin = None
    _is_rp = False
    _period = ""
    if _is_v4 and isinstance(_origin, dict) and _origin:
        _is_rp = str(_origin.get("scope") or "").startswith("rp:")
        _period = str(_origin.get("period") or "") if _is_rp else ""
    else:
        try:
            _rel = getattr(loop, "relation", None)
            if _rel is not None:
                _is_rp = _rel.is_roleplay_for(chat_id)
                _period = _rel.period_for(chat_id) if _is_rp else ""
        except Exception:  
            pass

    core_text = ""
    try:
        
        
        if _is_v4:
            from bridge import persona_v4 as _v4
            from bridge import persona_v4_store as _v4s_v
            
            
            _alter_id = ""
            try:
                from bridge.persona_core import alter as _am2
                _alter_id = _am2.current(loop.store, chat_id) or ""
            except Exception:  
                _alter_id = ""
            _scope = str((_origin or {}).get("scope") or "")
            _prof_eval = str((_origin or {}).get("profile") or _prof)
            if isinstance(_origin, dict) and _origin:
                _alter_id = str(_origin.get("alter") or "")
            _view = _v4s_v.authorized_view(loop.store, chat_id, getattr(loop, "cfg", {}) or {},
                                           profile=_prof_eval, origin=_origin)
            if _view.get("authorized"):
                _pv = _v4.period_view(loop.store, _prof_eval, period=_period,
                                      mode="roleplay" if _is_rp else "friend",
                                      alter=_alter_id, scope=_scope,
                                      chat_id=chat_id, origin=_origin)
                if _pv.get("authorized"):
                    core_text = str(_pv.get("text") or "")
                
                
            
        else:
            if not core_text:
                core_text = pc.core(chat_id, profile=_prof,
                                    mode="roleplay" if _is_rp else "friend",
                                    period=_period)
    except Exception:  
        if not _is_v4:
            try:
                core_text = pc.core(chat_id, profile=_prof,
                                    mode="roleplay" if _is_rp else "friend",
                                    period=_period)
            except Exception:  
                core_text = ""
        else:
            core_text = ""

    state_block = ""
    try:
        _rel2 = getattr(loop, "relation", None)
        state_block = (_rel2.context_block(chat_id) if _rel2 is not None
                       else loop.state_engine.context_block(chat_id))
    except Exception:  
        pass

    dialogue, topics = "", ""
    try:
        rows = None
        
        
        try:
            if _is_v4:
                from bridge import persona_v4_store as _v4s
                _o = _origin if isinstance(_origin, dict) and _origin else None
                if _o is None:
                    _o = _v4s.message_origin(loop.store, chat_id,
                                             getattr(loop, "cfg", {}) or {},
                                             profile=_prof)
                
                if isinstance(_o, dict) and _o and _o.get("authorized") is not False:
                    rows = _v4s.authorized_history(loop.store, _o, limit=16)
        except Exception:  
            rows = None
        
        
        if rows is None and not _is_v4:
            rows = loop.store.recent_messages(chat_id, limit=16)
        lines = []
        for m in (rows or [])[-8:]:
            who = "对方" if m.get("direction") == "in" else "她"
            lines.append(f"{who}：{(m.get('content') or '')[:60]}")
        dialogue = "\n".join(lines)
        eps = [e for e in loop.store.episodes(chat_id, limit=8)
               if e.get("status") == "unfinished"]
        topics = "；".join(f"{e.get('topic')}（还没完）" for e in eps[:4])
    except Exception:  
        pass

    
    _wd = "一二三四五六日"[time.localtime().tm_wday]
    time_block = time.strftime("%Y-%m-%d %H:%M") + f"（周{_wd}）"
    return {"core_text": core_text, "state_block": state_block,
            "dialogue_block": dialogue, "topics_block": topics,
            "track_block": "", "time_block": time_block}


def _run(loop, chat_id: str, user_text: str, round_id: str, mode: str) -> None:
    from bridge.persona_core import assessor as A
    try:
        from bridge import persona_core as _pc2
        try:
            _prof2 = _pc2.resolve_profile(chat_id)
        except Exception:  
            _prof2 = ""
        triggers = A.load_triggers(_prof2)
        
        
        
        if not A.has_triggers(_prof2):
            try:
                if loop.store:
                    loop.store.audit("assessor_triggers_fallback",
                                     f"{_prof2 or '(default)'} -> neutral")
            except Exception:  
                pass
        b = _blocks(loop, chat_id)
        b["track_block"] = A.track_block(chat_id, n=10)
        r = A.assess(loop.brain.llm, round_id=round_id, user_text=user_text,
                     triggers=triggers, **b)
        if not r.get("ok"):
            LOG.info("🧪 评估失败（本轮不推进）：%s", r.get("reason"))
            return
        if r.get("skipped"):
            return
        t = r.get("trigger_id")
        LOG.info("🧪 评估：%s / %s（%s）", t or "无事件", r.get("intensity") or "-",
                 r.get("reason") or "")
        if mode == "apply" and t:
            loop.state_engine.on_event(chat_id, t, cause=f"assessor:{r.get('intensity')}")
            if loop.store:
                loop.store.audit("assessor_applied", f"{t}/{r.get('intensity')}")
    except Exception as e:  
        LOG.warning("评估钩子异常（忽略）: %r", e)


def maybe_assess(loop, chat_id: str, user_text: str,
                 reply_text: str, batch_id: str = "") -> None:
    """一轮结束后调用。后台线程执行，绝不阻塞主流程。

    round_id 优先用**轮批次号**（batch_id）：秒级时间戳在连发时会同号，
    导致后一条被幂等逻辑误判为"已评"而漏评。
    """
    from bridge.persona_core import assessor as A
    m = A.mode()
    if m == "off" or not (user_text or "").strip():
        return
    if not batch_id:                      
        try:
            rows = loop.store.recent_messages(chat_id, limit=1)
            batch_id = str((rows[-1].get("batch_id") or rows[-1].get("msg_key") or "")
                           if rows else "")
        except Exception:  
            batch_id = ""
    round_id = f"{chat_id}:{batch_id}" if batch_id else f"{chat_id}:{int(time.time() * 1000)}"

    def _worker():
        if not _SEM.acquire(blocking=False):
            LOG.info("🧪 评估繁忙，跳过本轮（下轮会补）")
            return
        try:
            _run(loop, chat_id, user_text, round_id, m)
        finally:
            _SEM.release()

    threading.Thread(target=_worker, name="assess", daemon=True).start()

def roleplay_assess(loop, chat_id: str, user_text: str) -> dict | None:
    """角色模式的每轮评估（v3.1.0 接线）。

    返回可交给 RoleplayEngine.on_turn(assess=...) 的 dict；关闭/失败返回 None，
    None 会让引擎走"冻结"分支——与方案 §6.16.6 的失败语义一致。
    """
    try:
        mode = str((loop.cfg.get("assessor") or {}).get("mode") or "off").lower()
        if mode == "off":
            return None
        from bridge.persona_core import assessor as A
        b = _blocks(loop, chat_id)
        rid = f"rp:{chat_id}:{int(time.time() * 1000)}"
        res = A.assess_roleplay(loop.brain.llm, round_id=rid, user_text=user_text,
                                core_text=b["core_text"], state_block=b["state_block"],
                                dialogue_block=b["dialogue_block"],
                                topics_block=b["topics_block"], time_block=b["time_block"])
        if not res.get("ok"):
            LOG.info("角色评估未通过（保持冻结）：%s", res.get("reason"))
            return None
        
        
        
        return dict(res) or None
    except Exception as e:  
        LOG.debug("角色评估异常（保持冻结）: %r", e)
        return None
