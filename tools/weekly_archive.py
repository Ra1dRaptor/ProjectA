# -*- coding: utf-8 -*-
"""tools/weekly_archive.py — 每周自动归档（v3.0.3 / 批次 3 第 5 项）

做什么（一次跑完，产出可直接拿走的目录）：
    1. 用 SQLite 备份 API 拷一份数据库快照（服务在跑也安全）；
    2. 调用 export_archive 导出人类可读的聊天记录（Markdown）；
    3. 写 manifest.json + SHA256.txt（含条数、大小、哈希）；
    4. 只保留最近 N 周（默认 8），更早的整目录删除。

为什么不用 db 文件直接复制：WAL 模式下直接 copy 可能拿到半写状态；备份 API 有一致性保证。

★ F-121：内容先写暂存目录，全部成功后才原子替换最终周目录。备份失败或
  中途异常只清理暂存，不在最终路径留下残缺目录；重跑也不会复用旧文件。

用法：
    python tools/weekly_archive.py                  # 归档当前周
    python tools/weekly_archive.py --keep 12        # 保留 12 周
    python tools/weekly_archive.py --out D:\\bak     # 指定根目录（自检用）
    python tools/weekly_archive.py --dry-run
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
from datetime import datetime

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.stdout.reconfigure(encoding="utf-8", errors="replace")

WEEK_RE = re.compile(r"^\d{4}-W\d{2}$")


def _sha(p: str) -> str:
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _week_tag(ts: float | None = None) -> str:
    d = datetime.fromtimestamp(ts or time.time()).isocalendar()
    return f"{d[0]}-W{d[1]:02d}"


def _counts(db: str) -> dict:
    out = {}
    conn = None
    try:
        conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
        for t in ("messages", "episodes", "memory_snapshots", "audit"):
            try:
                out[t] = int(conn.execute(f"SELECT count(*) FROM {t}").fetchone()[0])
            except Exception:  
                out[t] = -1
    except Exception as e:  
        out["error"] = repr(e)
    finally:
        if conn is not None:
            conn.close()
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--keep", type=int, default=8, help="保留最近 N 周（默认 8）")
    ap.add_argument("--out", default=os.path.join(ROOT, "archive", "weekly"))
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()

    src = os.path.join(ROOT, "data", "bridge.db")
    if not os.path.exists(src):
        print(f"❌ 源库不存在：{src}")
        return 1
    tag = _week_tag()
    final = os.path.join(a.out, tag)
    print(f"归档周：{tag}\n输出：{final}")
    if a.dry_run:
        return 0
    os.makedirs(a.out, exist_ok=True)
    staging = tempfile.mkdtemp(prefix=".staging_" + tag + "_", dir=a.out)
    out = staging
    committed = False
    try:
        
        dst_db = os.path.join(out, "bridge.db")
        try:
            s = sqlite3.connect(f"file:{src}?mode=ro", uri=True)
            d = sqlite3.connect(dst_db)
            try:
                with d:
                    s.backup(d)
            finally:
                d.close()
                s.close()
            
            try:
                
                _jc = sqlite3.connect(dst_db)
                try:
                    _jc.execute("PRAGMA journal_mode=DELETE").fetchall()
                finally:
                    _jc.close()
            except Exception:  
                pass
        except Exception as e:  
            print(f"❌ 备份失败：{e!r}")
            return 2
        counts = _counts(dst_db)
        for ext in ("-wal", "-shm"):          
            fp = dst_db + ext
            if os.path.exists(fp):
                try:
                    os.remove(fp)
                except OSError:
                    pass

        
        chat_md = ""
        before_md = {f: os.path.getmtime(os.path.join(out, f))
                     for f in os.listdir(out) if f.endswith(".md")}
        try:
            r = subprocess.run([sys.executable, os.path.join(ROOT, "tools", "export_archive.py"),
                                "--format", "md", "--out", out, "--db", dst_db],
                               capture_output=True, text=True, encoding="utf-8",
                               errors="replace", timeout=600, cwd=ROOT)
            if r.returncode == 0:
                cand = [f for f in os.listdir(out) if f.endswith(".md")
                        and os.path.getmtime(os.path.join(out, f)) > before_md.get(f, -1)]
                cand.sort(key=lambda f: os.path.getmtime(os.path.join(out, f)), reverse=True)
                chat_md = cand[0] if cand else ""
                print(f"聊天记录：{chat_md or '(无)'}")
            else:
                print(f"⚠️ 导出聊天记录失败：{(r.stderr or '')[-160:]}")
        except Exception as e:  
            print(f"⚠️ 导出聊天记录异常：{e!r}")

        
        files = []
        for name in ["bridge.db"] + ([chat_md] if chat_md else []):
            p = os.path.join(out, name)
            if os.path.isfile(p):
                files.append({"name": name, "size": os.path.getsize(p), "sha256": _sha(p)})
        manifest = {"week": tag, "generated": datetime.now().isoformat(timespec="seconds"),
                    "counts": counts, "files": files}
        with open(os.path.join(out, "manifest.json"), "w", encoding="utf-8") as f:
            json.dump(manifest, f, ensure_ascii=False, indent=2)
        with open(os.path.join(out, "SHA256.txt"), "w", encoding="utf-8") as f:
            for x in files:
                f.write(f"{x['sha256']}  {x['name']}\n")
        committed = True
    finally:
        if not committed:
            shutil.rmtree(staging, ignore_errors=True)
            print(f"已清理未完成暂存：{staging}")
        else:
            try:
                if os.path.isdir(final):
                    bak = final + ".prev-" + time.strftime("%Y%m%d_%H%M%S")
                    os.replace(final, bak)
                    print(f"旧归档已保留：{bak}")
                os.replace(staging, final)
            except OSError as e:  
                print(f"❌ 提交归档失败：{e!r}")
                shutil.rmtree(staging, ignore_errors=True)
                return 2

    
    weeks = sorted(d for d in os.listdir(a.out)
                   if WEEK_RE.match(d) and os.path.isdir(os.path.join(a.out, d)))
    
    keep_n = max(0, int(a.keep))
    drop = weeks[:len(weeks) - keep_n] if keep_n > 0 else list(weeks)
    for d in drop:
        shutil.rmtree(os.path.join(a.out, d), ignore_errors=True)
        print(f"清理旧归档：{d}")

    print(f"✅ 完成：{len(files)} 个文件 / 消息 {counts.get('messages', '?')} 条 / 保留 {min(len(weeks) - len(drop), keep_n)} 周")
    return 0


if __name__ == "__main__":
    sys.exit(main())
