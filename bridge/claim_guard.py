# -*- coding: utf-8 -*-
"""bridge.claim_guard — 完成声明守卫（防谎报）

背景（用户实测，2026-10-17）：
    用户让删桌面快捷方式 → 高危确认提示被限流吞掉 → 任务从未派发 →
    模型却回了「嗯，好了」「嗯，删了」→ 被拆穿后又编造「可能是我这边没权限」。

    **说"好了"但实际没做，比不执行严重得多**——它摧毁的是信任。

本模块用**确定性规则**识别"声称已完成"的回复，供 loop 在
「本轮没有派发任务、近期也没有成功任务」时拦截并要求重写。

刻意保守（防误伤日常聊天）：
    只有当「回复含完成措辞」**且**「本轮无任务」**且**「近期无成功任务」
    **且**「用户消息像是请求」时才判定为可疑。
"""
from __future__ import annotations

import re


COMPLETION_PHRASES = (
    "已经帮你删", "已经删掉", "已经删除", "已经弄好", "已经处理",
    "帮你删掉", "帮你删了", "帮你弄好",
    "弄好了", "搞定了", "做好了", "完成了", "做完了", "处理好了",
    "删掉了", "删除了", "弄完了", "已经删", "删了", "好了",
)


REQUEST_HINTS = (
    "帮我", "帮忙", "操控", "操作", "删掉", "删除", "清理", "整理",
    "新建", "建一个", "写个", "查一下", "查查", "跑一下", "跑个",
    "处理一下", "弄一下", "弄好", "再操作", "操作一下",
    "桌面", "电脑", "文件", "文件夹", "快捷方式", "脚本",
)




PROMISE_PHRASES = (
    "我去", "我这就", "等我", "稍等", "马上", "正在", "我看看", "我查",
)




NEGATED_ACTION_PHRASES = (
    "我去不了", "我不过去", "我不能去", "我不去了", "去不了",
    "别等我", "不用等我", "不必等我", "别催我", "不催你",
)


def has_negated_action(text: str) -> bool:
    t = (text or "").strip()
    return any(p in t for p in NEGATED_ACTION_PHRASES)


def _strip_negated(text: str) -> str:
    t = (text or "").strip()
    for p in NEGATED_ACTION_PHRASES:
        t = t.replace(p, "")
    return t


def llm_promises(llm, text: str) -> bool:
    """意图层判断"这是不是空承诺"；失败返回 False（回退词表）。"""
    try:
        from bridge import intent as _it
        return bool((_it.classify(llm, text) or {}).get("is_promise"))
    except Exception:  
        return False


def promises_action(text: str) -> bool:
    """回复是否包含"我马上/我去/等我"这类行动承诺（纯函数）。

    ★ v4.2.3：先剔除否定式（我去不了/别等我），否则正常拒绝话术会被误判。
    """
    t = _strip_negated(text)
    if not t:
        return False
    return any(p in t for p in PROMISE_PHRASES)


def claims_completion(text: str) -> str | None:
    """返回回复中命中的"完成"措辞；无则 None（纯函数）。"""
    t = (text or "").strip()
    if not t:
        return None
    for p in COMPLETION_PHRASES:
        if p in t:
            return p
    return None


def looks_like_request(text: str) -> bool:
    """用户消息是否像一次"请求做事"（纯函数，保守判定）。"""
    t = (text or "").strip()
    if not t:
        return False
    return any(h in t for h in REQUEST_HINTS)


class ClaimGuard:
    """完成声明守卫。loop 在生成回复后调用。

    suspicious() 的四个条件全部由调用方传入（纯函数语义），便于测试：
        task_ran       本轮是否派发过任务
        request_like   用户本轮消息是否像请求
        recent_success 近期（窗口内）是否有成功完成的任务
    """

    def __init__(self, cfg: dict, store=None, recent_window: int = 900):
        self.cfg = cfg
        self.store = store
        self.recent_window = int(recent_window)

    def recent_success(self, chat_id: str) -> bool:
        """近期（窗口内）是否有成功完成的任务（查询用便捷方法）。"""
        if not self.store:
            return False
        try:
            last = self.store.last_task(chat_id)
        except Exception:  
            return False
        if not last:
            return False
        if (last.get("status") or "") != "done":
            return False
        ts = int(last.get("last_active_at") or 0)
        import time
        return bool(ts) and (time.time() - ts) <= self.recent_window

    @staticmethod
    def suspicious(reply: str, *, task_ran: bool, request_like: bool,
                   recent_success: bool = False) -> bool:
        """判定回复是否"谎报完成"（纯函数）。"""
        if not claims_completion(reply):
            return False
        if not request_like:
            return False          
        if recent_success:
            return False          
        return True               


if __name__ == "__main__":
    """自检：确定性用例，全过退出 0。"""
    import os
    import sys
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

    print("=" * 66)
    print(" 完成声明守卫自检")
    print("=" * 66)
    g = ClaimGuard({}, store=None)

    CASES = [
        
        ("嗯，好了", "帮我把桌面的快捷方式删掉", False, False, True,
         "★ 实测案例：没派任务却说好了"),
        ("嗯，删了", "删掉桌面快捷方式", False, False, True,
         "★ 实测案例：第二次谎报"),
        ("行，我去弄", "帮我把桌面的快捷方式删掉", True, False, False,
         "承接话（任务已派发）不拦"),
        ("行，我去弄", "帮我把桌面的快捷方式删掉", False, False, False,
         "无完成措辞不拦"),
        ("今天吃好了哈哈", "哈哈今天吃得不错", False, False, False,
         "日常聊天不拦（防误伤）"),
        ("嗯，删了", "再帮我操作一下嘛", True, False, True,
         "任务刚派发就声称完成 → 拦"),
        ("弄好了呀", "帮我建个文件", False, True, False,
         "近期确有成功任务 → 放行"),
        ("在的", "还在吗", False, False, False,
         "普通应答不拦"),
    ]

    bad = 0
    for reply, user, ran, ok_recent, want, note in CASES:
        res = ClaimGuard.suspicious(reply, task_ran=ran,
                                    request_like=looks_like_request(user),
                                    recent_success=ok_recent)
        ok = (res == want)
        if not ok:
            bad += 1
        print(f"  [{'OK  ' if ok else 'FAIL'}] {note}")
        print(f"        回复={reply!r} → suspicious={res}（期望 {want}）")

    print("=" * 66)
    print("  全部通过" if bad == 0 else f"  {bad} 项未通过")
    sys.exit(1 if bad else 0)
