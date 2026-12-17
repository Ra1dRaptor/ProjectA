# -*- coding: utf-8 -*-
"""bridge/ocr_win.py — Windows 自带 OCR 的轻量封装（零第三方依赖）。

★ 为什么不用第三方 OCR：
  · `winsdk` 在 Python 3.13 上构建失败（实测 `Failed building wheel`）；
  · `pytesseract` / `easyocr` / `paddleocr` 需要额外二进制或数百 MB 模型，
    无法保证"装到任何用户电脑都能跑通"。
  Windows 10 1809+ 与 Windows 11 **自带** `Windows.Media.Ocr`（本机实测 `zh-Hans-CN`
  已安装，MaxImageDimension=10000），因此走 powershell 子进程调用：
    · 不落 `.ps1`（本机实测执行策略直接 UnauthorizedAccess）；
    · 用 `-EncodedCommand`（base64 UTF-16LE），免引号转义、不经脚本执行策略；
    · 命令与路径全部经参数化，不拼接用户输入。

★ 对外接口（失败一律返回空/False，由调用方 fail closed）：
    available()                探测一次并缓存；无 OCR 引擎返回 False
    text_from_image(path)      按行返回识别文本；失败返回 ""
    norm(s)                    归一化：去空白/标点、统一小写
    matches(target, ocr_text)  目标名是否出现在识别结果中（归一化 + 容错）
"""
from __future__ import annotations

import base64
import json
import os
import re
import subprocess
import threading
import time

_PS = r"""
$ErrorActionPreference='Stop'
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
$OutputEncoding = [System.Text.Encoding]::UTF8
try {
  Add-Type -AssemblyName System.Runtime.WindowsRuntime | Out-Null
  $null = [Windows.Media.Ocr.OcrEngine, Windows.Foundation, ContentType = WindowsRuntime]
  $null = [Windows.Graphics.Imaging.BitmapDecoder, Windows.Foundation, ContentType = WindowsRuntime]
  $null = [Windows.Storage.StorageFile, Windows.Foundation, ContentType = WindowsRuntime]
  $null = [Windows.Storage.FileAccessMode, Windows.Foundation, ContentType = WindowsRuntime]
  $asTask = ([System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object {
      $_.Name -eq 'AsTask' -and $_.GetParameters().Count -eq 1 -and
      $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1' })[0]
  function Await($op, $type) {
      $t = $asTask.MakeGenericMethod($type).Invoke($null, @($op)); $t.Wait(-1) | Out-Null; $t.Result
  }
  $p = 'IMG_PATH'
  $file = Await ([Windows.Storage.StorageFile]::GetFileFromPathAsync($p)) ([Windows.Storage.StorageFile])
  $stream = Await ($file.OpenAsync([Windows.Storage.FileAccessMode]::Read)) ([Windows.Storage.Streams.IRandomAccessStream])
  $decoder = Await ([Windows.Graphics.Imaging.BitmapDecoder]::CreateAsync($stream)) ([Windows.Graphics.Imaging.BitmapDecoder])
  $bitmap = Await ($decoder.GetSoftwareBitmapAsync()) ([Windows.Graphics.Imaging.SoftwareBitmap])
  $engine = [Windows.Media.Ocr.OcrEngine]::TryCreateFromUserProfileLanguages()
  if ($null -eq $engine) {
    $engine = [Windows.Media.Ocr.OcrEngine]::TryCreateFromLanguage((New-Object Windows.Globalization.Language 'zh-Hans-CN'))
  }
  if ($null -eq $engine) { Write-Output 'RESULT:{"ok":false,"error":"no-engine"}'; exit 0 }
  $r = Await ($engine.RecognizeAsync($bitmap)) ([Windows.Media.Ocr.OcrResult])
  $lines = @()
  foreach ($l in $r.Lines) { $lines += $l.Text }
  Write-Output ('RESULT:' + (@{ ok = $true; lines = $lines; lang = $engine.RecognizerLanguage.LanguageTag } | ConvertTo-Json -Compress -Depth 4))
} catch {
  $m = [string]$_.Exception.Message
  $m = $m.Replace([string][char]34, [string][char]39)
  Write-Output ('RESULT:{"ok":false,"error":"' + $m + '"}')
}
"""

_AVAIL: bool | None = None
_AVAIL_LOCK = threading.Lock()
_TIMEOUT = 20.0



_PUNCT = re.compile(r"[\s\u3000，。！？、,.!?~～…·:：;；'\"“”‘’()（）\[\]【】<>《》\-—_/\\|｜│┃丨︱¦‖]+")
_TITLE_BAR = re.compile(r"[|｜│┃丨︱¦‖]")







_LATIN_INNER = ("l", "i", "1")
_BOPO_CHARS = ("\u311a", "\u4e2b")
_BOPO_CANON = "\u311a"


def available(force: bool = False) -> bool:
    """本机是否具备 Windows OCR 引擎（结果缓存；force=True 重新探测）。"""
    global _AVAIL
    with _AVAIL_LOCK:
        if _AVAIL is not None and not force:
            return _AVAIL
        try:
            
            import tempfile

            from PIL import Image
            fd, p = tempfile.mkstemp(suffix=".png")
            os.close(fd)
            try:
                Image.new("RGB", (8, 8), (255, 255, 255)).save(p)
                r = _run(p, timeout=12.0)
                _AVAIL = bool(r.get("ok"))
            finally:
                try:
                    os.remove(p)
                except OSError:
                    pass
        except Exception:  
            _AVAIL = False
        return bool(_AVAIL)


def _run(img_path: str, timeout: float = _TIMEOUT) -> dict:
    ps = _PS.replace("IMG_PATH", os.path.abspath(str(img_path)).replace("'", "''"))
    enc = base64.b64encode(ps.encode("utf-16-le")).decode("ascii")
    cmd = ["powershell", "-NoProfile", "-NonInteractive", "-OutputFormat", "Text",
           "-ExecutionPolicy", "Bypass", "-EncodedCommand", enc]
    cp = subprocess.run(cmd, capture_output=True, timeout=timeout,
                        creationflags=0x08000000)      
    out = (cp.stdout or b"").decode("utf-8", "replace")
    for ln in out.splitlines():
        if ln.startswith("RESULT:"):
            try:
                return json.loads(ln[7:])
            except Exception:  
                return {"ok": False, "error": "bad-json"}
    return {"ok": False, "error": "no-result"}


def text_from_image(img_path: str, timeout: float = _TIMEOUT) -> str:
    """识别图片文字，返回按行拼接的文本；任何失败返回空串（调用方据此 fail closed）。"""
    p = str(img_path or "")
    if not p or not os.path.isfile(p):
        return ""
    try:
        r = _run(p, timeout=timeout)
    except subprocess.TimeoutExpired:
        return ""
    except Exception:  
        return ""
    if not r.get("ok"):
        return ""
    return "\n".join(str(x) for x in (r.get("lines") or []))


def norm(s: str) -> str:
    """归一化：去空白与标点、统一小写。中文 OCR 常在字间插空格，必须去掉再比。"""
    return _PUNCT.sub("", str(s or "")).lower()



TITLE_MIN_CONFIDENCE = 0.75


def title_base(text: str) -> str:
    """标题主体（归一化）：去掉末尾微信群成员数后缀"（数字）"再归一化。

    只用于"双通道识别是否一致"的质量证明与群标题比对；不会把"张三丰"截成"张三"。
    后缀必须带右括号（如 `(164)` / `（1）` / OCR 残缺 `0）`），无括号的纯数字尾
    （如群名"项目2024"）不剥离。
    """
    s = re.sub(r"\s+", "", str(text or ""))
    s = re.sub(r"[（(\[〔]?[0-9０-９]+[）)\]〕]$", "", s)
    return norm(s)


def _group_title_line(target: str, line: str) -> bool:
    """群聊标题允许"群名 + 微信成员数括号后缀"；其他字符差异一律拒绝。"""
    t_raw = re.sub(r"\s+", "", str(target or ""))
    s = re.sub(r"\s+", "", str(line or ""))
    if not t_raw or not s:
        return False
    pat = "^" + re.escape(t_raw) + r"[（(\[〔]?[0-9０-９]+[）)\]〕]$"
    return re.match(pat, s) is not None


def _match_key(s: str, target: str = "") -> str:
    """安全归一：仅词内 l/i/1 折叠；词首不折叠；目标含注音时单向容忍 Y。"""
    t = norm(s)
    if not t:
        return ""
    out = []
    for i, ch in enumerate(t):
        prev = t[i - 1] if i > 0 else ""
        if ch in _LATIN_INNER and prev and prev.isascii() and prev.isalnum():
            out.append("l")
        else:
            out.append(ch)
    k = "".join(out)
    tgt = norm(target)
    if any(b in tgt for b in _BOPO_CHARS):
        k = k.replace("y", _BOPO_CANON).replace("\u4e2b", _BOPO_CANON)
    return k


def matches(target: str, ocr_text: str, *, allow_member_count: bool = False) -> bool:
    """C-08：当前会话标题必须归一化后**完整相等**，不接受部分命中。

    只认标题区内某一整行与目标完整标题归一化相等（去空白/标点、统一小写，
    容忍 OCR 字间插空格）。目标名只是标题的一部分（"张三" vs "张三丰"）、
    单字差异、缺字、乱序一律不匹配，调用方据此停止输入并转人工核对。
    R13：拉丁折叠仅限词内 l/I/1，词首 L/I 区分不同真实名；不再把汉字间
    l/I/1 当竖线，保证同折叠不同会话在正文写入前被拦下。
    allow_member_count=True（仅 @chatroom 群）时额外接受"群名 + （数字）"成员数后缀。
    """
    t = norm(target)
    if not t:
        return False
    tk = _match_key(target, target)
    for raw in str(ocr_text or "").splitlines():
        if norm(raw) == t:
            return True
        if _match_key(raw, target) == tk:
            return True
        if allow_member_count and _group_title_line(target, raw):
            return True
    return False


# R15：受限近似匹配（仅用于 verify_visible_target 的完整匹配失败后的受控补救）
_NEAR_MIN_LEN = 6


def _all_cjk(s: str) -> bool:
    return bool(s) and all("\u4e00" <= ch <= "\u9fff" or "\u3400" <= ch <= "\u4dbf" for ch in s)


def _edit_le1(a: str, b: str) -> bool:
    """归一化字符串的 Levenshtein 距离是否 ≤ 1（插入/删除/替换各计 1）。"""
    if a == b:
        return True
    la, lb = len(a), len(b)
    if abs(la - lb) > 1:
        return False
    if la == lb:
        diff = 0
        for x, y in zip(a, b):
            if x != y:
                diff += 1
                if diff > 1:
                    return False
        return diff == 1
    if la > lb:
        a, b, la, lb = b, a, lb, la
    i = 0
    while i < la and a[i] == b[i]:
        i += 1
    return a[i:] == b[i + 1:]


def near_matches(target: str, ocr_text: str, *, allow_member_count: bool = False) -> bool:
    """R15 受限近似：长中文标题允许 OCR 漏 1 字或认错 1 字。

    背景：Windows OCR 对「颢」这类多笔画汉字稳定漏识或读成形近字
    （实测「张颢平 | 方粤律所」→「张 平 丨 方 粤 律 所」/「张 颚 平 | 方 粤 律 所」），
    完整相等匹配会把合法目标永久拦下（2026-12-15 起张律师提醒与回复全部 title_mismatch）。

    启用条件（全部满足才可能返回 True，否则一律 False）：
      · 目标归一化后 ≥6 个字符且全部为汉字（短名/英文名/含数字名不启用，
        既有 matches 严格判据与 selfcheck C08/R12 不受影响）；
      · 整行读数归一化后全部为汉字，且不比目标长；
      · 读数与目标的编辑距离 ≤1（漏 1 字或错 1 字；漏 2 字/乱序不匹配）。
    仍需调用方复核交叉冲突（另一联系人也能命中同一读数时拒绝），
    本函数不替代 matches()，精确路径先判。
    """
    t = norm(target)
    if len(t) < _NEAR_MIN_LEN or not _all_cjk(t):
        return False
    for raw in str(ocr_text or "").splitlines():
        r = norm(raw)
        if not r:
            continue
        if allow_member_count:
            # norm 已去掉括号，成员数后缀只剩尾部数字（如 "群名32"）
            r2 = re.sub(r"[0-9０-９]+$", "", r)
            if r2:
                r = r2
        if not r or not _all_cjk(r) or len(r) > len(t):
            continue
        if _edit_le1(t, r):
            return True
    return False


def title_crop_box(rect: tuple[int, int, int, int], *, top_px: int = 64,
                   pane_left: int | None = None) -> tuple[int, int, int, int]:
    """只截窗口顶部标题条；pane_left 给定时从该 x 开始（绑定当前聊天窗格）。

    聊天正文/消息列表正文在裁剪区之外（非标题区）。pane_left 由同一轮已确认的
    可见编辑区左边界提供，使标题证据与编辑框来自同一个活动聊天窗格。
    """
    l, t, r, b = rect
    if pane_left is not None:
        try:
            pl = int(pane_left)
            if l < pl < r:
                
                
                
                left = max(int(l), pl - 20)
                pane_w = max(1, int(r) - pl)
                width = max(260, min(360, int(pane_w * 0.72)))
                right = min(int(r), pl + width)
                
                top = min(int(b) - 1, int(t) + 22)
                bottom = min(int(b), int(t) + 68)
                if right - left >= 80 and bottom - top >= 20:
                    return (left, top, right, bottom)
        except (TypeError, ValueError):
            pass
    return (int(l), int(t), int(r), int(min(b, t + max(32, int(top_px)))))


def _confidence(lines: list[str], *, corroborated: bool = False) -> float:
    """标题识别质量分：只有独立双通道识别一致时才可证明质量（corroborated）。

    Windows.Media.Ocr 不返回置信度；单个识别结果无法区分“正确”与“普通误读”，
    所以没有独立复核时一律返回 0（由调用方拒绝），不再用“无替换符=1.0”的启发式。
    """
    raw = [str(x) for x in (lines or [])]
    if not any(norm(x) for x in raw):
        return 0.0
    if any(("\ufffd" in x) or any(ord(ch) < 32 for ch in x) for x in raw):
        return 0.3 if corroborated else 0.0
    return 1.0 if corroborated else 0.0


import inspect as _inspect
import tempfile as _tempfile
import threading as _threading






_REQ = _threading.local()


def __getattr__(name):
    if name == "_FRAME_PATH":
        return getattr(_REQ, "frame_path", None)
    raise AttributeError(name)


def _grab_frame_file(box: tuple[int, int, int, int]) -> str | None:
    """抓取一次指定矩形（父帧）的 PNG 快照；失败返回 None（调用方必须 fail closed）。"""
    tmp = None
    try:
        from PIL import ImageGrab
        img = ImageGrab.grab(bbox=box)
        try:
            fd, p = _tempfile.mkstemp(suffix=".png")
            os.close(fd)
            tmp = p
            img.save(p)
            return p
        finally:
            try:
                img.close()
            except Exception:
                pass
    except Exception:
        if tmp:
            try:
                os.remove(tmp)
            except OSError:
                pass
        return None


def _fallback_box(win_rect, *, top_px: int = 64,
                  pane_left: int | None = None) -> tuple[int, int, int, int] | None:
    """短名后备 OCR 的扩展裁剪区（含左侧图标）；主路径与后备共用同一父帧。"""
    l, t, r, b = (int(x) for x in win_rect)
    if pane_left is None:
        return None
    box = (max(l, int(pane_left) - 100), min(b - 1, t + 28), r,
           min(b, t + max(84, int(top_px) + 20)))
    if box[2] - box[0] < 80 or box[3] - box[1] < 20:
        return None
    return box


def _crop_from_frame(frame_path: str, box, frame_rect):
    """从本次请求的父帧 PNG 裁剪 box 区域，返回 RGB 图像；失败返回 None。"""
    from PIL import Image
    try:
        with Image.open(frame_path) as src:
            src.load()
            base = src.convert("RGB")
        if frame_rect is None:
            return base
        dx0 = int(box[0]) - int(frame_rect[0])
        dy0 = int(box[1]) - int(frame_rect[1])
        dx1 = dx0 + (int(box[2]) - int(box[0]))
        dy1 = dy0 + (int(box[3]) - int(box[1]))
        try:
            return base.crop((max(0, dx0), max(0, dy0),
                              min(base.width, dx1), min(base.height, dy1)))
        finally:
            try:
                base.close()
            except Exception:
                pass
    except Exception:
        return None


def _accepts_frame_param(fn) -> bool:
    """真实实现接受显式 frame_path/frame_rect 或 **kwargs；旧版三参数替身桩走兼容调用。"""
    target = fn
    se = getattr(fn, "side_effect", None)
    if callable(se):
        target = se
    try:
        sig = _inspect.signature(target)
    except (TypeError, ValueError):
        return True
    for p in sig.parameters.values():
        if p.kind == p.VAR_KEYWORD:
            return True
        if p.name in ("frame_path", "frame_rect") or p.name in ("frame",):
            return True
    return False


def _capture_title_ocr(box: tuple[int, int, int, int], scale: int,
                       mode: str = "rgb", *, frame_path: str | None = None,
                       frame_rect: tuple[int, int, int, int] | None = None) -> dict:
    """对本次请求父帧中的标题区做预处理 + OCR；不再自行抓屏。"""
    if not frame_path:
        return {"ok": False, "error": "frame_required"}
    img = _crop_from_frame(frame_path, box, frame_rect)
    if img is None:
        return {"ok": False, "error": "frame_load_failed"}
    if img.width <= 0 or img.height <= 0:
        try:
            img.close()
        except Exception:
            pass
        return {"ok": False, "error": "frame_empty"}
    try:
        from PIL import ImageOps
        base = img
        if mode == "auto":
            img = ImageOps.autocontrast(base.convert("L")).convert("RGB")
        elif mode == "invert":
            rgb = base.convert("RGB")
            try:
                img = ImageOps.invert(rgb)
            finally:
                rgb.close()
        else:
            img = base.convert("RGB")
        if img is not base:
            base.close()
        if scale > 1:
            scaled = img.resize((img.width * scale, img.height * scale))
            img.close()
            img = scaled
        fd, p = _tempfile.mkstemp(suffix=".png")
        os.close(fd)
        try:
            img.save(p)
            return _run(p)
        finally:
            try:
                os.remove(p)
            except OSError:
                pass
    finally:
        try:
            img.close()
        except Exception:
            pass


_PS_BOXES = r"""
$ErrorActionPreference='Stop'
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
$OutputEncoding = [System.Text.Encoding]::UTF8
try {
  Add-Type -AssemblyName System.Runtime.WindowsRuntime | Out-Null
  $null = [Windows.Media.Ocr.OcrEngine, Windows.Foundation, ContentType = WindowsRuntime]
  $null = [Windows.Graphics.Imaging.BitmapDecoder, Windows.Foundation, ContentType = WindowsRuntime]
  $null = [Windows.Storage.StorageFile, Windows.Foundation, ContentType = WindowsRuntime]
  $null = [Windows.Storage.FileAccessMode, Windows.Foundation, ContentType = WindowsRuntime]
  $asTask = ([System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object {
      $_.Name -eq 'AsTask' -and $_.GetParameters().Count -eq 1 -and
      $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1' })[0]
  function Await($op, $type) {
      $t = $asTask.MakeGenericMethod($type).Invoke($null, @($op)); $t.Wait(-1) | Out-Null; $t.Result
  }
  $p = 'IMG_PATH'
  $file = Await ([Windows.Storage.StorageFile]::GetFileFromPathAsync($p)) ([Windows.Storage.StorageFile])
  $stream = Await ($file.OpenAsync([Windows.Storage.FileAccessMode]::Read)) ([Windows.Storage.Streams.IRandomAccessStream])
  $decoder = Await ([Windows.Graphics.Imaging.BitmapDecoder]::CreateAsync($stream)) ([Windows.Graphics.Imaging.BitmapDecoder])
  $bitmap = Await ($decoder.GetSoftwareBitmapAsync()) ([Windows.Graphics.Imaging.SoftwareBitmap])
  $engine = [Windows.Media.Ocr.OcrEngine]::TryCreateFromUserProfileLanguages()
  if ($null -eq $engine) { $engine = [Windows.Media.Ocr.OcrEngine]::TryCreateFromLanguage((New-Object Windows.Globalization.Language 'zh-Hans-CN')) }
  if ($null -eq $engine) { Write-Output 'RESULT:{"ok":false,"error":"no-engine"}'; exit 0 }
  $r = Await ($engine.RecognizeAsync($bitmap)) ([Windows.Media.Ocr.OcrResult])
  $lines = @()
  foreach ($l in $r.Lines) {
    $words = @()
    foreach ($w in $l.Words) {
      $words += @{ t = $w.Text; x = $w.BoundingRect.X; y = $w.BoundingRect.Y; w = $w.BoundingRect.Width; h = $w.BoundingRect.Height }
    }
    $lines += @{ text = $l.Text; words = $words }
  }
  Write-Output ('RESULT:' + (@{ ok = $true; lines = $lines } | ConvertTo-Json -Compress -Depth 8))
} catch {
  $m = [string]$_.Exception.Message
  Write-Output ('RESULT:{"ok":false,"error":"' + ($m.Replace([string][char]34, [string][char]39)) + '"}')
}
"""


def _run_boxes(img_path: str, timeout: float = _TIMEOUT) -> dict:
    ps = _PS_BOXES.replace("IMG_PATH", os.path.abspath(str(img_path)).replace("'", "''"))
    enc = base64.b64encode(ps.encode("utf-16-le")).decode("ascii")
    cmd = ["powershell", "-NoProfile", "-NonInteractive", "-OutputFormat", "Text",
           "-ExecutionPolicy", "Bypass", "-EncodedCommand", enc]
    cp = subprocess.run(cmd, capture_output=True, timeout=timeout,
                        creationflags=0x08000000)
    out = (cp.stdout or b"").decode("utf-8", "replace")
    for ln in out.splitlines():
        if ln.startswith("RESULT:"):
            try:
                return json.loads(ln[7:])
            except Exception:
                return {"ok": False, "error": "bad-json"}
    return {"ok": False, "error": "no-result"}


def _capture_box_ocr(box, scale: int, *, binarize: int | None = None,
                     min_x: float | None = None,
                     frame_path: str | None = None,
                     frame_rect: tuple[int, int, int, int] | None = None) -> list[str]:
    """从**本次请求的父帧**裁剪标题带并按 x 过滤词框；不再自行抓屏（无帧返回空）。"""
    if not frame_path:
        return []
    img = _crop_from_frame(frame_path, box, frame_rect)
    if img is None:
        return []
    if img.width <= 0 or img.height <= 0:
        try:
            img.close()
        except Exception:
            pass
        return []
    try:
        if binarize is not None:
            b = img.convert("L").point(lambda p: 255 if p > binarize else 0)
            img.close()
            img = b
        if scale != 1:
            scaled = img.resize((img.width * scale, img.height * scale))
            img.close()
            img = scaled
        fd, p = _tempfile.mkstemp(suffix=".png")
        os.close(fd)
        try:
            img.save(p)
            res = _run_boxes(p)
        finally:
            try:
                os.remove(p)
            except OSError:
                pass
    finally:
        try:
            img.close()
        except Exception:
            pass
    if not res.get("ok"):
        return []
    out: list[str] = []
    for line in res.get("lines") or []:
        words = line.get("words") or []
        if not words:
            txt = str(line.get("text") or "").strip()
            if txt:
                out.append(txt)
            continue
        kept = []
        for w in words:
            cx = box[0] + (float(w.get("x") or 0) + float(w.get("w") or 0) / 2.0) / scale
            if min_x is None or cx >= min_x:
                kept.append(str(w.get("t") or ""))
        if not kept:
            continue
        if len(kept) == len(words):
            txt = str(line.get("text") or "")
        else:
            cjk = any("\u4e00" <= ch <= "\u9fff" for ch in "".join(kept))
            txt = "".join(kept) if cjk else " ".join(kept)
        txt = txt.strip()
        if txt and norm(txt):
            out.append(txt)
    return out


def _title_oc_fallback(win_rect, *, top_px: int = 64, pane_left: int | None = None,
                       frame_path: str | None = None,
                       frame_rect: tuple[int, int, int, int] | None = None) -> dict:
    """单字/短拉丁标题的后备 OCR：与主路径使用同一父帧（不再另行抓屏）。"""
    if pane_left is None:
        return {"ok": False, "error": "empty", "lines": [], "corroborated": False}
    box = _fallback_box(win_rect, top_px=top_px, pane_left=pane_left)
    if box is None:
        return {"ok": False, "error": "capture_failed", "lines": [], "corroborated": False}
    try:
        min_x = int(pane_left) - 6
        l1 = _capture_box_ocr(box, 4, binarize=100, min_x=min_x,
                              frame_path=frame_path, frame_rect=frame_rect)
        l2 = _capture_box_ocr(box, 8, binarize=None, min_x=min_x,
                              frame_path=frame_path, frame_rect=frame_rect)
        if l1 and l2 and [norm(x) for x in l1] == [norm(x) for x in l2]:
            return {"ok": True, "lines": l1, "corroborated": True}
        if l1:
            return {"ok": True, "lines": l1, "corroborated": False}
        if l2:
            return {"ok": True, "lines": l2, "corroborated": False}
        return {"ok": False, "error": "empty", "lines": [], "corroborated": False}
    except Exception:
        return {"ok": False, "error": "exception", "lines": [], "corroborated": False}


def visible_title_result(hwnd: int, *, scale: int = 2, top_px: int = 64,
                         pane_left: int | None = None, expect: str = "",
                         allow_member_count: bool = False) -> dict:
    """只对窗口顶部标题条做 OCR，返回 {ok,error,lines,text,confidence,corroborated}。

    R14（CO-R13-002）：
      · 本次请求只抓**一张父帧**（覆盖主标题裁剪与短名后备裁剪的并集），主路径 5 个
        预处理变体与后备 OCR 都从这一张父帧派生；帧路径是本次调用的局部变量并显式
        传参，不再有进程级共享指针，并发请求互不串帧；
      · 抓帧失败立即返回 capture_failed：零变体调用、零后备抓屏、零后续原生抓屏；
      · 主读法需 ≥2 票且不存在另一个 ≥2 票的不相容读法，否则 title_conflict/unproven；
      · 所有临时文件与图像对象按请求关闭/删除。
    """
    base = {"ok": False, "error": "", "lines": [], "text": "", "confidence": 0.0,
            "corroborated": False}
    try:
        import win32gui  
        import PIL  
    except Exception:
        return {**base, "error": "unavailable"}
    frame_path = None
    try:
        l, t, r, b = win32gui.GetWindowRect(hwnd)
        if r - l < 200 or b - t < 120:
            return {**base, "error": "capture_failed"}
        main_box = title_crop_box((l, t, r, b), top_px=top_px, pane_left=pane_left)
        if main_box[2] - main_box[0] < 80:
            return {**base, "error": "capture_failed"}
        fb_box = _fallback_box((l, t, r, b), top_px=top_px, pane_left=pane_left)
        parent = main_box
        if fb_box is not None:
            parent = (min(main_box[0], fb_box[0]), min(main_box[1], fb_box[1]),
                      max(main_box[2], fb_box[2]), max(main_box[3], fb_box[3]))
        parent = (max(int(l), parent[0]), max(int(t), parent[1]),
                  min(int(r), parent[2]), min(int(b), parent[3]))
        frame_path = _grab_frame_file(parent)
        if not frame_path:
            return {**base, "error": "capture_failed", "frame_captured": False}
        _REQ.frame_path = frame_path
        sc = int(scale)
        variants = ((sc, "rgb"), (sc, "auto"), (sc, "invert"),
                    (sc + 1, "rgb"), (sc + 1, "invert"))
        use_frame = _accepts_frame_param(_capture_title_ocr)
        results = []
        last_err = ""
        for _sc, _mode in variants:
            try:
                if use_frame:
                    res = _capture_title_ocr(main_box, _sc, mode=_mode,
                                             frame_path=frame_path, frame_rect=parent)
                else:
                    res = _capture_title_ocr(main_box, _sc, mode=_mode)
            except Exception:
                continue
            if not res or not res.get("ok"):
                last_err = str((res or {}).get("error") or "")
                continue
            ls = [str(x) for x in (res.get("lines") or []) if str(x).strip()]
            # R15：投票键仅做词内 l/i/1 折叠（Lily/LiIy/L1ly 归并为同一读法），
            # 不剥群成员数后缀：成员数读数不一致仍按 R13 判据 title_conflict fail closed。
            key = tuple(_match_key(x) for x in ls if norm(x))
            if key:
                results.append((key, ls))
        if not results:
            fb = _title_oc_fallback((l, t, r, b), top_px=top_px, pane_left=pane_left,
                                    frame_path=frame_path, frame_rect=parent)
            if not fb.get("ok"):
                if last_err == "no-engine":
                    return {**base, "error": "unavailable"}
                return {**base, "error": "empty", "lines": []}
            lines = fb.get("lines") or []
            return {"ok": True, "error": "", "lines": lines, "text": "\n".join(lines),
                    "confidence": _confidence(lines, corroborated=bool(fb.get("corroborated"))),
                    "corroborated": bool(fb.get("corroborated"))}
        groups: dict[tuple, list] = {}
        for key, ls in results:
            groups.setdefault(key, []).append(ls)
        ranked = sorted(groups.items(), key=lambda kv: -len(kv[1]))
        dom_key, dom_list = ranked[0]
        others = [len(v) for _k, v in ranked[1:]]
        if len(dom_list) < 2 or any(n >= 2 for n in others):
            distinct = []
            for _k, ls in results:
                line = " / ".join(ls)[:60]
                if line not in distinct:
                    distinct.append(line)
            return {**base, "error": "title_conflict" if ranked[1:] else "unproven",
                    "observed": " | ".join(distinct)[:160]}
        chosen = dom_list[0]
        return {"ok": True, "error": "", "lines": chosen, "text": "\n".join(chosen),
                "confidence": _confidence(chosen, corroborated=True),
                "corroborated": True, "votes": len(dom_list), "total_variants": len(results)}
    except Exception:
        return {**base, "error": "exception"}
    finally:
        _REQ.frame_path = None
        if frame_path:
            try:
                os.remove(frame_path)
            except OSError:
                pass


def ocr_window_title(hwnd: int, *, scale: int = 2, top_px: int = 48,
                     pane_left: int | None = None) -> str:
    """兼容入口：返回标题区 OCR 文本（失败返回空串）。"""
    return str(visible_title_result(hwnd, scale=scale, top_px=top_px,
                                    pane_left=pane_left).get("text") or "")
