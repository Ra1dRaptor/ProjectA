# -*- coding: utf-8 -*-
"""bridge.local_ops — 本地确定性执行层（v2.4.0）

背景（2026-10-20 下午事故审计）：
  此前所有"干活"都压给外部 CLI，而 CLI 的命令审批闸在非交互模式下
  拒绝一切非只读命令（python/Remove-Item…）——导致"读 docx 打不开""删除删不掉"。
  本模块把高频本机操作做成 **ProjectA 进程内**的确定性实现：
  不依赖 CLI、不依赖模型执行、全程审计。

能力（用户 2026-10-20 指定首批）：
  · read    读文档（docx/doc 用标准库，pdf 用 pypdf，txt/md 直读）
  · delete  删除——**只移入回收站，不提供永久删除路径**（硬性要求）
  · rename  重命名（同目录内）
  · move    移动（目录→目录内，或改名移动）
  · mkdir   新建文件夹
  · list    列目录

安全策略：
  · 系统目录（Windows/Program Files/System32…）一律拒绝
  · 密钥类文件（config.secret.yaml/.env/id_rsa…）拒绝读取与操作
  · 项目根内的**破坏性操作**（删除/改名/移动）拒绝，避免助手误伤自身
  · 所有结果写审计（local_op / local_op_error）
"""
from __future__ import annotations

import ctypes
import datetime
import logging
import os
import yaml
import re
import shutil

LOG = logging.getLogger("localops")

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


SYSTEM_DENY = (
    "c:\\windows", "c:\\program files", "c:\\program files (x86)",
    "c:\\programdata", "system32", "\\windows\\", "$recycle.bin",
)
SECRET_DENY = (
    "config.secret.yaml", ".env", "id_rsa", "id_ed25519", "credentials",
    "cookies", "login data", "ntuser.dat",
)


def _norm(path: str) -> str:
    p = os.path.expandvars(os.path.expanduser(str(path or "").strip().strip('"').strip("'")))
    return os.path.abspath(p) if p else ""


def _under(path: str, parent: str) -> bool:
    try:
        return os.path.commonpath([os.path.normcase(path), os.path.normcase(parent)]) == \
            os.path.normcase(parent)
    except ValueError:
        return False


def resolve_existing(path: str) -> str:
    """把"用户说的名字"解析成真实路径（v2.9.2）。

    解决两类真实失败：
      1. 快捷方式 .lnk / 文档扩展名被省略 → 按 stem 匹配；
      2. "桌面" 实际可能在公共桌面 C://Users//Public//Desktop。
    只在**唯一命中**时替换，多个候选保持原样（宁可报错，不误删）。
    """
    p = _norm(path)
    if os.path.exists(p):
        return p
    parent = os.path.dirname(p)
    base = os.path.basename(p)
    if not base:
        return p
    dirs = [parent]
    user_desktop = os.path.join(os.path.expanduser("~"), "Desktop")
    if os.path.abspath(parent).lower() == os.path.abspath(user_desktop).lower():
        dirs.append(os.path.join(os.environ.get("PUBLIC", r"C://Users//Public"), "Desktop"))
    for d in dirs:
        if not os.path.isdir(d):
            continue
        try:
            entries = list(os.scandir(d))
        except OSError:
            continue
        exact = [e for e in entries if e.name.casefold() == base.casefold()]
        if len(exact) == 1:
            return exact[0].path
        stem = [e for e in entries
                if os.path.splitext(e.name)[0].casefold() == base.casefold()]
        if len(stem) == 1:
            return stem[0].path
        lnk = [e for e in stem if e.name.lower().endswith(".lnk")]
        if len(lnk) == 1:
            return lnk[0].path
    return p


def check_path(path: str, *, read: bool = True, destructive: bool = False) -> tuple[bool, str]:
    """路径安全检查。返回 (ok, reason)。"""
    p = _norm(path)
    if not p:
        return False, "路径为空"
    low = p.lower()
    for bad in SYSTEM_DENY:
        if bad in low:
            return False, "系统目录不允许操作"
    
    
    for bad in SECRET_DENY:
        if bad in low:
            return False, "密钥/凭据类文件不允许操作"
    if destructive and _under(p, ROOT):
        return False, "项目自身目录内的删除/改名/移动被禁止（防误伤）"
    return True, ""



class _SHFILEOPSTRUCTW(ctypes.Structure):
    _fields_ = [
        ("hwnd", ctypes.c_void_p),
        ("wFunc", ctypes.c_uint),
        ("pFrom", ctypes.c_wchar_p),
        ("pTo", ctypes.c_wchar_p),
        ("fFlags", ctypes.c_ushort),
        ("fAnyOperationsAborted", ctypes.c_int),
        ("hNameMappings", ctypes.c_void_p),
        ("lpszProgressTitle", ctypes.c_wchar_p),
    ]


_FO_DELETE = 3
_FOF_ALLOWUNDO = 0x40          
_FOF_NOCONFIRMATION = 0x10
_FOF_SILENT = 0x4
_FOF_NOERRORUI = 0x400


def recycle(path: str) -> dict:
    """移入回收站。**永不回退为永久删除**——失败即报错。"""
    p = _norm(path)
    ok, why = check_path(p, destructive=True)
    if not ok:
        return {"ok": False, "error": why}
    if not os.path.exists(p):
        return {"ok": False, "error": "目标不存在"}
    if os.path.abspath(p) == os.path.abspath(ROOT):
        return {"ok": False, "error": "拒绝删除项目根目录"}
    try:
        
        src = p + "\0\0"
        op = _SHFILEOPSTRUCTW(
            hwnd=None, wFunc=_FO_DELETE, pFrom=src, pTo=None,
            fFlags=_FOF_ALLOWUNDO | _FOF_NOCONFIRMATION | _FOF_SILENT | _FOF_NOERRORUI,
            fAnyOperationsAborted=0, hNameMappings=None, lpszProgressTitle=None)
        ctypes.windll.shell32.SHFileOperationW.argtypes = [ctypes.POINTER(_SHFILEOPSTRUCTW)]
        ctypes.windll.shell32.SHFileOperationW.restype = ctypes.c_int
        rc = ctypes.windll.shell32.SHFileOperationW(ctypes.byref(op))
        if rc != 0:
            return {"ok": False, "error": f"回收站操作失败（code={rc}）"}
        if op.fAnyOperationsAborted:
            return {"ok": False, "error": "操作被系统中止"}
        if os.path.exists(p):
            return {"ok": False, "error": "删除后目标仍存在（未知原因）"}
        return {"ok": True, "path": p, "mode": "recycle_bin"}
    except Exception as e:  
        return {"ok": False, "error": f"回收站异常: {e!r}"}



def _size_of(p: str) -> str:
    try:
        if os.path.isdir(p):
            return "文件夹"
        n = os.path.getsize(p)
        return f"{n / 1024:.0f}KB" if n < 1024 * 1024 else f"{n / 1048576:.1f}MB"
    except OSError:
        return "?"


def read_doc(path: str, max_chars: int = 6000) -> dict:
    p = _norm(path)
    ok, why = check_path(p, read=True)
    if not ok:
        return {"ok": False, "error": why}
    if not os.path.exists(p):
        return {"ok": False, "error": "文件不存在"}
    if os.path.isdir(p):
        return {"ok": False, "error": "这是文件夹，不是文档"}
    try:
        from bridge.docread import extract_text
        text = extract_text(p, max_chars=max_chars)
    except Exception as e:  
        return {"ok": False, "error": f"抽取异常: {e!r}"}
    if not text:
        return {"ok": False, "error": "抽不出文字（老式 .doc / 扫描版 PDF / 加密文档 / 缺依赖）"}
    return {"ok": True, "path": p, "text": text, "size": _size_of(p)}


def list_dir(path: str) -> dict:
    p = _norm(path)
    ok, why = check_path(p, read=True)
    if not ok:
        return {"ok": False, "error": why}
    if not os.path.isdir(p):
        return {"ok": False, "error": "目录不存在"}
    try:
        items = []
        for name in sorted(os.listdir(p))[:80]:
            full = os.path.join(p, name)
            items.append(f"{'[夹]' if os.path.isdir(full) else '[文]'} {name}  {_size_of(full)}")
        return {"ok": True, "path": p, "entries": items, "count": len(items)}
    except Exception as e:  
        return {"ok": False, "error": f"列目录异常: {e!r}"}


def mkdir(path: str) -> dict:
    p = _norm(path)
    ok, why = check_path(p, destructive=False)
    if not ok:
        return {"ok": False, "error": why}
    if os.path.exists(p):
        return {"ok": True, "path": p, "note": "目录已存在"}
    try:
        os.makedirs(p, exist_ok=False)
        return {"ok": True, "path": p}
    except Exception as e:  
        return {"ok": False, "error": f"新建失败: {e!r}"}


def rename(path: str, new_name: str) -> dict:
    p = _norm(path)
    ok, why = check_path(p, destructive=True)
    if not ok:
        return {"ok": False, "error": why}
    if not os.path.exists(p):
        return {"ok": False, "error": "目标不存在"}
    nn = str(new_name or "").strip()
    if not nn or any(ch in nn for ch in '\\/:*?"<>|'):
        return {"ok": False, "error": "新名字不合法"}
    dst = os.path.join(os.path.dirname(p), nn)
    if os.path.exists(dst):
        return {"ok": False, "error": "同名目标已存在"}
    try:
        os.rename(p, dst)
        return {"ok": True, "src": p, "dst": dst}
    except Exception as e:  
        return {"ok": False, "error": f"改名失败: {e!r}"}


def move(src: str, dst: str) -> dict:
    s = _norm(src)
    d = _norm(dst)
    ok, why = check_path(s, destructive=True)
    if not ok:
        return {"ok": False, "error": why}
    ok, why = check_path(d, destructive=False)
    if not ok:
        return {"ok": False, "error": why}
    if not os.path.exists(s):
        return {"ok": False, "error": "源不存在"}
    try:
        if os.path.isdir(d):
            target = os.path.join(d, os.path.basename(s))
        else:
            target = d
        if os.path.exists(target):
            return {"ok": False, "error": "目标位置已有同名项"}
        shutil.move(s, target)
        return {"ok": True, "src": s, "dst": target}
    except Exception as e:  
        return {"ok": False, "error": f"移动失败: {e!r}"}




_PLAN_PROMPT = (
    "你是一个本机文件操作解析器。把用户指令解析为 JSON，只输出 JSON。\n"
    "单个操作：\n"
    '{{"op":"read|delete|rename|move|mkdir|list|none","path":"绝对路径",'
    '"new_name":"改名时的新名字","target":"移动时的目标路径","why":"最多12字"}}\n'
    "多个操作（用户一次要动多个文件/夹时）：\n"
    '{{"op":"multi","ops":[{{"op":"delete","path":"..."}},{{"op":"move","path":"...",'
    '"target":"..."}}],"why":"最多12字"}}\n'
    "规则：\n"
    "- 路径必须是绝对 Windows 路径；用户说「桌面」→ {desktop}\n"
    "- 只在明确要操作本机文件/文件夹时给 op；聊天、查资料、写代码、研究类 → op=none\n"
    "- 删除只会进回收站；不确定就 op=none\n"
    "- 用户可能省略扩展名（.lnk/.txt 等），按用户说的名字给路径即可，系统会自动匹配真实文件\n"
    "- 找不到明确对象时 op=none，不要猜路径\n"
    "- 多个操作最多 5 个；read 只能单独使用，不能混在 multi 里\n"
    "用户指令：{q}"
)

MAX_OPS = 5


def _valid_single(d: dict) -> dict | None:
    op = str(d.get("op") or "none").lower()
    if op not in ("read", "delete", "rename", "move", "mkdir", "list"):
        return None
    path = str(d.get("path") or "")
    ok, _why = check_path(path, destructive=op in ("delete", "rename", "move"))
    if not ok:
        
        
        return {"op": "_denied", "why": str(_why or "安全策略拒绝"), "path": path}
    return {"op": op, "path": path,
            "new_name": str(d.get("new_name") or ""),
            "target": str(d.get("target") or ""),
            "why": str(d.get("why") or "")}


def plan_local(text: str, llm) -> dict | None:
    """用廉价 LLM 把指令解析成确定性操作。失败/不确定返回 None（走 CLI 兜底）。"""
    if llm is None:
        return None
    try:
        desktop = os.path.join(os.path.expanduser("~"), "Desktop")
        d = llm.chat_json(
            [{"role": "user",
              "content": _PLAN_PROMPT.format(desktop=desktop, q=(text or "")[:500])}],
            max_tokens=320, temperature=0.0, thinking="disabled")
    except Exception as e:  
        LOG.warning("本地操作规划失败（走 CLI 兜底）: %r", e)
        return None
    if not isinstance(d, dict) or d.get("_parse_error"):
        return None
    if str(d.get("op") or "").lower() == "multi":
        ops = d.get("ops")
        if not isinstance(ops, list) or not ops:
            return None
        planned = []
        for item in ops[:MAX_OPS]:
            if not isinstance(item, dict):
                continue
            one = _valid_single(item)
            if one and one.get("op") == "_denied":
                return one           
            if not one or one["op"] == "read":
                return None          
            if one["op"] in ("delete", "read", "rename", "move"):
                one["path"] = resolve_existing(one["path"])
            planned.append(one)
        if not planned:
            return None
        return {"op": "multi", "ops": planned, "why": str(d.get("why") or "")}
    one = _valid_single(d)
    if one and one.get("op") == "_denied":
        return one
    if one and one["op"] in ("delete", "read", "rename", "move"):
        one["path"] = resolve_existing(one["path"])
    return one



def _day_bounds(d: datetime.date) -> tuple[int, int]:
    a = datetime.datetime.combine(d, datetime.time.min)
    b = datetime.datetime.combine(d + datetime.timedelta(days=1), datetime.time.min)
    return int(a.timestamp()), int(b.timestamp())


def _parse_month_day(m1: str, m2: str, year: int | None = None) -> datetime.date | None:
    try:
        now = datetime.datetime.now()
        y = year or now.year
        d = datetime.date(y, int(m1), int(m2))
        if not year and d > now.date() + datetime.timedelta(days=1):
            d = datetime.date(y - 1, int(m1), int(m2))
        return d
    except Exception:  
        return None


def resolve_recap_target(text: str) -> dict:
    """从“和/跟/与 X 的聊天”解析目标会话；用 private audience 的 address 映射。"""
    t = (text or "").strip()
    m = re.search(r"(?:和|跟|与)\s*([^\s，。,.!?！？]{2,20}?)\s*(?:的)?(?:聊天|对话|记录)", t)
    if not m:
        return {}
    name = m.group(1).strip()
    path = os.path.join(ROOT, "private", "input", "audience.yaml")
    if not os.path.isfile(path):
        return {}
    try:
        d = yaml.safe_load(open(path, encoding="utf-8")) or {}
    except Exception:  
        return {}
    for a in (d.get("audience") or []):
        addr = str(a.get("address") or "").strip()
        aid = str(a.get("id") or "").strip()
        if name and name in (addr, aid):
            return {"target_chat_id": aid, "target_name": addr or name}
    return {}


def parse_recap_scope(text: str) -> dict | None:
    """解析“整理聊天记录”任务的范围：全部 / 时间段 / 话题。

    只在任务模式（前缀 + 执行词）调用；普通聊天绝不自动触发。
    """
    t = (text or "").strip()
    if not re.search(r"(聊天记录|聊天|聊过|聊的|对话)", t):
        return None
    if not re.search(r"(整理|总结|回顾|汇总|找一下|翻一下|梳理)", t):
        return None
    now = datetime.datetime.now()
    scope = {"mode": "all", "since": 0, "until": 0, "topic": "",
             "label": "全部聊天记录"}

    
    rel = None
    if "前天" in t:
        rel = (_day_bounds((now - datetime.timedelta(days=2)).date()))
        scope.update(mode="range", since=rel[0], until=rel[1], label="前天的聊天")
    elif "昨天" in t:
        rel = (_day_bounds((now - datetime.timedelta(days=1)).date()))
        scope.update(mode="range", since=rel[0], until=rel[1], label="昨天的聊天")
    elif "今天" in t:
        rel = (_day_bounds(now.date()))
        scope.update(mode="range", since=rel[0], until=rel[1], label="今天的聊天")
    elif "上周" in t:
        monday = (now - datetime.timedelta(days=now.weekday() + 7)).date()
        a = _day_bounds(monday)[0]
        b = _day_bounds(monday + datetime.timedelta(days=6))[1]
        scope.update(mode="range", since=a, until=b, label="上周的聊天")
    elif "本周" in t or "这周" in t:
        monday = (now - datetime.timedelta(days=now.weekday())).date()
        scope.update(mode="range", since=_day_bounds(monday)[0],
                     until=int(now.timestamp()), label="本周的聊天")
    m = re.search(r"最近\s*(\d+)\s*天", t)
    if m:
        n = max(1, min(365, int(m.group(1))))
        scope.update(mode="range", since=int((now - datetime.timedelta(days=n)).timestamp()),
                     until=int(now.timestamp()), label=f"最近 {n} 天的聊天")

    
    m2 = re.search(r"(\d{1,2})\s*[-月/]\s*(\d{1,2})\s*(?:日|号)?\s*(?:到|至|~|-)\s*"
                   r"(\d{1,2})\s*[-月/]\s*(\d{1,2})", t)
    if m2:
        d1 = _parse_month_day(m2.group(1), m2.group(2))
        d2 = _parse_month_day(m2.group(3), m2.group(4))
        if d1 and d2:
            if d2 < d1:
                d1, d2 = d2, d1
            scope.update(mode="range", since=_day_bounds(d1)[0],
                         until=_day_bounds(d2)[1],
                         label=f"{d1.month}-{d1.day} 至 {d2.month}-{d2.day} 的聊天")

    
    if scope.get("mode") == "all":
        m3 = re.search(r"(\d{1,2})\s*[-月/]\s*(\d{1,2})\s*(?:日|号)?", t)
        if m3:
            d = _parse_month_day(m3.group(1), m3.group(2))
            if d:
                a, b = _day_bounds(d)
                scope.update(mode="range", since=a, until=b,
                             label=f"{d.month}-{d.day} 的聊天")

    
    mt = re.search(r"(?:关于|聊到|提到|话题[是为：:]?)\s*([^，。,.!！?？]{1,20})", t)
    if mt:
        topic = mt.group(1).strip()
        
        
        
        for _ in range(3):
            cleaned = re.sub(r"(的)?(聊天记录|聊过|聊天|记录|内容|话题)$", "", topic).strip()
            if cleaned == topic:
                break
            topic = cleaned
        if topic:
            
            
            scope.update(topic=topic, label=f"关于「{topic}」的聊天")
            if scope.get("mode") == "all":
                scope["mode"] = "topic"

    target = resolve_recap_target(t)
    if target:
        scope.update(target)
        scope["label"] = f"{target.get('target_name') or '对方'}的聊天记录"
    return scope


def describe(plan: dict) -> str:
    """给确认提示用的一句话描述（不泄露额外信息）。"""
    op = plan.get("op")
    if op == "multi":
        names = "、".join(describe(x) for x in (plan.get("ops") or [])[:3])
        more = "…" if len(plan.get("ops") or []) > 3 else ""
        return f"连续执行 {len(plan.get('ops') or [])} 个操作（{names}{more}）"
    name = os.path.basename(_norm(plan.get("path", ""))) or plan.get("path", "")
    return {
        "read": f"读取文档《{name}》",
        "delete": f"把《{name}》移入回收站",
        "rename": f"把《{name}》改名为《{plan.get('new_name')}》",
        "move": f"把《{name}》移动到《{plan.get('target')}》",
        "mkdir": f"新建文件夹《{name}》",
        "list": f"查看文件夹《{name}》",
        "recap": f"整理{((plan.get('scope') or {}).get('label') or '聊天记录')}",
    }.get(op, f"本机操作 {op}")


def execute(plan: dict) -> dict:
    """执行计划（支持 multi：顺序执行，遇错停止）。"""
    if plan.get("op") == "multi":
        results, err = [], ""
        for one in plan.get("ops") or []:
            r = execute(one)
            results.append({"op": one.get("op"), "res": r})
            if not r.get("ok"):
                err = str(r.get("error") or "失败")
                break
        return {"ok": not err, "results": results, "error": err}
    op = plan.get("op")
    if op == "read":
        return read_doc(plan.get("path", ""), max_chars=int(plan.get("max_chars") or 6000))
    if op == "delete":
        return recycle(plan.get("path", ""))
    if op == "rename":
        return rename(plan.get("path", ""), plan.get("new_name", ""))
    if op == "move":
        return move(plan.get("path", ""), plan.get("target", ""))
    if op == "mkdir":
        return mkdir(plan.get("path", ""))
    if op == "list":
        return list_dir(plan.get("path", ""))
    return {"ok": False, "error": f"未知操作 {op}"}


def summarize(plan: dict, res: dict) -> str:
    """把执行结果转成给用户的一句话（不含内部路径细节时更自然）。"""
    if plan.get("op") == "multi":
        lines = []
        for item in res.get("results") or []:
            one = {"op": item["op"], "path": "", "new_name": "", "target": ""}
            r = item["res"]
            if r.get("ok"):
                if item["op"] == "delete":
                    lines.append("✅ 已移入回收站")
                elif item["op"] == "rename":
                    lines.append(f"✅ 已改名：{os.path.basename(r.get('dst', ''))}")
                elif item["op"] == "move":
                    lines.append(f"✅ 已移动：{r.get('dst')}")
                elif item["op"] == "mkdir":
                    lines.append(f"✅ 已建文件夹：{r.get('path')}")
                elif item["op"] == "list":
                    lines.append(f"✅ 已列出 {r.get('count', 0)} 项")
                else:
                    lines.append("✅ 完成")
            else:
                lines.append(f"❌ {item['op']} 失败：{str(r.get('error'))[:80]}")
        head = "\n".join(lines)
        if not res.get("ok"):
            return "没全弄成：\n" + head
        return "都弄好了：" + head if len(lines) > 1 else head
    op = plan.get("op")
    if not res.get("ok"):
        return f"没弄成：{res.get('error')}"
    if op == "read":
        return ""      
    if op == "delete":
        return "已经删掉了（放回收站了，反悔还能捞回来）。"
    if op == "rename":
        return f"改好了：{os.path.basename(res.get('dst', ''))}"
    if op == "move":
        return f"挪好了，现在在 {res.get('dst')}"
    if op == "mkdir":
        return f"文件夹建好了：{res.get('path')}"
    if op == "list":
        items = res.get("entries") or []
        head = "\n".join(items[:30])
        more = f"\n……还有 {len(items) - 30} 项" if len(items) > 30 else ""
        return f"里面有 {res.get('count', 0)} 项：\n{head}{more}"
    return "弄好了。"
