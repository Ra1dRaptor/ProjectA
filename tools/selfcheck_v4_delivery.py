# -*- coding: utf-8 -*-
"""独立读回标准包和纯净包：成员、来源、敏感模式与必需入口。"""
from __future__ import annotations

import argparse
import hashlib
import io
import json
from pathlib import Path
import re
import stat
import tokenize
import zipfile

if __package__:
    from . import package as policy
else:
    import package as policy

ROOT = Path(__file__).resolve().parent.parent
ARCHIVE = ROOT.parent.parent / "项目归档/projects/projecta"
PREFIX = "ProjectA/"
REQUIRED_TEXT = {
    "bridge/sender.py": ("strip_chat_timestamps",),
    "bridge/rounds.py": ("persist_path",),
    "bridge/media.py": ("_local_media_by_md5",),
    "tools/persona_compile.py": ("aliases", "wx_display_name"),
    "bridge/brain.py": ("_fix_media_denial", "_is_repeat_line"),
}
# 附加扫描不预先列举个人称谓；来源对账也独立于扫描能否识别其语义。
SENSITIVE = re.compile(
    r"(?i)(?<![\w])sk-[A-Za-z0-9_-]{16,}\b"
    r"|(?<![\w])(?:gh[pousr]_[A-Za-z0-9]{30,}|AKIA[A-Z0-9]{16})\b"
    r"|-----BEGIN (?:[A-Z]+ )?PRIVATE KEY-----"
    r"|(?<![\w])wxid_(?!placeholder\b|example\b)[a-z0-9]{12,}\b"
    r"|(?:隐私|私人)(?:标记|哨兵)\s*[:：]\s*[^\s,。]+"
)
DOCUMENT_SENSITIVE = re.compile(
    r"(?i)\d{6,}@chatroom\b|[A-Z]:[\\/]+Users[\\/]+(?!YourName\b)[^\\/\s]+"
    r"|(?:api_key|token|password)\s*[:=]\s*[\x27\x22][A-Za-z0-9_-]{24,}"
)


def _trusted_read(root: Path, rel: str) -> bytes:
    root = root.resolve(strict=True)
    path = root / rel
    for depth in range(1, len(Path(rel).parts) + 1):
        piece = root.joinpath(*Path(rel).parts[:depth])
        if piece.is_symlink() or getattr(piece.lstat(), "st_file_attributes", 0) & 0x400:
            raise ValueError("来源不可链接到其他路径")
    if path.resolve(strict=True) != path or not path.is_file():
        raise ValueError("声明来源不可读")
    return path.read_bytes()


def _expected_source(root: Path, rel: str, version: str) -> bytes:
    if rel in policy.PLACEHOLDERS:
        return b""
    if rel in policy.AUX_DOCS:
        return policy.AUX_DOCS[rel].encode("utf-8")
    sources = {"config.yaml": "docs/release_config.template.yaml",
               "persona/persona.yaml": "persona/persona.placeholder.yaml",
               "persona/input/persona.yaml": "persona/persona.placeholder.yaml"}
    docs = policy.document_templates(version)
    if rel in docs:
        original = _trusted_read(root, docs[rel])
        if b"@VERSION@" not in original:
            raise ValueError("公开文档缺版本占位")
        return original.replace(b"@VERSION@", f"v{version}".encode("ascii"))
    if rel == "README_部署说明.txt":
        return (f"ProjectA v{version} 候选包\n"
                "先运行 python install.py --check 检查平台、依赖和配置。\n"
                "首次安装运行 python install.py；默认无需 Agent，且不真实发送。\n"
                f"详细步骤：docs/使用手册_v{version}.md；许可与第三方声明见 LICENSE / THIRD_PARTY_NOTICES.md / licenses/。\n").encode("utf-8")
    source = sources.get(rel, rel)
    raw = _trusted_read(root, source)
    if source in policy.ASSET_SHA256 and hashlib.sha256(raw).hexdigest() != policy.ASSET_SHA256[source]:
        raise ValueError("公开资产与已登记基线不一致")
    if not rel.endswith(".py"):
        return raw
    # 独立重建允许发布的 Python 字节，不调用打包器读取/净化函数。
    text = raw.decode("utf-8-sig")
    lines = text.splitlines(keepends=True)
    starts = [0]
    for line in lines:
        starts.append(starts[-1] + len(line))
    cuts = [(starts[r - 1] + c, starts[r - 1] + e) for t, s, (r, c), (_, e), _
            in tokenize.generate_tokens(io.StringIO(text).readline)
            if t == tokenize.COMMENT and not (r <= 2 and re.match(r"#(?:!|.*coding[:=])", s))]
    for start, end in reversed(cuts):
        text = text[:start] + text[end:]
    return text.encode("utf-8")


def _scan_privacy(z: zipfile.ZipFile, names: list[str], words=()) -> list[str]:
    """附加标记核对覆盖所有普通成员（含二进制），诊断不回显标记。"""
    markers = {w.encode(enc) for w in words if w for enc in ("utf-8", "utf-16-le", "utf-16-be")}
    bad = []
    for i, name in enumerate(names, 1):
        if name.endswith("/"):
            continue
        data = z.read(name)
        marked = any(m in data or m in name.encode("utf-8") for m in markers)
        text = data.decode("utf-8", "replace") if not marked else ""
        if (marked or SENSITIVE.search(name) or SENSITIVE.search(text)
                or (name.endswith((".md", ".txt", ".yaml", ".html", ".json")) and DOCUMENT_SENSITIVE.search(text))):
            bad.append(f"成员 #{i}（{name}）：敏感标记命中（不回显匹配值）")
    return bad


def _check_config(raw: bytes) -> bool:
    cfg = policy.parse_release_config(raw)
    w, p = cfg["wechat"], cfg["persona"]
    groups, sec, llm = w["groups"], cfg["security"], cfg["llm"]
    if not (all(w.get(k) == "" for k in ("target_wxid", "target_display", "send_name", "self_wxid"))
            and w["contacts"] == [] and groups["enabled"] is False and groups["allow"] == []
            and sec == {"confirm_phrase": ""} and all(llm.get(k) == "" for k in ("api_key", "base_url", "model"))
            and p["pack"] == "public" and p["input_dir"] == "persona/input"
            and p["default_profile"] == "public_a" and p["bindings"] == {"default": "public_a"}
            and set(p["profiles"]) == {"public_a", "public_b"}
            and w.get("send_channel") == "keymouse"
            and w.get("allow_memory_write") is False
            and cfg["sender"]["dry_run"] is True and cfg["agent"]["enabled"] is False
            and cfg["v4"]["include_private_archive"] is False and cfg["proactive"]["enabled"] is False
            and cfg["weather"] == {"enabled": False, "city": ""}
            and cfg["alerts"]["webhook_url"] == "" and cfg["update"]["enabled"] is False
            and isinstance(cfg.get("privacy"), dict)
            and cfg["privacy"].get("doc_version") == "2026-12-16"
            and cfg["privacy"].get("consent_version") == ""
            and cfg["privacy"].get("consent_at") == 0):
        return False
    for name in ("public_a", "public_b"):
        profile = p["profiles"][name]
        if (profile["input_dir"] != f"persona/profiles/{name}"
                or profile["build_dir"] != f"persona/profiles/{name}/build"):
            return False
    return True


def inspect_archive(path, root: Path, version: str, kind: str, *, markers=()) -> list[str]:
    """不提取 ZIP；对源快照做逐字节比对，不信任包内自报哈希。"""
    failures = []
    expected = {PREFIX + rel for rel in policy.member_names(version)}
    if kind not in {"standard", "pure"}:
        return ["无效的候选包种类"]
    hashes = {}
    try:
        with zipfile.ZipFile(path) as z:
            entries = z.infolist()
            names = [entry.filename for entry in entries]
            if len(names) != len(set(n.casefold() for n in names)):
                failures.append("ZIP 成员重名或大小写冲突")
            missing, extra = expected - set(names), set(names) - expected
            if missing or extra:
                failures.append(f"ZIP 成员白名单不匹配：缺少 {len(missing)}，额外 {len(extra)}")
            for index, entry in enumerate(entries, 1):
                name = entry.filename
                if (entry.orig_filename != name or entry.is_dir() or
                        stat.S_IFMT(entry.external_attr >> 16) not in (0, stat.S_IFREG) or entry.flag_bits & 1):
                    failures.append(f"成员 #{index}：非法成员类型或加密")
                    continue
                if name not in expected:
                    continue
                rel = name[len(PREFIX):]
                raw = z.read(entry)
                if rel == "MANIFEST.txt":
                    continue
                hashes[name] = hashlib.sha256(raw).hexdigest()
                if raw != _expected_source(root, rel, version):
                    failures.append(f"{rel}：内容不符声明来源")
                if rel == "config.yaml" and not _check_config(raw):
                    failures.append("config.yaml：公开配置结构不符合默认安全要求")
                if rel == "VERSION.txt" and policy.version_from_text(raw.decode("utf-8")) != version:
                    failures.append("VERSION.txt：版本不匹配")
                if rel in REQUIRED_TEXT and not all(s.encode() in raw for s in REQUIRED_TEXT[rel]):
                    failures.append(f"{rel}：缺少必要运行入口")
            failures.extend(_scan_privacy(z, names, markers))
            if PREFIX + "MANIFEST.txt" in names:
                index = json.loads(z.read(PREFIX + "MANIFEST.txt"))
                if index != {"kind": kind, "version": version, "files": len(hashes) + 1, "sha256": hashes}:
                    failures.append("MANIFEST.txt：种类、版本、数量或哈希不符")
    except (OSError, zipfile.BadZipFile, RuntimeError, TypeError, KeyError, ValueError, tokenize.TokenError) as exc:
        failures.append(f"无法完整校验 ZIP 或来源：{type(exc).__name__}")
    except Exception as exc:
        # YAML 的解析异常不回显落入样本的值。
        failures.append(f"校验解析失败：{type(exc).__name__}")
    return failures


def _scanner_selftest() -> bool:
    marker = "雾岬折纸灯_虚构对照_74CB"
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("ProjectA/config.yaml.bak_probe", f"隐私标记：{marker}\n")
        z.writestr("ProjectA/image.bin", b"\0\x03" + marker.encode("utf-16-le"))
        z.writestr("ProjectA/ok.txt", "公开示例\n")
    with zipfile.ZipFile(buf) as z:
        return (len(_scan_privacy(z, z.namelist())) == 1
                and len(_scan_privacy(z, z.namelist(), (marker,))) == 2)


def _find_current(root: Path, version: str, kind: str) -> Path | None:
    pattern = f"ProjectA_v{version}_" + ("pure.zip" if kind == "pure" else "[0-9]" * 8 + ".zip")
    parent = root / ("delivery/pure" if kind == "pure" else "dist")
    files = list(parent.glob(pattern))
    if root == ROOT:
        files.extend(ARCHIVE.glob(f"00_当前版本_v{version}/{pattern}"))
    return max(files, key=lambda p: p.stat().st_mtime) if files else None


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=ROOT, help="与候选包对应的源码快照")
    parser.add_argument("--standard", type=Path, help="标准候选包")
    parser.add_argument("--pure", type=Path, help="纯净候选包")
    parser.add_argument("--scanner-only", action="store_true", help="只跑扫描器阴性对照，不声明候选包通过")
    parser.add_argument("--marker", action="append", default=[], help="附加合成隐私标记，可重复；结果不回显标记")
    args = parser.parse_args()
    if not _scanner_selftest():
        print("[FAIL] ZIP 扫描器阴性对照")
        return 1
    if args.scanner_only:
        print("[OK] ZIP 扫描器阴性对照；未校验候选包")
        return 0
    failed = False
    try:
        version = policy.version_from_text(_trusted_read(args.root, "VERSION.txt").decode("utf-8"))
        for kind, supplied in (("standard", args.standard), ("pure", args.pure)):
            target = supplied or _find_current(args.root, version, kind)
            problems = (inspect_archive(target, args.root, version, kind, markers=args.marker)
                        if target else ["缺少当前版本候选包"])
            label = "标准包" if kind == "standard" else "纯净包"
            print(f"[{'FAIL' if problems else 'OK'}] {label} v{version}：成员、来源、敏感标记、哈希")
            for problem in problems:
                print("  -", problem)
            failed |= bool(problems)
    except (OSError, ValueError) as exc:
        print(f"[FAIL] 无法确定对应源码版本：{type(exc).__name__}")
        failed = True
    return int(failed)


if __name__ == "__main__":
    raise SystemExit(main())
