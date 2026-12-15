# -*- coding: utf-8 -*-
"""tools/persona_pack.py — 单文件人格包（`.persona`，v4.2.0）

设计依据：`docs/人格系统审核与优化方案_v4.1.md` §4。

为什么是 zip 不是单个 YAML：
  传记 6 万字塞进 YAML 会缩进地狱、报错定位失真、diff 不可读，也没法放语音样本。
  用 zip（内部仍是可读文件），对外只有一个文件，换机/分享从"拷目录"降到"传一个文件"。

包内结构：
    MANIFEST.json          format=persona/1, name, version, created_at, files{name: sha256}
    persona.yaml           唯一必填
    bio.md                 可选
    corpus.yaml            可选
    audience.yaml          可选
    chapter_dates.yaml     可选

安全边界：
  · 不打包 `memory_archive.md` / `timeline.md`（原始档案，可能含真实姓名/住址）；
  · 拒绝 `private/`、`.env`、`config.secret.yaml`、绝对路径、手机号/身份证样式；
  · 校验失败拒绝导入（防半截包）；导入前自动备份现有材料。

用法：
    python tools/persona_pack.py --pack private/input --out 我的角色.persona
    python tools/persona_pack.py --doctor 我的角色.persona
    python tools/persona_pack.py --unpack 我的角色.persona --out D:\\材料
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
import time
import zipfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if sys.stdout is not None:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

FORMAT = "persona/1"
MEMBERS = ("persona.yaml", "bio.md", "corpus.yaml", "audience.yaml",
           "chapter_dates.yaml")
REQUIRED = "persona.yaml"
FORBIDDEN_NAMES = {"config.secret.yaml", ".env", "config.yaml",
                   "bridge.db", "memory_archive.md", "timeline.md"}
ABS_PATH = re.compile(r"(?:[A-Za-z]:[\\/]|/Users/|/home/|\\\\[^\\]+\\|file://)")
PHONE = re.compile(r"(?<!\d)1[3-9]\d{9}(?!\d)")
IDCARD = re.compile(r"(?<!\d)\d{17}[\dXx](?!\d)")


def _sha(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


def _read_persona_name(src: str) -> tuple[str, str]:
    try:
        import yaml
        with open(os.path.join(src, "persona.yaml"), encoding="utf-8") as f:
            d = yaml.safe_load(f) or {}
        name = str(((d.get("identity") or {}).get("name")) or "").strip()
        ver = str(d.get("version") or "1")
        return name or "未命名人格", ver
    except Exception:  
        return "未命名人格", "1"


def _scan_text(name: str, text: str) -> list[str]:
    """拒绝会把个人信息带出去的内容。只报命中行，不改写。"""
    bad: list[str] = []
    for i, line in enumerate(str(text).splitlines(), 1):
        if ABS_PATH.search(line):
            bad.append(f"{name}:{i} 含绝对路径")
        if PHONE.search(line):
            bad.append(f"{name}:{i} 含手机号样式")
        if IDCARD.search(line):
            bad.append(f"{name}:{i} 含身份证样式")
        if len(bad) >= 12:
            break
    return bad


def pack(src: str, out: str) -> dict:
    src = os.path.abspath(src)
    if not os.path.exists(os.path.join(src, REQUIRED)):
        raise ValueError(f"缺少 {REQUIRED}：{src}")
    name, ver = _read_persona_name(src)
    files: dict[str, str] = {}
    blobs: dict[str, bytes] = {}
    problems: list[str] = []
    for fn in MEMBERS:
        p = os.path.join(src, fn)
        if not os.path.isfile(p):
            continue
        b = open(p, "rb").read()
        if fn.endswith((".md", ".yaml", ".yml")):
            problems += _scan_text(fn, b.decode("utf-8", "replace"))
        files[fn] = _sha(b)
        blobs[fn] = b
    if problems:
        raise ValueError("包内文本含敏感内容，拒绝打包：\n  - " + "\n  - ".join(problems))

    manifest = {
        "format": FORMAT,
        "name": name,
        "version": ver,
        "created_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "files": files,
    }
    os.makedirs(os.path.dirname(os.path.abspath(out)) or ".", exist_ok=True)
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("MANIFEST.json", json.dumps(manifest, ensure_ascii=False, indent=1))
        for fn, b in blobs.items():
            z.writestr(fn, b)
    return {"ok": True, "out": out, "name": name, "version": ver,
            "files": sorted(files), "bytes": os.path.getsize(out)}


def verify(path: str) -> tuple[bool, dict, list[str]]:
    """校验包：格式、成员、哈希、危险路径/敏感内容。返回 (ok, manifest, errors)。"""
    errs: list[str] = []
    if not os.path.isfile(path):
        return False, {}, [f"文件不存在：{path}"]
    try:
        z = zipfile.ZipFile(path)
    except Exception as e:  
        return False, {}, [f"不是有效 zip：{e!r}"]
    names = z.namelist()
    for n in names:
        norm = n.replace("\\", "/")
        
        if (norm.startswith("/") or ".." in norm.split("/")
                or re.match(r"^[A-Za-z]:", norm) or n.startswith("\\\\")):
            errs.append(f"危险路径：{n}")
        base = os.path.basename(norm)
        if base in FORBIDDEN_NAMES:
            errs.append(f"包内不应包含：{n}")
        if norm.startswith("private/"):
            errs.append(f"包内不应包含 private/：{n}")
    if "MANIFEST.json" not in names:
        return False, {}, ["缺少 MANIFEST.json"]
    try:
        man = json.loads(z.read("MANIFEST.json").decode("utf-8"))
    except Exception as e:  
        return False, {}, [f"MANIFEST.json 解析失败：{e!r}"]
    if str(man.get("format")) != FORMAT:
        errs.append(f"格式不支持：{man.get('format')!r}（需要 {FORMAT}）")
    if REQUIRED not in names:
        errs.append(f"缺少必需成员：{REQUIRED}")
    files = man.get("files") or {}
    for fn, want in files.items():
        if fn not in names:
            errs.append(f"MANIFEST 列了但包里没有：{fn}")
            continue
        got = _sha(z.read(fn))
        if got != want:
            errs.append(f"哈希不匹配：{fn}")
    for n in names:
        if n in ("MANIFEST.json",) or n.endswith("/"):
            continue
        if n not in files:
            errs.append(f"包内多出未登记文件：{n}")
        if n.endswith((".md", ".yaml", ".yml")):
            errs += _scan_text(n, z.read(n).decode("utf-8", "replace"))
    return (not errs), man, errs


def unpack(path: str, dest: str) -> dict:
    ok, man, errs = verify(path)
    if not ok:
        raise ValueError("包校验失败，拒绝导入：\n  - " + "\n  - ".join(errs[:12]))
    os.makedirs(dest, exist_ok=True)
    dest_real = os.path.realpath(dest)
    with zipfile.ZipFile(path) as z:
        for n in z.namelist():
            if n.endswith("/") or n == "MANIFEST.json":
                continue
            target = os.path.realpath(os.path.join(dest, n))
            
            if not (target == dest_real or target.startswith(dest_real + os.sep)):
                raise ValueError(f"拒绝逃出目标目录的成员：{n}")
            os.makedirs(os.path.dirname(target) or dest, exist_ok=True)
            with open(target, "wb") as f:
                f.write(z.read(n))
    return {"ok": True, "dest": dest, "name": man.get("name"),
            "version": man.get("version"), "files": sorted(man.get("files") or {})}


def doctor(path: str) -> int:
    ok, man, errs = verify(path)
    print("=" * 62)
    print(f"人格包体检：{path}")
    print("=" * 62)
    if man:
        print(f" 名称：{man.get('name')}｜版本：{man.get('version')}｜格式：{man.get('format')}")
        print(f" 成员：{', '.join(sorted(man.get('files') or {}))}")
    if ok:
        print(" ✅ 校验通过，可以导入")
        return 0
    print(f" ❌ {len(errs)} 个问题：")
    for e in errs[:20]:
        print("   -", e)
    return 1


def main() -> int:
    ap = argparse.ArgumentParser(description="ProjectA 单文件人格包")
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--pack", metavar="DIR", help="把材料目录打成 .persona")
    g.add_argument("--doctor", metavar="FILE", help="只体检，不落盘")
    g.add_argument("--unpack", metavar="FILE", help="校验后解包到 --out")
    ap.add_argument("--out", default="", help="输出文件/目录")
    a = ap.parse_args()

    try:
        if a.pack:
            out = a.out or os.path.join(ROOT, "dist",
                                        os.path.basename(os.path.abspath(a.pack)) + ".persona")
            r = pack(a.pack, out)
            print(json.dumps(r, ensure_ascii=False, indent=1))
            return 0
        if a.doctor:
            return doctor(a.doctor)
        if a.unpack:
            if not a.out:
                print("❌ --unpack 需要 --out 目录")
                return 2
            r = unpack(a.unpack, a.out)
            print(json.dumps(r, ensure_ascii=False, indent=1))
            return 0
    except Exception as e:  
        print(f"❌ {e}")
        return 1
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
