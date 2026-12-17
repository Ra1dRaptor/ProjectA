# -*- coding: utf-8 -*-
"""bridge/keymouse_switch.py — 纯模拟键鼠（不读进程内存、不写进程内存）

为什么需要它：`input_sender` 的"键鼠"其实混了 UIA——它靠 `ControlFromHandle`
找到输入框、再用 `ValuePattern.SetValue` 写入；切会话又交给 `guia.open_chat`
（UIA/OCR）。UIA 树在微信 4.x 上必须靠热激活写 `Weixin.dll` 的一个字节才物化，
于是整条链被迫要管理员权限，还会被微信判成"应用程序被修改"。

这里只做三件远程控制软件会做的事：
  1. `FindWindow` 按标题找窗口（Win32，不读进程内存）；
  2. `Ctrl+F` 搜索 + 剪贴板粘贴 + 回车（SendInput）；
  3. 按窗口矩形的相对坐标点输入框（纯算术，不枚举控件）。

发送结果的判定不靠截图/控件，靠**只读解密库**回验：轮询 `messages` 表，
目标会话里出现这条出站才算成功。判定不确定时返回 unknown，由上层决定不重试。
"""
from __future__ import annotations

import logging
import time


_REAL_TIME = time

LOG = logging.getLogger("keymouse")


INPUT_X = (0.42, 0.94)     
INPUT_Y = (0.78, 0.90)     


def input_point(rect: tuple[int, int, int, int]) -> tuple[int, int]:
    """由窗口矩形算输入框中心点。纯函数，便于离线测试。"""
    left, top, right, bottom = rect
    w, h = max(1, right - left), max(1, bottom - top)
    x = int(left + w * (sum(INPUT_X) / 2))
    y = int(top + h * (sum(INPUT_Y) / 2))
    return x, y


def window_size_ok(rect: tuple[int, int, int, int], *, min_w: int = 600, min_h: int = 400) -> bool:
    """窗口太小说明微信是窄窗，右侧面板可能未渲染——不允许盲点。

    ★ v6.5.21：门槛从 900×600 下调到 600×400。实测微信默认窗口 670×493，
      `SetWindowPos` 又被系统拒绝（error 5），高门槛等于永久拒发。670×493 下
      右侧面板仍在，按实际矩形算相对坐标即可；窄于 600×400 才判定不可用。
    """
    left, top, right, bottom = rect
    return (right - left) >= min_w and (bottom - top) >= min_h


def outbound_watermark(store, chat_id: str) -> int:
    """提交前记录该会话的出站水位（当前最大 id）。查不到返回 0。"""
    try:
        row = store.conn.execute(
            "SELECT MAX(id) FROM messages WHERE chat_id=? AND direction='out'",
            (chat_id,)).fetchone()
        return int((row[0] if row else 0) or 0)
    except Exception:  
        return 0


def _norm_receipt_text(text: str) -> str:
    """回执比较的规范化：去空白/格式字符，不删正文标点与内容。"""
    import re
    return re.sub(r"\s+", "", str(text or "")).strip()


def _receipt_match(expected: str, actual: str) -> bool:
    """同一完整消息的有界相似度校验，避免 12 字前缀误命中（F-062）。

    空白差异由 normalize 消除；剩余编辑距离最多 max(1, 2%)，短文仍要求严格匹配。
    不做任意前缀匹配，避免不同正文共享开头时把旧消息当本次回执。
    """
    a, b = _norm_receipt_text(expected), _norm_receipt_text(actual)
    if not a or not b or len(a) != len(b):
        return False
    mismatches = sum(x != y for x, y in zip(a, b))
    budget = 0 if len(a) < 50 else max(1, int(len(a) * 0.02))
    return mismatches <= budget


def verify_sent(store, chat_id: str, text: str, *, timeout: float = 8.0,
                poll: float = 0.4, now=None, since_id: int = 0) -> str:
    """只读库回验：目标会话水位之后是否出现完整正文回执。返回 sent / unknown。"""
    expected = _norm_receipt_text(text)
    if not expected:
        return "unknown"
    deadline = time.time() + max(0.5, float(timeout))
    while True:
        try:
            rows = store.conn.execute(
                "SELECT content FROM messages WHERE chat_id=? AND direction='out' "
                "AND id > ? ORDER BY id ASC LIMIT 8", (chat_id, int(since_id or 0))).fetchall()
            
            vals = [_norm_receipt_text(str(r[0] or "")) for r in rows]
            if any(_receipt_match(expected, v) for v in vals):
                return "sent"
            joined = "".join(vals)
            if _receipt_match(expected, joined):
                return "sent"
        except Exception as e:  
            LOG.debug("回验查询失败: %r", e)
            return "unknown"
        if time.time() >= deadline:
            return "unknown"
        time.sleep(poll)


def _pid_of(hwnd: int) -> int:
    import win32process
    try:
        return int(win32process.GetWindowThreadProcessId(hwnd)[1])
    except Exception:  
        return 0


def _is_foreground(hwnd: int) -> bool:
    """CO-R2-006：前台判定绑定到**目标顶层窗口根**，不再按 PID 放行。

    同进程的另一个顶层窗口（自绘层/独立聊天窗/弹层）不等于目标窗口；
    其覆盖区域上的 OCR/点击都不能当作目标会话证据。
    """
    import win32gui
    fg = win32gui.GetForegroundWindow()
    if not fg or not hwnd:
        return False
    root = fg
    try:
        root = win32gui.GetAncestor(int(fg), 2) or fg   
    except Exception:  
        root = fg
    return int(root) == int(hwnd)


def _activate(hwnd: int) -> bool:
    """把微信带到前台；只做最小必要动作。成功返回 True，失败返回 False。

    ★ F-058（2026-12-11）：本函数原来内部用 `GetForegroundWindow() == hwnd` 判前台，
      而同文件 `_is_foreground()` 的注释已写明「微信 4.x 的前台窗口常是同进程的另一个
      顶层窗口（自绘渲染层），句柄相等永远不成立」。两者判据打架 → 三处
      `if _fg(): return` 永不成立 → 即使已经在前台，也必然执行到「最小化→还原」
      和「移到 (0,0) 并置顶」。用户侧表现为窗口乱跳、位置被改。
      现在：
        · 判据统一为 `_is_foreground()`（按 pid 比，同进程任一顶层窗口即算前台）；
        · 已在前台 → 直接 True，不触碰窗口；
        · 只在 `IsIconic(hwnd)` 证明最小化时 `SW_RESTORE`（不移动、不改尺寸）；
        · 删除「置顶」「最小化→还原」「移到左上角」三件破坏性动作；
        · 仍拿不到前台 → 返回 False，由调用方 fail closed（停止注入）。
    """
    import win32con
    import win32gui

    def _iconic(h: int) -> bool:
        """目标窗口是否处于最小化。取不到状态按"未最小化"处理（不误还原）。"""
        try:
            return bool(win32gui.IsIconic(h))
        except Exception:  
            return False

    if _is_foreground(hwnd) and not _iconic(hwnd):
        return True

    
    
    
    try:
        if _iconic(hwnd):
            win32gui.ShowWindow(hwnd, win32con.SW_RESTORE)
            time.sleep(0.25)
    except Exception as e:  
        LOG.debug("还原窗口失败: %r", e)

    if _is_foreground(hwnd):
        return True

    
    try:
        _key(win32con.VK_MENU)
        time.sleep(0.05)
        _key(win32con.VK_MENU, up=True)
        time.sleep(0.05)
        win32gui.SetForegroundWindow(hwnd)
        time.sleep(0.35)
        if _is_foreground(hwnd):
            return True
    except Exception as e:  
        LOG.debug("SetForegroundWindow 失败: %r", e)

    return False


def current_wechat_pid() -> int:
    """当前微信主窗口所属进程 PID；找不到返回 0。"""
    import win32gui
    import win32process
    found = []
    win32gui.EnumWindows(
        lambda w, _: found.append(w) if (win32gui.GetWindowText(w) == "微信"
                                          and win32gui.IsWindowVisible(w)) else None, None)
    if not found:
        return 0
    try:
        return int(win32process.GetWindowThreadProcessId(found[0])[1])
    except Exception:  
        return 0


def wechat_higher_integrity(pid: int) -> bool:
    """微信是否跑在更高完整性级别（UIPI 会丢弃我们发去的键鼠消息）。

    判据：能 OpenProcess(QUERY_LIMITED) 但 OpenProcessToken 被拒（错误 5）。
    本机实测微信即为此状态：鼠标可移动、点击可聚焦，但**键盘输入全部无效**，
    `PostMessage(WM_PASTE)`、`SendInput`、`WM_CLOSE` 均返回错误 5。
    """
    import win32api
    import win32security
    try:
        h = win32api.OpenProcess(0x1000, False, pid)
    except Exception:  
        return True
    try:
        win32security.OpenProcessToken(h, win32security.TOKEN_QUERY)
        return False
    except Exception:  
        return True




_LAST_INJECT = 0.0
_LAST_INJECT_TICK = 0


def _mark_inject() -> None:
    """记录助手自己最近一次注入的**系统 tick**（与 GetLastInputInfo 同时钟）。"""
    global _LAST_INJECT, _LAST_INJECT_TICK
    _LAST_INJECT = time.time()
    try:
        import win32api as _wa
        _LAST_INJECT_TICK = int(_wa.GetTickCount())
    except Exception:  
        _LAST_INJECT_TICK = 0


def user_busy(threshold: float = 3.0) -> bool:
    """用户是否正在操作本机（★ F-060 / F-187；R17 阈值 1.0→3.0 秒）。

    判据：GetLastInputInfo 的最后输入 tick 若**晚于**助手自己的最近注入 tick，
    且距今不足 threshold，才算用户在操作；同一 tick 时钟比较，避免自己刚点击/
    粘贴后被误判 busy（实测会卡在"已粘贴未回车"）。
    R17：用户阅读/思考时鼠标键盘常停顿 1-2 秒，1.0 秒阈值会在其操作间隙抢焦点；
    3.0 秒更接近真人接管节奏；电脑真正空闲后 3 秒内即可恢复发送。
    取不到输入状态时返回 True（fail closed）。
    """
    try:
        import win32api as _wa
        now_tick = int(_wa.GetTickCount())
        last_tick = int(_wa.GetLastInputInfo())
    except Exception:  
        return True
    idle = max(0.0, (now_tick - last_tick) / 1000.0)
    if _LAST_INJECT_TICK and last_tick <= _LAST_INJECT_TICK:
        return False        
    return idle < float(threshold)


def _move(x: int, y: int) -> None:
    """移动鼠标到绝对坐标。

    ★ 不用 SetCursorPos：本机（ARM64 上跑 x64 模拟）它返回 error 126
      「找不到指定的模块」，属 API 不可用而非权限问题。改走 mouse_event 绝对坐标。
    """
    import win32api
    import win32con
    sw = win32api.GetSystemMetrics(0)
    sh = win32api.GetSystemMetrics(1)
    nx = int(x * 65535 / max(1, sw - 1))
    ny = int(y * 65535 / max(1, sh - 1))
    win32api.mouse_event(win32con.MOUSEEVENTF_MOVE | win32con.MOUSEEVENTF_ABSOLUTE,
                         nx, ny, 0, 0)
    _mark_inject()


def _key(vk: int, up: bool = False) -> None:
    import win32api
    import win32con
    win32api.keybd_event(vk, 0, win32con.KEYEVENTF_KEYUP if up else 0, 0)
    _mark_inject()


def _combo(mod: int, vk: int, gap: float = 0.05) -> None:
    _key(mod)
    time.sleep(gap)
    _key(vk)
    time.sleep(gap)
    _key(vk, up=True)
    time.sleep(gap)
    _key(mod, up=True)



def search_names(sender) -> dict[str, list[str]]:
    """从运行配置重建「搜索词 → 命中 wxid 列表」白名单（P0-08）。

    只包含配置里显式登记的联系人/群/主会话。脱敏假名一旦出现在配置里，
    它本身也会成为"合法搜索词"——所以调用方必须再用 chat_id 反查：
    若某个搜索词对应的 wxid 与本次 chat_id 不一致，一律拒绝。
    """
    cfg = getattr(sender, "cfg", {}) or {}
    w = cfg.get("wechat") or {}
    out: dict[str, list[str]] = {}

    def _add(name, wid):
        term = search_term(str(name or "").strip())
        wid = str(wid or "").strip()
        if not term or term.startswith("wxid_") or not wid:
            return
        lst = out.setdefault(term, [])
        if wid not in lst:
            lst.append(wid)

    _add(w.get("send_name") or w.get("target_display"), w.get("target_wxid"))
    for c in (w.get("contacts") or []):
        _add(c.get("name"), c.get("wxid"))
    groups = w.get("groups") or {}
    if bool(groups.get("enabled")):
        for g in (groups.get("allow") or []):
            _add(g.get("name") or g.get("alias"),
                 g.get("chatroom") or g.get("wxid"))
    return out


def authorized_contacts(sender) -> list[dict]:
    """配置白名单仅用于授权判定：列出允许的显示名、会话 id 与群标记。"""
    cfg = getattr(sender, "cfg", {}) or {}
    w = cfg.get("wechat") or {}
    entries: list[dict] = []

    def _add(name, wid, is_group=False):
        name_s, wid_s = str(name or "").strip(), str(wid or "").strip()
        if not name_s or name_s.startswith("wxid_") or not wid_s:
            return
        if any(e["wxid"] == wid_s and e["name"] == name_s for e in entries):
            return
        entries.append({"name": name_s, "wxid": wid_s,
                        "is_group": bool(is_group or wid_s.endswith("@chatroom"))})

    _add(w.get("send_name") or w.get("target_display"), w.get("target_wxid"))
    for c in (w.get("contacts") or []):
        _add(c.get("name"), c.get("wxid"),
             str(c.get("wxid") or "").endswith("@chatroom"))
    groups = w.get("groups") or {}
    if bool(groups.get("enabled")):
        for g in (groups.get("allow") or []):
            _add(g.get("name") or g.get("alias"), g.get("chatroom") or g.get("wxid"), True)
    return entries



import hashlib as _hashlib
import json as _json
import threading as _threading

_OCR_IDENT_CACHE: dict = {}
_OCR_IDENT_LOCK = _threading.Lock()
_OCR_IDENT_TTL = 120.0


def clear_ocr_identity_cache() -> None:
    with _OCR_IDENT_LOCK:
        _OCR_IDENT_CACHE.clear()


def _entries_fingerprint(entries) -> str:
    try:
        raw = _json.dumps(entries, sort_keys=True, ensure_ascii=False)
        return _hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]
    except Exception:
        return ""


def _name_collision(a: str, b: str) -> bool:
    """两个显示名是否可能被同一 OCR 读数混淆（任一方向容错匹配成立即算）。"""
    from bridge import ocr_win as _ocr
    if not _ocr.norm(a) or not _ocr.norm(b):
        return False
    try:
        return bool(_ocr.matches(a, b) or _ocr.matches(b, a))
    except Exception:
        return True


def _ocr_variant_terms(name: str, limit: int = 24) -> list[str]:
    """从候选名派生有限的混淆搜索词（竖线变体 + 词内 l/i/1 与注音 ㄚ/Y）。

    输出顺序确定（不依赖 set 迭代）：原始名 → 分隔符头部 → 归一化名 → 组合变体，
    保证关键候选不会因截断/哈希随机而漏查。
    """
    from bridge import ocr_win as _ocr
    raw = str(name or "").strip()
    if not raw:
        return []
    base = _ocr.norm(raw)
    ordered: list[str] = [raw]
    for sep in ("|", "｜", "│", "┃", "丨", "︱", "¦", "‖"):
        if sep in raw:
            head = raw.split(sep)[0].strip()
            if head:
                ordered.append(head)
    ordered.append(base)
    chars = list(base)
    combos = [chars]
    for idx, ch in enumerate(list(base)):
        if ch in ("l", "i", "1"):
            alts = ("l", "i", "1")
        elif ch in ("\u311a", "\u4e2b", "y"):
            alts = ("\u311a", "\u4e2b", "y")
        else:
            continue
        nxt = []
        for seq in combos:
            for a in alts:
                item = list(seq)
                item[idx] = a
                nxt.append(item)
        combos = nxt[:limit]
        if len(combos) >= limit:
            break
    for seq in combos:
        t = "".join(seq).strip()
        if t:
            ordered.append(t)
    out: list[str] = []
    seen = set()
    for t in ordered:
        if t and t not in seen:
            seen.add(t)
            out.append(t)
    return out[:limit]


def _local_source_obj(sender):
    for obj in (getattr(sender, "replica", None), getattr(sender, "db", None),
                getattr(getattr(sender, "input", None), "replica", None),
                getattr(getattr(sender, "reader", None), "db", None),
                getattr(sender, "_replica", None)):
        if obj is not None and hasattr(obj, "search_contact"):
            return obj
    return None


def _local_name_candidates(sender, terms) -> tuple[list[dict], str]:
    """用有限混淆词在本机只读联系人来源查候选；返回 (contacts, status)。

    status: 'none'（无本地来源，如纯配置替身）| 'ok' | 'error'（有来源但读取失败）。
    """
    has = _local_source_obj(sender) is not None
    if not has:
        return [], "none"
    out: list[dict] = []
    err = False
    seen_terms = set()
    for term in list(terms):
        if term in seen_terms:
            continue
        seen_terms.add(term)
        if len(seen_terms) > 48:
            break
        rows = search_contact_candidates(sender, term)
        if rows is None:
            err = True
            continue
        for c in rows:
            disp = _candidate_display(c)
            wid = str(c.get("username") or "").strip()
            if disp and wid:
                out.append({"name": disp, "wxid": wid})
    return out, ("error" if err else "ok")


def _name_ocr_collision(sender, entries: list[dict], entry: dict) -> dict | None:
    """目标名本身是否存在另一不同 wxid 的 OCR 可混淆联系人（白名单 + 本机来源）。"""
    from bridge import ocr_win as _ocr
    name = str(entry.get("name") or "")
    wid = str(entry.get("wxid") or "")
    for other in entries:
        if str(other.get("wxid") or "") == wid:
            continue
        oname = str(other.get("name") or "")
        if _ocr.norm(oname) == _ocr.norm(name):
            continue  
        if _name_collision(name, oname):
            return {"other": oname, "other_wxid": other.get("wxid"),
                    "source": "whitelist"}
    src = _local_source_obj(sender)
    if src is None:
        return None
    src_id = id(src)
    fp = _entries_fingerprint(entries)
    key = ("resolve", fp, src_id, _ocr.norm(name))
    now = _REAL_TIME.time()
    with _OCR_IDENT_LOCK:
        hit = _OCR_IDENT_CACHE.get(key)
        if hit and now - hit[0] < _OCR_IDENT_TTL:
            return hit[1]
        if len(_OCR_IDENT_CACHE) > 256:
            _OCR_IDENT_CACHE.clear()
    contacts, status = _local_name_candidates(sender, _ocr_variant_terms(name))
    res = None
    if status == "error":
        res = {"other": "", "other_wxid": "", "source": "local_error"}
    else:
        for c in contacts:
            if c["wxid"] == wid:
                continue
            if _ocr.norm(c["name"]) == _ocr.norm(name):
                continue  
            if _name_collision(name, c["name"]):
                res = {"other": c["name"], "other_wxid": c["wxid"], "source": "local"}
                break
    with _OCR_IDENT_LOCK:
        _OCR_IDENT_CACHE[key] = (now, res)
    return res


def _observed_identity_conflict(sender, auth: dict, lines: list[str],
                                allow_member_count: bool) -> dict | None:
    """观察到的标题读数能否被另一不同 wxid 的联系人同样产生 → 返回冲突信息。"""
    from bridge import ocr_win as _ocr
    entries = authorized_contacts(sender)
    target_wid = str(auth.get("wxid") or "")
    expected = str(auth.get("expected_title") or "")
    obs = "\n".join(str(x) for x in lines if str(x).strip())
    if not obs:
        return None
    tolerance_used = True
    for ln in lines:
        if _ocr.norm(ln) == _ocr.norm(expected) or (
                allow_member_count and _ocr._group_title_line(expected, ln)):
            tolerance_used = False
            break
    src = _local_source_obj(sender)
    fp = _entries_fingerprint(entries)
    key = ("observed", fp, id(src) if src is not None else 0,
           _ocr.norm(obs), bool(allow_member_count))
    now = _REAL_TIME.time()
    with _OCR_IDENT_LOCK:
        hit = _OCR_IDENT_CACHE.get(key)
        if hit and now - hit[0] < _OCR_IDENT_TTL:
            return hit[1]
    known: list[dict] = []
    seen = set()

    def _add(name, wid, origin):
        ns, ws = str(name or "").strip(), str(wid or "").strip()
        if not ns or not ws:
            return
        k = (ws, _ocr.norm(ns))
        if k in seen:
            return
        seen.add(k)
        known.append({"name": ns, "wxid": ws, "origin": origin})

    for e in entries:
        _add(e.get("name"), e.get("wxid"), "whitelist")
    local_contacts, status = _local_name_candidates(
        sender, _ocr_variant_terms(obs) + _ocr_variant_terms(expected))
    for c in local_contacts:
        _add(c["name"], c["wxid"], "local")
    conflicts = []
    matched_target = False
    for c in known:
        hit_line = False
        for ln in lines:
            try:
                # R15：仅当本次读数本身不是精确相等（tolerance_used，即走了受限近似/容错）
                # 时，才对已知联系人叠加长中文名近 1 字命中，避免目标精确读数被另一近名误伤；
                # 目标本人命中 → matched_target；别的 wxid 也命中 → conflicts 拒绝。
                if (_ocr.matches(c["name"], ln, allow_member_count=allow_member_count)
                        or (tolerance_used and _ocr.near_matches(
                            c["name"], ln, allow_member_count=allow_member_count))):
                    hit_line = True
                    break
            except Exception:
                hit_line = True
                break
        if not hit_line:
            continue
        if c["wxid"] == target_wid:
            matched_target = True
        else:
            conflicts.append({"name": c["name"], "wxid": c["wxid"], "origin": c["origin"]})
    result = None
    if conflicts:
        result = {"conflicts": conflicts[:4], "source": status}
    elif tolerance_used and status == "error":
        result = {"conflicts": [], "source": "local_error"}
    elif not matched_target and tolerance_used:
        
        result = {"conflicts": [], "source": "unmatched"}
    with _OCR_IDENT_LOCK:
        _OCR_IDENT_CACHE[key] = (now, result)
    return result


def resolve_authorized_target(sender, who: str, chat_id: str = "") -> dict:
    """按唯一联系人映射核定目标（同名/多义/不在白名单一律拒绝）。"""
    from bridge import ocr_win as _ocr
    entries = authorized_contacts(sender)
    who_s = str(who or "").strip()
    cid = str(chat_id or "").strip()
    by_norm: dict[str, set[str]] = {}
    for e in entries:
        by_norm.setdefault(_ocr.norm(e["name"]), set()).add(e["wxid"])
    def _term_collision(name: str) -> bool:
        term = search_term(name)
        if not term:
            return False
        return len({e["wxid"] for e in entries if search_term(e["name"]) == term}) > 1

    if cid:
        hits = [e for e in entries if e["wxid"] == cid]
        if not hits:
            return {"ok": False, "reason": "target_not_in_whitelist"}
        entry = next((e for e in hits if who_s and not who_s.startswith("wxid_")
                      and (_ocr.norm(e["name"]) == _ocr.norm(who_s)
                           or search_term(e["name"]) == search_term(who_s))), hits[0])
    else:
        exact = [e for e in entries if _ocr.norm(e["name"]) == _ocr.norm(who_s)]
        if not exact:
            term = search_term(who_s)
            exact = [e for e in entries if search_term(e["name"]) == term and term]
        if not exact:
            return {"ok": False, "reason": "target_not_resolvable"}
        if len({e["wxid"] for e in exact}) > 1:
            return {"ok": False, "reason": "target_ambiguous"}
        entry = exact[0]
        cid = entry["wxid"]
    if len(by_norm.get(_ocr.norm(entry["name"]), set())) > 1:
        return {"ok": False, "reason": "target_ambiguous_same_name"}
    if _term_collision(entry["name"]):
        return {"ok": False, "reason": "target_ambiguous_search_term"}
    if who_s and not who_s.startswith("wxid_"):
        
        name_norm = _ocr.norm(who_s)
        direct = [e for e in entries if _ocr.norm(e["name"]) == name_norm]
        if direct and {e["wxid"] for e in direct} != {entry["wxid"]}:
            return {"ok": False, "reason": "target_id_mismatch"}
        if not direct and search_term(who_s) != search_term(entry["name"]):
            return {"ok": False, "reason": "target_not_in_whitelist"}
    _coll = _name_ocr_collision(sender, entries, entry)
    if _coll:
        return {"ok": False, "reason": "ambiguous_ocr_identity", "wxid": entry["wxid"],
                "conflict": _coll}
    return {"ok": True, "entry": entry, "expected_title": entry["name"],
            "wxid": entry["wxid"], "is_group": bool(entry["is_group"])}


def verify_visible_target(sender, who: str, chat_id: str, hwnd: int = 0, *,
                          ocr_capture=None, pane_left: int | None = None) -> dict:
    """可见当前会话标题完整匹配 + 唯一联系人映射 + 单一标题行；任何不确定 fail closed。

    CO-R2-004：
      · 标题区只允许出现一行（归一化非空行计数必须为 1），重复/多行不同文本
        一律视为身份来源不唯一；
      · confidence 必须显式存在、为有限数值且 ≥ TITLE_MIN_CONFIDENCE，缺字段/
        NaN/Inf/非数值/纯字符串结果全部拒绝；
      · 真实识别路径由 visible_title_result 对同一聊天窗格（pane_left）做两次
        独立识别一致后才给出可证明的置信度。
    """
    import math
    from bridge import ocr_win as _ocr
    try:
        from bridge import wechat_gate as _wg
        if _wg.is_halted():
            return {"ok": False, "target_check": "wechat_down_halt",
                    "reason": "target_identity:wechat_down_halt",
                    "expected_title": "", "wxid": ""}
    except Exception:
        pass
    auth = resolve_authorized_target(sender, who, chat_id)
    if not auth.get("ok"):
        return {"ok": False, "target_check": auth.get("reason") or "unauthorized",
                "reason": "target_identity:" + str(auth.get("reason") or "unauthorized"),
                "expected_title": "", "wxid": auth.get("wxid") or ""}
    expected = auth["expected_title"]
    try:
        if ocr_capture is not None:
            raw = ocr_capture(hwnd)
        else:
            # R16：默认只用 UIA 只读识别会话标题（不再用 OCR 投票读法；UIA 失败 fail closed）
            from bridge import uia_title as _uia_t
            raw = _uia_t.visible_title_result(hwnd, pane_left=pane_left, expect=expected,
                                              allow_member_count=bool(auth.get("is_group")))
        if not isinstance(raw, dict):
            return {"ok": False, "target_check": "confidence_missing",
                    "reason": "target_identity:unproven_quality", "expected_title": expected,
                    "wxid": auth["wxid"]}
        if raw.get("ok") is False:
            err = str(raw.get("error") or "ocr_error")
            _er = {"ok": False, "target_check": err,
                   "reason": "target_identity:" + err, "expected_title": expected,
                   "wxid": auth["wxid"]}
            if raw.get("observed"):
                _er["observed"] = str(raw.get("observed"))[:120]
            return _er
        lines = [str(x) for x in (raw.get("lines") or
                                  str(raw.get("text") or "").splitlines())]
        conf_raw = raw.get("confidence", None)
        if isinstance(conf_raw, bool) or not isinstance(conf_raw, (int, float)):
            return {"ok": False, "target_check": "confidence_missing",
                    "reason": "target_identity:confidence_missing", "expected_title": expected,
                    "wxid": auth["wxid"]}
        confidence = float(conf_raw)
        if not math.isfinite(confidence):
            return {"ok": False, "target_check": "confidence_missing",
                    "reason": "target_identity:confidence_invalid", "expected_title": expected,
                    "wxid": auth["wxid"]}
    except Exception:  
        return {"ok": False, "target_check": "error",
                "reason": "target_identity:ocr_exception", "expected_title": expected,
                "wxid": auth["wxid"]}
    norm_lines = [_ocr.norm(x) for x in lines if _ocr.norm(x)]
    if not norm_lines:
        return {"ok": False, "target_check": "empty",
                "reason": "target_identity:ocr_empty", "expected_title": expected,
                "wxid": auth["wxid"]}
    if confidence < _ocr.TITLE_MIN_CONFIDENCE:
        return {"ok": False, "target_check": "low_confidence",
                "reason": "target_identity:low_confidence", "expected_title": expected,
                "wxid": auth["wxid"], "observed": " / ".join(lines)[:60]}
    if len(norm_lines) != 1:
        return {"ok": False, "target_check": "title_ambiguous",
                "reason": "target_identity:title_not_unique", "expected_title": expected,
                "wxid": auth["wxid"], "observed": " / ".join(lines)[:60]}
    _is_grp = bool(auth.get("is_group"))
    _near_used = False
    if not _ocr.matches(expected, "\n".join(lines), allow_member_count=_is_grp):
        # R15：长中文标题被 OCR 漏/误 1 字（如「颢」）时的受控补救。
        # 仍需通过下面的交叉冲突复核（其它联系人也能命中同一读数 → 拒绝）。
        if _ocr.near_matches(expected, "\n".join(lines), allow_member_count=_is_grp):
            _near_used = True
        else:
            return {"ok": False, "target_check": "mismatch",
                    "reason": "target_identity:title_mismatch", "expected_title": expected,
                    "wxid": auth["wxid"], "observed": " / ".join(lines)[:40]}
    _conf = _observed_identity_conflict(sender, auth, lines,
                                        bool(auth.get("is_group")))
    if _conf:
        _names = ",".join(str(c.get("name") or "") for c in (_conf.get("conflicts") or []))[:40]
        return {"ok": False, "target_check": "ambiguous_ocr_identity",
                "reason": "target_identity:ambiguous_ocr_identity",
                "expected_title": expected, "wxid": auth["wxid"],
                "observed": " / ".join(lines)[:40],
                "conflict": _conf, "conflict_names": _names,
                "conflict_source": str(_conf.get("source") or "")}
    _ok_ret = {"ok": True, "target_check": "ok", "expected_title": expected,
               "wxid": auth["wxid"], "lines": lines, "confidence": confidence,
               "match_mode": "near_1" if _near_used else "exact",
               "source": str(raw.get("source") or ("ocr" if ocr_capture is not None else ""))}
    if _near_used:
        _ok_ret["observed"] = " / ".join(lines)[:40]
    return _ok_ret


def target_gate(sender, who: str, chat_id: str = "") -> dict:
    """发送前确定性校验（P0-08）。不通过时返回 reason，绝不打开搜索框。"""
    term = search_term(str(who or "").strip())
    if not term or term.startswith("wxid_"):
        return {"ok": False, "reason": "target_not_resolvable",
                "phase": "presubmit", "submitted": False}
    names = search_names(sender)
    hits = names.get(term) or []
    if not hits:
        return {"ok": False, "reason": "target_not_in_whitelist",
                "phase": "presubmit", "submitted": False, "term": term}
    if len(hits) > 1:
        return {"ok": False, "reason": "target_ambiguous",
                "phase": "presubmit", "submitted": False, "term": term}
    if chat_id and hits[0] != chat_id:
        return {"ok": False, "reason": "target_id_mismatch",
                "phase": "presubmit", "submitted": False,
                "term": term, "hit": hits[0], "want": chat_id}
    return {"ok": True, "term": term, "wxid": hits[0]}

def search_term(name: str) -> str:
    """搜索框里用的词（2026-12-08 事故：wxid 搜不到 → 会话没切 → 发错人）。
    永不返回 wxid；显示名含分隔符时只取分隔符前的部分。"""
    n = str(name or "").strip()
    if not n or n.startswith("wxid_"):
        return n
    for sep in ("|", "｜", "—", "/"):
        if sep in n:
            head = n.split(sep)[0].strip()
            if head:
                return head
    return n


def _snapshot_clipboard(clip, con) -> list[tuple[int, object]]:
    """★ F-165：保存剪贴板全部格式的**独立副本**（str/bytes），绝不保存系统借用句柄。

    GetClipboardDataHandle 的句柄归剪贴板所有，CloseClipboard/EmptyClipboard 后即失效；
    拿失效句柄再 SetClipboardData 会破坏堆（0xC0000374 崩溃循环）。pywin32 的
    GetClipboardData(fmt) 会把数据复制成 Python str/bytes，可安全持有再写回。
    """
    saved: list[tuple[int, object]] = []
    clip.OpenClipboard()
    try:
        fmt = 0
        while True:
            try:
                fmt = clip.EnumClipboardFormats(fmt)
            except Exception:  
                break
            if not fmt:
                break
            try:
                payload = clip.GetClipboardData(fmt)
            except Exception:  
                continue  
            if isinstance(payload, (str, bytes)):
                saved.append((fmt, payload))
    finally:
        try:
            clip.CloseClipboard()
        except Exception:  
            pass
    return saved


def _restore_clipboard(saved: list[tuple[int, object]], clip) -> None:
    """把 _snapshot_clipboard 保存的全部格式写回；单项失败不影响其它格式。

    ★ F-165：原本为空的剪贴板在粘贴后也必须清空，恢复"用户原状"而不是
    把助手刚粘贴的文本留在系统剪贴板里。
    """
    try:
        clip.OpenClipboard()
        try:
            clip.EmptyClipboard()
            for fmt, payload in saved:
                try:
                    clip.SetClipboardData(fmt, payload)
                except Exception:  
                    continue
        finally:
            clip.CloseClipboard()
    except Exception:  
        pass


def _paste(text: str) -> None:
    """写剪贴板 → Ctrl+V → **恢复用户原剪贴板的全部格式**。

    2026-12-10 用户明确：可以调用剪贴板，禁止的是"注入微信本体"（写进程内存/UIA 门限）。
    发送链路按远程控制软件的标准做：模拟人操作，不改被控程序。
    恢复全部格式是为了不弄丢用户复制的图片/文件（实测曾只剩文本）。
    """
    import win32clipboard
    import win32con
    saved = _snapshot_clipboard(win32clipboard, win32con)
    try:
        win32clipboard.OpenClipboard()
        try:
            win32clipboard.EmptyClipboard()
            win32clipboard.SetClipboardData(win32con.CF_UNICODETEXT, text)
        finally:
            win32clipboard.CloseClipboard()
    except Exception:  
        _restore_clipboard(saved, win32clipboard)
        raise
    
    try:
        _combo(win32con.VK_CONTROL, ord("V"))
    finally:
        _restore_clipboard(saved, win32clipboard)



_READER_CACHE: dict = {}


def verify_via_reader(cfg: dict, chat_id: str, text: str, *, timeout: float = 2.5,
                      poll: float = 0.8) -> str:
    """用**微信自己的库**回验刚发出去的消息（只读解密库，不碰进程内存）。

    为什么不用 store：`deliver()` 返回后调用方才写自家账本，此刻自家库必然还没有
    这条记录，拿它回验会把已成功的发送误判成 unknown（本机 05:19 实测：消息已到
    对方会话，判定却是 unverified）。
    """
    tail = str(text or "").strip()[:12]
    if not tail:
        return "unknown"
    
    
    global _READER_CACHE
    _key = id(cfg) if isinstance(cfg, dict) else 0
    reader = _READER_CACHE.get(_key)
    if reader is None:
        try:
            from bridge.reader import build_reader
            reader = build_reader(cfg or {})
            _READER_CACHE[_key] = reader
        except Exception as e:  
            LOG.debug("回验读取器构建失败: %r", e)
            return "unknown"
    deadline = time.time() + max(1.0, float(timeout))
    while True:
        try:
            msgs = reader.fetch(chat_id, limit=5) or []
            for m in msgs:
                content = str(getattr(m, "content", "") or "")
                direction = str(getattr(m, "direction", "") or "")
                if content.startswith(tail) and direction in ("out", "self"):
                    return "sent"
        except Exception as e:  
            LOG.debug("回验读取失败: %r", e)
        if time.time() >= deadline:
            return "unknown"
        time.sleep(poll)

def _presubmit_review(status: str, detail: str = "") -> dict:
    """C-08：提交前目标/编辑区/焦点无法确认 → 零输入零提交，进控制台待核对。"""
    reason = "presubmit:" + str(status or "unverified")
    if detail:
        reason += ":" + str(detail)[:80]
    return {"ok": False, "blocked": True, "presubmit_blocked": True, "review": True,
            "hold_state": "blocked", "phase": "presubmit", "submitted": False,
            "target_check": str(status or "unverified"), "reason": reason}


def _audit_check(sender, action: str, detail: str) -> None:
    try:
        if getattr(sender, "store", None) is not None:
            sender.store.audit(action, str(detail or "")[:200])
    except Exception:  
        pass


def ensure_uia_gate(sender, hwnd, *, purpose: str = "video_preview") -> bool:
    """微信 Qt accessibility gate 为 0 时 mmui 树不会物化（UIA 只见 Qt 空壳）。

    CO-R8-003：热写 gate 属于微信进程内存写入，视频缓存例外与发送权限必须分开：
      · purpose="video_preview"（默认，兼容旧调用）→ 仅认 media.allow_uia_video_preview；
      · purpose="send" → 仅认 wechat.allow_memory_write（默认配置 false，即发送
        路径不唤醒、不写 gate；拿不到普通可见 UI 证据就待核对，绝不借用视频例外）。
    失败静默返回 False，调用方保持 fail closed。
    """
    cfg = getattr(sender, "cfg", {}) or {}
    try:
        if str(purpose or "") == "send":
            if not bool((cfg.get("wechat") or {}).get("allow_memory_write", False)):
                return False
        else:
            if not bool((cfg.get("media") or {}).get("allow_uia_video_preview", False)):
                return False
        from wechatauto import accessibility as _acc
        return bool(_acc.wake([int(hwnd)], set_flag=True, verify=True))
    except Exception:  
        return False


def _edit_rect_ok(IS, hwnd, win_rect, sender=None):
    """取得可见编辑区（UIA Edit 控件）证据；失败返回 (None, reason)。"""
    ev = IS.edit_area_evidence(hwnd, win_rect) if hasattr(IS, "edit_area_evidence") else {"ok": False, "reason": "no_evidence_api"}
    if not ev.get("ok") and sender is not None and str(ev.get("reason") or "") in ("edit_not_found", "edit_evidence_error"):
        if ensure_uia_gate(sender, hwnd, purpose="send"):
            try:
                time.sleep(0.4)
            except Exception:  
                pass
            ev = IS.edit_area_evidence(hwnd, win_rect)
    if not ev.get("ok"):
        return None, str(ev.get("reason") or "edit_area_unverified")
    return ev, ""



def search_contact_candidates(sender, term: str) -> list[dict] | None:
    """CO-R8-005：从本机同账号只读副本查搜索词命中的联系人/群候选；不可用返回 None。"""
    db = None
    for obj in (getattr(sender, "replica", None),
                getattr(sender, "db", None),
                getattr(getattr(sender, "input", None), "replica", None),
                getattr(getattr(sender, "reader", None), "db", None),
                getattr(sender, "_replica", None)):
        if obj is not None and hasattr(obj, "search_contact"):
            db = obj
            break
    if db is None:
        return None
    try:
        rows = db.search_contact(str(term or "")) or []
    except Exception:  
        return None
    return [dict(x) for x in rows if isinstance(x, dict)]


def _sender_account_id(sender) -> str:
    inp = getattr(sender, "input", None)
    for val in (getattr(inp, "self_wxid", ""), getattr(sender, "self_wxid", ""),
                getattr(sender, "_self_wxid", ""),
                ((getattr(sender, "cfg", {}) or {}).get("wechat") or {}).get("self_wxid", "")):
        s = str(val or "").strip()
        if s:
            return s
    return ""


def verify_account_binding(sender) -> dict:
    """核对发送端当前登录账号归属（CO-R9-006）：reader 优先，其次同账号只读副本。

    有可核来源时账号不一致或缺失一律 fail closed；无任何来源（纯桩环境）返回
    unavailable，交付到实机时由 M2 核对真实界面账号与选中行。
    """
    expected = _sender_account_id(sender)
    reader = getattr(sender, "reader", None)
    cfg = getattr(sender, "cfg", {}) or {}
    if reader is not None:
        try:
            from bridge.groups import resolve_self_account
            ident = resolve_self_account(reader, cfg)
        except Exception:
            ident = {}
        if ident and (not expected or ident.get("wxid") == expected):
            return {"ok": True, "binding_check": "reader",
                    "wxid": ident.get("wxid"), "source": ident.get("source")}
        if not ident:
            
            rid = str(getattr(reader, "self_wxid", "") or "").strip()
            raw = None
            try:
                raw = reader.self_info() or {}
            except Exception:
                raw = {}
            u = str(raw.get("username") or "").strip() if isinstance(raw, dict) else ""
            if expected and ((rid and rid != expected) or (u and u != expected)):
                return {"ok": False, "binding_check": "account_mismatch",
                        "reason": "account_binding:mismatch"}
        return {"ok": False, "binding_check": "account_mismatch" if ident else "account_unavailable",
                "reason": "account_binding:" + ("mismatch" if ident else "unavailable")}
    db = None
    for obj in (getattr(sender, "replica", None), getattr(sender, "db", None),
                getattr(getattr(sender, "input", None), "replica", None)):
        if obj is not None and hasattr(obj, "get_self_info"):
            db = obj
            break
    if db is not None:
        try:
            info = db.get_self_info() or {}
        except Exception:
            info = None
        if not isinstance(info, dict):
            return {"ok": False, "binding_check": "account_unavailable",
                    "reason": "account_binding:unreadable"}
        u = str(info.get("username") or "").strip()
        if not u:
            return {"ok": False, "binding_check": "account_unavailable",
                    "reason": "account_binding:missing_username"}
        if expected and u != expected:
            return {"ok": False, "binding_check": "account_mismatch",
                    "reason": "account_binding:mismatch"}
        return {"ok": True, "binding_check": "replica_self", "wxid": u}
    return {"ok": False, "binding_check": "account_unavailable",
            "reason": "account_binding:no_source"}


def _candidate_display(cand: dict) -> str:
    return str(cand.get("remark") or cand.get("nick_name") or "").strip()


def verify_search_binding(sender, who: str, chat_id: str = "",
                          term: str | None = None) -> dict:
    """将搜索候选、当前聊天窗格与实际目标绑定（CO-R8-005）。

    · 搜索词命中候选里，显示名（备注优先）归一化后等于目标标题的必须**恰好 1 个**，
      且其 username 必须等于目标 chat_id；名单外同名群/同名联系人同样计入歧义；
    · 本机联系人来源不可用、目标缺席、同名多候选或 ID 不符 → fail closed，
      调用方保持零正文零提交。
    """
    from bridge import ocr_win as _ocr
    auth = resolve_authorized_target(sender, who, chat_id)
    if not auth.get("ok"):
        why = str(auth.get("reason") or "unauthorized")
        return {"ok": False, "binding_check": why, "reason": "search_binding:" + why}
    expected = str(auth.get("expected_title") or "")
    target_cid = str(auth.get("wxid") or chat_id or "").strip()
    _term = str(term or search_term(who if who else expected)).strip()
    if not expected or not _term:
        return {"ok": False, "binding_check": "empty_term",
                "reason": "search_binding:empty_term"}
    cands = search_contact_candidates(sender, _term)
    if cands is None:
        return {"ok": False, "binding_check": "source_unavailable",
                "reason": "search_binding:source_unavailable"}
    en = _ocr.norm(expected)
    same = [c for c in cands if _ocr.norm(_candidate_display(c)) == en]
    if not same:
        return {"ok": False, "binding_check": "target_missing",
                "reason": "search_binding:target_missing"}
    ids = {str(c.get("username") or "").strip() for c in same
           if str(c.get("username") or "").strip()}
    if len(same) > 1 or len(ids) > 1:
        return {"ok": False, "binding_check": "ambiguous_same_name",
                "reason": "search_binding:ambiguous_same_name"}
    if target_cid and ids != {target_cid}:
        return {"ok": False, "binding_check": "id_mismatch",
                "reason": "search_binding:id_mismatch",
                "expected_id": target_cid, "candidate_id": next(iter(ids), "")}
    return {"ok": True, "binding_check": "unique", "expected_title": expected,
            "wxid": target_cid, "candidate_count": len(cands)}


def deliver(sender, who: str, text: str, *, chat_id: str = "") -> dict:
    """纯模拟键鼠投递：目标闸门 → 前台根窗口绑定 → 搜索 → 标题/编辑区/焦点确认 → 粘贴 →
    提交前再确认 → 回车 → 读库回验。

    CO-R2-005/006/007：
      · 只认目标顶层窗口根为前台；已在前台或正常窗口不移动、不缩放（不再自动拉大窗口）；
      · 每次写入正文前与提交前都重新证明：目标窗口前台 + 唯一标题 + 同一编辑控件焦点 + 无人工接管；
      · 越过写入边界后的任何不确定异常统一进入 draft-left / unknown 待核对，不返回可自动重排或落备用通道的结果。
    """
    import win32api
    import win32con
    import win32gui

    from bridge import input_sender as IS

    target = str(who or "").strip()
    if not target:
        return {"ok": False, "reason": "fallback:no-target", "phase": "presubmit", "submitted": False}
    try:
        from bridge import wechat_gate as _wg0
        if _wg0.is_halted():
            return {"ok": False, "reason": "wechat_down_halt:" + (_wg0.halted_reason() or "halted"),
                    "phase": "precheck", "submitted": False, "blocked": True,
                    "target_check": "wechat_down_halt"}
    except Exception:
        pass
    _gate = target_gate(sender, target, chat_id)
    if not _gate["ok"]:
        LOG.warning("⛔ 目标闸门拒绝（未碰窗口）：%s term=%r chat_id=%r",
                    _gate["reason"], _gate.get("term"), chat_id)
        try:
            if getattr(sender, "store", None) is not None:
                sender.store.audit("send_target_gate_blocked",
                                   "%s | %s | chat_id=%s" % (_gate["reason"], _gate.get("term"), chat_id))
        except Exception:  
            pass
        res = _presubmit_review("gate_" + str(_gate.get("reason") or "blocked"))
        res["target_check"] = str(_gate.get("reason") or "")
        res["term"] = _gate.get("term", "")
        return res
    _acct = verify_account_binding(sender)
    if not _acct.get("ok"):
        _audit_check(sender, "send_account_binding_blocked",
                     f"{target[:24]} {_acct.get('binding_check')}")
        _ar = _presubmit_review(str(_acct.get("binding_check") or "account_unverified"),
                                str(_acct.get("reason") or ""))
        _ar["target_check"] = str(_acct.get("binding_check") or "account_unverified")
        return _ar
    _cid_bound = str(_gate.get("wxid") or chat_id or "").strip()

    hwnd, rect = IS.find_wechat_window()
    if not hwnd:
        # R17：进程还在但窗口被最小化到托盘/隐藏 → 不是异常退出，不 halt；延后到窗口恢复再发
        try:
            from bridge import wechat_gate as _wg1
            _g = _wg1.ensure_alive(getattr(sender, "store", None), LOG)
            if not _g.get("ok"):
                return {"ok": False, "reason": "wechat_down_halt:" + (
                    _wg1.halted_reason() or "halted"), "phase": "precheck",
                    "submitted": False, "blocked": True,
                    "presubmit_blocked": True, "review": True,
                    "hold_state": "blocked", "target_check": "wechat_down_halt"}
        except Exception:
            pass
        LOG.info("微信窗口当前不可用（已收起到托盘/隐藏）→ 延后重试，不停止助手")
        return {"ok": False, "reason": "defer:window-hidden", "phase": "precheck",
                "submitted": False}
    
    if user_busy():
        LOG.info("检测到用户正在操作（入口）→ 本次延后，不抢输入")
        return {"ok": False, "reason": "defer:user-busy",
                "phase": "precheck", "submitted": False}
    if not window_size_ok(rect):
        LOG.warning("微信窗口小于安全门槛（%s）→ 不缩放不盲点，转待核对", rect)
        _audit_check(sender, "send_presubmit_blocked", f"{target[:24]} window_too_small {rect}")
        return _presubmit_review("window_too_small", "window_size_below_min")
    try:
        if wechat_higher_integrity(_pid_of(hwnd)):
            LOG.warning("微信进程完整性高于助手：键盘注入会被系统丢弃（需以普通权限重启微信）")
            return {"ok": False, "reason": "fallback:wechat-higher-il", "phase": "precheck",
                    "submitted": False}
    except Exception:  
        pass

    try:
        fg0 = win32gui.GetForegroundWindow()
        if fg0 and fg0 != hwnd and "ProjectA" in (win32gui.GetWindowText(fg0) or ""):
            win32gui.ShowWindow(fg0, win32con.SW_MINIMIZE)
            LOG.info("已最小化助手控制台以让出前台")
            time.sleep(0.25)
    except Exception as e:  
        LOG.debug("最小化自身控制台失败: %r", e)

    
    if not _is_foreground(hwnd):
        _activate(hwnd)
        time.sleep(0.35)
    if not _is_foreground(hwnd):
        _audit_check(sender, "send_presubmit_blocked", f"{target[:24]} focus-entry")
        return _presubmit_review("focus_unverified", "target_not_foreground")

    
    _ev1, _ev_why = _edit_rect_ok(IS, hwnd, rect, sender)
    if _ev1 is None:
        LOG.warning("可见编辑区未确认（%s）→ 零输入零提交", _ev_why)
        _audit_check(sender, "send_presubmit_blocked", f"{target[:24]} edit:{_ev_why}")
        return _presubmit_review("edit_area_unverified", _ev_why)
    _pt = ((_ev1["rect"][0] + _ev1["rect"][2]) // 2,
           (_ev1["rect"][1] + _ev1["rect"][3]) // 2)

    def _click(x: int, y: int) -> bool:
        try:
            _move(x, y)
            time.sleep(0.12)
            win32api.mouse_event(win32con.MOUSEEVENTF_LEFTDOWN, 0, 0, 0, 0)
            win32api.mouse_event(win32con.MOUSEEVENTF_LEFTUP, 0, 0, 0, 0)
            _mark_inject()
            return True
        except Exception as e:  
            LOG.warning("鼠标点击失败: %r", e)
            return False

    def _draft_left(detail: str, target_check: str = "ok") -> dict:
        _audit_check(sender, "send_draft_left_manual", f"{target[:24]} {detail}")
        LOG.warning("写入阶段状态变化/人工接管（%s）→ 草稿留输入框，零提交，转人工", detail)
        return {"ok": False, "unknown": True, "review": True, "hold_state": "draft-left",
                "reason": "keymouse:draft-left:" + str(detail)[:60], "phase": "presubmit",
                "submitted": False, "target_check": target_check,
                "write_stage": "draft-left"}

    if user_busy():
        LOG.info("点击前检测到用户操作 → 停止本次（未点击）")
        return {"ok": False, "reason": "defer:user-busy",
                "phase": "precheck", "submitted": False}
    if not _click(*_pt):
        return {"ok": False, "reason": "fallback:click-failed",
                "phase": "presubmit", "submitted": False}
    time.sleep(0.35)
    if not _is_foreground(hwnd):
        _activate(hwnd)
        time.sleep(0.35)
        if not _is_foreground(hwnd):
            LOG.warning("点击后微信仍非前台，放弃本次（避免把字敲进别的窗口）")
            return _presubmit_review("focus_unverified", "focus-after-click-failed")

    
    _combo(win32con.VK_CONTROL, ord("F"))
    time.sleep(0.5)
    _paste(search_term(target))
    time.sleep(1.0)
    
    
    _sb = verify_search_binding(sender, target, _cid_bound, term=search_term(target))
    if not _sb.get("ok") or not _cid_bound or str(_sb.get("wxid") or "") != _cid_bound:
        _bc = str(_sb.get("binding_check") or "search_unbound")
        if _sb.get("ok") and (not _cid_bound or str(_sb.get("wxid") or "") != _cid_bound):
            _bc = "pane_id_mismatch"
        _audit_check(sender, "send_target_identity_blocked",
                     f"{target[:24]} binding={_bc} {str(_sb.get('reason') or '')[:70]}")
        LOG.warning("⛔ 搜索候选/授权会话绑定未确认（%s）→ 不回车不写正文零提交", _bc)
        return _presubmit_review(_bc, str(_sb.get("reason") or ""))
    _key(win32con.VK_RETURN)
    time.sleep(1.2)
    
    _tgt = "unverified"
    _cid_eff = _cid_bound
    _pane1 = int(_ev1["rect"][0])
    _tv = verify_visible_target(sender, target, _cid_eff, hwnd, pane_left=_pane1)
    if not _tv.get("ok") or (_tv.get("wxid") and str(_tv.get("wxid")) != _cid_eff):
        _tc = str(_tv.get("target_check") or "target_unverified")
        _audit_check(sender, "send_target_identity_blocked",
                     f"{target[:24]} target_check={_tc} {(_tv.get('reason') or '')[:80]}"
                     + (f" seen={str(_tv.get('observed') or '')[:60]}" if _tv.get("observed") else ""))
        LOG.warning("⛔ 当前会话身份未确认（%s）→ 不点击不粘贴不提交", _tc)
        return _presubmit_review(_tc, str(_tv.get("reason") or ""))
    _tgt = "ok"

    
    if not _is_foreground(hwnd):
        _activate(hwnd)
        time.sleep(0.3)
    if not _is_foreground(hwnd):
        _audit_check(sender, "send_presubmit_blocked", f"{target[:24]} focus-after-search")
        return _presubmit_review("focus_unverified", "focus-lost-after-search")
    if user_busy():
        LOG.warning("搜索结果确认前检测到用户操作 → 停止（未写入正文）")
        return {"ok": False, "reason": "defer:user-busy",
                "phase": "presubmit", "submitted": False, "target_check": _tgt}
    _ev2, _why2 = _edit_rect_ok(IS, hwnd, rect, sender)
    if _ev2 is None:
        _audit_check(sender, "send_presubmit_blocked", f"{target[:24]} edit:{_why2}")
        return _presubmit_review("edit_area_unverified", _why2)
    _pt2 = ((_ev2["rect"][0] + _ev2["rect"][2]) // 2,
            (_ev2["rect"][1] + _ev2["rect"][3]) // 2)
    if not _click(*_pt2):
        return {"ok": False, "reason": "fallback:click-failed",
                "phase": "presubmit", "submitted": False, "target_check": _tgt}
    time.sleep(0.3)
    if not _is_foreground(hwnd):
        _activate(hwnd)
        time.sleep(0.3)
    if not _is_foreground(hwnd):
        _audit_check(sender, "send_presubmit_blocked", f"{target[:24]} focus-after-click")
        return _presubmit_review("focus_unverified", "focus-lost-after-click")
    _fe = (IS.focused_edit_evidence(hwnd, _ev2["rect"], _ev2.get("identity"))
           if hasattr(IS, "focused_edit_evidence") else {"ok": False, "reason": "no_focus_api"})
    if not _fe.get("ok"):
        _audit_check(sender, "send_presubmit_blocked",
                     f"{target[:24]} focus:{_fe.get('reason')}")
        return _presubmit_review("focus_unverified", str(_fe.get("reason") or "focus_not_edit"))
    time.sleep(0.25)
    if user_busy():
        LOG.warning("粘贴前检测到用户操作 → 停止（未写入正文）")
        return {"ok": False, "reason": "defer:user-busy",
                "phase": "presubmit", "submitted": False, "target_check": _tgt}

    
    _pane2 = int(_ev2["rect"][0])
    _tv2 = verify_visible_target(sender, target, _cid_eff, hwnd, pane_left=_pane2)
    if not _tv2.get("ok"):
        _audit_check(sender, "send_target_identity_blocked",
                     f"{target[:24]} prewrite target_check={_tv2.get('target_check')}")
        return _presubmit_review(str(_tv2.get("target_check") or "target_unverified"),
                                 str(_tv2.get("reason") or ""))
    _ev3, _why3 = _edit_rect_ok(IS, hwnd, rect, sender)
    if _ev3 is None:
        _audit_check(sender, "send_presubmit_blocked", f"{target[:24]} edit:{_why3}")
        return _presubmit_review("edit_area_unverified", _why3)
    _fe2 = (IS.focused_edit_evidence(hwnd, _ev3["rect"], _ev3.get("identity"))
            if hasattr(IS, "focused_edit_evidence") else {"ok": False, "reason": "no_focus_api"})
    if not _fe2.get("ok"):
        _audit_check(sender, "send_presubmit_blocked",
                     f"{target[:24]} focus:{_fe2.get('reason')}")
        return _presubmit_review("focus_unverified", str(_fe2.get("reason") or "focus_not_edit"))
    
    if user_busy():
        LOG.warning("写入前检测到用户操作 → 零正文写入")
        return {"ok": False, "reason": "defer:user-busy",
                "phase": "presubmit", "submitted": False, "target_check": _tgt}
    if not _is_foreground(hwnd):
        _audit_check(sender, "send_presubmit_blocked", f"{target[:24]} foreground-before-paste")
        return _presubmit_review("focus_unverified", "foreground_lost_before_paste")

    _wm = outbound_watermark(getattr(sender, "store", None), chat_id or target)
    try:
        _paste(text)
    except Exception as _pe:  
        
        _audit_check(sender, "send_paste_failed", f"{target[:24]} {type(_pe).__name__}")
        return _draft_left("paste-failed:" + type(_pe).__name__, _tgt)
    time.sleep(0.5)
    
    if user_busy():
        return _draft_left("human_takeover_after_paste", _tgt)
    if not _is_foreground(hwnd):
        _activate(hwnd)
        time.sleep(0.25)
        if not _is_foreground(hwnd):
            return _draft_left("foreground_lost_after_paste", _tgt)
    _fe3 = (IS.focused_edit_evidence(hwnd, _ev3["rect"], _ev3.get("identity"))
            if hasattr(IS, "focused_edit_evidence") else {"ok": False, "reason": "no_focus_api"})
    if not _fe3.get("ok"):
        return _draft_left("focus_lost_after_paste:" + str(_fe3.get("reason") or ""), _tgt)
    _tv3 = verify_visible_target(sender, target, _cid_eff, hwnd, pane_left=_pane2)
    if not _tv3.get("ok"):
        _audit_check(sender, "send_target_identity_blocked",
                     f"{target[:24]} postpaste target_check={_tv3.get('target_check')}")
        return _draft_left("title_changed_after_paste:" + str(_tv3.get("target_check") or ""), _tgt)
    
    if user_busy():
        return _draft_left("human_takeover_before_submit", _tgt)
    if not _is_foreground(hwnd):
        return _draft_left("foreground_lost_before_submit", _tgt)
    _fe4 = (IS.focused_edit_evidence(hwnd, _ev3["rect"], _ev3.get("identity"))
            if hasattr(IS, "focused_edit_evidence") else {"ok": False, "reason": "no_focus_api"})
    if not _fe4.get("ok"):
        return _draft_left("focus_lost_before_submit:" + str(_fe4.get("reason") or ""), _tgt)
    try:
        _key(win32con.VK_RETURN)
    except Exception as _se:  
        _audit_check(sender, "send_unverified", f"{target[:24]} submit-exception {type(_se).__name__}")
        return {"ok": False, "unknown": True, "review": True, "hold_state": "unknown",
                "reason": "keymouse:unknown:submit-exception", "phase": "receipt",
                "submitted": True, "target_check": _tgt, "write_stage": "submitting"}

    
    state = verify_sent(getattr(sender, "store", None), chat_id or target, text,
                        timeout=2.0, since_id=_wm)
    if state != "sent":
        state = verify_via_reader(getattr(sender, "cfg", {}) or {}, chat_id or target, text)
    if state == "sent":
        return {"ok": True, "phase": "done", "submitted": True,
                "target_check": _tgt, "receipt_check": "confirmed",
                "watermark_before": _wm}
    LOG.warning("回执未确认：目标校验=%s 水位=%s（不自动重发，转人工核对）", _tgt, _wm)
    return {"ok": False, "unknown": True, "review": True, "hold_state": "unknown",
            "reason": "keymouse:unverified", "phase": "receipt", "submitted": True,
            "target_check": _tgt, "receipt_check": "unverified",
            "watermark_before": _wm, "write_stage": "submitted"}
