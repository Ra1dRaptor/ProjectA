# -*- coding: utf-8 -*-
"""以明确的源码、公开资源和公开模板生成标准候选包，不扫描工作区运行文件。"""
from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
from pathlib import Path
import re
import stat
import sys
import tempfile
import time
import tokenize
import zipfile

ROOT = Path(__file__).resolve().parent.parent
DIST = ROOT / "dist"
VERSION_FILE = ROOT / "VERSION.txt"
PREFIX = "ProjectA/"
MANIFEST = "MANIFEST.txt"
PROFILES = ("public_a", "public_b")
VERSION_RE = re.compile(r"[0-9]+\.[0-9]+\.[0-9]+")

ROOT_FILES = frozenset("""
install.py requirements-core.txt requirements.txt run_bridge.bat check_status.bat
hidden_launcher.vbs rollback.bat 安装音视频依赖.bat 启动控制台.bat 一键安装.bat 运行24小时浸泡.bat
""".split())
TOOLS_KEEP = frozenset("""
__init__.py supervisor.py update.py persona_compile.py build_profiles.py
persona_import.py persona_wizard.py import_corpus.py backup_db.py export_archive.py
weekly_archive.py reset_memory.py doc_extract.py memory_admin.py repair_dup_outbound.py
fetch_media_deps.py delivery_cli.py offline_pack.py migrate.py cleanup.py persona_pack.py
runlog.py canon_extract.py persona_v4_compile.py v4_migrate.py soak_log.py soak_v3.py
""".split())
BRIDGE_MODULES = {
    "bridge": """
__init__ agent agent_codex agent_dsh agent_router alert asr assess_hook attribution_review dailylog enrich history_policy
 audio_events brain bubbles budget business chat_memory claim_guard commands constants
 contacts docread episodes shared_memory fatigue group_memory groups growth guards humanize input_sender
 intent keymouse_switch linkexpand linkread llm local_ops loop media media_decode media_queue memory_digest memory_import memory_ledger
 metrics micro_adjust news outbound_guard paths persona persona_v4 persona_v4_judge
 persona_v4_scene persona_v4_store pricing privacy proactive quiet_window quoteparse reader
 relation_runtime reminders report research rounds self_memory semantic send_policy sender state_engine
 store strictbool style_guard taboo task_flow text_sanitize text_sim topics untrusted wb_task weather wechat_guard wechat_gate winsta ocr_win uia_title
""".split(),
    "bridge/delivery_kit": """
__init__ capacity compliance config_history crashhook db_repair diag doctor export industry
log_rotate migrations persona_pack retention selfheal system updater
""".split(),
    "bridge/persona_core": "__init__ alter assessor events relation story".split(),
    "bridge/web": "__init__ console delivery_api schema service_ctl".split(),
}
PUBLIC_PROFILE_FILES = frozenset({"persona.yaml", "bio.md", "audience.yaml",
                                  "build/system.default.friend.md", "build/system.default.roleplay.md",
                                  "build/chronicle/memories.yaml", "build/periods/_index.yaml"})
BINARY_FILES = frozenset({"models/yamnet/yamnet_3s.onnx"})
NOTICE_FILES = frozenset({"LICENSE", "THIRD_PARTY_NOTICES.md",
                          "licenses/Apache-2.0.txt",
                          "licenses/TensorFlow-Models-LICENSE.txt"})
SOURCE_FILES = (ROOT_FILES | BINARY_FILES | NOTICE_FILES | {
    "bridge/web/static/index.html", "bridge/delivery_kit/industries.yaml",
    "models/yamnet/class_map.txt", "persona/corpus_import_template.yaml",
} | {f"tools/{name}" for name in TOOLS_KEEP}
  | {f"{folder}/{mod}.py" for folder, modules in BRIDGE_MODULES.items() for mod in modules}
  | {f"persona/profiles/{profile}/{name}" for profile in PROFILES for name in PUBLIC_PROFILE_FILES})
PLACEHOLDERS = frozenset(f"{d}/.keep" for d in ("data", "logs", "inbox", "outbox", "archive"))
# 公开资产固定到明确的基线，拒绝把同路径的运行重编译结果或替换文件当作公开来源。
ASSET_SHA256 = dict(line.split() for line in """
bridge/delivery_kit/industries.yaml 8e84bec52df0c8997ae75b2aa35f928af2ce142c47383017760e9a10a566bac0
models/yamnet/class_map.txt 108826ee87f1c9ef2c907e73dadfb9444141fda2069f742b568bd3a93c71da1d
models/yamnet/yamnet_3s.onnx 47363761b27c34fe1f9da8177c40589e9714b422e129f3210be730338f8cf72c
persona/corpus_import_template.yaml 99718368d29bde1c7f0cb4ecc0a947f5287f163272d3d5c4aecf96aefba095cf
persona/persona.placeholder.yaml e156fcb3a183420028b95ef63e570b6515dd1fb5b59fcb58959003326f813d61
persona/profiles/public_a/audience.yaml 102ea2ae15baed9c51407909351384dfedc3c608e4c4d4ec83bb5e705a79271a
persona/profiles/public_a/bio.md caae45222284e086aa0ce658ba332c27efd689ac43bf0230dd3d15ebce83c5f8
persona/profiles/public_a/build/chronicle/memories.yaml c3c4fcafa2070943440029ccfd6455807e71696dce6772eb08dc1b185422d77f
persona/profiles/public_a/build/periods/_index.yaml 02c54dcc4bde3d86b817e37b4a31e0aba4b8f95159d182fb55b1613a4472e6ae
persona/profiles/public_a/build/system.default.friend.md 3532573ef56a3b456ec53895fa59e33a4b65acf71ea8cfe7abcd070955700c6f
persona/profiles/public_a/build/system.default.roleplay.md b61c9633682dbcda5aa42bd2bc69a091e35f630904d5b829495dc7f0d043816e
persona/profiles/public_a/persona.yaml d90bfa38da71237162490bb98e594e33d2116edfeab5dfd143a477dc8a44491f
persona/profiles/public_b/audience.yaml 102ea2ae15baed9c51407909351384dfedc3c608e4c4d4ec83bb5e705a79271a
persona/profiles/public_b/bio.md 6a87a0acbfc3cb5f03c442aee974f80ceaaa0b896a83f82e8e0aefa7e00438bd
persona/profiles/public_b/build/chronicle/memories.yaml a18a49870f5ef935beaf5166b1216d9280e9d1a0051afb88d12cee8b9c7b7fbc
persona/profiles/public_b/build/periods/_index.yaml 02c54dcc4bde3d86b817e37b4a31e0aba4b8f95159d182fb55b1613a4472e6ae
persona/profiles/public_b/build/system.default.friend.md 6e827271838f7a70440c2746eb6d71a2f4c20bcc10bb7be8b7913456f48fd583
persona/profiles/public_b/build/system.default.roleplay.md 0a0f5c6cd225b6eddc32f4df3e0ee793a2f5f78196a03111d860d55a23c6a5b4
persona/profiles/public_b/persona.yaml beb130f28c8f712517b9ae1fa84b6509109a2ff6267da79755dbe3877706b283
""".strip().splitlines())

AUX_DOCS = {
    f"docs/{name}": (ROOT / "docs" / name).read_text(encoding="utf-8")
    for name in (
        "快速上手.md", "故障码.md", "小批量测试说明.md", "安装指南.md",
        "故障排查.md", "已知限制.md", "隐私与试用说明.md",
    )
}

def read_version() -> str:
    return version_from_text(Path(VERSION_FILE).read_text(encoding="utf-8"))


def version_from_text(text: str) -> str:
    match = re.search(r"(?m)^version\s*=\s*([0-9]+\.[0-9]+\.[0-9]+)\s*$", text)
    if match is None:
        raise ValueError("版本字段不存在或不合法")
    return match[1]


def document_templates(version: str) -> dict[str, str]:
    return {f"docs/{name}_v{version}.md": f"docs/release_{template}.template.md"
            for name, template in (("使用手册", "manual"), ("人格创建指南", "guide"), ("更新说明", "notes"))}


def member_names(version: str) -> frozenset[str]:
    if VERSION_RE.fullmatch(version) is None:
        raise ValueError("版本号不合法")
    return (SOURCE_FILES | PLACEHOLDERS | document_templates(version).keys() | AUX_DOCS.keys()
            | {"VERSION.txt", "config.yaml", "README_部署说明.txt", MANIFEST,
               "persona/persona.yaml", "persona/input/persona.yaml"})


def should_skip(rel: str, name: str, version: str = "") -> bool:
    """仅匹配声明的发行成员名；并不授权从同名运行文件读取。"""
    return rel.replace("\\", "/") not in member_names(version or read_version())


def _read_source(root: Path, rel: str) -> bytes:
    p = root / rel
    base = root.resolve(strict=True)
    # 不跟随符号链接、目录联接或重解析点进入其他来源。
    for part in (p, *p.parents):
        if part == root:
            break
        st = part.lstat()
        if stat.S_ISLNK(st.st_mode) or getattr(st, "st_file_attributes", 0) & 0x400:
            raise ValueError(f"发行来源不是普通路径：{rel}")
    if not p.is_file() or p.resolve(strict=True) != base / rel:
        raise ValueError(f"发行来源不是普通文件：{rel}")
    data = p.read_bytes()
    if rel in ASSET_SHA256 and hashlib.sha256(data).hexdigest() != ASSET_SHA256[rel]:
        raise ValueError(f"公开资产与已登记基线不一致：{rel}")
    return data


def parse_release_config(data: bytes):
    import yaml

    class UniqueLoader(yaml.SafeLoader):
        def construct_mapping(self, node, deep=False):
            seen = set()
            for raw_key, _ in node.value:
                key = self.construct_object(raw_key, deep=deep)
                if not isinstance(key, str) or key in seen:
                    raise ValueError("公开配置中存在非字符串键或重复键")
                seen.add(key)
            return super().construct_mapping(node, deep=deep)

    cfg = yaml.load(data, Loader=UniqueLoader)
    if not isinstance(cfg, dict):
        raise ValueError("公开配置不是 YAML 映射")
    return cfg


def release_config(root: Path) -> bytes:
    data = _read_source(root, "docs/release_config.template.yaml")
    try:
        parse_release_config(data)
    except ImportError as exc:
        raise ValueError("发行配置校验需要已安装的 PyYAML") from exc
    except Exception as exc:
        raise ValueError(f"公开配置解析失败（{type(exc).__name__}）") from exc
    # 用解析器验证实际数据，直接分发模板原字节：引号、#、转义及块标量均不重写。
    return data


def _sanitize_config_text(_s: str) -> str:
    """历史重建工具的旧入口；运行配置不构成发行来源。"""
    return release_config(Path(ROOT)).decode("utf-8")


def _source_payload(root: Path, rel: str) -> bytes:
    data = _read_source(root, rel)
    if rel.endswith(".py"):
        # 不分发源码中的行注释；保留声明编码、行数和 Python 字符串原值。
        text = data.decode("utf-8-sig")
        lines = text.splitlines(keepends=True)
        for tok in tokenize.generate_tokens(io.StringIO(text).readline):
            if tok.type != tokenize.COMMENT:
                continue
            i, c = tok.start
            if i <= 2 and (re.match(r"#.*coding[:=]", tok.string) or tok.string.startswith("#!")):
                continue
            lines[i - 1] = lines[i - 1][:c] + lines[i - 1][tok.end[1]:]
        return "".join(lines).encode("utf-8")
    return data


def release_payloads(root: Path, version: str) -> dict[str, bytes]:
    names = member_names(version)
    version_data = _read_source(root, "VERSION.txt")
    if version_from_text(version_data.decode("utf-8")) != version:
        raise ValueError("候选版本与源码版本不一致")
    payloads = {rel: _source_payload(root, rel) for rel in sorted(SOURCE_FILES)}
    payloads.update({rel: b"" for rel in PLACEHOLDERS})
    payloads.update({rel: text.encode("utf-8") for rel, text in AUX_DOCS.items()})
    for rel, template in document_templates(version).items():
        text = _read_source(root, template).decode("utf-8")
        if "@VERSION@" not in text:
            raise ValueError(f"公开文档缺少版本占位：{template}")
        payloads[rel] = text.replace("@VERSION@", f"v{version}").encode("utf-8")
    payloads["VERSION.txt"] = version_data
    payloads["config.yaml"] = release_config(root)
    payloads["persona/persona.yaml"] = payloads["persona/input/persona.yaml"] = _read_source(
        root, "persona/persona.placeholder.yaml")
    payloads["README_部署说明.txt"] = (
        f"ProjectA v{version} 候选包\n"
        "先运行 python install.py --check 检查平台、依赖和配置。\n"
        "首次安装运行 python install.py；默认无需 Agent，且不真实发送。\n"
        f"详细步骤：docs/使用手册_v{version}.md；许可与第三方声明见 LICENSE / THIRD_PARTY_NOTICES.md / licenses/。\n"
    ).encode("utf-8")
    if payloads.keys() != names - {MANIFEST}:
        raise ValueError("发行来源映射不完整")
    return payloads


def _archive_info(name: str) -> zipfile.ZipInfo:
    # 固定成员元数据，使同一输入在任意时间/目录重建得到相同 ZIP 摘要。
    info = zipfile.ZipInfo(name, date_time=(1980, 1, 1, 0, 0, 0))
    info.compress_type = zipfile.ZIP_DEFLATED
    info.external_attr = 0o600 << 16
    return info


def write_archive(destination, payloads: dict[str, bytes], version: str, kind: str) -> int:
    index = {PREFIX + rel: hashlib.sha256(data).hexdigest() for rel, data in sorted(payloads.items())}
    manifest = json.dumps({"version": version, "kind": kind, "files": len(index) + 1,
                           "sha256": index}, ensure_ascii=False, indent=2) + "\n"
    with zipfile.ZipFile(destination, "w", zipfile.ZIP_DEFLATED) as z:
        for rel, data in sorted(payloads.items()):
            z.writestr(_archive_info(PREFIX + rel), data)
        z.writestr(_archive_info(PREFIX + MANIFEST), manifest.encode("utf-8"))
    return len(index) + 1


def verify_zip(path, *, root: Path | None = None, version: str | None = None,
               kind: str = "standard") -> list[str]:
    if __package__:
        from .selfcheck_v4_delivery import inspect_archive
    else:
        from selfcheck_v4_delivery import inspect_archive
    root = Path(ROOT if root is None else root)
    try:
        version = version or version_from_text(_read_source(root, "VERSION.txt").decode("utf-8"))
        return inspect_archive(path, root, version, kind)
    except (OSError, ValueError) as exc:
        return [f"不能验证发行来源：{type(exc).__name__}"]


def verified_candidate(out: Path, root: Path, version: str, kind: str) -> int:
    payloads = release_payloads(root, version)
    with tempfile.TemporaryDirectory(prefix="projecta-candidate-", dir=out.parent) as tmp:
        candidate = Path(tmp) / out.name
        files = write_archive(candidate, payloads, version, kind)
        failures = verify_zip(candidate, root=root, version=version, kind=kind)
        if failures:
            raise ValueError("候选包未通过独立门禁：\n" + "\n".join(failures))
        if out.exists() or out.with_suffix(".zip.sha256").exists():
            raise FileExistsError("同名候选件已存在，不能覆盖")
        digest = hashlib.sha256()
        with candidate.open("rb") as f:
            for chunk in iter(lambda: f.read(1024 * 1024), b""):
                digest.update(chunk)
        sidecar = candidate.with_suffix(".zip.sha256")
        sidecar.write_text(f"{digest.hexdigest()} *{out.name}\n", encoding="utf-8")
        final_sidecar = out.with_suffix(".zip.sha256")
        os.rename(sidecar, final_sidecar)
        try:
            os.rename(candidate, out)
        except OSError:
            final_sidecar.unlink()
            raise
    return files



def _docs_freshness_gate(version: str) -> tuple[bool, str]:
    """文档门禁：CHANGELOG 必须记录当前版本，HANDOFF 必须晚于上一个包。

    为什么需要这条：2026-12-01 之后连出 20 个版本（6.5.19 → 6.7.3），
    HANDOFF 与 CHANGELOG 都没更新。结果换模型接手时只能看到版本号，
    不知道这 20 个版本改了什么——这就是进度丢失的直接原因。
    """
    changelog = ROOT / "CHANGELOG.md"
    handoff = ROOT / "HANDOFF.md"
    problems = []

    if not changelog.exists():
        problems.append("CHANGELOG.md 不存在")
    else:
        text = changelog.read_text(encoding="utf-8", errors="ignore")
        if version not in text:
            problems.append("CHANGELOG.md 未记录当前版本 " + version)

    if not handoff.exists():
        problems.append("HANDOFF.md 不存在")

    zips = sorted(DIST.glob("*.zip"), key=lambda x: x.stat().st_mtime)
    if zips and handoff.exists():
        last = zips[-1].stat().st_mtime
        if handoff.stat().st_mtime < last:
            fmt = "%Y-%m-%d %H:%M"
            problems.append(
                "HANDOFF.md 早于上一个包（"
                + time.strftime(fmt, time.localtime(handoff.stat().st_mtime))
                + " < "
                + time.strftime(fmt, time.localtime(last))
                + "）"
            )

    if problems:
        return False, "；".join(problems)
    return True, "文档已更新到 " + version


def build(version: str) -> str:
    DIST.mkdir(exist_ok=True)
    out = DIST / f"ProjectA_v{version}_{time.strftime('%Y%m%d')}.zip"
    files = verified_candidate(out, Path(ROOT), version, "standard")
    print(f"标准候选包：{out.name}（{files} 项）；仅通过 ZIP 门禁，未完成放行复验。")
    return str(out)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--list", action="store_true", help="列出现有候选件")
    ap.add_argument("--skip-docs-gate", action="store_true",
                    help="跳过文档门禁（仅限紧急回滚包；正常发版不得使用）")
    args = ap.parse_args()
    if args.list:
        for p in sorted(DIST.glob("*.zip")):
            print(p.name)
        return 0
    try:
        # 候选包门禁不使用历史 ZIP 代替本次检验。
        if __package__:
            from .selfcheck_v4_delivery import _scanner_selftest
        else:
            from selfcheck_v4_delivery import _scanner_selftest
        if not _scanner_selftest():
            raise ValueError("发行门禁阴性对照失败")
        if not args.skip_docs_gate:
            ok_docs, msg_docs = _docs_freshness_gate(read_version())
            print("文档门禁：" + msg_docs)
            if not ok_docs:
                raise ValueError("文档门禁未过：" + msg_docs)
        print("阶段：只生成可复验候选件；未运行全量回归或干净机器实机验收。")
        build(read_version())
    except OSError as exc:
        print(f"发行候选包生成失败（{type(exc).__name__}）", file=sys.stderr)
        return 1
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
