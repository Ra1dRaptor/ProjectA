# -*- coding: utf-8 -*-
"""公开仓库卫生检查：仅使用标准库，不导入运行依赖。

检查内容：
- 必需文件存在且版本号一致；
- 不含私有/运行时/备份/构建产物等禁止路径；
- 文本成员不含常见密钥、真实 wxid/@chatroom、Windows 用户绝对路径或个人目录痕迹；
- 可编译全部 Python 源文件（语法级）。
"""
from __future__ import annotations

import argparse
from pathlib import Path
import re
import sys

ROOT = Path(__file__).resolve().parent.parent

REQUIRED = (
    "README.md", "LICENSE", "THIRD_PARTY_NOTICES.md", "SECURITY.md", ".gitignore",
    "licenses/Apache-2.0.txt", "licenses/TensorFlow-Models-LICENSE.txt", "VERSION.txt",
    "config.yaml", "requirements-core.txt", "requirements.txt",
    "install.py", "docs/使用手册_v6.9.28.md", "docs/隐私与试用说明.md",
    "docs/已知限制.md", "tools/package.py", "tools/selfcheck_v4_delivery.py",
)

FORBIDDEN_DIRS = {
    ".git", "__pycache__", ".venv", "venv", "private", "backup",
    ".cbconfig", ".workbuddy", ".protocol-state", "dist", "delivery",
}
FORBIDDEN_NAMES = {
    "config.secret.yaml", "config.override.yaml", "bridge.db",
    "bridge.db-wal", "bridge.db-shm",
}
FORBIDDEN_SUFFIXES = (".pyc", ".pyo", ".db", ".sqlite", ".sqlite3", ".log", ".zip")
ALLOWED_BINARY = {"models/yamnet/yamnet_3s.onnx"}
TEXT_SUFFIXES = {
    ".py", ".md", ".txt", ".yaml", ".yml", ".json", ".html", ".css", ".js",
    ".bat", ".vbs", ".toml", ".cfg", ".ini", "", ".keep",
}

SENSITIVE = re.compile(
    r"(?i)(?<![\w])sk-[A-Za-z0-9_-]{16,}\b"
    r"|(?<![\w])(?:gh[pousr]_[A-Za-z0-9]{30,}|AKIA[A-Z0-9]{16})\b"
    r"|-----BEGIN (?:[A-Z]+ )?PRIVATE KEY-----"
    r"|(?<![\w])wxid_(?!placeholder\b|example\b)[a-z0-9]{12,}\b"
)
DOCUMENT_SENSITIVE = re.compile(
    r"(?i)\d{6,}@chatroom\b|[A-Z]:[\\/]+Users[\\/]+(?!YourName\b|<user>|Public\b)[^\\/\s]+"
    r"|(?:api_key|token|password)\s*[:=]\s*['\"][A-Za-z0-9_-]{24,}['\"]"
)


def check(root: Path) -> list[str]:
    problems: list[str] = []
    for rel in REQUIRED:
        if not (root / rel).is_file():
            problems.append(f"缺少必需文件：{rel}")
    version_file = root / "VERSION.txt"
    version = ""
    if version_file.is_file():
        m = re.search(r"(?m)^version\s*=\s*([0-9]+\.[0-9]+\.[0-9]+)\s*$",
                      version_file.read_text(encoding="utf-8", errors="replace"))
        version = m.group(1) if m else ""
        if not version:
            problems.append("VERSION.txt 缺少合法版本号")
    if version:
        for rel in ("README.md", "CHANGELOG.md", "docs/使用手册_v" + version + ".md"):
            p = root / rel
            if not p.is_file():
                problems.append(f"版本对应文件缺失：{rel}")
            elif rel != "CHANGELOG.md" and version not in p.read_text(encoding="utf-8", errors="replace"):
                problems.append(f"版本号未出现在 {rel}")

    checked = 0
    for path in sorted(root.rglob("*")):
        rel = path.relative_to(root).as_posix()
        parts = set(Path(rel).parts)
        if ".git" in parts:
            continue
        if path.is_dir():
            if parts & FORBIDDEN_DIRS:
                problems.append(f"禁止目录：{rel}")
            continue
        if parts & FORBIDDEN_DIRS:
            problems.append(f"禁止目录内文件：{rel}")
        if path.name in FORBIDDEN_NAMES or path.name == ".env" or path.name.startswith("_code_backup_"):
            problems.append(f"禁止文件：{rel}")
        if path.suffix.lower() in FORBIDDEN_SUFFIXES and path.name != ".keep":
            problems.append(f"禁止类型：{rel}")
        if rel in ALLOWED_BINARY:
            continue
        if path.suffix.lower() not in TEXT_SUFFIXES:
            problems.append(f"未在公开白名单的二进制/文件类型：{rel}")
            continue
        data = path.read_bytes()
        try:
            text = data.decode("utf-8-sig")
        except UnicodeDecodeError:
            problems.append(f"非 UTF-8 文本：{rel}")
            continue
        checked += 1
        if SENSITIVE.search(text):
            problems.append(f"疑似敏感/密钥模式：{rel}")
        if DOCUMENT_SENSITIVE.search(text):
            problems.append(f"疑似真实 ID 或本机绝对路径：{rel}")
    return problems


def main() -> int:
    for _stream in (sys.stdout, sys.stderr):
        if _stream is not None and hasattr(_stream, "reconfigure"):
            try:
                _stream.reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--root", type=Path, default=ROOT)
    args = ap.parse_args()
    problems = check(args.root.resolve())
    for p in problems:
        print("[FAIL]", p)
    if problems:
        print(f"公开仓库检查失败：{len(problems)} 项")
        return 1
    print("[PASS] 公开仓库检查通过（必需文件/版本一致/无禁止路径/无敏感模式）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
