# -*- coding: utf-8 -*-
"""R17 回归：窗口临时隐藏不误停、用户操作不抢键鼠且空闲尽快补发、长发送心跳续命、重复记账收口。

覆盖：
  A. wechat_gate：进程消失→halt；进程仍在+窗口隐藏/最小化→不 halt，window_available 标记
  B. keymouse.deliver：窗口隐藏→defer:window-hidden 零粘零键；进程消失→wechat_down_halt
  C. user_busy：默认阈值 3.0s（阅读暂停不误触）；注入后不误判自己
  D. 瞬时退避：reminder defer_reminder 5s 不计失败；sender outbox 延后 5s；flush 重试 5s
  E. 群提醒 defer 后 5s 内不重复尝试（防日志刷屏），到期可重试
  F. loop._record_out：已由 confirm_send_segment 确认落库的正文不重复记账
  G. 心跳续命：_keep_hb/_hb_keeper_tick 有界续写心跳，结束后不掩盖卡死；run 接入检查
"""
from __future__ import annotations

import os
import sys
import tempfile
import time
from unittest.mock import patch

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.stdout.reconfigure(encoding="utf-8", errors="replace")
FAIL = []
OKN = [0]


def check(cond, name, detail=""):
    print(f"  [{'OK  ' if cond else 'FAIL'}] {name}" + (f"  ({detail})" if detail and not cond else ""))
    if cond:
        OKN[0] += 1
    else:
        FAIL.append(name)


def main() -> int:
    from bridge import wechat_gate as WG
    from bridge import keymouse_switch as K
    from bridge import sender as S

    print("== A. wechat_gate：窗口隐藏≠异常退出 ==")
    WG.reset_for_tests()
    with patch.object(WG, "wechat_proc_alive", return_value=True), \
            patch.object(WG, "wechat_window_alive", return_value=False):
        g = WG.ensure_alive(None)
    check(g.get("ok") and not WG.is_halted() and g.get("window_available") is False
          and g.get("window") is False,
          "R17-A-01 进程仍在、窗口收起到托盘 → ensure_alive ok 且不 halt", str(g))

    WG.reset_for_tests()
    with patch.object(WG, "wechat_proc_alive", return_value=False):
        g2 = WG.ensure_alive(None)
    check((not g2.get("ok")) and WG.is_halted() and WG.halted_reason() == "wechat_process_gone",
          "R17-A-02 微信进程消失 → 仍立即 halt", f"{g2} {WG.halted_reason()}")

    WG.reset_for_tests()
    with patch.object(WG, "wechat_proc_alive", return_value=True):
        WG.note_uia_exception(None)
    check(not WG.is_halted(), "R17-A-03 窗口隐藏/UIA 单次异常但进程仍在 → 不 halt")

    WG.reset_for_tests()
    with patch.object(WG, "wechat_proc_alive", return_value=True), \
            patch.object(WG, "wechat_window_alive", return_value=True):
        g3 = WG.ensure_alive(None)
    check(g3.get("ok") and g3.get("window_available") is True, "R17-A-04 正常可见窗口 → ok+window_available", str(g3))

    from bridge import uia_title as U
    WIN = (922, 142, 1601, 637)

    def _nd(name, l, t, r, b):
        return {"ct": 50020, "name": name, "cls": "mmui::XTextView",
                "l": l, "t": t, "r": r, "b": b}

    # R17 现场：群聊标题带下方有「M提到了你」提醒横幅（y=238..255）
    with patch.object(U, "_iter_text_nodes", return_value=[
            _nd("今天用Ai了吗(12)", 1219, 187, 1435, 207),
            _nd("今天用Ai了吗", 1219, 187, 1311, 207),
            _nd("(12)", 1313, 187, 1339, 207),
            _nd("M提到了你", 1494, 238, 1554, 255)]):
        r_t = U.visible_title_result(1, win_rect=WIN)
    check(r_t.get("ok") and r_t.get("lines") == ["今天用Ai了吗 (12)"],
          "R17-A-05 群标题下方『M提到了你』提醒横幅不参与标题归纳，不误判 title_conflict", str(r_t))

    print("== B. keymouse.deliver：窗口隐藏延后，不碰键鼠 ==")
    from bridge import input_sender as IS
    WG.reset_for_tests()
    s = type("S", (), {"cfg": {}, "store": None, "send_name": "X"})()
    calls = []
    with patch.object(K, "target_gate", return_value={"ok": True, "term": "张", "wxid": "wxid_x"}), \
            patch.object(K, "verify_account_binding", return_value={"ok": True}), \
            patch.object(IS, "find_wechat_window", return_value=(None, None)), \
            patch.object(WG, "wechat_proc_alive", return_value=True), \
            patch.object(WG, "wechat_window_alive", return_value=False), \
            patch.object(K, "user_busy", return_value=False), \
            patch.object(K, "_paste", side_effect=lambda t: calls.append(("paste", t))), \
            patch.object(K, "_key", side_effect=lambda *a: calls.append(("key", a))):
        r = K.deliver(s, "张颢平 | 方粤律所", "测试正文", chat_id="wxid_x")
    check((not r.get("ok")) and r.get("reason") == "defer:window-hidden"
          and r.get("submitted") is False and not calls and not WG.is_halted(),
          "R17-B-01 窗口隐藏 → defer:window-hidden，零粘贴零按键且不 halt", f"{r} {calls}")

    WG.reset_for_tests()
    with patch.object(K, "target_gate", return_value={"ok": True, "term": "张", "wxid": "wxid_x"}), \
            patch.object(K, "verify_account_binding", return_value={"ok": True}), \
            patch.object(IS, "find_wechat_window", return_value=(None, None)), \
            patch.object(WG, "wechat_proc_alive", return_value=False), \
            patch.object(K, "_paste", side_effect=AssertionError("不应用粘贴")), \
            patch.object(K, "_key", side_effect=AssertionError("不应按键")):
        r2 = K.deliver(s, "张颢平 | 方粤律所", "测试正文", chat_id="wxid_x")
    check((not r2.get("ok")) and r2.get("blocked") and r2.get("target_check") == "wechat_down_halt"
          and WG.is_halted(), "R17-B-02 进程消失（异常退出）→ 立即拒绝并 halt", str(r2))
    WG.reset_for_tests()

    print("== C. user_busy 阈值 ==")
    import inspect
    sig = inspect.signature(K.user_busy)
    check(float(sig.parameters["threshold"].default) >= 2.5,
          "R17-C-01 user_busy 默认阈值 ≥2.5s（阅读停顿不误触）", str(sig))

    def _fake_wa(now_tick, last_tick):
        class _W:
            @staticmethod
            def GetTickCount():
                return now_tick

            @staticmethod
            def GetLastInputInfo():
                return last_tick
        return _W

    old_tick = K._LAST_INJECT_TICK
    try:
        K._LAST_INJECT_TICK = 0
        with patch.dict(sys.modules, {"win32api": _fake_wa(100_000, 100_000 - 2_000)}):
            check(K.user_busy() is True, "R17-C-02 空闲 2.0s（用户可能正在阅读）→ 仍判忙，不抢键鼠")
        with patch.dict(sys.modules, {"win32api": _fake_wa(100_000, 100_000 - 3_500)}):
            check(K.user_busy() is False, "R17-C-03 空闲 3.5s → 判空闲，可发送")
        K._LAST_INJECT_TICK = 100_000 - 500
        with patch.dict(sys.modules, {"win32api": _fake_wa(101_000, 100_000 - 600)}):
            check(K.user_busy() is False, "R17-C-04 仅助手自己注入（last_tick <= 注入 tick）→ 不判忙")
    finally:
        K._LAST_INJECT_TICK = old_tick

    print("== D. 瞬时退避改为 5 秒且不计失败 ==")
    from bridge.store import Store
    tmp = tempfile.mkdtemp(prefix="pa_r17_")
    st = Store(os.path.join(tmp, "t.db"))
    now = 1_800_000_000
    rid = st.add_reminder("u1", now, "提醒正文", "daily")
    tok = st.claim_reminder(rid, due_ts=now, now_ts=now)
    d = st.defer_reminder(rid, due_ts=now, token=tok, now_ts=now, reason="defer:user-busy")
    row = st.conn.execute("SELECT due_ts,retry_ts,fail_count,claim_token FROM reminders WHERE id=?", (rid,)).fetchone()
    check(d == 5 and row["due_ts"] == now and row["retry_ts"] == now + 5
          and int(row["fail_count"] or 0) == 0,
          "R17-D-01 提醒 defer:user-busy → 5s 重试、due_ts 不变、不计失败", f"{d} {dict(row)}")
    tok2 = st.claim_reminder(rid, due_ts=now, now_ts=now + 5)
    check(bool(tok2), "R17-D-02 5 秒后即可重新领取重试")
    d2 = st.defer_reminder(rid, due_ts=now, token=tok2, now_ts=now + 5, reason="defer:window-hidden")
    check(d2 == 5, "R17-D-03 窗口隐藏 defer 同样 5s 重试", str(d2))
    # 非瞬时失败仍保持指数退避
    rid2 = st.add_reminder("u2", now, "x", "daily")
    t3 = st.claim_reminder(rid2, due_ts=now, now_ts=now)
    d3 = st.defer_reminder(rid2, due_ts=now, token=t3, now_ts=now, reason="no_content")
    check(d3 == 60, "R17-D-04 非瞬时失败仍按 60s 起指数退避", str(d3))
    st.close()

    print("== E. sender/flush defer 延迟 5s ==")
    src = open(os.path.join(ROOT, "bridge", "sender.py"), encoding="utf-8").read()
    check("delay = 5 if r.get(\"deferred\")" in src,
          "R17-E-01 flush_queue 重试队列对 deferred 改为 5s（原 90s）")
    check(src.count("delay=5, error=reason") >= 2,
          "R17-E-02 send_text/_deliver defer 入队延迟 5s")

    print("== F. loop._record_out 不重复记账 ==")
    from bridge.loop import Loop
    tmp2 = tempfile.mkdtemp(prefix="pa_r17_dup_")
    st2 = Store(os.path.join(tmp2, "t.db"))
    sid = "cid:out:1:abc"
    out = st2.confirm_send_segment(send_id=sid, seq=0, msg_key=sid + ":seg:0",
                                   chat_id="wxid_a", content="同一句回复", ts=int(time.time()))
    check(out.get("recorded") is True, "R17-F-01 预置：confirm_send_segment 已写一条出站",
          str(out))
    fake_loop = Loop.__new__(Loop)
    fake_loop.store = st2
    fake_loop.sender = type("S", (), {"consume_confirmed_receipt": lambda self, c, t: False})()
    before = st2.conn.execute("SELECT count(*) FROM messages WHERE direction='out'").fetchone()[0]
    fake_loop._record_out("wxid_a", "同一句回复")
    mid = st2.conn.execute("SELECT count(*) FROM messages WHERE direction='out'").fetchone()[0]
    check(before == 1 and mid == 1, "R17-F-02 回执过期/缺失时按已确认记录去重，不再写第二行",
          f"{before}->{mid}")
    fake_loop._record_out("wxid_a", "另一句不同的回复")
    after = st2.conn.execute("SELECT count(*) FROM messages WHERE direction='out'").fetchone()[0]
    check(after == 2, "R17-F-03 阴性对照：不同正文仍正常记账", f"{after}")
    st2.close()

    print("== G. 心跳续命与主循环接入 ==")
    import bridge.loop as LP
    fake = Loop.__new__(Loop)
    written = []
    fake._beat = lambda note="": written.append((note, time.time()))
    t0 = time.time()
    fake._keep_hb(0.05, "test-busy")
    ok1 = fake._hb_keeper_tick(t0)
    ok2 = fake._hb_keeper_tick(t0 + 0.5)
    check(ok1 is True and ok2 is False and len(written) == 1 and written[0][0] == "test-busy",
          "R17-G-01 续命窗口内写心跳；窗口过期后停搏（不掩盖真卡死）", f"{written} {ok1} {ok2}")
    lsrc = inspect.getsource(Loop.run)
    check(lp := ("_keep_hb(420.0, \"handling\")" in lsrc and "_keep_hb(420.0, \"reminders\")" in lsrc
                 and "_keep_hb(420.0, \"flush\")" in lsrc and "_hb_keeper_loop" in lsrc),
          "R17-G-02 loop.run 在收消息/提醒/重发队列三个长操作处接入心跳续命", str(lp))
    check("_hit = self.store.conn.execute" in inspect.getsource(Loop._record_out),
          "R17-G-03 _record_out 加入已确认去重查询")

    print("=" * 56)
    print(f"R17 合计：{OKN[0]} 通过 / {len(FAIL)} 失败")
    for x in FAIL:
        print("  FAIL:", x)
    return 0 if not FAIL else 1


if __name__ == "__main__":
    raise SystemExit(main())
