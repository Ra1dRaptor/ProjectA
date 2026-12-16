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

# OCR 常把标题里的竖线分隔符读成全角/制表竖线（｜│┃丨︱¦‖），归一化一并去除；
# R12：联系人名含分隔符时，l/I/1 夹在两个汉字之间也只是竖线误读（见 matches）。
_PUNCT = re.compile(r"[\s\u3000，。！？、,.!?~～…·:：;；'\"“”‘’()（）\[\]【】<>《》\-—_/\\|｜│┃丨︱¦‖]+")
_TITLE_BAR = re.compile(r"[|｜│┃丨︱¦‖]")
# R13（CO-R12-002）：OCR 容错只做安全的辅助归一：
#   · 标点/竖线分隔符（|｜│┃丨︱¦‖）全部按标点去除；
#   · 拉丁/数字名**词内** l/I/1 混淆归一（如 Lily↔LiIy、Chos1npm↔ChosInpm），
#     词首 L/I 是常见不同真实名（Lvy↔Ivy）绝不折叠；
#   · 目标名含注音 ㄚ/丫 时，允许 OCR 把末尾 Y 读作 ㄚ（LVVㄚ↔LVVY），
#     反向不启用，避免真实英文名被注音联系人吞并；
#   · 不再把汉字间 l/I/1 当竖线（张|三 与 张l三 必须区分）。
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
                # R12：标题行只到约 t+68；之前 t+88..120 会把首条消息/气泡读成额外行（title_ambiguous）。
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


_FRAME_PATH: str | None = None


def _grab_frame_file(box: tuple[int, int, int, int]) -> str | None:
    """抓取一次标题裁剪区的单帧 PNG；多变体 OCR 都对这同一帧做预处理，
    避免多个变体跨帧读到切换前后的不同会话标题（CO-R12-002 同帧互证）。"""
    try:
        from PIL import ImageGrab
        import tempfile
        img = ImageGrab.grab(bbox=box)
        fd, p = tempfile.mkstemp(suffix=".png")
        os.close(fd)
        img.save(p)
        return p
    except Exception:
        return None


def _capture_title_ocr(box: tuple[int, int, int, int], scale: int,
                       mode: str = "rgb") -> dict:
    from PIL import ImageGrab
    if _FRAME_PATH:
        from PIL import Image
        img = Image.open(_FRAME_PATH).convert("RGB")
    else:
        img = ImageGrab.grab(bbox=box).convert("RGB")
    if mode == "auto":
        from PIL import ImageOps
        img = ImageOps.autocontrast(img.convert("L")).convert("RGB")
    elif mode == "invert":
        from PIL import ImageOps
        img = ImageOps.invert(img.convert("RGB"))
    else:
        img = img.convert("RGB")
    if scale > 1:
        img = img.resize((img.width * scale, img.height * scale))
    import tempfile
    fd, p = tempfile.mkstemp(suffix=".png")
    os.close(fd)
    try:
        img.save(p)
        return _run(p)
    finally:
        try:
            os.remove(p)
        except OSError:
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
                     min_x: float | None = None) -> list[str]:
    """抓窗口标题带并按 x 过滤词框：单字拉丁标题（如 M）只有在含左侧图标时
    Windows OCR 才会出词框，过滤掉聊天窗格左侧的静态图标（x < min_x）后保留标题。"""
    from PIL import ImageGrab
    img = ImageGrab.grab(bbox=box)
    if binarize is not None:
        img = img.convert("L").point(lambda p: 255 if p > binarize else 0)
    if scale != 1:
        img = img.resize((img.width * scale, img.height * scale))
    import tempfile
    fd, p = tempfile.mkstemp(suffix=".png")
    os.close(fd)
    try:
        img.save(p)
        res = _run_boxes(p)
    finally:
        try:
            os.remove(p)
        except OSError:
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


def _title_oc_fallback(win_rect, *, top_px: int = 64, pane_left: int | None = None) -> dict:
    """单字/短拉丁标题的兜底 OCR：扩展标题带含左侧图标，按窗格 x 几何过滤后双通道核验。"""
    l, t, r, b = (int(x) for x in win_rect)
    if pane_left is None:
        return {"ok": False, "error": "empty", "lines": [], "corroborated": False}
    try:
        box = (max(l, int(pane_left) - 100), min(b - 1, t + 28), r,
               min(b, t + max(84, int(top_px) + 20)))
        if box[2] - box[0] < 80 or box[3] - box[1] < 20:
            return {"ok": False, "error": "capture_failed", "lines": [], "corroborated": False}
        min_x = int(pane_left) - 6
        l1 = _capture_box_ocr(box, 4, binarize=100, min_x=min_x)
        l2 = _capture_box_ocr(box, 8, binarize=None, min_x=min_x)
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

    R13（CO-R12-002）：
      · 同一帧来源：整次校验只抓一次标题裁剪区 PNG，5 个预处理变体（scale 2/3 ×
        rgb/auto/invert）都读这同一帧，避免跨帧焦点切换导致"相互佐证"；
      · 冲突/不可证一律 fail closed：只有主读法 ≥2 票、且不存在另一个 ≥2 票的
        不相容读法时才算 corroborated（confidence=1.0）；2 票对 3 票的冲突、或
        所有读法互不一致 → ok=False/error=title_conflict、confidence=0；
      · expect 只供调用方核对，不再用于挑选少数派读法；
      · 安全容错限定为词内 l/I/1 与目标注音 ㄚ 单向 Y（见 _match_key/matches）。
    """
    base = {"ok": False, "error": "", "lines": [], "text": "", "confidence": 0.0,
            "corroborated": False}
    try:
        import win32gui  # noqa: F401
        import PIL  # noqa: F401
    except Exception:
        return {**base, "error": "unavailable"}
    global _FRAME_PATH
    frame_path = None
    try:
        l, t, r, b = win32gui.GetWindowRect(hwnd)
        if r - l < 200 or b - t < 120:
            return {**base, "error": "capture_failed"}
        box = title_crop_box((l, t, r, b), top_px=top_px, pane_left=pane_left)
        if box[2] - box[0] < 80:
            return {**base, "error": "capture_failed"}
        sc = int(scale)
        variants = ((sc, "rgb"), (sc, "auto"), (sc, "invert"),
                    (sc + 1, "rgb"), (sc + 1, "invert"))
        frame_path = _grab_frame_file(box)
        _FRAME_PATH = frame_path
        results = []
        last_err = ""
        try:
            for _sc, _mode in variants:
                try:
                    res = _capture_title_ocr(box, _sc, mode=_mode)
                except Exception:
                    continue
                if not res.get("ok"):
                    last_err = str(res.get("error") or "")
                    continue
                ls = [str(x) for x in (res.get("lines") or []) if str(x).strip()]
                key = tuple(norm(x) for x in ls if norm(x))
                if key:
                    results.append((key, ls))
        finally:
            _FRAME_PATH = None
        if not results:
            fb = _title_oc_fallback((l, t, r, b), top_px=top_px, pane_left=pane_left)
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
        _FRAME_PATH = None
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
