# -*- coding: utf-8 -*-
"""tools/update.py — 本地升级工具（安全地更新代码，保留你的配置与数据）

解决的问题：
  直接解压新版本包会**覆盖你的配置**（API Key、聊天对象、人设）。
  本工具只替换**代码与文档**，绝不动你的配置、数据、人格。

保护清单（永不被覆盖）：
    config.yaml / config.secret.yaml / config.override.yaml
    persona/            （你打磨的人设）
    data/               （聊天数据库、路径缓存、状态）
    logs/ archive/ inbox/ outbox/
    VERSION.txt 由本工具更新

用法：
    python tools/update.py --check                       查看将要变更的文件
    python tools/update.py --from dist/ProjectA_v1.3.0.zip     执行升级
    python tools/update.py --from <dir>                  也可以直接给解压后的目录
    python tools/update.py --rollback                    回滚到上一次升级前
"""
from __future__ import annotations

import argparse
import filecmp
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
import time
import zipfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


PROTECTED = (
    "config.yaml",
    "config.secret.yaml",
    "config.override.yaml",
    "persona/",
    "data/",
    "logs/",
    "archive/",
    "inbox/",
    "outbox/",
    "dist/",
    ".cbconfig/",
)



UPGRADE_PREFIXES = ("bridge/", "tools/", "docs/", "models/", "bin/", "licenses/")
UPGRADE_FILES = ("install.py", "一键安装.bat", "run_bridge.bat", "check_status.bat",
                 "启动控制台.bat", "hidden_launcher.vbs", "安装音视频依赖.bat",
                 "rollback.bat",  
                 "运行24小时浸泡.bat", "requirements-core.txt", "requirements.txt", "CHANGELOG.md", "VERSION.txt",
                 "LICENSE", "THIRD_PARTY_NOTICES.md")


def _is_protected(rel: str) -> bool:
    r = rel.replace("\\", "/")
    return any(r == p.rstrip("/") or r.startswith(p) for p in PROTECTED)


def _should_upgrade(rel: str) -> bool:
    r = rel.replace("\\", "/")
    if any(not part or part in {'.', '..'} or part.endswith((' ', '.')) or ':' in part
           for part in r.split('/')) or _is_protected(r):
        return False
    if r in UPGRADE_FILES:
        return True
    return any(r.startswith(p) for p in UPGRADE_PREFIXES)






assert _should_upgrade("rollback.bat"), "rollback.bat 必须在升级白名单 UPGRADE_FILES 中"



def _read_version(src_dir: str) -> str:
    try:
        import re
        with open(os.path.join(src_dir, "VERSION.txt"), encoding="utf-8") as f:
            m = re.search(r"version\s*=\s*([0-9.]+)", f.read())
            return m.group(1) if m else "?"
    except Exception:  
        return "?"


def _local_version() -> str:
    return _read_version(ROOT)


def prepare_source(source: str, workdir: str, expected_sha: str | None = None) -> str:
    """把来源（zip 或目录）准备成一个可用的目录，返回其路径。

    CO-R9-008：ZIP 升级必须从可信发布清单核对 SHA-256（同名 .sha256 或 --sha256）；
    缺失、空值、格式错误或摘要不符一律拒绝，不进入解包/写入阶段。
    """
    if os.path.isdir(source):
        if os.path.isdir(os.path.join(source, "bridge")):
            return source
        inner = os.path.join(source, "ProjectA")
        if os.path.isdir(os.path.join(inner, "bridge")):
            return inner
        return source
    if not os.path.isfile(source):
        raise SystemExit(f"找不到来源：{source}")
    import hashlib
    import re as _re
    want = str(expected_sha or "").strip().lower()
    side = source + ".sha256"
    if not want and os.path.exists(side):
        try:
            parts = open(side, encoding="utf-8").read().split()
        except OSError:
            parts = []
        want = str(parts[0] if parts else "").strip().lower()
    if not _re.fullmatch(r"[0-9a-f]{64}", want):
        raise SystemExit("缺少有效的 SHA-256 校验值（同名 .sha256 或 --sha256），拒绝升级")
    got = hashlib.sha256(open(source, "rb").read()).hexdigest()
    if got != want:
        raise SystemExit(f"包哈希不符，拒绝升级：\n  期望 {want}\n  实际 {got}")
    print(f"  SHA-256 校验通过：{got}")
    os.makedirs(workdir, exist_ok=True)
    root = os.path.abspath(workdir)
    with zipfile.ZipFile(source) as z:
        for info in z.infolist():
            if info.is_dir():
                continue
            target = os.path.abspath(os.path.join(root, info.filename))
            if os.path.commonpath([root, target]) != root:
                raise SystemExit(f"包内路径越界，拒绝升级：{info.filename}")
            os.makedirs(os.path.dirname(target), exist_ok=True)
            with z.open(info) as srcf, open(target, "wb") as dstf:
                shutil.copyfileobj(srcf, dstf)
    inner = os.path.join(workdir, "ProjectA")
    return inner if os.path.isdir(inner) else workdir


def collect(src_dir: str) -> list[str]:
    out: list[str] = []
    for base, dirs, files in os.walk(src_dir):
        dirs[:] = [d for d in dirs if d != "__pycache__"]
        for fn in files:
            full = os.path.join(base, fn)
            rel = os.path.relpath(full, src_dir)
            if _should_upgrade(rel):
                out.append(rel.replace("\\", "/"))
    return sorted(out)


def _assert_in_root(root: str, rel: str) -> None:
    """升级清单里的相对路径必须仍在 ROOT 内（防构造包穿出目录）。"""
    root_real = os.path.realpath(root)
    target = os.path.realpath(os.path.join(root, rel))
    if target != root_real and not target.startswith(root_real + os.sep):
        raise RuntimeError(f"升级目标越界，拒绝写入：{rel}")


class RecoveryError(RuntimeError):
    """提交和恢复均未完成，调用方必须保留暂存目录。"""


def copy_verified(source: Path, target: Path) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(source, target)
    filecmp.clear_cache()
    if not filecmp.cmp(source, target, shallow=False):
        raise OSError(f"暂存副本校验失败：{target.name}")


def commit_staged(changes: list[tuple[Path | None, Path, Path]]) -> None:
    """按给定顺序发布已暂存的文件或目录；第三列是可恢复前像。"""
    plans = []
    for staged, target, saved in changes:
        exists = target.exists()
        if target.is_symlink() or (exists and getattr(target.lstat(), "st_file_attributes", 0) & 0x400):
            raise OSError(f"目标不能是链接：{target}")
        directory = target.is_dir()
        if exists and not directory and not target.is_file():
            raise OSError(f"目标不是普通文件或目录：{target}")
        if exists and (staged is None and directory or staged is not None and staged.is_dir() != directory):
            raise OSError(f"目标类型与提交不符：{target}")
        saved.parent.mkdir(parents=True, exist_ok=True)
        if saved.exists():
            raise OSError(f"前像位置已存在：{saved}")
        if exists and not directory:
            copy_verified(target, saved)
        plans.append((staged, target, saved, exists, directory))

    attempted = []
    created = []
    try:
        for staged, target, saved, exists, directory in plans:
            missing = []
            for parent in target.parents:
                if parent.exists():
                    break
                missing.append(parent)
            for parent in reversed(missing):
                parent.mkdir()
                created.append(parent)
            attempted.append((target, saved, exists, directory))
            if directory:
                os.replace(target, saved)
            if staged is not None:
                os.replace(staged, target)
            elif exists:
                target.unlink()
    except BaseException as exc:
        failures = []
        for target, saved, exists, directory in reversed(attempted):
            try:
                if directory and saved.exists():
                    if target.exists():
                        os.replace(target, saved.with_name(saved.name + '.rejected'))
                    os.replace(saved, target)
                elif exists and not directory:
                    os.replace(saved, target)
                elif not exists and target.is_dir():
                    os.replace(target, saved.with_name(saved.name + '.rejected'))
                elif not exists:
                    target.unlink(missing_ok=True)
            except OSError as err:
                failures.append(f"{target}：{err}（前像：{saved}）")
        for parent in reversed(created):
            try:
                parent.rmdir()
            except OSError as err:
                failures.append(f"{parent}：{err}")
        if failures:
            raise RecoveryError("恢复失败：" + "；".join(failures)) from exc
        raise


def apply_with_rollback(files: list[str], src: str, backup: str, root: str, *,
                        remove=(), manifest: bytes | None = None, record: bool = False,
                        remove_manifest: bool = False, consume: Path | None = None) -> int:
    """先在目标盘写完整副本，清单和删除亦参与事务，VERSION.txt 最后发布。"""
    incoming, removed = set(files), set(remove) - set(files)
    rels = incoming | removed
    if any(not _should_upgrade(rel) for rel in rels):
        raise ValueError("清单包含不可更新路径")
    for rel in rels:
        _assert_in_root(root, rel)
        if rel in incoming:
            _assert_in_root(src, rel)
    work = Path(tempfile.mkdtemp(prefix=".update-stage-", dir=root))
    retained = False
    try:
        changes = []
        manifest_rels = {"data/installed_files.json"} if manifest is not None or remove_manifest else set()
        for rel in sorted(rels | manifest_rels,
                          key=lambda rel: (rel == "VERSION.txt", rel == "data/installed_files.json", rel)):
            staged = work / rel
            if rel == "data/installed_files.json":
                _assert_in_root(root, rel)
                if manifest is None:
                    staged = None
                else:
                    staged.parent.mkdir(parents=True, exist_ok=True)
                    staged.write_bytes(manifest)
                    if staged.read_bytes() != manifest:
                        raise OSError("安装清单暂存不完整")
            elif rel in incoming:
                copy_verified(Path(src) / rel, staged)
            else:
                staged = None
            changes.append((staged, Path(root) / rel, Path(backup) / rel))
        if record:
            record_path = work / "transaction.json"
            record_path.write_text(json.dumps(sorted(rels)), encoding="utf-8")
            changes.insert(len(changes) - ("VERSION.txt" in rels),
                           (record_path, Path(backup) / "transaction.json", work / "old-record"))
        if consume is not None:
            changes.insert(len(changes) - ("VERSION.txt" in rels),
                           (None, consume, work / "consumed-record"))
        commit_staged(changes)
    except RecoveryError:
        retained = True
        raise
    finally:
        if not retained:
            shutil.rmtree(work, ignore_errors=True)
    return len(incoming)


def run(source: str, apply: bool, expected_sha: str | None = None) -> None:
    with tempfile.TemporaryDirectory(prefix=".update-source-", dir=ROOT) as workdir:
        _run(prepare_source(source, workdir, expected_sha), source, apply)


def _run(src: str, source: str, apply: bool) -> None:
    stamp = f"{time.strftime('%Y%m%d_%H%M%S')}_{time.time_ns()}"

    old_v = _local_version()
    new_v = _read_version(src)
    files = collect(src)

    print("=" * 60)
    print(f" 本地升级：v{old_v}  →  v{new_v}")
    print("=" * 60)
    print(f" 来源：{source}")
    print(f" 将更新 {len(files)} 个文件（配置 / 人设 / 数据全部保留）\n")

    if not apply:
        for f in files:
            print("   ·", f)
        print("\n 这是预览。确认无误后加 --from 参数执行升级。")
        return

    if new_v == "?" or "VERSION.txt" not in files:
        raise ValueError("升级来源缺少有效的 VERSION.txt")
    backup = os.path.join(ROOT, ".upgrade_tmp", f"backup_{stamp}")
    _retired = {rel for rel in ("bin/wx.exe",)
                if os.path.exists(os.path.join(ROOT, rel)) and rel not in files}
    removed = (set(_load_installed()) | _retired) - set(files)

    
    
    try:
        import zipfile
        vdir = os.path.join(ROOT, "backup", "versions")
        os.makedirs(vdir, exist_ok=True)
        snap = os.path.join(vdir, f"ProjectA_v{old_v}_{stamp}.zip")
        
        
        
        skip = {".venv", "data", "logs", "backup", "dist", "private", ".git",
                "__pycache__", ".upgrade_tmp", "delivery", "inbox", "outbox",
                "archive", "output", "models", "bin", ".workbuddy", "_build",
                "examples", "dist_old", "wechatauto_logs"}
        with zipfile.ZipFile(snap, "w", zipfile.ZIP_DEFLATED) as z:
            for base, dirs, fs in os.walk(ROOT):
                dirs[:] = [d for d in dirs if d not in skip]
                for fn in fs:
                    
                    if fn in ("config.secret.yaml", "config.override.yaml") or (
                            base == ROOT and fn in ("config.yaml",)):
                        continue
                    full = os.path.join(base, fn)
                    rel = os.path.relpath(full, ROOT)
                    
                    if rel.startswith(("persona/", "private/")):
                        continue
                    z.write(full, os.path.join("ProjectA", rel))
        print(f" 已生成升级前快照 → {snap}")
        
        snaps = sorted(
            [os.path.join(vdir, f) for f in os.listdir(vdir)
             if f.startswith("ProjectA_v") and f.endswith(".zip")],
            key=lambda p: os.path.getmtime(p))
        for old in snaps[:-3]:
            try:
                os.remove(old)
            except OSError:
                pass
        if len(snaps) > 3:
            print(f" 已清理旧快照 {len(snaps) - 3} 份（保留最近 3 份）")
    except Exception as e:  
        print(f" ⚠️ 升级前快照失败（回滚将依赖 dist/）：{e!r}")

    
    n = apply_with_rollback(files, src, backup, ROOT, remove=removed,
                            manifest=_manifest_bytes(files), record=True)
    print(f" ✅ 已更新 {n} 个文件，回滚记录：{backup}")

    
    check_config()
    print(f"\n 本地版本 → v{new_v}")
    print(" 请重启服务使新代码生效：")
    print("   1) 结束 python.exe 进程")
    print("   2) 双击 run_bridge.bat")
    print(f"\n 如需回滚：python tools\\update.py --rollback")


def check_config() -> None:
    """比对 config.yaml 与包内的默认配置，提示缺失的新配置项。"""
    try:
        import yaml
    except Exception:  
        return
    p = os.path.join(ROOT, "config.yaml")
    try:
        with open(p, encoding="utf-8") as f:
            cur = yaml.safe_load(f) or {}
    except Exception:
        return

    defaults = {
        "humanize": ["send_jitter_min", "send_jitter_max", "reply_delay_min",
                     "reply_delay_max", "sleep_hours", "night_slowdown"],
        "proactive": ["enabled", "max_per_day", "min_gap_seconds",
                      "idle_hours_trigger", "quiet_hours", "check_interval_seconds"],
        "weather": ["enabled", "city"],
        "agent": ["enabled", "model", "timeout_seconds", "max_turns"],
        "llm": ["base_url", "model", "temperature", "max_tokens"],
        "brain": ["max_history", "recall_topk", "context_since"],
    }
    missing = []
    for sec, keys in defaults.items():
        got = cur.get(sec) or {}
        for k in keys:
            if k not in got:
                missing.append(f"{sec}.{k}")
    if missing:
        print("\n ⚠️ 配置项缺失（不影响运行，用默认值）：")
        for m in missing:
            print("     ·", m)
        print("   如需显式写入，可手动补进 config.yaml。")
    else:
        print("\n ✅ 配置项完整")


def rollback() -> None:
    base = os.path.join(ROOT, ".upgrade_tmp")
    if not os.path.isdir(base):
        print(" 没有可回滚的记录。")
        return
    backups = sorted(p for p in Path(base).glob('backup_*') if (p / 'transaction.json').is_file())
    if not backups:
        raise SystemExit("没有新格式的回滚记录；旧快照可用 rollback.bat <version> 回滚。")
    latest = backups[-1]
    files = collect(str(latest))
    touched = json.loads((latest / 'transaction.json').read_text(encoding='utf-8'))
    old_manifest = latest / 'data/installed_files.json'
    restore = old_manifest.read_bytes() if old_manifest.is_file() else None
    n = apply_with_rollback(files, str(latest), str(latest) + '.redo', ROOT,
                            remove=set(touched) - set(files), manifest=restore,
                            remove_manifest=restore is None, consume=latest / 'transaction.json')
    print(f" ✅ 已回滚 {n} 个文件（来自 {latest.name}）")



MANIFEST_PATH = os.path.join(ROOT, "data", "installed_files.json")


def _load_installed() -> list:
    _assert_in_root(ROOT, 'data/installed_files.json')
    try:
        with open(MANIFEST_PATH, encoding="utf-8") as f:
            files = json.load(f)
    except FileNotFoundError:
        return []
    if not isinstance(files, list) or not all(isinstance(rel, str) and _should_upgrade(rel) for rel in files):
        raise ValueError("安装清单无效")
    return files


def _manifest_bytes(files: list) -> bytes:
    return json.dumps(files, ensure_ascii=False, indent=2).encode('utf-8')


def load_manifest() -> dict:
    import json
    p = os.path.join(ROOT, "data", "versions.json")
    try:
        with open(p, encoding="utf-8") as f:
            return json.load(f)
    except Exception:  
        return {}


def list_versions() -> None:
    m = load_manifest()
    vs = m.get("versions") or []
    if not vs:
        print(" 版本索引为空。先运行：python tools\\version_index.py")
        return
    cur = m.get("current", "?")
    print("=" * 66)
    print(f" 本地可用版本（当前 v{cur}，共 {len(vs)} 个）")
    print("=" * 66)
    for e in vs:
        mark = " ← 当前" if e["version"] == cur else ""
        print(f"  v{e['version']:<8} {e['size_kb']:>7} KB  {e['sha256']}  "
              f"{e['file']}{mark}")
    print()
    print(" 回滚推荐：rollback.bat <版本号>   （恒定入口，不受工具自身被替换影响）")
    print(" 或：      python tools\\update.py --rollback-to <版本号>")


def rollback_to(version: str, apply: bool) -> None:
    """回滚到指定版本：把该版本的包当作升级来源应用。"""
    import glob as _g
    m = load_manifest()
    target = None
    for e in (m.get("versions") or []):
        if e["version"] == version:
            target = e
            break
    if target and os.path.exists(target["path"]):
        print(f" 将回滚到 v{version}（{target['file']}）")
        run(target["path"], apply=apply, expected_sha=target.get("sha256"))
        return
    cands = _g.glob(os.path.join(ROOT, "dist", f"*_v{version}_*.zip"))
    if cands:
        run(cands[0], apply=apply)
        return
    print(f" 找不到 v{version} 的包：{target['file'] if target else '(无记录)'}")
    print(" 请从资料库 ProjectA 文件夹下载同名 zip 放回 dist\\ 后再执行。")
    print(" 当前可用版本见：python tools\\update.py --list")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--from", dest="source", default=None,
                    help="新版本 zip 或解压目录")
    ap.add_argument("--sha256", dest="sha256", default=None,
                    help="来自可信发布清单的期望 SHA-256（缺省读同名 .sha256；缺失/错误拒绝升级）")
    ap.add_argument("--check", action="store_true", help="只预览，不执行")
    ap.add_argument("--rollback", action="store_true", help="撤销上一次升级")
    ap.add_argument("--rollback-to", dest="rollback_to_ver", default=None,
                    metavar="VERSION", help="回滚到指定版本，如 1.4.0")
    ap.add_argument("--list", action="store_true", help="列出所有可用版本")
    args = ap.parse_args()

    if args.list:
        list_versions()
        return
    if args.rollback:
        rollback()
        return
    if args.rollback_to_ver:
        rollback_to(args.rollback_to_ver, apply=not args.check)
        return
    if not args.source:
        print(__doc__)
        print(f" 当前本地版本：v{_local_version()}")
        print(" 可用命令：--list | --rollback | --rollback-to <版本> | --from <zip>")
        return
    run(args.source, apply=not args.check, expected_sha=args.sha256)


if __name__ == "__main__":
    main()
