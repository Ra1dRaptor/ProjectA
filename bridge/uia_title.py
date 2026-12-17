# -*- coding: utf-8 -*-
"""R16 会话标题识别：只用 UI Automation 只读识别当前会话标题（替代 OCR 标题读法）。

背景（2026-12-17 21:00–21:19 现场）：
  · OCR 对生僻字（如「颢」）稳定漏识；群标题的成员数括号在 5 变体投票里读数互不一致
    （seen=「西 木 木 （ 1 ） | 西 - （ 1 ）」）→ R13 判据 title_conflict fail-closed
    → 西木木群的群提醒与群回复（21:00 / 21:18 / 21:19）全部被拦。
  · 实测微信 4.x（mmui::MainWindow）UIA 树在标题带内暴露 Text 控件，Name 即会话标题原文
    （如 "LVVㄚ" / "张颢平 | 方粤律所" / "西木木 (1)"），精确、无 OCR 误差。

边界（防风控）：
  · 纯只读：FindAll + 读 Name/ControlType/BoundingRectangle 属性；不调用任何 UIA 动作
    pattern（不 SetValue/不 Invoke/不 Focus/不改选区/不写内存）；键鼠点击/粘贴/回车仍全部
    走原模拟键鼠链路（humanize 节奏、限流、人工接管检测、唯一行/唯一目标/冲突复核不变）。
  · 只认标题带内的 Text 控件（ControlType=50020）；按钮/输入框/消息列表/会话列表一律忽略。
  · FAIL-CLOSED：标题带 0 个 Text → uia_no_title；多个不同名且非「群名+成员数」形态 →
    title_conflict；wechat_gate 已 halt → wechat_down_halt；COM 异常 → uia_exception
    （若进程已死，note_uia_exception 会触发 halt）。
"""
from __future__ import annotations

import re

TEXT_CT = 50020
_PID_NAME = 30005
_PID_CTRL = 30003
_PID_CLS = 30012
_PID_RECT = 30001
_MEMBER_RE = re.compile(r"^[（(]?\s*([0-9０-９]{1,5})\s*[）)]?$")
_MEMBER_FULL_RE = re.compile(r"^(.*?)[（(]\s*([0-9０-９]{1,5})\s*[）)]$")
_UI_LABELS = {"@所有人", "@我", "有人@我", "群公告", "草稿"}
# R17：标题栏下方/右侧的「M提到了你」「有人提到了我」等提醒标签不是会话名，必须剔除
_UI_LABEL_RE = re.compile(r"(?:提到了你|提到了我|有人@我|@所有人|群公告|草稿)")
_FULLWIDTH_DIGITS = str.maketrans("０１２３４５６７８９", "0123456789")


def _parse_title_names(names: list[str]) -> tuple[bool, str]:
    """把标题带内多个 Text 名归纳成一行会话标题；不确定 → (False,"")。

    现场（2026-12-17 22:00 西木木群）UIA 标题带同时读出 4 个 Text：
      「西木木(162)」「西木木」「(162)」「@所有人」
    其中「@所有人」是标题栏提示标签（非会话名）；群名与成员数可能合成一个控件、
    也可能拆成「群名」+「(162)」。归纳规则：
      · 丢弃 UI 提示标签（@开头 / 群公告/草稿 等）；
      · 纯成员数 token（"(162)" / "162"）只进数字集合；
      · 「名(数字)」拆出 名 + 数字；其余作为名字主体；
      · 名字主体去重后必须唯一；数字去重后 ≤1；否则 title_conflict（fail closed）；
      · 有数字 → "名 (数字)"；无数字 → "名"。
    """
    nums: list[str] = []
    bases: list[str] = []
    for nm in names or []:
        t = str(nm or "").strip()
        if not t or t in _UI_LABELS or t.startswith("@") or _UI_LABEL_RE.search(t):
            continue
        t2 = re.sub(r"\s+", "", t)
        if not t2:
            continue
        d = _member_digits(t2)
        if d:
            if d not in nums:
                nums.append(d)
            continue
        m = _MEMBER_FULL_RE.match(t2)
        if m and m.group(1).strip():
            # 名称主体保留原文（含分隔符/空格），仅剥掉尾部成员数括号
            b = re.sub(r"[（(]\s*[0-9０-９]{1,5}\s*[）)]\s*$", "", t).strip() or m.group(1).strip()
            d2 = str(m.group(2)).translate(_FULLWIDTH_DIGITS)
            if b not in bases:
                bases.append(b)
            if d2 not in nums:
                nums.append(d2)
            continue
        if t not in bases:
            bases.append(t)
    if len(bases) != 1 or len(nums) > 1:
        return False, ""
    return True, ("%s (%s)" % (bases[0], nums[0]) if nums else bases[0])


def _member_digits(s: str) -> str:
    m = _MEMBER_RE.match(str(s or "").strip())
    if not m:
        return ""
    return str(m.group(1)).translate(_FULLWIDTH_DIGITS)


def _win_rect(hwnd: int) -> tuple[int, int, int, int]:
    """窗口矩形；最小化时 GetWindowRect 返回 (-32000,...) 哨兵 → 退回 GetWindowPlacement 的
    rcNormalPosition（还原位置），使 UIA 标题带在窗口最小化时仍按正常布局判定（不误报 no_window）。"""
    import win32gui
    h = int(hwnd)
    l, t, r, b = win32gui.GetWindowRect(h)
    if (r - l) >= 200 and (b - t) >= 120:
        return int(l), int(t), int(r), int(b)
    try:
        pl = win32gui.GetWindowPlacement(h)
        rc = pl[4] if pl and len(pl) > 4 else None
        if rc:
            l2, t2, r2, b2 = rc
            if (r2 - l2) >= 200 and (b2 - t2) >= 120:
                return int(l2), int(t2), int(r2), int(b2)
    except Exception:
        pass
    return int(l), int(t), int(r), int(b)


def _iter_text_nodes(hwnd: int) -> list[dict]:
    """只读遍历微信窗口 UIA 后代，返回带 Name 的 Text 控件（ControlType=50020）列表。

    先用 ControlType 过滤（每元素只读 1 个属性），再仅对 Text 控件读 Name/Rect。
    测试可 patch 本函数注入节点。
    """
    from bridge import input_sender as IS
    iuia = IS._iuia()
    el = iuia.ElementFromHandle(int(hwnd))
    out: list[dict] = []
    if el is None:
        return out
    arr = el.FindAll(4, iuia.CreateTrueCondition())  # TreeScope_Descendants = 4
    if arr is None:
        return out
    n = int(arr.Length)
    for i in range(n):
        try:
            e = arr.GetElement(i)
            ct = int(e.GetCurrentPropertyValue(_PID_CTRL) or 0)
        except Exception:
            continue
        if ct != TEXT_CT:
            continue
        try:
            nm = e.GetCurrentPropertyValue(_PID_NAME)
            if nm is None or not str(nm).strip():
                continue
            cls = str(e.GetCurrentPropertyValue(_PID_CLS) or "")
            v = e.GetCurrentPropertyValue(_PID_RECT)
            if hasattr(v, "left") and not isinstance(v, tuple):
                l, t, r, b = v.left, v.top, v.right, v.bottom
            else:
                l, t, w, h = v
                r, b = l + w, t + h
            out.append({"ct": ct, "name": str(nm).strip(), "cls": cls,
                        "l": int(l), "t": int(t), "r": int(r), "b": int(b)})
        except Exception:
            continue
    return out


def _base() -> dict:
    return {"ok": False, "error": "", "lines": [], "text": "", "confidence": 0.0,
            "corroborated": False, "source": "uia"}


def visible_title_result(hwnd: int, *, win_rect=None, pane_left: int | None = None,
                         top_px: int = 64, expect: str = "",
                         allow_member_count: bool = False) -> dict:
    """UIA 只读：返回当前会话标题带内 Text 控件文本（与 ocr_win.visible_title_result 同形）。

    · 标题带：窗口顶部 [t+18, t+100]，横向只取标题窗格（左边界 l + max(60, 0.25w) 之后），
      与右缘外的文本不计；pane_left（编辑区左界）仅供调用方传参，不参与裁剪（UIA 无像素）。
    · 同名多控件（如 XHBoxView 与 XTextView 同为标题）去重为一行；
    · 两段名且第二段为成员数（"(16)" / "1" / "（16）"）→ 归一为「群名 (成员数)」一行；
    · 其它多段不同名 → title_conflict（fail closed）。
    """
    base = _base()
    try:
        from bridge import wechat_gate as _wg
        if _wg.is_halted():
            return {**base, "error": "wechat_down_halt"}
    except Exception:
        pass
    try:
        h = int(hwnd or 0)
    except Exception:
        h = 0
    if not h:
        return {**base, "error": "uia_no_window"}
    try:
        if win_rect is None:
            win_rect = _win_rect(h)
        l, t, r, b = (int(x) for x in win_rect)
        nodes = _iter_text_nodes(h)
    except Exception:
        try:
            from bridge import wechat_gate as _wg
            _wg.note_uia_exception()
        except Exception:
            pass
        return {**base, "error": "uia_exception"}
    if r - l < 200 or b - t < 120:
        return {**base, "error": "uia_no_window"}
    # R17：标题带收紧到窗口顶部约 5.5%~16%（现场 495 高窗口标题在 +45..+65，提醒横幅在 +96）
    y_top = int(t) + max(20, int((b - t) * 0.055))
    y_bot = min(int(b), int(t) + max(64, int((b - t) * 0.16)))
    x_min = int(l) + max(60, int((r - l) * 0.25))
    x_max = int(r) + 4
    cand = []
    for nd in nodes or []:
        try:
            if int(nd.get("ct") or 0) != TEXT_CT:
                continue
            x0, y0, x1, y1 = int(nd["l"]), int(nd["t"]), int(nd["r"]), int(nd["b"])
        except Exception:
            continue
        if y1 <= y_top or y0 >= y_bot:
            continue
        if x0 < x_min or x1 > x_max:
            continue
        if (x1 - x0) < 6 or (y1 - y0) < 8:
            continue
        nm = str(nd.get("name") or "").strip()
        if nm:
            cand.append((x0, y0, nm))
    if not cand:
        return {**base, "error": "uia_no_title"}
    cand.sort(key=lambda z: (z[0], z[1]))
    names: list[str] = []
    for _x, _y, nm in cand:
        if nm not in names:
            names.append(nm)
    _ok, _line = _parse_title_names(names)
    if not _ok:
        return {**base, "error": "title_conflict",
                "observed": " | ".join(names)[:120]}
    lines = [_line]
    return {"ok": True, "error": "", "lines": lines, "text": "\n".join(lines),
            "confidence": 1.0, "corroborated": True, "source": "uia",
            "votes": 1, "total_variants": 1, "observed": lines[0][:80]}
