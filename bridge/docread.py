# -*- coding: utf-8 -*-
"""bridge.docread — 文档内容抽取（★ v2.3.1 P1-3「读文档功能」）

背景（审核报告 P1-3）：文件消息此前只有文件名+大小进上下文，PDF/DOCX/文本
内容对模型完全不可见——"发个文档你帮我看看"类请求无法完成。

本模块按扩展名把文档抽成纯文本（全部本地解析，无网络）：
  · 纯文本族：txt / md / csv / log / json / 代码 / 配置 ……（utf-8 → gbk 降级解码）
  · docx：zipfile + ElementTree 解析 word/document.xml（标准库，无第三方依赖）
  · pdf：pypdf（若环境已安装；未安装则如实返回 None，不编造）
  · 表格：xlsx（openpyxl）/ xls（xlrd）
  · 演示：pptx（python-pptx）
  · 压缩包：zip 内纯文本成员（不执行、防 zip 炸弹）
  · 老式 doc：优先 antiword（未安装则返回 None）

安全与资源约束：
  · 文件 >10MB 不读（防大文件拖垮内存）；
  · 抽取文本截断到 max_chars（默认 4000，config media.doc_max_chars），
    截断时尾部带「…(已截断)」标记，绝不静默吞掉后半篇的知情权；
  · 任何异常都返回 None，绝不抛出打断聊天主流程。
"""
from __future__ import annotations

import logging
import os
import re
import shutil
import subprocess
import zipfile
import xml.etree.ElementTree as ET

LOG = logging.getLogger("docread")

MAX_BYTES = 10 * 1024 * 1024          
TRUNCATE_MARK = "…(已截断)"


PLAIN_EXTS = {
    ".txt", ".md", ".markdown", ".csv", ".tsv", ".log", ".json", ".jsonl",
    ".py", ".js", ".ts", ".jsx", ".tsx", ".java", ".c", ".cpp", ".h", ".cs",
    ".go", ".rs", ".sh", ".bat", ".ps1", ".sql", ".html", ".htm", ".xml",
    ".yaml", ".yml", ".ini", ".cfg", ".conf", ".toml", ".env", ".srt", ".vtt",
}


KNOWN_DOC_EXTS = PLAIN_EXTS | {".docx", ".pdf", ".doc", ".xls", ".xlsx", ".pptx", ".zip"}

_W_NS = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"


def _decode_bytes(raw: bytes) -> str:
    """utf-8 优先，gbk 兜底，errors=replace 保证不抛。"""
    for enc in ("utf-8", "gbk"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", "replace")


def _read_plain(path: str) -> str | None:
    with open(path, "rb") as f:
        raw = f.read(MAX_BYTES + 1)
    if len(raw) > MAX_BYTES:
        return _decode_bytes(raw[:MAX_BYTES])
    text = _decode_bytes(raw)
    
    ctrl = sum(1 for ch in text[:2000] if ord(ch) < 9 or 13 < ord(ch) < 32)
    if ctrl > len(text[:2000]) * 0.1:
        return None
    return text


def _read_docx(path: str) -> str | None:
    """docx = zip 包；正文在 word/document.xml，按 <w:p> 段落拼文本。"""
    try:
        with zipfile.ZipFile(path) as z:
            
            info = z.getinfo("word/document.xml")
            if int(getattr(info, "file_size", 0) or 0) > MAX_BYTES * 8:
                LOG.warning("docx 解压体积过大，拒绝读取：%s", path)
                return None
            xml_bytes = z.read("word/document.xml")
    except (KeyError, zipfile.BadZipFile, OSError) as e:
        LOG.debug("docx 读取失败 %s: %r", path, e)
        return None
    try:
        root = ET.fromstring(xml_bytes)
    except ET.ParseError as e:
        LOG.debug("docx XML 解析失败 %s: %r", path, e)
        return None
    paras: list[str] = []
    for p in root.iter(f"{_W_NS}p"):
        runs = [t.text or "" for t in p.iter(f"{_W_NS}t")]
        line = "".join(runs).strip()
        if line:
            paras.append(line)
    return "\n".join(paras)


def _read_pdf(path: str) -> str | None:
    """PDF：依赖 pypdf（纯 Python）。环境未安装时如实返回 None。"""
    try:
        from pypdf import PdfReader  
    except ImportError:
        LOG.info("PDF 读取需要 pypdf（本环境未安装），跳过内容抽取")
        return None
    try:
        reader = PdfReader(path)
        pages: list[str] = []
        total = 0
        for page in reader.pages:
            try:
                t = page.extract_text() or ""
            except Exception:  
                t = ""
            pages.append(t)
            total += len(t)
            if total > MAX_BYTES:
                break
        return "\n".join(pages)
    except Exception as e:  
        LOG.debug("pdf 解析失败 %s: %r", path, e)
        return None



def _read_xlsx(path: str) -> str | None:
    try:
        from openpyxl import load_workbook  
    except ImportError:
        LOG.info("xlsx 读取需要 openpyxl（本环境未安装）")
        return None
    try:
        wb = load_workbook(path, read_only=True, data_only=True)
        lines: list[str] = []
        total = 0
        for ws in wb.worksheets:
            lines.append(f"[sheet] {ws.title}")
            for row in ws.iter_rows(values_only=True):
                vals = [str(v).strip() for v in row if v is not None and str(v).strip()]
                if vals:
                    line = " | ".join(vals)
                    lines.append(line)
                    total += len(line) + 1
                if total > MAX_BYTES:
                    break
            if total > MAX_BYTES:
                break
        try:
            wb.close()
        except Exception:  
            pass
        return "\n".join(lines) or None
    except Exception as e:  
        LOG.debug("xlsx 解析失败 %s: %r", path, e)
        return None


def _read_xls(path: str) -> str | None:
    try:
        import xlrd  
    except ImportError:
        LOG.info("xls 读取需要 xlrd（本环境未安装）")
        return None
    try:
        book = xlrd.open_workbook(path, on_demand=True)
        lines: list[str] = []
        total = 0
        for sh in book.sheets():
            lines.append(f"[sheet] {sh.name}")
            for r in range(min(sh.nrows, 5000)):
                vals = [str(sh.cell_value(r, c)).strip() for c in range(min(sh.ncols, 100))]
                vals = [v for v in vals if v]
                if vals:
                    line = " | ".join(vals)
                    lines.append(line)
                    total += len(line) + 1
                if total > MAX_BYTES:
                    break
        try:
            book.release_resources()
        except Exception:  
            pass
        return "\n".join(lines) or None
    except Exception as e:  
        LOG.debug("xls 解析失败 %s: %r", path, e)
        return None


def _read_pptx(path: str) -> str | None:
    try:
        from pptx import Presentation  
    except ImportError:
        LOG.info("pptx 读取需要 python-pptx（本环境未安装）")
        return None
    try:
        prs = Presentation(path)
        lines: list[str] = []
        total = 0
        for i, slide in enumerate(prs.slides, 1):
            lines.append(f"[slide {i}]")
            for shape in slide.shapes:
                if getattr(shape, "has_text_frame", False):
                    txt = (shape.text_frame.text or "").strip()
                    if txt:
                        lines.append(txt)
                        total += len(txt) + 1
                if getattr(shape, "has_table", False):
                    for row in shape.table.rows:
                        vals = [cell.text.strip() for cell in row.cells if cell.text.strip()]
                        if vals:
                            line = " | ".join(vals)
                            lines.append(line)
                            total += len(line) + 1
                if total > MAX_BYTES:
                    break
            try:
                notes = slide.notes_slide.notes_text_frame.text.strip()
                if notes:
                    lines.append(f"[notes] {notes}")
            except Exception:  
                pass
            if total > MAX_BYTES:
                break
        return "\n".join(lines) or None
    except Exception as e:  
        LOG.debug("pptx 解析失败 %s: %r", path, e)
        return None


def _read_zip(path: str) -> str | None:
    """只读取 zip 内的纯文本成员；防 zip 炸弹/不执行任何内容。"""
    try:
        with zipfile.ZipFile(path) as z:
            lines: list[str] = []
            total = 0
            for info in z.infolist()[:80]:
                if info.is_dir() or info.file_size > MAX_BYTES:
                    continue
                if info.flag_bits & 0x1:  
                    continue
                ext = os.path.splitext(info.filename)[1].lower()
                if ext not in PLAIN_EXTS:
                    continue
                try:
                    
                    
                    with z.open(info) as fh:
                        raw = fh.read(MAX_BYTES)
                except Exception:  
                    continue
                txt = _decode_bytes(raw).strip()
                if not txt:
                    continue
                block = f"[zip entry] {info.filename}\n{txt}"
                lines.append(block)
                total += len(block) + 1
                if total > MAX_BYTES:
                    break
            return "\n\n".join(lines) or None
    except Exception as e:  
        LOG.debug("zip 解析失败 %s: %r", path, e)
        return None


def _read_doc(path: str) -> str | None:
    """老式 .doc：优先 antiword（若系统安装），否则如实返回 None。"""
    antiword = shutil.which("antiword")
    if not antiword:
        LOG.info("老式 .doc 读取需要 antiword（本机未安装）")
        return None
    try:
        r = subprocess.run([antiword, path], capture_output=True, timeout=15)
        if r.returncode != 0:
            return None
        return _decode_bytes(r.stdout)
    except Exception as e:  
        LOG.debug("doc 解析失败 %s: %r", path, e)
        return None


def extract_text(path: str, max_chars: int = 4000) -> str | None:
    """按扩展名抽取文档文本。失败/不支持一律返回 None（绝不抛出）。

    返回内容已截断到 max_chars（截断带标记）。调用方把返回值并入媒体说明。
    """
    try:
        if not path or not os.path.isfile(path):
            return None
        try:
            size = os.path.getsize(path)
        except OSError:
            size = 0
        if size > MAX_BYTES:
            return None
        ext = os.path.splitext(path)[1].lower()
        text: str | None = None
        if ext in PLAIN_EXTS:
            text = _read_plain(path)
        elif ext == ".docx":
            text = _read_docx(path)
        elif ext == ".pdf":
            text = _read_pdf(path)
        elif ext == ".xlsx":
            text = _read_xlsx(path)
        elif ext == ".xls":
            text = _read_xls(path)
        elif ext == ".pptx":
            text = _read_pptx(path)
        elif ext == ".zip":
            text = _read_zip(path)
        elif ext == ".doc":
            text = _read_docx(path) or _read_doc(path)
        if not text or not text.strip():
            return None
        text = re.sub(r"\n{3,}", "\n\n", text).strip()
        if len(text) > max_chars:
            text = text[:max_chars].rstrip() + TRUNCATE_MARK
        return text
    except Exception as e:  
        LOG.warning("文档抽取异常 %s: %r", path, e)
        return None


def is_known_doc(path: str) -> bool:
    """是否为「本模块理论上支持」的文档格式（用于失败时给用户的提示口径）。"""
    return os.path.splitext(path or "")[1].lower() in KNOWN_DOC_EXTS


if __name__ == "__main__":
    """自检：纯文本/docx 抽取 + 截断标记（不依赖网络）。"""
    import sys
    import tempfile
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    ok = True
    with tempfile.TemporaryDirectory() as td:
        
        p1 = os.path.join(td, "a.txt")
        with open(p1, "w", encoding="utf-8") as f:
            f.write("第一行\n第二行\n" * 10)
        t1 = extract_text(p1, max_chars=4000)
        ok &= bool(t1 and "第二行" in t1)
        print(f"  [{'OK' if t1 else 'FAIL'}] txt 抽取")
        
        doc_xml = ('<?xml version="1.0"?><w:document '
                   'xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
                   '<w:body><w:p><w:r><w:t>测试段落一</w:t></w:r></w:p>'
                   '<w:p><w:r><w:t>测试段落二</w:t></w:r></w:p></w:body></w:document>')
        p2 = os.path.join(td, "b.docx")
        with zipfile.ZipFile(p2, "w") as z:
            z.writestr("word/document.xml", doc_xml)
        t2 = extract_text(p2)
        ok &= bool(t2 and "测试段落一" in t2 and "测试段落二" in t2)
        print(f"  [{'OK' if t2 else 'FAIL'}] docx 抽取: {t2!r}")
        
        p3 = os.path.join(td, "c.md")
        with open(p3, "w", encoding="utf-8") as f:
            f.write("字" * 9000)
        t3 = extract_text(p3, max_chars=100)
        ok &= bool(t3 and t3.endswith(TRUNCATE_MARK) and len(t3) <= 110)
        print(f"  [{'OK' if t3.endswith(TRUNCATE_MARK) else 'FAIL'}] 截断标记")
        
        p4 = os.path.join(td, "d.xlsx")
        with open(p4, "wb") as f:
            f.write(b"PK\x03\x04fake")
        t4 = extract_text(p4)
        ok &= t4 is None
        print(f"  [{'OK' if t4 is None else 'FAIL'}] 不支持格式返回 None")
        
        p5 = os.path.join(td, "e.txt")
        with open(p5, "wb") as f:
            f.write(bytes(range(256)) * 40)
        t5 = extract_text(p5)
        ok &= t5 is None
        print(f"  [{'OK' if t5 is None else 'FAIL'}] 二进制内容拒读")
    print("=" * 50)
    print("全部通过" if ok else "存在失败项")
    sys.exit(0 if ok else 1)
