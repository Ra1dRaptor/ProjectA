# -*- coding: utf-8 -*-
"""tools/persona_compile.py — v3 人格编译器（S1）

职责（方案 §4 离线层）
    input/ 三槽 + 档案 + 时间表
      → 记忆卡（`when` + `known_at` + `source.pov`）
      → 自动分期（相邻事件 ≥ period_gap_days 切段；或 `## 时期：` 标题）
      → 时期人设切片
      → 逐对象 × 逐模式 × 逐时期编译 system.<aud>.<mode>[.<period>].md
      → report.json（评分 / 缺口 / 分期材料充足度 / source_hash）

硬规则（写在代码里，不靠提示词）
    1. **只采信【实】与【她说】**；【推】/【核】/【缺】不进事实层，只在 report.inferred 里列出。
    2. **不许推断人设漂移**：没有 `## 时期：` 标注的时期，人设切片 == 基础设定，
       并标 `material: thin`；绝不从事件里生成"她变冷了"这类描述。
    3. **已知时间不可早于事发时间**：`known_at` 缺省 = `when`，且校验 known_at >= when。
    4. 输出**确定性**：卡片按 (when, 源行号) 排序，id 顺序生成；同一输入两次编译产物逐字节一致。

用法
    python tools/persona_compile.py                 # 编译到 config 的 build_dir
    python tools/persona_compile.py --out D         # 指定输出目录（自检用）
    python tools/persona_compile.py --report        # 只打印 report，不写文件
"""
from __future__ import annotations

import argparse
import hashlib
import json
import logging
import os
import re
import shutil
import sys
import tempfile
from datetime import date
from pathlib import Path

if __package__:
    from .update import RecoveryError, commit_staged
else:
    from update import RecoveryError, commit_staged

import yaml

LOG = logging.getLogger("compile")

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

WEIGHTS = {"persona": 40, "bio": 40, "corpus": 20}
ACCEPT_MARKS = {"实", "她说"}          
REJECT_MARKS = {"推", "核", "缺"}      


FIVE_DIMS = ("memory", "affect", "vital", "identity", "expression")
DEATH_WORDS = ("死", "去世", "过世", "葬礼", "墓", "遗体", "骨灰", "弥留")

_VITAL_LEGAL = (
    ("alive", "aware", "normal"),
    ("alive", "unaware", "normal"),      
    ("dead", "unaware", "normal"),       
    ("dead", "aware", "memorial"),       
)


def five_dim(persona: dict) -> dict:
    """解析五维；缺失取安全默认（memory=full / vital=活着且知情）。"""
    st = (persona.get("state") or {}) if isinstance(persona.get("state"), dict) else {}
    mem = st.get("memory") or {}
    vit = st.get("vital") or {}
    return {
        "memory": {"mode": str(mem.get("mode") or "full").strip().lower(),
                   "until": str(mem.get("until") or "").strip()},
        "affect": st.get("affect") or {},
        "vital": {"status": str(vit.get("status") or "alive").strip().lower(),
                  "awareness": str(vit.get("awareness") or "aware").strip().lower(),
                  "mode": str(vit.get("mode") or "normal").strip().lower()},
        "identity": st.get("identity") or (persona.get("identity") or {}),
        "expression": st.get("expression") or {},
    }


def validate_vital(vital: dict) -> list[str]:
    """C15：非法组合必须让编译失败（退出码 1），不能靠运行期兜底。"""
    combo = (str(vital.get("status")), str(vital.get("awareness")), str(vital.get("mode")))
    if combo in _VITAL_LEGAL:
        return []
    return [f"vital 非法组合：{combo[0]}+{combo[1]}+{combo[2]}（允许："
            + "、".join("+".join(x) for x in _VITAL_LEGAL) + "）"]


def strip_death_refs(text: str) -> str:
    """死亡 + 不知情 → 删掉含死亡词的整行/整卡（R-10：死亡词 0）。"""
    keep = [ln for ln in (text or "").split("\n")
            if not any(w in ln for w in DEATH_WORDS)]
    return "\n".join(keep)


def _privacy_of(section: str) -> str:
    """按章节标注决定卡片披露级别（方案 §5.7 的 `privacy`）。

    默认 `shared`；作者可用章节标题显式标注：
      `## 私密：…` / `## 隐私` → private
      `## 公开：…` / `## 人尽皆知` → public
    没有标注就按 shared，**不根据内容猜测**（猜就会误伤）。
    """
    t = (section or "").strip()
    if any(k in t for k in ("私密", "隐私", "只有她知道", "不能说的")):
        return "private"
    if any(k in t for k in ("公开", "人尽皆知", "大家都知道")):
        return "public"
    return "shared"


def _is_pov_unknown(section: str) -> bool:
    """章节标题是否属于"作者全知、角色不知道"的视角段（方案 §6.20）。

    识别：含「视角」且含「不知道/未知/他不晓」，或直接写 `视角：unknown`。
    注意：只认标题，不做正文语义判断（避免用词表猜）。
    """
    t = (section or "").strip()
    if not t:
        return False
    if "unknown" in t.lower():
        return True
    return ("视角" in t) and any(k in t for k in ("不知道", "未知", "不晓", "blind"))



CARD_FIELDS = ("id", "when", "known_at", "trigger", "fact", "detail", "say", "vague", "privacy", "source")



def _read(path: str) -> str:
    """读文本：UTF-8（含 BOM）→ GBK → 替换乱码。读不到返回空串，不抛异常。

    其他用户的材料可能是 Windows 记事本存的 GBK 或带 BOM 的 UTF-8，
    不能让编码问题把导入整体打断。
    """
    if not os.path.exists(path):
        return ""   
    
    
    for enc in ("utf-8-sig", "utf-8", "gbk"):
        try:
            with open(path, encoding=enc) as f:
                return f.read()
        except (UnicodeDecodeError, LookupError):
            continue
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            return f.read()
    except OSError as e:
        raise OSError(f"材料文件存在但读取失败：{path}: {e}") from e


def _cfg() -> dict:
    """读取生效配置。

    ★ v3.1.0：安装向导把联系人写进 `config.override.yaml`，旧实现只读 config.yaml，
    导致编译产物恒为 `system.wxid_placeholder.*`，真实会话找不到产物而回退 legacy。
    这里优先复用运行时的 load_config（合并 secret/override），失败再退回纯 yaml。
    """
    try:
        import sys
        if ROOT not in sys.path:
            sys.path.insert(0, ROOT)
        from bridge.reader import load_config
        return load_config(os.path.join(ROOT, "config.yaml")) or {}
    except Exception:  
        try:
            import yaml
            with open(os.path.join(ROOT, "config.yaml"), encoding="utf-8") as f:
                return yaml.safe_load(f) or {}
        except Exception:  
            return {}


def _pcfg() -> dict:
    return (_cfg().get("persona") or {})


def input_dir() -> str:
    """材料目录。★ v3.0.8：配置指向的目录不存在或缺 persona.yaml 时，
    回落到 `persona/`（交付包只有占位人格，没有 private/input）。

    ★ v4.6.0：支持 PROJECTA_PERSONA_INPUT，多 profile 编译时用环境变量切换。
    """
    _env = os.environ.get("PROJECTA_PERSONA_INPUT", "").strip()
    if _env:
        _p = _env if os.path.isabs(_env) else os.path.join(ROOT, _env)
        return _p
    rel = str(_pcfg().get("input_dir") or "private/input")
    p = rel if os.path.isabs(rel) else os.path.join(ROOT, rel)
    if os.path.exists(os.path.join(p, "persona.yaml")):
        return p
    alt = os.path.join(ROOT, "persona")
    if os.path.exists(os.path.join(alt, "persona.yaml")):
        return alt
    return p


def pack_root() -> str:
    """按档案包决定落点：private 只在 private/ 下产出，public 才进 persona/。

    ⚠️ persona/ 会随交付包走，private/ 已被 packaging 排除；
    卡片里有私密事实，落错地方就是泄漏，所以这里强制分流。
    """
    p = str(_pcfg().get("pack") or "private").strip().lower()
    return os.path.join(ROOT, "private" if p == "private" else "persona")


def build_dir() -> str:
    
    env = os.environ.get("PROJECTA_PERSONA_BUILD", "").strip()
    if env:
        return env if os.path.isabs(env) else os.path.join(ROOT, env)
    rel = str(_pcfg().get("build_dir") or "").strip()
    if rel and rel not in ("persona/build",):
        return rel if os.path.isabs(rel) else os.path.join(ROOT, rel)
    return os.path.join(pack_root(), "build")


def _norm_date(raw: str) -> tuple[str, str]:
    """把 `2020.03` / `2020.04.19` / `2020.04 底` 归一为 (iso, 精度)。

    精度：day / month / year / unknown。不可解析返回 ("", "unknown")。
    """
    s = (raw or "").strip()
    m = re.search(r"(20\d{2})\s*[.\-/年]\s*(\d{1,2})(?:\s*[.\-/月]\s*(\d{1,2}))?", s)
    if not m:
        m2 = re.search(r"(20\d{2})", s)
        if m2:
            return f"{m2.group(1)}-01-01", "year"
        return "", "unknown"
    y, mo, d = m.group(1), int(m.group(2)), m.group(3)
    if d:
        return f"{y}-{mo:02d}-{int(d):02d}", "day"
    return f"{y}-{mo:02d}-01", "month"


def _days_between(a: str, b: str) -> int:
    try:
        da = date.fromisoformat(a)
        db = date.fromisoformat(b)
        return abs((db - da).days)
    except ValueError:
        return 10 ** 6


def _sha(text: str) -> str:
    return "sha256:" + hashlib.sha256(text.encode("utf-8")).hexdigest()



def parse_tables(text: str) -> list[dict]:
    """解析 markdown 表格，返回 [{headers, rows:[{cells, line}], line}]。

    只认标准 `| a | b |` 且下一行是分隔行 `|---|---|` 的表。
    """
    lines = text.split("\n")
    out: list[dict] = []
    i = 0
    while i < len(lines) - 1:
        if lines[i].lstrip().startswith("|") and re.match(r"^\s*\|[\s:|-]+\|\s*$", lines[i + 1]):
            headers = [c.strip() for c in lines[i].strip().strip("|").split("|")]
            rows = []
            j = i + 2
            while j < len(lines) and lines[j].lstrip().startswith("|"):
                cells = [c.strip() for c in lines[j].strip().strip("|").split("|")]
                rows.append({"cells": cells, "line": j + 1})
                j += 1
            out.append({"headers": headers, "rows": rows, "line": i + 1})
            i = j
        else:
            i += 1
    return out


def _mark_of(cell: str) -> str:
    c = (cell or "").strip()
    for m in ACCEPT_MARKS | REJECT_MARKS:
        if c.startswith(m):
            return m
    return c[:2] if c else ""



def parse_timeline(text: str) -> list[dict]:
    """从 `时间 | 事件 | 标注 | 补充` 表提取事件。"""
    events: list[dict] = []
    for t in parse_tables(text):
        hdr = [h.replace(" ", "") for h in t["headers"]]
        if not any("时间" in h for h in hdr):
            continue
        idx = {h: i for i, h in enumerate(hdr)}
        i_t = next((i for h, i in idx.items() if "时间" in h), 0)
        i_e = next((i for h, i in idx.items() if "事件" in h), 1)
        i_m = next((i for h, i in idx.items() if "标注" in h), 2)
        for r in t["rows"]:
            cells = r["cells"]
            if len(cells) <= max(i_t, i_e):
                continue
            raw_t, raw_e = cells[i_t], cells[i_e]
            mark = _mark_of(cells[i_m]) if len(cells) > i_m else ""
            iso, prec = _norm_date(raw_t)
            if not raw_e.strip():
                continue
            events.append({
                "when_raw": raw_t.strip(), "when": iso, "precision": prec,
                "text": raw_e.strip(), "mark": mark,
                "line": r["line"],
            })
    events.sort(key=lambda e: (e["when"] or "9999", e["line"]))
    return events



def parse_archive(text: str) -> dict:
    """从 `项 | 内容 | 标注` 表提取身份事实；只采信 实/她说。"""
    facts: list[dict] = []
    inferred: list[dict] = []
    for t in parse_tables(text):
        hdr = [h.replace(" ", "") for h in t["headers"]]
        if not any("项" == h or "项目" == h for h in hdr):
            continue
        i_k = next((i for i, h in enumerate(hdr) if h in ("项", "项目")), 0)
        i_v = next((i for i, h in enumerate(hdr) if "内容" in h), 1)
        i_m = next((i for i, h in enumerate(hdr) if "标注" in h), 2)
        for r in t["rows"]:
            cells = r["cells"]
            if len(cells) <= max(i_k, i_v):
                continue
            key, val = cells[i_k].strip(), cells[i_v].strip()
            mark = _mark_of(cells[i_m]) if len(cells) > i_m else ""
            if not key or not val:
                continue
            item = {"key": key, "value": val, "mark": mark, "line": r["line"]}
            if mark in ACCEPT_MARKS:
                facts.append(item)
            elif mark in REJECT_MARKS:
                inferred.append(item)
    return {"facts": facts, "inferred": inferred}








_CN_DIGIT = {"〇": 0, "零": 0, "一": 1, "二": 2, "三": 3, "四": 4,
             "五": 5, "六": 6, "七": 7, "八": 8, "九": 9}


def _cn_num(s: str) -> int:
    """中文数字转阿拉伯：三→3、十九→19、二十三→23、二〇二〇→2020。"""
    s = (s or "").strip()
    if not s:
        return 0
    if all(ch in _CN_DIGIT for ch in s):          
        v = 0
        for ch in s:
            v = v * 10 + _CN_DIGIT[ch]
        return v
    total, cur = 0, 0
    for ch in s:
        if ch == "十":
            total += (cur or 1) * 10
            cur = 0
        elif ch in _CN_DIGIT:
            cur = _CN_DIGIT[ch]
    return total + cur



_RE_YEAR = re.compile(r"([〇零一二三四五六七八九]{4})\s*年")
_RE_MD = re.compile(r"([一二三四五六七八九十]{1,3})\s*月(?:\s*([一二三四五六七八九十]{1,3})\s*日)?")
_RE_YMD = re.compile(r"(20\d{2})\s*年\s*(\d{1,2})\s*月(?:\s*(\d{1,2})\s*日)?")


def parse_bio_sections(bio: str) -> list[dict]:
    """按 `## ` 切章，返回 [{title, line, paragraphs:[{text,line}]}]。"""
    lines = bio.split("\n")
    heads = [(i, ln.strip()) for i, ln in enumerate(lines) if re.match(r"^#{2,3}\s+", ln)]
    if not heads:                      
        body = [ln.strip() for ln in lines if ln.strip()]
        paras, buf, start = [], [], 1
        for j, ln in enumerate(lines):
            if not ln.strip():
                if buf:
                    paras.append({"text": "".join(buf), "line": start})
                    buf = []
                continue
            if not buf:
                start = j + 1
            buf.append(ln.strip())
        if buf:
            paras.append({"text": "".join(buf), "line": start})
        return [{"title": "全文", "line": 1, "paragraphs": paras}]
    out: list[dict] = []
    for idx, (start, title) in enumerate(heads):
        end = heads[idx + 1][0] if idx + 1 < len(heads) else len(lines)
        paras: list[dict] = []
        buf: list[str] = []
        buf_line = start + 2
        for j in range(start + 1, end):
            raw = lines[j].strip()
            if not raw:
                if buf:
                    paras.append({"text": "".join(buf), "line": buf_line})
                    buf = []
                continue
            if not buf:
                buf_line = j + 1
            buf.append(raw)
        if buf:
            paras.append({"text": "".join(buf), "line": buf_line})
        out.append({"title": title.lstrip("# ").strip(), "line": start + 1, "paragraphs": paras})
    return out



def load_chapter_meta(idir: str) -> dict:
    """读 `chapter_dates.yaml`。

    返回 {"dates": {章节: "YYYY-MM"}, "skip": [章节...]}：
      · dates —— 作者标注的时间锚（唯一权威，代码不推算）
      · skip  —— 不作为记忆卡来源的章节（作者独白、标题页、后记等）
    """
    import yaml
    p = os.path.join(idir, "chapter_dates.yaml")
    out = {"dates": {}, "skip": []}
    if not os.path.exists(p):
        return out
    try:
        with open(p, encoding="utf-8") as f:
            d = yaml.safe_load(f) or {}
        out["dates"] = {str(k): str(v) for k, v in (d.get("chapters") or {}).items() if v}
        out["skip"] = [str(x) for x in (d.get("skip_sections") or [])]
    except Exception:  
        pass
    return out


def load_chapter_dates(idir: str) -> dict:
    """兼容旧调用：只要日期表。"""
    return load_chapter_meta(idir)["dates"]


_RE_QUOTED = re.compile(r"「[^」]*」")


def _actor_of(text: str) -> str:
    """判断这段材料的主语是谁。**只看代词，不做语义猜测**（禁编造）。

    背景（v4.0.4 现场问题）：传记可能是「他」写的回忆录，
    正文里的「我」= 写书的人，「她」= 角色本人。
    原实现把整段原样注入人格段，于是产物里出现
        「某年某月，我开着车带他去了一个地方。」
    ——助手会把这句当成自己的经历说出来，性别与角色全错。

    返回值：
      narrator = 这段是「他」做的事（她在场，但不是她做的）
      subject  = 这段写的是「她」
      mixed    = 两种代词都出现，无法只凭代词判定
      unknown  = 只有引号原话，没写是谁说的
    """
    prose = _RE_QUOTED.sub("", str(text or ""))
    n_self = len(re.findall(r"(?<![你他她])我(?!们)", prose))
    
    
    n_other = len(re.findall(r"她", prose))
    if n_self and not n_other:
        return "narrator"
    if n_other and not n_self:
        return "subject"
    if n_self and n_other:
        return "mixed"
    return "quote" if not prose.strip(" ，。；、！？…—\n\t") else "note"


def _bio_pov(persona: dict) -> str:
    """传记的叙述视角。

    narrator = 传记由「他」以第一人称写成（书里的「我」＝写书的人，不是角色本人）
    self     = 传记以角色本人第一人称写成（默认；其他用户的材料多是这种，原样使用）
    """
    raw = str(((persona or {}).get("source") or {}).get("bio_pov") or "self").strip().lower()
    return "narrator" if raw in ("narrator", "third", "other", "he", "他述", "第三人称") else "self"


def _reframe(text: str, actor: str, *, pov: str = "self") -> str:
    """把材料里的代词换成**这个角色自己的视角**（只换代词，不改内容）。

    pov=narrator 时：「我」一律换成「他」（这份材料里「我」永远是写书的人），
    写她（actor=subject）的段落再把「她」换成「你」。
    不这么做，产物里就会出现
        「二〇二〇年三月，我开着一个男人的车，带他去找律师。」
    ——助手会把这句当成自己的经历说出来，性别与角色全错。

    引号「」内的原话一律不动：那是原话，改了就是编造。
    """
    if pov != "narrator":
        return str(text or "")
    parts = re.split(r"(「[^」]*」)", str(text or ""))
    for i in range(0, len(parts), 2):        
        parts[i] = re.sub(r"(?<![你他她])我(?!们)", "他", parts[i])
        if actor == "subject":
            parts[i] = re.sub(r"她(?!们)", "你", parts[i])
    return "".join(parts)


def build_cards_from_bio(bio: str, *, chapter_dates: dict | None = None,
                         skip_sections: list[str] | None = None,
                         max_cards: int = 60, per_section: int = 3,
                         min_cards: int = 8, bio_pov: str = "self") -> list[dict]:
    """从**脱敏传记**生成记忆卡。文本只取传记，时间只取作者标注。

    为什么不在代码里推算日期（2026-10-27 实测教训）：
      这本传记是非线叙事——第七章里出现「二〇一六年」（回忆），第十章整章是回叙。
      按段落滚动日期会把 2020 的事算成 2016；按章取"唯一出现的年份"同样错。
      与其给出一堆看起来精确、实际错位的日期，不如**留空并显式要求作者标注**。

    时间来源优先级：
      1. `chapter_dates.yaml`（作者提供，唯一权威）→ `date_source="author-mapping"`
      2. 都没有 → `when=""`，`date_source="unavailable"`（不猜、不借时间表）

    选段规则：每章 ≤3 段——① 含原话（「」）最多 2 段；② 含明确日期最多 1 段；
    ③ 都不命中则取最长一段（≥30 字）。
    """
    dates = chapter_dates or {}
    skip = set(skip_sections or [])
    sections = [x for x in parse_bio_sections(bio) if x["title"] not in skip]
    picked: list[dict] = []

    for sec in sections:
        when = dates.get(sec["title"], "")
        
        if when and not re.match(r"^\d{4}-\d{2}(-\d{2})?$", when):
            when = ""
        prec = "chapter" if when else "unknown"
        src = "author-mapping" if when else "unavailable"

        cand: list[dict] = []
        for para in sec["paragraphs"]:
            text = para["text"]
            if len(text) < 8:          
                continue
            has_quote = ("「" in text and "」" in text)
            has_date = bool(_RE_MD.search(text) or _RE_YEAR.search(text) or _RE_YMD.search(text))
            prio = 0 if has_quote else (1 if has_date else 2)
            cand.append({"text": text, "line": para["line"], "prio": prio})
        if not cand:
            continue
        sel = ([c for c in cand if c["prio"] == 0][:2]
               + [c for c in cand if c["prio"] == 1][:1])
        if not sel:
            
            longest = max(cand, key=lambda c: len(c["text"]))
            if len(longest["text"]) >= 8:
                sel = [longest]
        
        
        year_ch = 0
        m_year = re.match(r"^(二[〇零][一二三四五六七八九][〇零一二三四五六七八九])$", sec["title"].strip())
        if m_year:
            year_ch = _cn_num(m_year.group(1))
        for c in sorted(sel[:per_section], key=lambda x: x["line"]):
            c_when, c_prec, c_src = when, prec, src
            if year_ch:
                mm = _RE_MD.search(c["text"])
                if mm:
                    mo = _cn_num(mm.group(1))
                    if 1 <= mo <= 12:
                        c_when = f"{year_ch}-{mo:02d}-01"
                        c_prec, c_src = "month", "chapter-text"
            picked.append({**c, "when": c_when, "precision": c_prec, "date_source": c_src,
                           "section": sec["title"]})

    
    
    if len(picked) < min_cards:
        used = {(c["section"], c["line"]) for c in picked}
        pool: list[dict] = []
        for sec in sections:
            when = dates.get(sec["title"], "")
            if when and not re.match(r"^\d{4}-\d{2}(-\d{2})?$", when):
                when = ""
            for para in sec["paragraphs"]:
                t = para["text"]
                if len(t) < 8 or (sec["title"], para["line"]) in used:
                    continue
                pool.append({"text": t, "line": para["line"], "prio": 2,
                             "when": when, "precision": "chapter" if when else "unknown",
                             "date_source": "author-mapping" if when else "unavailable",
                             "section": sec["title"]})
        pool.sort(key=lambda x: (-len(x["text"]), x["line"]))
        for c in pool:
            if len(picked) >= min_cards:
                break
            picked.append(c)

    if len(picked) > max_cards:
        picked = picked[:max_cards]
    picked.sort(key=lambda x: (x["when"] or "9999", x["line"]))

    cards: list[dict] = []
    for i, c in enumerate(picked, 1):
        text = re.sub(r"\s+", "", c["text"])
        actor = _actor_of(text) if bio_pov == "narrator" else "subject"
        
        text = _reframe(text, actor, pov=bio_pov)
        fact = text[:58] + ("…" if len(text) > 58 else "")
        cards.append({
            "id": f"mc_{i:04d}",
            "when": c["when"] or "",
            "known_at": c["when"] or "",
            "trigger": _triggers(text),
            "fact": fact,
            "detail": text,
            "say": "passive",
            "vague": False,
            "privacy": _privacy_of(c.get("section", "")),
            
            "source": {"file": "bio.md", "para": c["line"],
                       "pov": ("unknown" if _is_pov_unknown(c.get("section", "")) else "known")},
            "precision": c["precision"],
            "date_source": c["date_source"],
            
            
            
            "actor": actor,
            "level": ("L2" if re.search(r"她说|她讲|她告诉我|她自己说", text) else "L1"),
            "section": c["section"],
            "when_raw": c["when"] or "",
        })
    return cards


def _mk_identity_card(text: str, *, index: int, source_file: str, para: int,
                      when: str = "", section: str = "身份",
                      bio_pov: str = "self", field: str = "") -> dict:
    """生成一张"身份/习惯"类卡片（无日期或按章节日期）。"""
    actor = _actor_of(text) if bio_pov == "narrator" else "subject"
    body = _reframe(text, actor, pov=bio_pov)
    src = {"file": source_file, "para": para, "pov": "known"}
    if field:
        src["field"] = field
    return {
        "id": f"mc_{index:04d}",
        "when": when,
        "known_at": when,
        "trigger": _triggers(body),
        "fact": body[:58] + ("…" if len(body) > 58 else ""),
        "detail": body,
        "say": "passive",
        "vague": False,
        "privacy": "shared",
        "source": src,
        "precision": "chapter" if when else "unknown",
        "date_source": "author-mapping" if when else "unavailable",
        "actor": actor,
        "level": "L1",
        "section": section,
        "when_raw": when,
        "origin": "identity",
    }


def build_identity_cards(persona: dict, *, start_index: int = 1,
                         max_cards: int = 8) -> list[dict]:
    """从 `persona.yaml` 的**已脱敏设定**补抽身份事实卡（★ v4.1.0 A7）。

    ⚠️ 为什么不用 `memory_archive.md`：那份是原始档案，含真实姓名、住址、
    学校等个人信息；把它写进 system prompt = 把个人信息发给模型服务，
    违反"真实姓名/地名只存在于 private/"与数据边界。`persona.yaml` 是
    经过作者审定的设定集（全化名），只从这里抽。

    覆盖：职业（含"后来转行/兼职"这类经历）、外形、毛病、会反对什么。
    """
    ident = persona.get("identity") or {}
    per = persona.get("personality") or {}
    vals = persona.get("values") or {}
    items: list[tuple[str, str]] = []
    if str(ident.get("occupation") or "").strip():
        items.append(("你的身份：" + str(ident["occupation"]).strip(), "identity.occupation"))
    for x in (ident.get("appearance") or [])[:3]:
        if str(x).strip():
            items.append((str(x).strip(), "identity.appearance"))
    for x in (per.get("flaws") or [])[:2]:
        if str(x).strip():
            items.append((str(x).strip(), "personality.flaws"))
    for x in (vals.get("will_oppose") or [])[:1]:
        if str(x).strip():
            items.append((str(x).strip(), "values.will_oppose"))

    out: list[dict] = []
    for i, (text, field) in enumerate(items[:max_cards], start_index):
        out.append(_mk_identity_card(text, index=i, source_file="persona.yaml",
                                     para=0, section="身份", field=field))
    return out


def build_cards_from_bio_keywords(bio: str, *, chapter_dates: dict | None = None,
                                  keywords: tuple[str, ...] = ("母亲", "妈妈", "父亲", "家里"),
                                  max_cards: int = 3, start_index: int = 1,
                                  bio_pov: str = "self",
                                  seen: set[str] | None = None) -> list[dict]:
    """从传记里补抽"家庭/亲人"相关段落（★ v4.1.0 A7）。

    传记是全化名版本，安全；只补抽含关键词的段落，日期仍只认 `chapter_dates.yaml`。
    目的：让"你妈跟你说过什么"这类问题有卡可召回（`mem_bench` 第 2 条漏召回）。
    """
    dates = chapter_dates or {}
    seen = seen or set()
    out: list[dict] = []
    for sec in parse_bio_sections(bio):
        when = str(dates.get(sec["title"]) or "")
        if when and not re.match(r"^\d{4}-\d{2}(-\d{2})?$", when):
            when = ""
        for para in sec["paragraphs"]:
            text = re.sub(r"\s+", "", para["text"])
            if len(text) < 8 or not any(k in text for k in keywords):
                continue
            key = text[:30]
            if key in seen:
                continue
            seen.add(key)
            out.append(_mk_identity_card(text, index=start_index + len(out),
                                         source_file="bio.md", para=para["line"],
                                         when=when, section=sec["title"],
                                         bio_pov=bio_pov))
            if len(out) >= max_cards:
                return out
    return out



def load_card_meta(idir: str) -> tuple[dict, dict]:
    """读记忆卡主语表与人工覆盖（v4.3.0）。

    只影响编译产物，不改原始传记/记忆档案：
      memory_subjects.yaml   defaults（按 actor）+ overrides（按卡 id）
      memory_overrides.yaml  cards（按 id 覆盖 when/fact/detail/subject）
    """
    defaults: dict = {}
    overrides: dict = {}
    sp = os.path.join(idir, "memory_subjects.yaml")
    op = os.path.join(idir, "memory_overrides.yaml")
    try:
        if os.path.exists(sp):
            d = yaml.safe_load(open(sp, encoding="utf-8")) or {}
            defaults = dict(d.get("defaults") or {})
            overrides.update(dict(d.get("overrides") or {}))
    except Exception as e:  
        LOG.warning("memory_subjects.yaml 读取失败（忽略）：%r", e)
    try:
        if os.path.exists(op):
            d = yaml.safe_load(open(op, encoding="utf-8")) or {}
            for cid, ov in (d.get("cards") or {}).items():
                cid = str(cid)
                cur = overrides.get(cid)
                if isinstance(cur, str):
                    overrides[cid] = {"subject": cur}
                elif not isinstance(cur, dict):
                    overrides[cid] = {}
                overrides[cid].update(dict(ov or {}))
    except Exception as e:  
        LOG.warning("memory_overrides.yaml 读取失败（忽略）：%r", e)
    return defaults, overrides


def apply_card_meta(cards: list[dict], defaults: dict, overrides: dict) -> list[dict]:
    """给每张卡加 subject，并应用人工覆盖。subject 是渲染用的明确主语。"""
    for c in cards:
        cid = str(c.get("id") or "")
        ov = overrides.get(cid) or {}
        if isinstance(ov, str):
            ov = {"subject": ov}
        for k, v in ov.items():
            c[k] = v
        subj = str(ov.get("subject") or "").strip()
        if not subj:
            subj = str(defaults.get(str(c.get("actor") or "unknown")) or
                       defaults.get("unknown") or "").strip()
        c["subject"] = subj
    return cards


def build_cards(events: list[dict], idir: str) -> list[dict]:
    """事件 → 记忆卡。`when` 取事件时间，`known_at` 缺省同 `when`（方案默认）。"""
    cards: list[dict] = []
    n = 0
    for e in events:
        if e["mark"] and e["mark"] not in ACCEPT_MARKS:
            continue                      
        if not e["when"]:
            continue
        n += 1
        text = e["text"]
        cards.append({
            "id": f"mc_{n:04d}",
            "when": e["when"],
            "known_at": e["when"],        
            "trigger": _triggers(text),
            "fact": text,
            "detail": "",
            "say": "passive",
            "vague": False,
            
            
            "privacy": _privacy_of(e.get("section", "")),
            "source": {"file": "timeline.md",
                       "para": e["line"], "pov": "known"},
            "precision": e["precision"],
            "when_raw": e["when_raw"],
        })
    return cards


def _triggers(text: str, k: int = 3) -> list[str]:
    """从事件文本抽 2–4 个触发词（专有名词优先，不用词表做语义判断）。"""
    words = re.findall(r"[A-Za-z]{2,}|[\u4e00-\u9fa5]{2,6}", text)
    stop = {"她说", "他说", "本人", "当时", "后来", "然后", "自己", "没有", "已经",
            "一次", "那个", "这个", "什么", "因为", "所以", "但是", "还是", "就是"}
    out: list[str] = []
    for w in words:
        if w in stop or w in out:
            continue
        out.append(w)
        if len(out) >= k:
            break
    return out



PERIOD_RE = re.compile(r"^#{2,3}\s*时期[：:]\s*(.+?)\s*$", re.M)


def segment_periods(cards: list[dict], gap_days: int, factor: float = 2.0,
                    max_periods: int = 10) -> list[dict]:
    """按事件时间切段（确定性）。

    两个坑都踩过了，规则写成这样：
      1) 只用"间隔 ≥ gap_days 就切"在月度事件上会过切（每月都 30 天 → 30 段）；
      2) 用中位间隔做基准也不行——同月事件间隔为 0，中位数被拉到 0。

    现在的规则：
      · 基准 = **非零间隔**的中位数；阈值 = max(gap_days, 基准 × factor)；
      · 超过 max_periods（默认 10，方案复杂度红线）时，按"最小间隔优先合并"直到 ≤10。
    全程无随机、无时间依赖，同输入必同输出。
    """
    dated = [c for c in cards if c.get("when")]
    if not dated:
        return []
    gaps = [_days_between(dated[i - 1]["when"], dated[i]["when"]) for i in range(1, len(dated))]
    nz = sorted(g for g in gaps if g > 0)
    base = nz[len(nz) // 2] if nz else gap_days
    thresh = max(int(gap_days), int(base * factor))

    
    cuts: list[int] = []          
    for i in range(1, len(dated)):
        if _days_between(dated[i - 1]["when"], dated[i]["when"]) >= thresh:
            cuts.append(i)

    
    while len(cuts) + 1 > max_periods and cuts:
        gs = [(_days_between(dated[c - 1]["when"], dated[c]["when"]), c) for c in cuts]
        gs.sort()
        cuts.remove(gs[0][1])

    periods: list[dict] = []
    bounds = [0] + cuts + [len(dated)]
    for k in range(len(bounds) - 1):
        chunk = dated[bounds[k]:bounds[k + 1]]
        if chunk:
            periods.append(_mk_period(chunk))
    for p in periods:
        p["gap_threshold_days"] = thresh
    return periods


def _mk_period(cards: list[dict]) -> dict:
    first, last = cards[0]["when"], cards[-1]["when"]
    label = f"{first[:7]} → {last[:7]}"
    return {
        "id": "p_" + re.sub(r"\D", "", first) + "_" + re.sub(r"\D", "", last),
        "label": label,
        "at": first,
        "until": last,
        "events": [c["id"] for c in cards],
        "count": len(cards),
    }



def segment_periods_by_year(cards: list[dict], max_periods: int = 10) -> list[dict]:
    """按年份分期（有作者时间锚时使用）。

    为什么不用"间隔阈值"：材料一旦按月连续标注，间隔大多在 30–60 天，
    阈值法会把六年压成一期（实测就是这样），失去分期意义。
    有了可信时间锚，"一年一期"是最贴近"时期"语义、也最可解释的切法。
    """
    dated = [c for c in cards if c.get("when")]
    if not dated:
        return []
    groups: dict[str, list[dict]] = {}
    for c in dated:
        groups.setdefault(c["when"][:4], []).append(c)
    years = sorted(groups.keys())
    if len(years) > max_periods:                      
        head = years[: len(years) - max_periods + 1]
        merged = [c for y in head for c in groups[y]]
        periods = [_mk_period(merged)]
        for y in years[len(head):]:
            periods.append(_mk_period(groups[y]))
    else:
        periods = [_mk_period(groups[y]) for y in years]
    for p in periods:
        p["basis"] = "year"
    return periods


def parse_period_slices(bio: str) -> list[dict]:
    """解析 bio 里的 `## 时期：<label>` 段；返回 [{label, body, line}]。"""
    lines = bio.split("\n")
    out: list[dict] = []
    cur: dict | None = None
    for i, ln in enumerate(lines):
        m = PERIOD_RE.match(ln)
        if m:
            if cur:
                out.append(cur)
            cur = {"label": m.group(1).strip(), "body": [], "line": i + 1}
        elif cur is not None:
            if re.match(r"^#{1,2}\s+", ln) and not PERIOD_RE.match(ln):
                out.append(cur)
                cur = None
            else:
                cur["body"].append(ln)
    if cur:
        out.append(cur)
    for p in out:
        p["body"] = "\n".join(p["body"]).strip()
    return out



def annotate_periods(periods: list[dict], slices: list[dict]) -> list[dict]:
    """给每个时期标注材料充足度，并挂上对应的人设切片。

    规则：只有 bio 里有对应 `## 时期：<label>` 段才算 rich（用作者写的性格）；
    没有就标 thin，**切片留空**——绝不从事件里推断"她后来变冷了"。
    实现与自检共用这一个函数，避免两处判定不同源。
    """
    for p in periods:
        hit = None
        for sl in slices:
            if sl["label"] and (sl["label"] in p["label"] or p["label"] in sl["label"]):
                hit = sl
                break
        p["material"] = "rich" if hit else "thin"
        p["slice_from"] = hit["line"] if hit else 0
        p["slice_body"] = hit["body"] if hit else ""
    return periods


def load_persona_yaml(idir: str) -> tuple[dict, bool, str]:
    """读 persona.yaml，返回 (数据, 是否读到了, 错误说明)。

    ⚠️ 必须区分三种情况，否则会出现"静默成功"：
      · 文件不存在 → (…, False, "")            → 由调用方决定是否生成骨架
      · 文件存在但 YAML 写错 → (…, False, "第 N 行…") → **必须报错**，
        不能当成空设定继续跑——那样会产出"看起来正常、实际没有人格"的产物。
      · 正常 → (dict, True, "")
    """
    import yaml
    p = os.path.join(idir, "persona.yaml")
    if not os.path.exists(p):
        return {}, False, ""
    try:
        with open(p, encoding="utf-8") as f:
            d = yaml.safe_load(f)
        if d is None:
            return {}, False, "persona.yaml 是空文件"
        if not isinstance(d, dict):
            return {}, False, "persona.yaml 顶层不是键值结构"
        return d, True, ""
    except yaml.YAMLError as e:
        mark = getattr(e, "problem_mark", None)
        where = f"第 {mark.line + 1} 行第 {mark.column + 1} 列" if mark else "位置未知"
        return {}, False, f"persona.yaml 语法错误（{where}）：{getattr(e, 'problem', e)}"
    except OSError as e:
        return {}, False, f"persona.yaml 读不了：{e}"


def load_audiences(idir: str) -> list[dict]:
    import yaml
    p = os.path.join(idir, "audience.yaml")
    if os.path.exists(p):
        try:
            with open(p, encoding="utf-8") as f:
                d = yaml.safe_load(f) or {}
            auds = d.get("audience") or []
            if auds:
                return auds
        except Exception:  
            pass
    return []


def audience_from_config() -> list[dict]:
    """没有 audience.yaml 时，用 config.wechat.contacts 兜底（不编造称呼）。"""
    w = (_cfg().get("wechat") or {})
    out = []
    for c in (w.get("contacts") or []):
        out.append({"id": c.get("wxid") or "default", "type": "dm",
                    "address": "你", "relation_preset": c.get("relation") or "close_friend",
                    "register": "casual", "length_bias": -1, "memory_level": "private",
                    "topics_closed": []})
    if not out:
        out.append({"id": "default", "type": "dm", "address": "你",
                    "relation_preset": "close_friend", "register": "casual",
                    "length_bias": -1, "memory_level": "private", "topics_closed": []})
    return out



def ensure_input_skeletons(idir: str, bio: str, archive: dict, audiences: list[dict]) -> dict:
    """缺 persona.yaml / audience.yaml 时，生成**骨架**。

    只填能溯源到材料的字段（传记标题 → 名字；档案【实】→ 性别），其余留空，
    并在文件头标 `_draft: true`。**绝不生成性格/口癖/底线**——那是作者的活。
    """
    import yaml
    created = []
    pp = os.path.join(idir, "persona.yaml")
    if not os.path.exists(pp):
        m = re.search(r"^#\s+(.+?)\s*$", bio, re.M)
        name = m.group(1).strip() if m else ""
        gender = ""
        for f in archive.get("facts", []):
            if f["key"] in ("性别",) and f["mark"] in ACCEPT_MARKS:
                gender = f["value"].split("/")[0].strip()
        doc = {
            "_draft": True,
            "_note": "骨架：仅填入可溯源字段（名字取传记标题、性别取档案【实】）。"
                     "性格/口癖/底线必须由作者补，编译器不会推断。",
            "version": 3,
            "identity": {"name": name, "self_reference": "我", "age": "",
                         "gender": gender, "occupation": "", "appearance": []},
            "personality": {"traits": [], "not": [], "flaws": []},
            "values": {"never_do": [], "will_oppose": []},
            "language": {"sentence_length": "", "catchphrases": [],
                         "catchphrases_conditional": [], "address_habit": "",
                         "punctuation": "", "emoji_habit": "", "rhetoric": [], "avoid": []},
            "boundaries": {"never_say": [], "topics_closed": []},
            "narration": "reliable",
            "cognition": {"level": "adult", "expert": [], "unknown": [], "teachable": True},
            "examples": [],
        }
        _write_yaml(pp, doc)
        created.append("persona.yaml")
    ap = os.path.join(idir, "audience.yaml")
    if not os.path.exists(ap):
        auds = []
        for a in audiences:
            auds.append({"id": a.get("id") or "default", "type": "dm",
                         "address": a.get("address") or "你", "self_address": "我",
                         "relation_preset": a.get("relation_preset") or "close_friend",
                         "register": a.get("register") or "casual",
                         "length_bias": a.get("length_bias", -1),
                         "memory_level": a.get("memory_level") or "private",
                         "topics_closed": []})
        _write_yaml(ap, {"_draft": True, "audience": auds})
        created.append("audience.yaml")
    return {"created": created}



def _identity_block(persona: dict, public_group: bool = False) -> str:
    ident = persona.get("identity") or {}
    name = ident.get("name") or ""
    bits = [f"你是{name}。" if name else "你是一个具体的人。"]
    if ident.get("gender"):
        bits.append(f"{ident['gender']}性。")
    if public_group:
        
        desc = str(ident.get("description") or "").strip()
        if desc:
            bits.append(f"{desc}。")
        return " ".join(bits)
    if ident.get("age"):
        bits.append(f"年龄{ident['age']}。")
    if ident.get("occupation"):
        bits.append(f"身份：{ident['occupation']}。")
    
    _aliases = [str(x).strip() for x in (ident.get("aliases") or []) if str(x).strip()]
    if _aliases:
        bits.append("别人也可能叫你：" + "、".join(_aliases) + "；"
                    "这些都是你，不要当成别人。")
    _wx = str(ident.get("wx_display_name") or "").strip()
    if _wx:
        bits.append(f"你的微信显示名是「{_wx}」；聊天截图里显示这个名字的发言，"
                    "就是你本人说的。")
    
    if str(ident.get("description") or "").strip():
        bits.append(f"{str(ident['description']).strip()}。")
    
    
    _app = [str(x).strip() for x in (ident.get("appearance") or []) if str(x).strip()]
    if _app:
        _line = "；".join(_app)[:120]
        bits.append(f"外形：{_line}。")
    return " ".join(bits)


def _voice_block(persona: dict, public_group: bool = False) -> str:
    lang = persona.get("language") or {}
    lines = []
    if lang.get("sentence_length"):
        lines.append(f"- 句子长度：{lang['sentence_length']}")
    if lang.get("catchphrases") and not public_group:
        lines.append("- 口头禅（平时就可以说）：" + "、".join(f"「{x}」" for x in lang["catchphrases"][:6]))
    
    
    conds = [] if public_group else (lang.get("catchphrases_conditional") or [])
    if conds:
        parts = [f"「{c.get('phrase')}」（{c.get('when')}）" for c in conds
                 if isinstance(c, dict) and c.get("phrase")]
        if parts:
            lines.append("- 这些话**只在特定情况下**才说，平时不说：" + "；".join(parts[:4]))
    if lang.get("address_habit"):
        lines.append(f"- 称呼习惯：{lang['address_habit']}")
    if lang.get("punctuation"):
        lines.append(f"- 标点：{lang['punctuation']}")
    if lang.get("emoji_habit"):
        lines.append(f"- 表情：{lang['emoji_habit']}")
    if lang.get("rhetoric"):
        lines.append("- 修辞倾向：" + "、".join(str(x) for x in lang["rhetoric"][:6]))
    if lang.get("avoid"):
        lines.append("- 避免：" + "、".join(str(x) for x in lang["avoid"][:8]))
    return "\n".join(lines)


def _traits_block(persona: dict, public_group: bool = False) -> str:
    per = persona.get("personality") or {}
    lines = []
    if per.get("traits") and not public_group:
        lines.append("- 行为特征：")
        lines += [f"  · {t}" for t in per["traits"][:8]]
    if per.get("not"):
        lines.append("- 不是这样：" + "、".join(str(x) for x in per["not"][:6]))
    if per.get("flaws") and not public_group:
        lines.append("- 毛病：" + "、".join(str(x) for x in per["flaws"][:6]))
    vals = persona.get("values") or {}
    if vals.get("never_do") and not public_group:
        lines.append("- 绝不做：" + "、".join(str(x) for x in vals["never_do"][:8]))
    
    if vals.get("will_oppose"):
        lines.append("- 你会反对：" + "、".join(str(x) for x in vals["will_oppose"][:6]))
    b = persona.get("boundaries") or {}
    if b.get("never_say") and not public_group:
        lines.append("- 绝不说：" + "、".join(str(x) for x in b["never_say"][:8]))
    return "\n".join(lines)


def _topics_block(persona: dict) -> str:
    """封闭话题段（★ v4.1.0 A6）。

    此前 `boundaries.topics_closed` 在 v3 产物里完全不出现，只剩 never_say 里
    一句近似描述；这里单独成段，告诉模型"这些话题不主动碰"。
    """
    b = persona.get("boundaries") or {}
    topics = [str(x).strip() for x in (b.get("topics_closed") or []) if str(x).strip()]
    if not topics:
        return ""
    return ("【不碰的话题】\n- 这些话题你不主动提，被问起也只用一句带过、不展开："
            + "、".join(topics[:6]))



def _self_knowledge_block(persona: dict) -> str:
    """「你是谁」段：知道自己是谁、知道另一条线，但不主动提。

    为什么单独成段：这类设定不是性格、不是底线、也不是记忆，塞进任何一段都会串味。
    给它独立一段，模型才不会把"我知道自己以前叫什么"误解成"我要扮演那个旧身份"。
    """
    sk = persona.get("self_knowledge") or {}
    if not sk:
        return ""
    parts: list[str] = []
    if sk.get("prior_note"):
        parts.append(str(sk["prior_note"]).strip())
    if sk.get("knows_if_line") and sk.get("if_line_note"):
        parts.append(str(sk["if_line_note"]).strip())
    if not parts:
        return ""
    disc = str(sk.get("disclosure") or "reluctant")
    tail = {"reluctant": "这些事你不主动提；被问到时可以承认，但不展开。",
            "deny": "这些事你不承认，也不解释。",
            "open": "这些事你可以坦然谈。"}.get(disc, "")
    return "【你是谁】\n" + "\n".join(parts) + (("\n" + tail) if tail else "")



_COGNITION_LIMITS = {
    "child": ("因果连接词（因为/所以/如果/虽然）", "抽象概念（意义/感觉/应该/责任）",
              "长跨度时间（只说明天/昨天，不说上周三）", "数字与隐喻"),
    "nonhuman": ("人类生理经验（疼/饿/累的具体感受）", "社会常识（排队/请假/报销）",
                 "情绪隐喻（心里堵得慌）"),
    "adult": (),
}


MAX_ALTERS = 2


def validate_alters(persona: dict) -> tuple[list[dict], list[str]]:
    """校验 persona.alters（方案 §6.19：≤2 且含主格）。

    返回 (合法列表, 错误列表)。S1 只做解析与校验；切换/注入在 S4d。
    """
    alts = persona.get("alters") or []
    errs: list[str] = []
    if not isinstance(alts, list):
        return [], ["alters 必须是列表"]
    if len(alts) > MAX_ALTERS:
        errs.append(f"alters 超上限：{len(alts)} > {MAX_ALTERS}")
    out: list[dict] = []
    for i, a in enumerate(alts):
        if not isinstance(a, dict) or not str(a.get("id") or "").strip():
            errs.append(f"alters[{i}] 缺 id")
            continue
        item = {"id": str(a["id"]).strip(),
                "primary": bool(a.get("primary")),
                "name": str(a.get("name") or a["id"]).strip(),
                "voice": str(a.get("voice") or "").strip(),
                "memory_visibility": str(a.get("memory_visibility") or "own").strip()}
        out.append(item)
    if out and not any(x["primary"] for x in out):
        errs.append("alters 必须有一个 primary（主格）")
    return out, errs


def _mask_block(persona: dict) -> str:
    """表里不一（方案 §6.21.3）：只注入"外显层"，真实立场绝不写进 prompt。"""
    st = persona.get("stance") or {}
    mask = st.get("mask")
    if not mask:
        return ""
    outer = mask if isinstance(mask, str) else str((mask or {}).get("outer") or "").strip()
    if not outer:
        return ""
    return ("【你表达出来的立场】\n"
            f"- {outer}\n"
            "- 这是你**说出口**的样子。真实想法不要直说，只能通过行为边界体现"
            "（该拒绝就拒绝、该沉默就沉默）。被追问时也不要承认。")


def _narration_block(persona: dict) -> str:
    """不可靠自述（方案 §6.21.4）：只做一段注入，不加记忆字段、不标记真假卡。"""
    mode = str((persona.get("persona") or {}).get("narration")
               or persona.get("narration") or "reliable").strip().lower()
    if mode != "unreliable":
        return ""
    return ("【你对过去的讲述】\n"
            "- 你会记错、会自相矛盾，讲同一件事两次可能不一样；\n"
            "- 被指出矛盾时**不要强行纠正、不要圆回去**，可以岔开或坚持自己的版本；\n"
            "- 这不是撒谎，是你真的记不清了。")


def load_corpus(path: str) -> dict:
    """读 corpus.yaml（可选）。两种写法都支持：

        scenes:                      # 推荐
          日常: ["...", "..."]
          生气: ["..."]
        # 或
        - {scene: 日常, line: "..."}
        # 或纯列表（按"日常"处理）
        - "..."

    读不到/格式错 → 返回空 dict（不抛、不猜）。
    """
    try:
        import yaml
        if not path or not os.path.exists(path):
            return {}
        with open(path, encoding="utf-8") as f:
            d = yaml.safe_load(f) or {}
    except Exception:  
        return {}
    out: dict[str, list[str]] = {}
    try:
        if isinstance(d, dict) and isinstance(d.get("scenes"), dict):
            for k, v in d["scenes"].items():
                items = [str(x).strip() for x in (v or []) if str(x).strip()]
                if items:
                    out[str(k)] = items
        elif isinstance(d, list):
            for it in d:
                if isinstance(it, dict) and it.get("line"):
                    out.setdefault(str(it.get("scene") or "日常"), []).append(str(it["line"]).strip())
                elif isinstance(it, str) and it.strip():
                    out.setdefault("日常", []).append(it.strip())
    except Exception:  
        return {}
    return out




REGISTER_HINTS = {
    "casual": "偏随意：句子短、能接话打断、可以互损两句，不用客套，别端着。",
    "neutral": "客气但不生硬：句子长短适中，先接话再表态，少开玩笑、少用表情。",
    "formal": "讲分寸：称呼用敬语，句子说完整，不打断、不调侃，表情能不用就不用。",
}
_REGISTER_ALIAS = {
    "随意": "casual", "放松": "casual", "熟人": "casual",
    "一般": "neutral", "普通": "neutral", "客气": "neutral",
    "正式": "formal", "敬称": "formal", "拘谨": "formal",
}


def register_hint(audience: dict) -> str:
    """取该对象的语气分寸说明（未知取值回落到 casual，不报错）。"""
    raw = str((audience or {}).get("register") or "casual").strip().lower()
    key = _REGISTER_ALIAS.get(raw, raw)
    return REGISTER_HINTS.get(key, REGISTER_HINTS["casual"])


MAX_CORPUS_LINES = 24        
MAX_PER_SCENE = 4           




CONDITIONAL_SCENES = {"不耐烦", "生气", "激将", "冲突", "沉重", "冷淡"}


def _corpus_block(corpus: dict, *, allow_strong: bool = False,
                  strong_limit: int = 3) -> str:
    """把语料渲染成产物里的一段（日常语感 + 情绪语感）。

    ★ v3.0.2（R-40）：强情绪场景（不耐烦/生气/激将/沉重…）不能和日常混在一起——
      混进来会让模型把"要你管"当口头禅（所有者反馈：平时不这么说，频率过高）。
    ★ v4.1.0（A5）：不整类丢弃，改成**单独一小段 + 明确"只在对应情绪下用"**：
      好友模式每场景最多 3 句，角色模式 4 句。这样既保留语感，又不教成口头禅。

    没有语料就返回空串（产物不变），这样"其他用户没语料"也能正常跑。
    """
    if not corpus:
        return ""
    daily: list[str] = []
    strong: list[str] = []
    for scene, items in corpus.items():
        bucket = strong if str(scene) in CONDITIONAL_SCENES else daily
        cap = strong_limit if bucket is strong else MAX_PER_SCENE
        for x in [x for x in items if x][:cap]:
            bucket.append(f"- [{scene}] {x}")

    lines = daily[:MAX_CORPUS_LINES]
    if allow_strong and strong:
        room = max(0, MAX_CORPUS_LINES - len(lines))
        if room:
            lines.append("（下面这些**只在对应情绪下**才说，别当口头禅；平时不说）")
            lines.extend(strong[:room])
    if not lines:
        return ""
    return ("【你以前是这么说话的】（照着这个语感说，不要照抄；场合对不上就别说）\n"
            + "\n".join(lines))


def _cognition_block(persona: dict) -> str:
    """认知边界段：level 推导 limits + expert（敢下判断）+ unknown（明确不懂）。"""
    cg = persona.get("cognition") or {}
    if not cg:
        return ""
    level = str(cg.get("level") or "adult")
    lines = []
    limits = _COGNITION_LIMITS.get(level, ())
    if limits:
        lines.append(f"- 你的认知档位是「{level}」，这些你**不懂或表达不出来**："
                     + "、".join(limits) + "；被问到时用符合档位的方式回应，不要硬解释。")
    if level == "child":
        lines.append("- 说话：单句不超过 12 字，不用关联词，可以答非所问。")
    
    
    def _labels(items, limit: int) -> list[str]:
        out = []
        for x in (items or [])[:limit * 2]:
            if isinstance(x, dict):
                dom = str(x.get("domain") or x.get("name") or x.get("topic") or "").strip()
                lvl = str(x.get("level") or "").strip()
                if dom:
                    out.append(f"{dom}（{lvl}）" if lvl else dom)
            else:
                s = str(x).strip()
                if s:
                    out.append(s)
            if len(out) >= limit:
                break
        return out

    experts = _labels(cg.get("expert"), 3)
    if experts:
        lines.append("- 你真正懂的领域：" + "、".join(experts)
                     + "；这些话题上你**敢直接下判断**，不要说不确定。")
    unknowns = _labels(cg.get("unknown"), 8)
    if unknowns:
        lines.append("- 你明确不懂、也没听说过：" + "、".join(unknowns)
                     + "；被问到时直接说不知道，不要编。")
    if cg.get("teachable"):
        lines.append("- 别人教你的新东西，你可以学会并记住。")
    return "【认知边界】\n" + "\n".join(lines) if lines else ""


def _alter_block(alter: dict) -> str:
    """人格实例段（方案 §6.19）：只覆盖名字/口吻/记忆可见性，不碰关系四维。"""
    if not alter:
        return ""
    name = str(alter.get("name") or alter.get("label") or alter.get("id") or "").strip()
    voice = str(alter.get("voice") or "").strip()
    lines = [f"- 你现在是「{name}」这个人格。"]
    if voice:
        lines.append(f"- 说话方式：{voice}")
    if alter.get("sentence_length"):
        lines.append(f"- 句子长度：{alter['sentence_length']}")
    if alter.get("address_habit"):
        lines.append(f"- 称呼习惯：{alter['address_habit']}")
    cps = [str(x) for x in (alter.get("catchphrases") or []) if str(x).strip()]
    if cps:
        lines.append("- 你常挂嘴边的话：" + "、".join(f"「{x}」" for x in cps[:5]))
    nd = [str(x) for x in (alter.get("never_do") or []) if str(x).strip()]
    if nd:
        lines.append("- 你绝不做的：" + "、".join(nd[:5]))
    lines.append("- 这是同一个身体里的另一重人格；你们共用经历，但记忆不必然共享。")
    return "【当前人格实例】\n" + "\n".join(lines)


def compile_system(*, audience: dict, mode: str, persona: dict, cards: list[dict],
                   period: dict | None, slice_body: str, budget: dict,
                   alter: dict | None = None, corpus: dict | None = None) -> tuple[str, dict]:
    """产出一份 system.<aud>.<mode>[.<period>].md；返回 (文本, 用量统计)。"""
    aud_id = audience.get("id") or "default"
    addr = audience.get("address") or "你"
    level = audience.get("memory_level") or "private"
    _public_group = (str(audience.get("type") or "").lower() == "group"
                     and level == "public")

    core_parts = [_identity_block(persona, _public_group)]
    _ab = _alter_block(alter) if alter else ""
    if _ab:
        core_parts.append(_ab)
    v = _voice_block(persona, _public_group)
    if v:
        core_parts.append("【说话方式】\n" + v)
    
    _cb = "" if _public_group else _corpus_block(
        corpus or {}, allow_strong=True,
        strong_limit=(4 if mode == "roleplay" else 3))
    if _cb:
        core_parts.append(_cb)
    t = _traits_block(persona, _public_group)
    if t:
        core_parts.append("【性格与底线】\n" + t)
    tp = _topics_block(persona) if not _public_group else ""
    if tp:
        core_parts.append(tp)
    cg = _cognition_block(persona)
    if cg:
        core_parts.append(cg)
    mk = _mask_block(persona)
    if mk:
        core_parts.append(mk)
    nr = _narration_block(persona)
    if nr:
        core_parts.append(nr)
    sk = _self_knowledge_block(persona) if not _public_group else ""
    if sk:
        core_parts.append(sk)
    if slice_body:
        core_parts.append("【这一时期】\n" + slice_body)
    
    
    
    _CORE_PROTECTED = ("【你是谁】", "【说话方式】", "【性格与底线】", "【认知边界】",
                       "【不碰的话题】")
    _b_core = int((budget or {}).get("core_chars") or 1000)
    _kept, _used, _dropped = [], 0, []
    for _p in core_parts:
        _t = (_p or "").strip()
        if not _t:
            continue
        _prot = _t.startswith(_CORE_PROTECTED)
        if not _prot and _used + len(_t) + 2 > _b_core:
            _dropped.append(_t.split("\n", 1)[0][:18])
            continue
        _kept.append(_t)
        _used += len(_t) + 2
    core = "\n\n".join(_kept)
    if _dropped:
        LOG.debug("核心段超预算，已整段舍弃：%s（预算 %d 字）", _dropped, _b_core)

    
    rank = {"public": 0, "shared": 1, "private": 2}
    
    _dim = five_dim(persona)
    if _dim["memory"]["mode"] == "sealed":
        cards = []

    
    
    
    _mv = str((alter or {}).get("memory_visibility") or "all")
    _pool = cards if _mv == "all" else []
    
    vis = [c for c in _pool if (c.get("source") or {}).get("pov") != "unknown"
           and c.get("privacy", "shared")
           and rank.get(level, 2) >= rank.get(c.get("privacy") or "shared", 1)]
    if period:
        ids = set(period.get("events") or [])
        vis = [c for c in vis if c["id"] in ids]
    
    _ghost = (_dim["vital"]["status"] == "dead"
              and _dim["vital"]["awareness"] == "unaware")
    if _ghost:
        vis = [c for c in vis
               if not any(w in (c.get("fact") or "") + (c.get("detail") or "")
                          for w in DEATH_WORDS)]

    
    
    
    if period is None and len(vis) > 1:
        
        
        _idc = [c for c in vis if c.get("origin") == "identity"]
        _rest = [c for c in vis if c.get("origin") != "identity"]
        buckets: dict[str, list[dict]] = {}
        for c in _rest:
            buckets.setdefault((c.get("when") or "")[:4] or "0000", []).append(c)
        for b in buckets.values():
            b.sort(key=lambda x: (x.get("when") or "", x.get("id") or ""))
        order: list[dict] = []
        keys = sorted(buckets, reverse=True)
        i = 0
        while len(order) < len(_rest):
            added = False
            for k in keys:
                b = buckets[k]
                if i < len(b):
                    order.append(b[len(b) - 1 - i])     
                    added = True
            if not added:
                break
            i += 1
        vis = _idc + order

    
    
    _ACTOR_MARK = {"narrator": "他·你本人", "subject": "她·本人", "mixed": "双方",
                   "note": "旁记·他", "quote": "她·原话", "unknown": "旁记"}
    _pov = _bio_pov(persona)
    mem_lines = []
    for c in vis:
        d = (c.get("when") or "")[:7]
        if _pov != "narrator":
            tag = ""
        else:
            mark = str(c.get("subject") or "").strip() or \
                _ACTOR_MARK.get(str(c.get("actor") or "unknown"), "旁记")
            tag = f"（{mark}）"
        mem_lines.append(f"- {d}｜{tag}{c['fact']}" if d else f"- {tag}{c['fact']}")
    memory = "\n".join(mem_lines)

    
    
    if str(audience.get("type") or "dm").lower() == "dm":
        state = (f"【关系】她称呼你为「{addr}」；当前模式：{mode}；"
                 f"记忆等级：{level}。\n"
                 f"【对这个人说话的分寸】{register_hint(audience)}")
    else:
        _note = "（群里不提私事）" if level == "public" else ""
        state = (f"【关系】这是在群里说话，在场的是「{addr}」；当前模式：{mode}；"
                 f"记忆等级：{level}{_note}。\n"
                 f"【在这个群里的分寸】{register_hint(audience)}"
                 f"不用点名，也不要只对某一个人说；别人没问就别主动翻旧账。")

    
    def trimmed(text: str, limit: int) -> str:
        """按行裁剪：宁可少一条，也不要在句子中间切断。"""
        if len(text) <= limit:
            return text
        out, used = [], 0
        for ln in text.split("\n"):
            if used + len(ln) + 1 > limit - 1:
                break
            out.append(ln)
            used += len(ln) + 1
        return ("\n".join(out) + "\n…") if out else text[: limit - 1] + "…"

    b_core = int(budget.get("core_chars") or 1000)
    b_mem = int(budget.get("memory_chars") or 667)
    b_state = int(budget.get("state_chars") or 350)
    
    core_t = core
    mem_t = trimmed(memory, b_mem)
    state_t = trimmed(state, b_state)

    name = (persona.get("identity") or {}).get("name") or ""
    head = f"# {name}｜{aud_id}｜{mode}" + (f"｜{period['label']}" if period else "")
    _mem_head = ("（这些是写书的人记下来的片段。**书里的「我」是他，不是你**。"
                 "标【他】的是他做过的事、你当时在场；标【你】的是你自己的事；"
                 "【旁记】是旁人转述；【原话】只留了句子、没写是谁说的，别当成自己的口头禅。"
                 "回忆时用你自己的口吻，不要照抄句子。）"
                 if _pov == "narrator" else
                 "（下面是你自己记得的事；用你自己的口吻回忆，不要照抄句子）")
    body = "\n\n".join(x for x in (
        head,
        core_t,
        ("【你记得的事】\n" + _mem_head + "\n" + mem_t) if mem_t else "",
        state_t,
    ) if x.strip())
    usage = {"core": len(core_t), "memory": len(mem_t), "state": len(state_t),
             "cards_visible": len(vis), "total": len(body)}
    return body + "\n", usage



def score(persona: dict, cards: list[dict], periods: list[dict], corpus_segments: int,
          bio_chars: int) -> dict:
    ident = persona.get("identity") or {}
    per = persona.get("personality") or {}
    vals = persona.get("values") or {}
    bd = persona.get("boundaries") or {}
    lang = persona.get("language") or {}
    p_fields = [
        bool(ident.get("name")), bool(ident.get("age")), bool(ident.get("gender")),
        len(per.get("traits") or []) >= 3, len(vals.get("never_do") or []) >= 2,
        len(bd.get("never_say") or []) >= 2, bool(lang.get("catchphrases")),
    ]
    p_ratio = sum(p_fields) / len(p_fields)

    per_10k = (len(cards) / bio_chars * 10000) if bio_chars else 0
    trace = sum(1 for c in cards
                if (c.get("source") or {}).get("para") or (c.get("source") or {}).get("field"))
    b_ratio = min(1.0, (len(cards) / 8)) * 0.5 + min(1.0, per_10k / 8) * 0.3 + \
        (trace / len(cards) if cards else 0) * 0.2

    c_ratio = 1.0 if corpus_segments > 0 else 0.0

    bd_ = {
        "persona": round(WEIGHTS["persona"] * p_ratio),
        "bio": round(WEIGHTS["bio"] * b_ratio),
        "corpus": round(WEIGHTS["corpus"] * c_ratio),
    }
    total = sum(bd_.values())
    tier = ("高保真" if total >= 80 else "良好" if total >= 60
            else "可用" if total >= 35 else "骨架")
    missing = []
    if not ident.get("name"):
        missing.append("identity.name")
    if len(per.get("traits") or []) < 3:
        missing.append("personality.traits（需 ≥3 条行为级描述）")
    if len(vals.get("never_do") or []) < 2:
        missing.append("values.never_do（需 ≥2 条）")
    if len(bd.get("never_say") or []) < 2:
        missing.append("boundaries.never_say（需 ≥2 条）")
    if not lang.get("catchphrases"):
        missing.append("language.catchphrases")
    if corpus_segments <= 0:
        missing.append("corpus（语料未导入）")
    thin = [p["id"] for p in periods if p.get("material") == "thin"]
    if thin:
        missing.append(f"{len(thin)} 个时期缺 `## 时期：` 标注（人设只能沿用基础设定）")
    return {"score": total, "tier": tier, "breakdown": bd_, "missing": missing,
            "cards": len(cards), "cards_per_10k": round(per_10k, 2),
            "traceable": trace}



def _next_actions(errors: list[str], missing: list[str], persona: dict,
                 audiences: list[dict] | None = None) -> list[str]:
    """把"缺什么"翻译成"改哪个文件、加什么、长什么样"。

    用户不需要懂 report 字段，他需要知道下一步动手改哪儿。
    """
    acts: list[str] = []
    joined = " ".join(errors)
    if "persona.yaml" in joined and "语法错误" in joined:
        acts.append("先修 persona.yaml 的 YAML 语法（多半是缩进：同级键对齐，子项比父项多两个空格）")
    if "缺少 bio.md" in joined or "抽不出任何可用段落" in joined:
        acts.append("在材料目录放 bio.md，写角色的经历/背景正文，每段 ≥20 字；至少 8 段才够抽卡")
    if "identity.name" in joined or any("identity.name" in m for m in missing):
        acts.append('persona.yaml 里补 identity.name（例：name: "角色名"）')
    for m in missing:
        if m.startswith("personality.traits"):
            acts.append("补 personality.traits：≥3 条「能预测具体动作」的描述，"
                        "例：生气时不提高音量，只是把话变短")
        elif m.startswith("values.never_do"):
            acts.append("补 values.never_do：≥2 条底线行为，例：不卖盗版")
        elif m.startswith("boundaries.never_say"):
            acts.append("补 boundaries.never_say：≥2 条绝不说的话，例：不说「我保证」")
        elif m.startswith("language.catchphrases"):
            acts.append("补 language.catchphrases：2–6 条角色真说过的口头禅")
        elif m.startswith("corpus"):
            acts.append("（可选）放 corpus.yaml 真实语料，能明显提升「像」的程度")
        elif "时期缺" in m:
            acts.append("（可选）要时期差异，在 bio.md 里加 `## 时期：<标签>` 段，写该时期的性格")
    if not acts:
        acts.append("无阻塞项；跑 tools/persona_accept.py 生成验收清单，逐条问助手核对")
    
    if (persona.get("identity") or {}).get("call_you"):
        _addrs = {str((a or {}).get("address") or "") for a in (audiences or [])} - {""}
        if _addrs and str(persona["identity"]["call_you"]) not in _addrs:
            acts.append("`identity.call_you` 与 audience.address 不一致："
                        "v3 产物只用 audience.address，该字段仅 legacy 回退时生效")
    return acts


def _safe_seg(value) -> str:
    """文件名段清洗（F-016）：只保留 [A-Za-z0-9_-]，拒绝路径分隔符与 .. 逃逸。"""
    import re as _re
    s = _re.sub(r"[^A-Za-z0-9_-]", "_", str(value or "")).strip("_")
    return (s or "default")[:64]


def _guard_pack_input(effective_dir: str = "") -> None:
    """★ v3.1.0：pack=public 时材料目录不能还指向 private，否则私密内容会编进随包产物。

    ★ F-016/F-036：必须检查**实际生效**的目录——环境变量 PROJECTA_PERSONA_INPUT
      可覆盖配置，只查配置值会让 private 输入绕过闸门编入公开包。
    """
    p = _pcfg()
    pack = str(p.get("pack") or "private").lower()
    if pack != "public":
        return
    
    target = effective_dir or input_dir()
    _parts = [s for s in str(target).replace("\\", "/").lower().split("/") if s]
    _root_rel = os.path.relpath(os.path.abspath(target), os.path.abspath(ROOT)).replace("\\", "/").lower()
    
    if ("private" in _parts or str(target).replace("\\", "/").lower().startswith("private")
            or _root_rel.split("/")[0] == "private"):
        raise SystemExit("拒绝编译：persona.pack=public 但输入目录指向 private，"
                         "请先把输入改成 persona/input。")


def compile_all(out_dir: str | None = None, input_dir_override: str | None = None) -> dict:
    """编译。`input_dir_override` 供自检/其他用户指定任意材料目录。"""
    
    
    if not input_dir_override and os.environ.get("PROJECTA_PERSONA_INPUT", "").strip():
        input_dir_override = input_dir()
    idir = input_dir_override or input_dir()
    
    _guard_pack_input(idir)
    odir = out_dir or build_dir()
    rep_missing: list[str] = []      
    
    
    
    planned: list[tuple[str, str]] = []

    bio = _read(os.path.join(idir, "bio.md"))
    arc = _read(os.path.join(idir, "memory_archive.md"))
    tml = _read(os.path.join(idir, "timeline.md"))
    corpus = _read(os.path.join(idir, "corpus.yaml"))
    corpus_scenes = load_corpus(os.path.join(idir, "corpus.yaml"))

    errors: list[str] = []
    persona, has_persona, perr = load_persona_yaml(idir)
    if perr:
        errors.append(perr)
    
    notes: list[str] = []
    if not bio.strip():
        notes.append("缺 bio.md：空人格可正常使用，只是没有记忆（导入传记后才有记忆）")
    audiences = load_audiences(idir) or audience_from_config()

    
    
    if not has_persona and not perr:
        skel = ensure_input_skeletons(idir, bio, parse_archive(arc), audiences)
        if skel["created"]:
            persona, has_persona, perr = load_persona_yaml(idir)
            if perr:
                errors.append(perr)
            audiences = load_audiences(idir) or audiences
    else:
        skel = {"created": []}

    events = parse_timeline(tml)          
    archive = parse_archive(arc)
    
    meta = load_chapter_meta(idir)
    cards = build_cards_from_bio(bio, chapter_dates=meta["dates"],
                                 skip_sections=meta["skip"],
                                 bio_pov=_bio_pov(persona))
    
    
    _seen = {str(c.get("detail") or "")[:30] for c in cards}
    _ident_cards = build_identity_cards(persona, start_index=len(cards) + 1)
    if _ident_cards:
        cards = cards + _ident_cards
        _seen |= {str(c.get("detail") or "")[:30] for c in _ident_cards}
        notes.append(f"身份事实卡：从 persona.yaml 补抽 {len(_ident_cards)} 张（无日期）")
    _fam_cards = build_cards_from_bio_keywords(
        bio, chapter_dates=meta["dates"], start_index=len(cards) + 1,
        bio_pov=_bio_pov(persona), seen=_seen)
    if _fam_cards:
        cards = cards + _fam_cards
        notes.append(f"家庭/亲人卡：从 bio 补抽 {len(_fam_cards)} 张")
    
    _subj_def, _subj_ov = load_card_meta(idir)
    if _subj_def or _subj_ov:
        cards = apply_card_meta(cards, _subj_def, _subj_ov)
        notes.append("记忆卡主语表/人工覆盖：已应用")
    gap = int((_cfg().get("story") or {}).get("period_gap_days") or 30)
    
    periods = (segment_periods_by_year(cards) if meta["dates"]
               else segment_periods(cards, gap))
    slices = parse_period_slices(bio)

    
    periods = annotate_periods(periods, slices)

    budget = _pcfg().get("budget") or {}
    artifacts: list[dict] = []
    for aud in audiences:
        for mode in ("friend", "roleplay"):
            
            
            variants = (periods or [None]) if mode == "roleplay" else [None]
            for p in variants:
                text, usage = compile_system(
                    audience=aud, mode=mode, persona=persona, cards=cards,
                    period=p, slice_body=(p or {}).get("slice_body", ""), budget=budget,
                    corpus=corpus_scenes)
                
                
                fname = f"system.{_safe_seg(aud.get('id','default'))}.{_safe_seg(mode)}" \
                        + (f".{_safe_seg(p['id'])}" if p else "") + ".md"
                planned.append((fname, text))
                artifacts.append({"file": fname, "audience": aud.get("id"),
                                  "mode": mode, "period": (p or {}).get("id", ""),
                                  "material": (p or {}).get("material", ""), **usage})
                
                for alt in (persona.get("alters") or []):
                    if not isinstance(alt, dict) or not alt.get("id"):
                        continue
                    
                    if alt.get("primary"):
                        continue
                    
                    if alt.get("primary"):
                        continue
                    atext, ausage = compile_system(
                        audience=aud, mode=mode, persona=persona, cards=cards,
                        period=p, slice_body=(p or {}).get("slice_body", ""),
                        budget=budget, alter=alt, corpus=corpus_scenes)
                    aname = f"system.{_safe_seg(aud.get('id','default'))}.{_safe_seg(mode)}" \
                            + (f".{_safe_seg(p['id'])}" if p else "") \
                            + f".alter-{_safe_seg(alt['id'])}.md"
                    planned.append((aname, atext))
                    artifacts.append({"file": aname, "audience": aud.get("id"),
                                      "mode": mode, "period": (p or {}).get("id", ""),
                                      "alter": alt["id"], "material": "", **ausage})

    
    
    
    idx_root = odir if input_dir_override else pack_root()

    if not cards:
        rep_missing.append("bio.md 里抽不出任何可用段落（空人格可正常使用，只是没有记忆）")
    
    _dims = five_dim(persona)
    for e in validate_vital(_dims["vital"]):
        errors.append(e)
    if not (persona.get("identity") or {}).get("name"):
        errors.append("persona.yaml 缺 identity.name（人格没名字，产物无法使用）")

    if errors:
        rep_missing.append("本轮有必须修的问题，**未替换线上产物**（上一版仍可用）")

    rep = score(persona, cards, periods, len(corpus.split("---")) if corpus else 0, len(bio))
    rep["ok"] = not errors
    rep["errors"] = errors
    if rep_missing or notes:
        rep["missing"] = list(rep.get("missing") or []) + notes + rep_missing
    rep["five_dim"] = {k: _dims[k] for k in ("memory", "vital")}
    rep["cognition"] = {
        "level": str(((persona.get("cognition") or {}).get("level")) or "adult"),
        "expert": list((persona.get("cognition") or {}).get("expert") or []),
        "unknown": list((persona.get("cognition") or {}).get("unknown") or []),
    }
    rep["next_actions"] = _next_actions(errors, rep.get("missing") or [], persona, audiences)
    report = {
        **rep,
        "periods": [{"id": p["id"], "label": p["label"], "material": p["material"],
                     "events": p["count"]} for p in periods],
        "audiences": [a.get("id") for a in audiences],
        "artifacts": artifacts,
        "inferred_excluded": [{"key": x["key"], "mark": x["mark"]} for x in archive["inferred"]],
        "meta": {
            "source_hash": _sha(bio + arc + tml),
            "persona_yaml": has_persona,
            "cards": len(cards),
            "events": len(events),
            "period_gap_days": gap,
            "skeletons_created": skel["created"],
            "inputs": {n: len(_read(os.path.join(idir, n))) for n in
                       ("bio.md", "memory_archive.md", "timeline.md")},
        },
    }
    if not errors:
        _publish_compilation(Path(odir), Path(idx_root), planned, cards, periods, report)
    return report


def _publish_compilation(output, index, planned, cards, periods, report) -> None:
    output, index = output.absolute(), index.absolute()
    targets = {output / name: text.encode('utf-8') for name, text in planned}
    targets[output / 'cards.json'] = json.dumps(cards, ensure_ascii=False, indent=2).encode('utf-8')
    targets[output / 'report.json'] = json.dumps(report, ensure_ascii=False, indent=2).encode('utf-8')
    for path, data in (
        (index / 'chronicle/memories.yaml', {'cards': cards}),
        (index / 'periods/_index.yaml', {'periods': [{k: v for k, v in p.items() if k != 'slice_body'} for p in periods]}),
    ):
        targets[path] = yaml.safe_dump(data, allow_unicode=True, sort_keys=False, width=100).encode('utf-8')

    workdirs = {}
    retained = False
    try:
        changes = []
        for target in sorted(set(targets) | set(output.glob('system.*.md'))):
            parent = next(p for p in target.parents if p.is_dir())
            if parent not in workdirs:
                workdirs[parent] = Path(tempfile.mkdtemp(prefix='.compile-stage-', dir=parent))
            work = workdirs[parent]
            serial = str(len(changes))
            staged = None
            if target in targets:
                staged = work / f'new-{serial}'
                staged.write_bytes(targets[target])
                if staged.read_bytes() != targets[target]:
                    raise OSError(f'暂存产物校验失败：{target.name}')
            changes.append((staged, target, work / f'old-{serial}'))
        commit_staged(changes)
    except RecoveryError:
        retained = True
        raise
    finally:
        if not retained:
            for work in workdirs.values():
                shutil.rmtree(work, ignore_errors=True)


def _write_yaml(path: str, data: dict) -> None:
    import yaml
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        yaml.safe_dump(data, f, allow_unicode=True, sort_keys=False, width=100)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="")
    ap.add_argument("--report", action="store_true")
    a = ap.parse_args()
    if a.report:
        idir = input_dir()
        events = parse_timeline(_read(os.path.join(idir, "timeline.md")))
        cards = build_cards(events, idir)
        persona, has, _perr = load_persona_yaml(idir)
        periods = segment_periods(cards, 30)
        print(json.dumps({"events": len(events), "cards": len(cards),
                          "periods": [p["id"] for p in periods],
                          "persona_yaml": has}, ensure_ascii=False, indent=2))
        return 0
    
    
    
    
    if not a.out and not os.environ.get("PROJECTA_PERSONA_BUILD"):
        try:
            import yaml as _y
            _cfg = _y.safe_load(open(os.path.join(ROOT, "config.yaml"),
                                     encoding="utf-8")) or {}
            _profs = (_cfg.get("persona") or {}).get("profiles") or {}
        except Exception:  
            _profs = {}
        if _profs:
            print("❌ 当前是多 profile 配置，不能直接编译到根目录。")
            print("   运行期按 profile 读 private/build/<profile>/，写 private/build/ 不会生效。")
            print("   请用：python tools/build_profiles.py            # 全部档案")
            print("         python tools/build_profiles.py <档案名>  # 单个档案")
            return 2
    rep = compile_all(a.out or None)
    ok = rep.get("ok", True)
    print(f"{'编译完成' if ok else '编译有问题'}：卡片 {rep['cards']}｜分期 {len(rep['periods'])}｜"
          f"产物 {len(rep['artifacts'])}｜评分 {rep['score']}（{rep['tier']}）")
    if rep.get("errors"):
        print("\n❌ 必须修的问题：")
        for e in rep["errors"]:
            print(f"  · {e}")
    if rep["missing"]:
        print("\n可选改进（不影响运行）：")
        for m in rep["missing"]:
            print(f"  · {m}")
    if rep.get("next_actions"):
        print("\n下一步：")
        for i, act in enumerate(rep["next_actions"], 1):
            print(f"  {i}. {act}")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
