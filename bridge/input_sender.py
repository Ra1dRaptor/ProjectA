# -*- coding: utf-8 -*-
"""bridge.input_sender — 键鼠+动态定位发送（v2.3.0 方案C：三层定位链）

★ v2.3.0（方案C，根治 WalkControl 全树遍历段错误根因）：
  定位降级链（input.locator_mode: "findfirst"（默认）| "walkcontrol_child"（v2.2.x 回滚开关））：
    C1 主路径  locate_input_rect_findfirst()   主进程 FindAll(PropertyCondition=Edit)，
               COM 调用个位数，<0.3s——机制上消除全树遍历的段错误概率源；
    C2 兜底    locate_input_rect_snapshot()    BuildUpdatedCache 一次 COM 快照取整树，
               离线解析（仅 C1 异常/无结果时启用）；
    C3 防线    locate_input_rect_safe()        子进程 WalkControl（v2.1.x 现状，保留）。
  其余修复：
    P4 发送按钮坐标改由输入框 rect 推导（按钮在输入框右下外侧固定偏移），
       未命中时自动按 v2.2.x 窗口启发式补点一次（双保险）；
    缓存键升级为「窗口矩形+微信PID」（微信重启后陈旧控件树自动失效重定位）；
    子进程定位超时 40s→12s（P6）。
v1.15.1 基线（保留）：
  ① 进程级 DPI 感知（PER_MONITOR_AWARE）——此前 DPI 感知为 0，
     UIA/截图/鼠标坐标三套坐标系不一致，启发式点击必然偏移；
  ② 动态定位：UIA 遍历窗口内 Edit 控件（只读），取下半区最宽者=聊天输入框，
     取其 BoundingRectangle 中心——**不使用任何写死坐标**；
  ③ 截图差分验证：回车前/后抓取气泡区，像素差分超阈值=已发送（截图证据）；
  ④ 多显示器/缩放：DPI 感知后 UIA rect 与鼠标坐标同为物理像素，天然一致。
执行流：置前台 → 拟人鼠标点击输入框 → UIA SetValue 写入+读回验证 →
       拟人点击发送按钮 → 截图差分+replica DB 双重确认。
失败重试 1 次 → UIA 兜底。
"""
from __future__ import annotations

import ctypes
import logging
import os
import random
import re
import threading
import time

try:
    ctypes.windll.shcore.SetProcessDpiAwareness(2)   
except Exception:  
    ctypes.windll.user32.SetProcessDPIAware()

import json

import win32api
import win32clipboard
import win32con
import win32gui
from PIL import Image, ImageGrab, ImageChops

import uiautomation as auto


LOG = logging.getLogger("input")
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_SENSITIVE = re.compile(r"(wxid_\w+|sk-[A-Za-z0-9]{8,}|\d{16,19})")


def _mask(t: str) -> str:
    return _SENSITIVE.sub("***", t or "")



DIFF_THRESHOLD = 2000


def find_wechat_window():
    """按类名/标题识别微信主窗。返回 (hwnd, rect)。"""
    hits = []

    def _cb(h, _):
        if win32gui.IsWindowVisible(h):
            hits.append(h)

    win32gui.EnumWindows(_cb, None)
    for h in hits:
        try:
            title = win32gui.GetWindowText(h)
            cls = win32gui.GetClassName(h)
        except Exception:  
            continue
        if not title:
            continue
        if not (cls in ("WeChatMainWndForPC",) or cls.startswith("Weixin")
                or "微信" in title or "WeChat" in title):
            continue
        l, t, r, b = win32gui.GetWindowRect(h)
        if (r - l) < 300 or (b - t) < 400:
            
            
            
            
            try:
                if win32gui.IsIconic(h):
                    _pl = win32gui.GetWindowPlacement(h)
                    _nr = _pl[4]          
                    _w, _h = _nr[2] - _nr[0], _nr[3] - _nr[1]
                    if _w >= 300 and _h >= 400:
                        return h, (_nr[0], _nr[1], _nr[2], _nr[3])
            except Exception:  
                pass
            continue
        return h, (l, t, r, b)
    return None, None


def locate_input_rect(hwnd, win_rect):
    """★ 动态定位：UIA 只读遍历 Edit 控件，取窗口下半区最宽者为聊天输入框。"""
    _ensure_com()
    try:
        ctrl = auto.ControlFromHandle(hwnd)
    except Exception as e:  
        return None, f"uia-bind-failed:{e!r}"[:60]
    l, t, r, b = win_rect
    mid_y = t + (b - t) * 0.5
    best = None
    try:
        for c, _depth in auto.WalkControl(ctrl, includeTop=False, maxDepth=18):
            try:
                if c.ControlTypeName != "EditControl":
                    continue
                rect = c.BoundingRectangle
                w, hh = rect.right - rect.left, rect.bottom - rect.top
                if w < 100 or hh < 20:
                    continue
                cy = (rect.top + rect.bottom) / 2
                if cy < mid_y:
                    continue
                if best is None or w > best[0]:
                    best = (w, rect)
            except Exception:  
                continue
    except Exception as e:  
        return None, f"uia-walk-failed:{e!r}"[:60]
    if best:
        w, rect = best
        LOG.info("🎯 动态定位输入框(%dx%d) @ (%d,%d)",
                 w, rect.bottom - rect.top, rect.left, rect.top)
        return rect, "uia-edit"
    return None, "no-edit-found"




from collections import namedtuple

_R = namedtuple("_R", "left top right bottom")


_PID_ControlType = 30003        
_PID_BoundingRectangle = 30001  
_CT_Edit = 50004                
_TREE_Descendants = 4           
_TREE_Subtree = 7               

_TLS = threading.local()


def _ensure_com() -> None:
    """发送线程首次调用 UIA 前必须 CoInitializeEx。

    否则 uiautomation 的 _AutomationClient 在 rounds-*/proactive 等后台线程创建时
    抛 WinError -2147221008（尚未调用 CoInitialize），编辑区/焦点证据拿不到，
    真实发送会以 presubmit:edit_area_unverified:edit_not_found 全部转待核对。
    """
    if getattr(_TLS, "com_ready", False):
        return
    try:
        import comtypes
        comtypes.CoInitializeEx()
        _TLS.com_ready = True
    except Exception:  
        pass


def _iuia():
    """取 uiautomation 已初始化的 IUIAutomation COM 接口（与库共用单例/COM 环境）。

    ⚠ 包命名空间（import *）不导出下划线名，必须从子模块 uiautomation.uiautomation 取。
    """
    _ensure_com()
    from uiautomation import uiautomation as _core
    return _core._AutomationClient.instance().IUIAutomation


def _rect_of(el, cached=False):
    """IUIAutomationElement → _R(left,top,right,bottom)。

    ⚠ UIA BoundingRectangle 的 VARIANT 是 (left, top, width, height) 四元组
    （UIA 规范即 l/t/w/h，与 Win32 RECT 的 l/t/r/b 不同）——须换算 right/bottom。
    cached=True 时读缓存属性（C2 快照零额外跨 COM）。
    """
    try:
        v = (el.GetCachedPropertyValue(_PID_BoundingRectangle) if cached
             else el.GetCurrentPropertyValue(_PID_BoundingRectangle))
        if hasattr(v, "left") and not isinstance(v, tuple):
            l, t = v.left, v.top
            r, b = v.right, v.bottom      
        else:
            l, t, w, h = v                 
            r, b = l + w, t + h
        return _R(int(l), int(t), int(r), int(b))
    except Exception:  
        return None


def _pick_widest_lower(rects, win_rect):
    """★ 与 v2.2.x WalkControl 完全同一套过滤：w>=100/h>=20、中心在下半区、取最宽。"""
    l, t, r, b = win_rect
    mid_y = t + (b - t) * 0.5
    best = None
    for rect in rects:
        if rect is None:
            continue
        w, hh = rect.right - rect.left, rect.bottom - rect.top
        if w < 100 or hh < 20:
            continue
        cy = (rect.top + rect.bottom) / 2
        if cy < mid_y:
            continue
        if best is None or w > best[0]:
            best = (w, rect)
    return best


def locate_input_rect_findfirst(hwnd, win_rect):
    """★ C1 主路径（方案C）：主进程 FindAll(PropertyCondition=Edit)。

    不再全树遍历：COM 调用从数千次（WalkControl）降到个位数，
    机制上消除 comtypes marshaling 段错误的概率源；实测 <0.05s。
    过滤规则与旧 WalkControl 一致（_pick_widest_lower），一致性由
    tools/selfcheck_locator.py 对照保证。任何异常返回 None（降级，不影响主进程）。
    """
    try:
        iuia = _iuia()
        el = iuia.ElementFromHandle(hwnd)
        cond = iuia.CreatePropertyCondition(_PID_ControlType, _CT_Edit)
        arr = el.FindAll(_TREE_Descendants, cond)
        rects = []
        if arr is not None:
            for i in range(arr.Length):
                rects.append(_rect_of(arr.GetElement(i)))
        best = _pick_widest_lower(rects, win_rect)
        if best:
            w, rect = best
            LOG.info("🎯 [C1-findfirst] 输入框(%dx%d) @ (%d,%d)",
                     w, rect.bottom - rect.top, rect.left, rect.top)
            return rect, "findfirst"
        return None, "findfirst-no-edit"
    except Exception as e:  
        return None, f"findfirst-error:{e!r}"[:60]


def _collect_cached_edits(el, out, depth):
    """C2 递归：从快照元素离线收集 Edit（属性已缓存，不再逐控件跨 COM）。"""
    if el is None or depth > 18:
        return
    try:
        ct = el.GetCachedPropertyValue(_PID_ControlType)
        if ct == _CT_Edit:
            rect = _rect_of(el, cached=True)
            if rect:
                out.append(rect)
    except Exception:  
        pass
    try:
        children = el.GetCachedChildren()
    except Exception:  
        return
    if children:
        for i in range(children.Length):
            _collect_cached_edits(children.GetElement(i), out, depth + 1)


def locate_input_rect_snapshot(hwnd, win_rect):
    """★ C2 兜底（方案C）：BuildUpdatedCache 一次 COM 调用取整树快照后离线解析。

    仅当 C1 异常/无结果时启用。跨 COM 只 1 次快照抓取（避免逐控件 marshaling）。
    Qt 窗口对 BuildUpdatedCache 的兼容性已实测可用；不支持时安全降级返回 None
    （走子进程 WalkControl 最后防线）。
    """
    try:
        iuia = _iuia()
        el = iuia.ElementFromHandle(hwnd)
        req = iuia.CreateCacheRequest()
        req.AddProperty(_PID_ControlType)
        req.AddProperty(_PID_BoundingRectangle)
        req.TreeFilter = iuia.CreateTrueCondition()
        req.TreeScope = _TREE_Subtree
        cached = el.BuildUpdatedCache(req)
        rects = []
        _collect_cached_edits(cached, rects, 0)
        best = _pick_widest_lower(rects, win_rect)
        if best:
            w, rect = best
            LOG.info("🎯 [C2-snapshot] 输入框(%dx%d) @ (%d,%d)",
                     w, rect.bottom - rect.top, rect.left, rect.top)
            return rect, "snapshot"
        return None, "snapshot-no-edit"
    except Exception as e:  
        return None, f"snapshot-error:{e!r}"[:60]


def locate_input_rect_safe(hwnd, win_rect):
    """★ C3 最后防线（保留 v2.1.x 现状）：子进程隔离 WalkControl 定位。

    WalkControl 段错误只死子进程，主进程安全。v2.3.0 起仅在 C1/C2 均未命中
    时调用（或 locator_mode=walkcontrol_child 回滚模式下的唯一路径）。
    超时 40s→12s（P6：微信卡顿时 deliver 总时长不再失控；正常定位 2-4s）。
    """
    import subprocess, sys as _sys
    code = (
        "import sys, json\n"
        f"sys.path.insert(0, r'{ROOT}')\n"
        "import ctypes\n"
        "try: ctypes.windll.shcore.SetProcessDpiAwareness(2)\n"
        "except Exception: pass\n"
        "from bridge import input_sender as IS\n"
        "hwnd = int(sys.argv[1])\n"
        "wr = tuple(int(x) for x in sys.argv[2:6])\n"
        "rect, how = IS.locate_input_rect(hwnd, wr)\n"
        "print('@@' + json.dumps({'rect': [rect.left, rect.top, rect.right, rect.bottom] if rect else None, 'how': how}))\n"
    )
    try:
        r = subprocess.run([_sys.executable, "-c", code, str(hwnd)]
                           + [str(x) for x in win_rect],
                           capture_output=True, timeout=12, text=True,
                           creationflags=0x08000000)
        for line in (r.stdout or "").splitlines():
            if line.startswith("@@"):
                d = json.loads(line[2:])
                if d.get("rect"):
                    return _R(*d["rect"]), d["how"]
                return None, d.get("how", "locate-failed")
        return None, f"subprocess-no-output(rc={r.returncode})"
    except Exception as e:  
        return None, f"subprocess-error:{e!r}"[:60]





class _Diff:
    """回车前帧缓存 → 差分像素数（截图证据）。"""
    last = None
    lock = threading.Lock()

    @classmethod
    def snap(cls, bbox):
        with cls.lock:
            try:
                cls.last = ImageGrab.grab(bbox=bbox, all_screens=True)
            except Exception as e:  
                LOG.warning("截图失败: %r", e)

    @classmethod
    def diff(cls, bbox) -> int:
        with cls.lock:
            try:
                img = ImageGrab.grab(bbox=bbox, all_screens=True)
                if cls.last is None:
                    cls.last = img
                    return 0
                import numpy as np
                d = ImageChops.difference(cls.last, img).convert("L")
                cnt = int((np.asarray(d) > 24).sum())   
                cls.last = img
                return cnt
            except Exception as e:  
                LOG.warning("差分失败: %r", e)
                return -1


def confirm_sent(diff: int, verify, *, threshold: int = DIFF_THRESHOLD,
                 has_db: bool = True) -> tuple[bool, str]:
    """发送确认的纯判定。返回 (sent, evidence)。

    ★ v4.0.3（交叉审核 P1-01 修复）：原实现把 `diff`/`threshold` 全部丢弃，
      只 `return bool(verify()), bool(verify())`；而无 replica 时 `_verify_db`
      立刻返回 (False, "no-evidence-source") → **恒判未送达** → 补点 + UIA 补救
      + 入重试队列 → 一条已发出的消息被重复发送（直接违反"防封号"优先级）。

    现在的证据语义（由强到弱）：
      ① `has_db=True` 且 verify() 为真 → (True, "db")
      ② `has_db=True` 但查不到 → (False, "none")：保留"漏发检测"能力
         （补点一次 + 深查 15s，仍失败才入队列）
      ③ `has_db=False`（没配 replica / 没有 chat_id）→ **不再声称"未送达"**：
         · 差分 > threshold → (True, "diff")      —— 大概率已发出
         · 差分为 0        → (True, "assumed")    —— 无证据源时不确定，
           按"宁可不重发"处理，由调用方记 audit，人工可查。
    这样做把"重复发送"的概率降到 0，代价是极端情况下可能漏一次补发。
    """
    if not has_db:
        return True, ("diff" if int(diff or 0) > threshold else "assumed")
    try:
        db_ok = bool(verify())
    except Exception:  
        
        return True, ("diff" if int(diff or 0) > threshold else "assumed")
    return (True, "db") if db_ok else (False, "none")



def _bezier_move(x, y, *, fast=False):
    x0, y0 = win32api.GetCursorPos()
    cx = (x0 + x) / 2 + random.uniform(-80, 80)
    cy = (y0 + y) / 2 + random.uniform(-60, 60)
    steps = random.randint(18, 30)
    dur = 0.22 if fast else random.uniform(0.35, 0.8)
    over = random.choice([0, 0, 3, -3])
    for i in range(1, steps + 1):
        t = i / steps
        bx = (1 - t) ** 2 * x0 + 2 * (1 - t) * t * cx + t * t * (x + over)
        by = (1 - t) ** 2 * y0 + 2 * (1 - t) * t * cy + t * t * (y + over)
        win32api.SetCursorPos((int(bx), int(by)))
        time.sleep(dur / steps)
    win32api.SetCursorPos((x, y))
    time.sleep(random.uniform(0.05, 0.2))


def _clipboard_set(text):
    old = None
    win32clipboard.OpenClipboard()
    try:
        if win32clipboard.IsClipboardFormatAvailable(win32clipboard.CF_UNICODETEXT):
            try:
                old = win32clipboard.GetClipboardData(win32clipboard.CF_UNICODETEXT)
            except Exception:  
                old = None
        win32clipboard.EmptyClipboard()
        win32clipboard.SetClipboardText(text, win32clipboard.CF_UNICODETEXT)
    finally:
        win32clipboard.CloseClipboard()
    return old



def edit_area_evidence(hwnd, win_rect=None) -> dict:
    """C-08/CO-R2-006：可见编辑区（UIA Edit 控件）证据 + 控件身份；不可确认一律 fail closed。"""
    _ensure_com()
    try:
        if not hwnd or not win32gui.IsWindowVisible(hwnd) or win32gui.IsIconic(hwnd):
            return {"ok": False, "reason": "window_not_visible"}
        if win_rect is None:
            win_rect = win32gui.GetWindowRect(hwnd)
        l, t, r, b = (int(x) for x in win_rect)
        if r - l < 200 or b - t < 120:
            return {"ok": False, "reason": "window_too_small"}
        rect, how = locate_input_rect_findfirst(hwnd, win_rect)
        if rect is None:
            rect, how2 = locate_input_rect_snapshot(hwnd, win_rect)
            how = how2 if rect is not None else how
        if rect is None:
            return {"ok": False, "reason": "edit_not_found", "detail": str(how)[:60]}
        rl, rt, rr, rb = int(rect.left), int(rect.top), int(rect.right), int(rect.bottom)
        if rr - rl < 100 or rb - rt < 20:
            return {"ok": False, "reason": "edit_too_small"}
        if rl < l - 4 or rt < t - 4 or rr > r + 4 or rb > b + 4:
            return {"ok": False, "reason": "edit_outside_window"}
        try:
            sw, sh = win32api.GetSystemMetrics(0), win32api.GetSystemMetrics(1)
            if rr <= 0 or rb <= 0 or rl >= sw or rt >= sh:
                return {"ok": False, "reason": "edit_offscreen"}
        except Exception:  
            pass
        ident = _edit_control_identity(hwnd, (rl, rt, rr, rb))
        if ident == "ambiguous":
            return {"ok": False, "reason": "edit_identity_ambiguous"}
        return {"ok": True, "rect": (rl, rt, rr, rb), "how": how, "identity": ident}
    except Exception as exc:  
        return {"ok": False, "reason": "edit_evidence_error:" + type(exc).__name__}


def focused_edit_evidence(hwnd, edit_rect=None, edit_identity=None) -> dict:
    """CO-R2-006：前台根窗口必须是目标 hwnd、焦点必须落在同一编辑控件上。

    仅比较进程 PID 或矩形中心会放行同进程另一顶层窗口/另一窗格；这里要求：
      · GetForegroundWindow() 的顶层根 == hwnd（不是同 PID 即可）；
      · 焦点控件为 EditControl、ProcessId 匹配且顶层窗口属于目标；
      · 若可用，UIA RuntimeId 必须与已确认编辑区控件一致；
      · 边界矩形与已确认编辑区的四边误差 ≤12px（同尺寸增长允许），非仅中心重叠。
    """
    _ensure_com()
    try:
        import win32process
        _, pid = win32process.GetWindowThreadProcessId(hwnd)
        pid = int(pid or 0)
        if not pid:
            return {"ok": False, "reason": "window_pid_unavailable"}
        fg = win32gui.GetForegroundWindow()
        if not fg:
            return {"ok": False, "reason": "no_foreground_window"}
        fg_root = fg
        try:
            fg_root = win32gui.GetAncestor(int(fg), 2) or fg
        except Exception:  
            fg_root = fg
        if int(fg_root) != int(hwnd):
            return {"ok": False, "reason": "foreground_other_window",
                    "foreground": int(fg) if fg else 0}
        ctrl = auto.GetFocusedControl()
        if ctrl is None:
            return {"ok": False, "reason": "no_focus_control"}
        if str(getattr(ctrl, "ControlTypeName", "")) != "EditControl":
            return {"ok": False, "reason": "focus_not_edit"}
        if int(getattr(ctrl, "ProcessId", 0) or 0) != pid:
            return {"ok": False, "reason": "focus_other_process"}
        try:
            top = ctrl.GetTopLevelControl() if hasattr(ctrl, "GetTopLevelControl") else None
            if top is not None:
                nh = int(getattr(top, "NativeWindowHandle", 0) or 0)
                if nh:
                    root = win32gui.GetAncestor(nh, 2) or nh
                    if int(root) != int(hwnd):
                        return {"ok": False, "reason": "focus_other_window"}
        except Exception:  
            pass
        rid = _control_runtime_id(ctrl)
        if edit_identity and str(edit_identity) != "ambiguous" and rid and rid != str(edit_identity):
            return {"ok": False, "reason": "focus_control_mismatch"}
        br = ctrl.BoundingRectangle
        rect = (int(br.left), int(br.top), int(br.right), int(br.bottom))
        if rect[2] - rect[0] < 100 or rect[3] - rect[1] < 20:
            return {"ok": False, "reason": "focus_edit_too_small"}
        if edit_rect:
            el, et, er, eb = (int(x) for x in edit_rect)
            if any(abs(a - b) > 12 for a, b in zip(rect, (el, et, er, eb))):
                return {"ok": False, "reason": "focus_edit_rect_mismatch"}
        return {"ok": True, "rect": rect, "foreground": int(fg), "identity": rid}
    except Exception as exc:  
        return {"ok": False, "reason": "focus_evidence_error:" + type(exc).__name__}


def _foreground_is_window(hwnd) -> bool:
    """CO-R2-006：前台窗口的顶层根必须是被操作的目标窗口。"""
    try:
        fg = win32gui.GetForegroundWindow()
        if not fg:
            return False
        root = win32gui.GetAncestor(int(fg), 2) or fg
        return int(root) == int(hwnd)
    except Exception:  
        return False


def _control_runtime_id(ctrl) -> str:
    try:
        fn = getattr(ctrl, "GetRuntimeId", None)
        if fn is not None:
            rid = fn()
            if rid:
                return "rid:" + ".".join(str(x) for x in rid)
    except Exception:  
        pass
    return ""


def _edit_control_identity(hwnd, rect=None) -> str:
    """按已定位矩形绑定具体 Edit 控件的 UIA RuntimeId；多控件同矩形视为歧义。"""
    if rect is None:
        return ""
    try:
        iuia = _iuia()
        el = iuia.ElementFromHandle(hwnd)
        cond = iuia.CreatePropertyCondition(_PID_ControlType, _CT_Edit)
        arr = el.FindAll(_TREE_Descendants, cond)
        hits = []
        n = arr.Length if arr is not None else 0
        for i in range(n):
            e = arr.GetElement(i)
            rr = _rect_of(e)
            if rr is None:
                continue
            if all(abs(a - b) <= 2 for a, b in
                   zip((rr.left, rr.top, rr.right, rr.bottom), tuple(rect))):
                hits.append(e)
        if len(hits) == 1:
            try:
                return "rid:" + ".".join(str(x) for x in hits[0].GetRuntimeId())
            except Exception:  
                return ""
        if len(hits) > 1:
            return "ambiguous"
    except Exception:  
        pass
    return ""


class InputSender:
    def __init__(self, cfg: dict, store=None, replica_db=None, self_wxid: str = ""):
        self.cfg = cfg or {}
        i = (cfg.get("input", {}) or {})
        self.mode = i.get("mode", "input_first")
        self._locate_cache = None   
        self.fallback = bool(i.get("fallback_to_uia", True))
        
        
        self.locator_mode = i.get("locator_mode", "findfirst")
        self.store = store
        
        self.dry_run = bool((cfg.get("sender", {}) or {}).get("dry_run", False))
        
        self.replica = replica_db
        self.self_wxid = str(self_wxid or "")

    @property
    def enabled(self) -> bool:
        return self.mode == "input_first"

    def _wechat_pid(self, hwnd: int) -> int:
        """取微信主窗所属进程 PID（缓存键的一部分；微信重启后 PID 变化→缓存自动失效）。"""
        try:
            import win32process
            _, pid = win32process.GetWindowThreadProcessId(hwnd)
            return int(pid or 0)
        except Exception:  
            return 0

    @staticmethod
    def _point_belongs_to(hwnd, x: int, y: int) -> bool:
        """坐标点是否属于该窗口（v4.2.0 G5：防"窗口被别的窗口挡住还补点"）。"""
        try:
            h = win32gui.WindowFromPoint((int(x), int(y)))
            if not h:
                return False
            try:
                root = win32gui.GetAncestor(h, win32con.GA_ROOT)
            except Exception:  
                root = h
            return int(root or h) == int(hwnd)
        except Exception:  
            return True

    @staticmethod
    def _send_btn_coords(rect, win_rect):
        """★ v2.3.0 P4 修复：发送按钮坐标由输入框 rect 推导（不再用窗口启发式）。"""
        w_in = max(1, rect.right - rect.left)
        bx = int(rect.right - w_in * 0.03)
        by = int(rect.bottom + 28)
        bx = max(win_rect[0] + 5, min(bx, win_rect[2] - 5))
        by = max(win_rect[1] + 5, min(by, win_rect[3] - 25))
        return bx, by

    @staticmethod
    def _send_btn_coords_legacy(win_rect):
        """v2.2.x 窗口启发式坐标（保留：坐标回退双保险 + walkcontrol_child 模式）。"""
        return (int(win_rect[0] + (win_rect[2] - win_rect[0]) * 0.955),
                int(win_rect[3] - 42))

    @staticmethod
    def _click_xy(x: int, y: int) -> None:
        """拟人鼠标移动+左键单击。"""
        _bezier_move(x + random.randint(-2, 2), y + random.randint(-1, 1))
        win32api.mouse_event(win32con.MOUSEEVENTF_LEFTDOWN, 0, 0, 0, 0)
        time.sleep(random.uniform(0.04, 0.09))
        win32api.mouse_event(win32con.MOUSEEVENTF_LEFTUP, 0, 0, 0, 0)

    def _locate_input(self, hwnd, win_rect):
        """★ v2.3.0 三层定位链（方案C）：缓存 → C1 findfirst → C2 snapshot → C3 子进程。"""
        key = (tuple(win_rect), self._wechat_pid(hwnd))
        if self._locate_cache and self._locate_cache[0] == key:
            return self._locate_cache[1], self._locate_cache[2] + "(cached)"
        if self.locator_mode == "walkcontrol_child":
            rect, how = locate_input_rect_safe(hwnd, win_rect)
        else:
            t0 = time.time()
            rect, how = locate_input_rect_findfirst(hwnd, win_rect)
            if rect is None:
                rect, how2 = locate_input_rect_snapshot(hwnd, win_rect)
                how = how2 if rect is not None else how
            if rect is None:
                rect, how2 = locate_input_rect_safe(hwnd, win_rect)
                how = how2 if rect is not None else how
            if rect is not None:
                LOG.info("定位耗时 %.2fs (%s)", time.time() - t0, how)
        if rect is not None:
            self._locate_cache = (key, rect, how)
        return rect, how

    def deliver(self, text: str, chat_id: str = "", to_name: str = "", *,
                requeue: bool = True, before_submit=None) -> dict:
        """★ 第一优先级流程：定位→点击→SetValue→点发送→截图差分+replica DB 双确认。

        CO-R2-006/007：前台根窗口/同一编辑控件身份绑定；写入成功后任何不确定异常
        都返回 draft-left / unknown 待核对，不再作为 fallback 交回上层自动重排或落备用通道。
        """
        if not self.enabled:
            return {"ok": False, "reason": "disabled"}
        _ensure_com()
        t_all = time.time()
        t_mark = {"find": 0.0, "locate": 0.0, "write": 0.0}
        hwnd, win_rect = find_wechat_window()
        t_mark["find"] = time.time() - t_all
        if not hwnd:
            self._audit("input_no_window", text)
            return {"ok": False, "reason": "fallback:window-not-found", "phase": "precheck",
                    "submitted": False}

        def _draft(detail: str, vid=None) -> dict:
            self._audit("input_draft_left", str(detail)[:80])
            return {"ok": False, "unknown": True, "review": True, "hold_state": "draft-left",
                    "reason": "keymouse:draft-left:" + str(detail)[:50], "phase": "presubmit",
                    "submitted": False,
                    "target_check": str((vid or {}).get("target_check") or "")}

        
        try:
            if win32gui.IsIconic(hwnd):
                win32gui.ShowWindow(hwnd, win32con.SW_RESTORE)
                time.sleep(0.8)
                win_rect = win32gui.GetWindowRect(hwnd)
                self._audit("input_restored", "微信最小化→已还原")
                LOG.info("🪟 微信最小化，已自动还原窗口")
        except Exception as e:  
            LOG.warning("窗口还原失败: %r", e)
        
        try:
            if not _foreground_is_window(hwnd):
                p1 = win32api.GetCursorPos()
                time.sleep(0.35)
                p2 = win32api.GetCursorPos()
                if p1 != p2:
                    self._audit("input_defer_user_busy", text)
                    LOG.info("⏸ 用户正在操作电脑，本次键鼠发送推迟")
                    return {"ok": False, "reason": "defer:user-busy", "phase": "precheck",
                            "submitted": False}
        except Exception:  
            pass
        rect, how = self._locate_input(hwnd, win_rect)
        t_mark["locate"] = time.time() - t_all
        if rect is None:
            self._locate_cache = None
            self._audit("input_locate_failed", how)
            return {"ok": False, "reason": f"fallback:locate-failed({how})",
                    "phase": "precheck", "submitted": False}
        cx = (rect.left + rect.right) // 2
        cy = (rect.top + rect.bottom) // 2
        bbox = (rect.left, max(0, rect.top - 320), rect.right, rect.top)
        _Diff.snap(bbox)                                  
        t_send = time.time()                              
        submitted = False
        written = False
        write_started = False   
        try:
            if self.dry_run:
                LOG.info("🧪 [DRY][input] 动态定位(%s) %dx%d，拟键鼠发送 %d 字",
                         how, rect.right - rect.left, rect.bottom - rect.top, len(text))
                return {"ok": True, "dry_run": True}
            from bridge import keymouse_switch as _km
            try:
                _vid = _km.verify_visible_target(self, to_name, chat_id, hwnd,
                                                 pane_left=rect.left)
            except TypeError:
                _vid = _km.verify_visible_target(self, to_name, chat_id, hwnd)
            if not _vid.get("ok"):
                self._audit("input_target_identity_blocked",
                            str(_vid.get("target_check") or "target_unverified"))
                return _km._presubmit_review(
                    str(_vid.get("target_check") or "target_unverified"),
                    str(_vid.get("reason") or ""))
            if not _foreground_is_window(hwnd):
                win32gui.SetForegroundWindow(hwnd)
                time.sleep(0.3)
            if not _foreground_is_window(hwnd):
                self._audit("input_presubmit_blocked", "focus:not-foreground")
                return _km._presubmit_review("focus_unverified", "target_not_foreground")
            _ev = edit_area_evidence(hwnd, win_rect)
            if not _ev.get("ok") and str(_ev.get("reason") or "") == "edit_not_found" \
                    and _km.ensure_uia_gate(self, hwnd, purpose="send"):
                time.sleep(0.4)
                _ev = edit_area_evidence(hwnd, win_rect)
            if not _ev.get("ok"):
                self._audit("input_presubmit_blocked", "edit:" + str(_ev.get("reason")))
                return _km._presubmit_review("edit_area_unverified", str(_ev.get("reason") or ""))
            
            try:
                self._click_xy(cx, cy)
                time.sleep(0.25)
            except Exception as _ce:  
                self._audit("input_presubmit_blocked", "focus-click:" + type(_ce).__name__)
                return _km._presubmit_review("focus_unverified", "edit_focus_click_failed")
            _fe = focused_edit_evidence(hwnd, _ev.get("rect"), _ev.get("identity"))
            if not _fe.get("ok"):
                self._audit("input_presubmit_blocked", "focus:" + str(_fe.get("reason")))
                return _km._presubmit_review("focus_unverified",
                                             str(_fe.get("reason") or "focus_not_edit"))
            target_ctrl = auto.ControlFromPoint(cx, cy)
            for _ in range(4):
                if target_ctrl is None or target_ctrl.ControlTypeName == "EditControl":
                    break
                target_ctrl = target_ctrl.GetParentControl()
            if target_ctrl is None or target_ctrl.ControlTypeName != "EditControl":
                self._audit("input_presubmit_blocked", "edit-control-not-found")
                return _km._presubmit_review("edit_area_unverified", "uia_edit_control_missing")
            _vp = target_ctrl.GetValuePattern()
            write_started = True
            _vp.SetValue(text)
            written = True
            time.sleep(random.uniform(0.3, 0.5))
            
            
            _rb_err = ""
            try:
                got = target_ctrl.GetValuePattern().Value or ""
            except Exception as _rbe:  
                got = ""
                _rb_err = type(_rbe).__name__
            t_mark["write"] = time.time() - t_all
            if _rb_err or re.sub(r"\s", "", got) != re.sub(r"\s", "", text):
                try:
                    if target_ctrl.GetValuePattern().Value == text:
                        target_ctrl.GetValuePattern().SetValue("")
                except Exception:  
                    pass
                return _draft("readback_failed:" + (_rb_err or "mismatch"), _vid)
            if not _foreground_is_window(hwnd):
                return _draft("foreground_lost_after_write", _vid)
            
            try:
                _vid2 = _km.verify_visible_target(self, to_name, chat_id, hwnd,
                                                  pane_left=rect.left)
            except TypeError:
                _vid2 = _km.verify_visible_target(self, to_name, chat_id, hwnd)
            _fe2 = focused_edit_evidence(hwnd, _ev.get("rect"), _ev.get("identity"))
            _ev2 = edit_area_evidence(hwnd, win_rect)
            if not _vid2.get("ok") or not _fe2.get("ok") or not _ev2.get("ok"):
                try:
                    if target_ctrl.GetValuePattern().Value == text:
                        target_ctrl.GetValuePattern().SetValue("")
                except Exception:  
                    pass
                return _draft("state_changed_before_submit", _vid2)
            
            if not InputSender._point_belongs_to(hwnd, cx, cy):
                self._audit("input_occluded", f"input({cx},{cy})")
                return _draft("input_occluded", _vid)
            
            bx, by = InputSender._send_btn_coords(rect, win_rect)
            if not InputSender._point_belongs_to(hwnd, bx, by):
                self._audit("input_occluded", f"send({bx},{by})")
                return _draft("send_button_occluded", _vid)
            if before_submit is not None and not before_submit():
                try:
                    if target_ctrl.GetValuePattern().Value == text:
                        target_ctrl.GetValuePattern().SetValue("")
                except Exception:  
                    pass
                return {"ok": False, "blocked": True, "reason": "origin:submit-refused"}
            t_send = time.time()
            submitted = True
            self._click_xy(bx, by)
            time.sleep(1.8)
            diff = _Diff.diff(bbox)
            db_ok, _ = self._verify_db(text, t0=t_send, chat_id=chat_id, timeout=8)
            if db_ok:
                self._audit("input_sent", f"diff={diff} evidence=reader")
                return {"ok": True, "text": text}
            self._audit("input_unverified", f"diff={diff} reader=unconfirmed")
            return {"ok": False, "unknown": True, "review": True, "hold_state": "unknown",
                    "reason": "submit:unconfirmed", "phase": "receipt", "submitted": True}
        except Exception as e:  
            code = getattr(e, "winerror", None)
            self._audit("input_error", f"{type(e).__name__} code={code}")
            if submitted:
                return {"ok": False, "unknown": True, "review": True, "hold_state": "unknown",
                        "reason": f"submit:{type(e).__name__}:{code}", "phase": "receipt",
                        "submitted": True}
            if write_started or written:
                
                return _draft(f"{type(e).__name__}:{code}", {"ok": True, "target_check": "ok"})
            return {"ok": False, "unknown": False,
                    "reason": f"fallback:{type(e).__name__}:{code}",
                    "phase": "presubmit", "submitted": False}

    def _verify_db(self, text: str, *, t0: float = 0.0, chat_id: str = "",
                   timeout: float = 5.0):
        """发送确认（证据源优先级）：

        ① replica 微信库（真实证据）：本机账号在该会话于发送开始**之后**落库的
           相同文本出站消息。
        ② 无 replica / 无 chat_id → 立即返回（★ v2.3.1 P2-3）：
           自家 DB 的出站记录由主循环在**发送成功后**才写，发送中途轮询它
           必然空转超时（键鼠路径每次白等 9s，是发送时长的最大变量）；
           此情形以截图差分为主证据。

        ★ v2.1.2 修复：原实现查自家 DB 的全部出站记录——而该记录由主循环在
        **发送成功后**才写入，键鼠路径下确认时必然查不到（通道失效）；且重发
        历史相同文本时会误判"已发送"（假阳性 → 真漏发）。
        ★ v2.3.1 P2-3：replica 轮询默认超时 9s→5s（replica 命中通常 1-2s；
        首查+补点查两段合计最多 10s，漏发场景总时长 41s→27s）。
        """
        want = re.sub(r"\s", "", (text or ""))
        if not want:
            return False, "empty"
        
        if self.replica is not None and chat_id:
            deadline = time.time() + timeout
            while time.time() < deadline:
                try:
                    raws = list(self.replica.get_messages(chat_id, limit=6) or [])
                    for raw in raws:
                        sender = str(raw.get("sender_username")
                                     or raw.get("sender_id") or "")
                        if self.self_wxid and sender != self.self_wxid:
                            continue
                        if t0 and int(raw.get("create_time") or 0) < int(t0) - 2:
                            continue
                        if re.sub(r"\s", "", str(raw.get("content") or "")) == want:
                            return True, "replica"
                except Exception:  
                    pass
                time.sleep(1.0)
            return False, "replica-timeout"

        
        return False, "no-evidence-source"

    def _audit(self, action: str, text: str) -> None:
        if self.store:
            try:
                self.store.audit(action, _mask(f"len={len(text)} {text[:40]}"))
            except Exception:  
                pass


if __name__ == "__main__":
    import sys
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    print("=" * 60)
    print(" 键鼠动态定位自检（DPI/UIA 定位/剪贴板；不真实发送）")
    print("=" * 60)
    ok = True
    try:
        v = ctypes.c_uint(-1)
        ctypes.windll.shcore.GetProcessDpiAwareness(None, ctypes.byref(v))
        aw = v.value
    except Exception:
        aw = -1
    print(f"  [{'OK' if aw == 2 else 'FAIL'}] DPI 感知 = {aw}（需 2=PER_MONITOR_AWARE）")
    ok &= (aw == 2)
    hwnd, wr = find_wechat_window()
    if hwnd:
        rect, how = locate_input_rect(hwnd, wr)
        if rect:
            cx, cy = (rect.left + rect.right) // 2, (rect.top + rect.bottom) // 2
            inwin = wr[0] <= cx <= wr[2] and wr[1] <= cy <= wr[3]
            print(f"  [OK] 动态定位({how}): {rect.right-rect.left}x{rect.bottom-rect.top} "
                  f"@ ({cx},{cy}) 在窗口内={inwin}")
            ok &= inwin
            
            tf = time.time()
            rect1, how1 = locate_input_rect_findfirst(hwnd, wr)
            dt1 = time.time() - tf
            same = (rect1 is not None and rect.left == rect1.left
                    and rect.top == rect1.top and rect.right == rect1.right
                    and rect.bottom == rect1.bottom)
            print(f"  [{'OK' if same else 'FAIL'}] C1-findfirst({how1}) 一致={same} "
                  f"耗时={dt1:.2f}s（应 <0.5s 且与 WalkControl 同 rect）")
            ok &= same and dt1 < 0.5
            
            ts2 = time.time()
            rect2, how2 = locate_input_rect_snapshot(hwnd, wr)
            dt2 = time.time() - ts2
            same2 = (rect2 is not None and rect.left == rect2.left
                     and rect.top == rect2.top and rect.right == rect2.right
                     and rect.bottom == rect2.bottom)
            print(f"  [{'OK' if same2 else 'WARN'}] C2-snapshot({how2}) 一致={same2} "
                  f"耗时={dt2:.2f}s（兜底通道，不一致不阻断）")
            
            bx, by = InputSender._send_btn_coords(rect, wr)
            bx2, by2 = InputSender._send_btn_coords_legacy(wr)
            btn_ok = (wr[0] <= bx <= wr[2] and wr[1] <= by <= wr[3])
            near = abs(bx - bx2) < 60 and abs(by - by2) < 30
            print(f"  [{'OK' if btn_ok else 'FAIL'}] 发送按钮坐标: rect推导=({bx},{by}) "
                  f"启发式=({bx2},{by2}) 在窗口内={btn_ok} 接近={near}")
            ok &= btn_ok
        else:
            print(f"  [FAIL] 未定位到输入框: {how}")
            ok = False
    else:
        print("  [SKIP] 微信窗口未找到（自动走 UIA 兜底）")
    _clipboard_set("dpi_test")
    win32clipboard.OpenClipboard()
    got = win32clipboard.GetClipboardData(win32clipboard.CF_UNICODETEXT)
    win32clipboard.CloseClipboard()
    print(f"  [{'OK' if got == 'dpi_test' else 'FAIL'}] 剪贴板读写")
    ok &= (got == "dpi_test")
    print("=" * 60)
    print(" 全部通过" if ok else " 存在失败项")
    sys.exit(0 if ok else 1)
