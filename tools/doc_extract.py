# -*- coding: utf-8 -*-
"""tools/doc_extract.py — 文档文本抽取命令行（给外部 agent CLI 的 Bash 通道用）

背景（2026-10-20 实锤）：
  WorkBuddy CLI 的 Read 工具对 .docx/.pdf 直接拒绝：
  `Cannot display content of binary file: ...`
  而项目自己的 bridge.docread 支持 docx（标准库）/ pdf（pypdf）/ 纯文本。
  本脚本把 docread 包成一条命令，供 agent 任务通过 Bash 调用：

      python tools/doc_extract.py "C:\\path\\to\\file.docx" [--max-chars 6000]

约定：
  · 成功 → stdout 输出正文（可能带"…(已截断)"尾巴），退出码 0
  · 失败 → stderr 输出原因，退出码 1
  · PDF 依赖 pypdf：当前解释器缺包时，自动改用 data/python_exe.txt 记录的
    项目 venv 解释器重跑（PATH 里的系统 python 一般没有 pypdf）
"""
from __future__ import annotations

import os
import subprocess
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

USAGE = '用法: python tools/doc_extract.py "文件路径" [--max-chars 6000]'


def _venv_python() -> str | None:
    """从 data/python_exe.txt 读取项目 venv 解释器（存在才算数）。"""
    try:
        p = os.path.join(ROOT, "data", "python_exe.txt")
        with open(p, "r", encoding="utf-8", errors="replace") as f:
            exe = f.read().strip()
        return exe if exe and os.path.exists(exe) else None
    except Exception:  
        return None


def _needs_pypdf(path: str) -> bool:
    return os.path.splitext(path)[1].lower() == ".pdf"


def _has_pypdf() -> bool:
    try:
        import pypdf  
        return True
    except Exception:  
        return False


def main(argv: list[str]) -> int:
    if not argv or argv[0] in ("-h", "--help"):
        print(USAGE, file=sys.stderr)
        return 1

    path = argv[0]
    max_chars = 6000
    if "--max-chars" in argv:
        try:
            max_chars = int(argv[argv.index("--max-chars") + 1])
        except Exception:  
            print("--max-chars 需要一个整数", file=sys.stderr)
            return 1

    if not os.path.exists(path):
        print(f"文件不存在: {path}", file=sys.stderr)
        return 1

    
    if _needs_pypdf(path) and not _has_pypdf() and not os.environ.get("_DOCEXTRACT_REEXEC"):
        alt = _venv_python()
        if alt and os.path.normcase(alt) != os.path.normcase(sys.executable):
            env = dict(os.environ)
            env["_DOCEXTRACT_REEXEC"] = "1"
            try:
                r = subprocess.run([alt, os.path.abspath(__file__), path,
                                    "--max-chars", str(max_chars)],
                                   capture_output=True, timeout=120, env=env)
            except Exception as e:  
                print(f"切换项目解释器失败: {e!r}", file=sys.stderr)
                return 1
            sys.stdout.write(r.stdout.decode("utf-8", "replace"))
            sys.stderr.write(r.stderr.decode("utf-8", "replace"))
            return r.returncode

    try:
        from bridge.docread import extract_text, is_known_doc
    except Exception as e:  
        print(f"加载 bridge.docread 失败: {e!r}", file=sys.stderr)
        return 1

    try:
        text = extract_text(path, max_chars=max_chars)
    except Exception as e:  
        print(f"抽取异常: {e!r}", file=sys.stderr)
        return 1

    if text:
        print(text)
        return 0

    ext = os.path.splitext(path)[1].lower()
    if is_known_doc(path):
        print(f"抽不出文字（{ext}）。可能原因：老式 .doc 格式 / 扫描版 PDF / 加密文档 / 缺 pypdf。"
              f"请如实告诉用户读不了这个文档，不要编造内容。", file=sys.stderr)
    else:
        print(f"不支持的文件类型（{ext or '无扩展名'}）。支持：.docx .pdf .txt .md .log .csv .json .yaml",
              file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
