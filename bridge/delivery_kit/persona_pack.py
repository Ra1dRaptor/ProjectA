# -*- coding: utf-8 -*-
"""bridge.delivery_kit.persona_pack — 人格包 v2（G1/G2/G4/G5/G6）。

格式（zip）：
    manifest.json      format=2, name/version/author/license/files{sha256}/preview
    persona.yaml       必需
    bio.md             必需
    corpus.yaml / audience.yaml / chapter_dates.yaml / timeline.md  可选
    preview/*.png|jpg  可选（≤2 张）

安全：不执行任何文件；只允许白名单扩展名；拒绝 zip-slip；解压后逐文件校验 sha。
导入：写到 persona/profiles/<name>，并把 profile 写进 config.override.yaml；
      随后由调用方决定是否 build_profiles（默认 build）。
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time
import zipfile

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
ALLOW = {".yaml", ".yml", ".md", ".txt", ".json", ".png", ".jpg", ".jpeg", ".webp"}
MAX_BYTES = 20 << 20


def _sha(p: str) -> str:
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for b in iter(lambda: f.read(1 << 20), b""):
            h.update(b)
    return h.hexdigest()


def _safe_name(s: str) -> str:
    s = re.sub(r"[^A-Za-z0-9_\-]+", "_", str(s or "")).strip("_")
    return s[:40] or "persona"


def export(profile: str, out_dir: str = "") -> dict:
    from bridge import persona_core as pc
    src = pc.input_dir(profile)
    if not os.path.isdir(src):
        raise ValueError(f"档案不存在：{profile}")
    per = os.path.join(src, "persona.yaml")
    if not os.path.exists(per):
        raise ValueError("缺 persona.yaml")
    import yaml
    data = yaml.safe_load(open(per, encoding="utf-8")) or {}
    ident = data.get("identity") or {}
    name = _safe_name(profile)
    files = {}
    payload = []
    for dp, dn, fn in os.walk(src):
        if "build" in dp.replace("\\", "/").split("/"):
            continue
        for f in fn:
            p = os.path.join(dp, f)
            ext = os.path.splitext(f)[1].lower()
            if ext not in ALLOW:
                continue
            rel = os.path.relpath(p, src).replace("\\", "/")
            if rel.startswith(".."):
                continue
            files[rel] = _sha(p)
            payload.append((p, rel))
    if "persona.yaml" not in files or "bio.md" not in files:
        raise ValueError("人格包至少需要 persona.yaml + bio.md")
    preview = []
    for ex in (data.get("examples") or [])[:3]:
        if isinstance(ex, dict) and ex.get("user"):
            preview.append({"user": str(ex.get("user"))[:120],
                            "assistant": str(ex.get("assistant") or "")[:160]})
    man = {
        "format": 2, "name": name, "label": str(ident.get("name") or profile),
        "version": str(data.get("version") or "1.0"), "author": str(data.get("author") or ""),
        "license": str(data.get("license") or "个人使用，禁止转售"),
        "created_at": time.strftime("%Y-%m-%d %H:%M"), "files": files, "preview": preview,
    }
    out_dir = out_dir or os.path.join(ROOT, "dist", "personas")
    os.makedirs(out_dir, exist_ok=True)
    out = os.path.join(out_dir, f"{name}_v{man['version']}.persona.zip")
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("manifest.json", json.dumps(man, ensure_ascii=False, indent=2))
        for p, rel in payload:
            z.write(p, rel)
    return {"ok": True, "path": out, "name": os.path.basename(out),
            "bytes": os.path.getsize(out), "manifest": man}


def validate(zip_path: str) -> dict:
    zp = str(zip_path or "")
    if not os.path.isfile(zp):
        return {"ok": False, "error": "文件不存在"}
    if os.path.getsize(zp) > MAX_BYTES:
        return {"ok": False, "error": "人格包超过 20MB"}
    try:
        z = zipfile.ZipFile(zp)
    except Exception as e:  
        return {"ok": False, "error": f"不是有效 zip：{e}"}
    names = z.namelist()
    bad = [n for n in names if n.startswith("/") or ".." in n.replace("\\", "/").split("/")]
    if bad:
        return {"ok": False, "error": "包含不安全路径", "files": bad[:5]}
    ext_bad = [n for n in names if os.path.splitext(n)[1].lower() not in ALLOW | {".json"}]
    if ext_bad:
        return {"ok": False, "error": "包含不允许的文件类型", "files": ext_bad[:5]}
    
    
    if len(names) > 200:
        return {"ok": False, "error": "人格包成员数过多"}
    _total = 0
    for info in z.infolist():
        _sz = int(getattr(info, "file_size", 0) or 0)
        if _sz > MAX_BYTES:
            return {"ok": False, "error": "包内单文件过大", "files": [info.filename]}
        _total += _sz
        if _total > (MAX_BYTES * 2):
            return {"ok": False, "error": "包内总展开量过大"}
    if "manifest.json" not in names or "persona.yaml" not in names or "bio.md" not in names:
        return {"ok": False, "error": "缺 manifest/persona/bio"}
    try:
        man = json.loads(z.read("manifest.json").decode("utf-8"))
    except Exception as e:  
        return {"ok": False, "error": f"manifest 解析失败：{e}"}
    if int(man.get("format") or 0) != 2:
        return {"ok": False, "error": f"不支持的格式 {man.get('format')}"}
    for rel, want in (man.get("files") or {}).items():
        try:
            got = hashlib.sha256(z.read(rel)).hexdigest()
        except KeyError:
            return {"ok": False, "error": f"manifest 列出的文件不存在：{rel}"}
        if got != want:
            return {"ok": False, "error": f"文件哈希不符：{rel}"}
    return {"ok": True, "manifest": man, "files": names}


def _read_profile_name(persona_yaml: bytes) -> str:
    import yaml
    d = yaml.safe_load(persona_yaml.decode("utf-8")) or {}
    return str((d.get("identity") or {}).get("name") or "")


class _ImportBuildFailed(Exception):
    def __init__(self, result: dict):
        super().__init__(result.get("error", "build failed"))
        self.result = result


def _write_atomic(path: str, data: bytes) -> None:
    fd, tmp = tempfile.mkstemp(prefix=".override-", suffix=".tmp",
                               dir=os.path.dirname(path) or ".")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise


def import_pack(zip_path: str, *, force: bool = False, build: bool = True) -> dict:
    v = validate(zip_path)
    if not v.get("ok"):
        return v
    man = v["manifest"]
    name = _safe_name(man.get("name") or man.get("label"))
    profiles = os.path.join(ROOT, "persona", "profiles")
    dest = os.path.join(profiles, name)
    if os.path.exists(dest) and not force:
        return {"ok": False, "error": f"目标已存在：persona/profiles/{name}（需 force）"}
    os.makedirs(profiles, exist_ok=True)
    
    
    stage = tempfile.mkdtemp(prefix=f".{name}.import-stage-", dir=profiles)
    backup = dest + ".import_backup"
    ov = os.path.join(ROOT, "config.override.yaml")
    old_ov = None
    moved_old = False
    committed = False
    ov_written = False
    try:
        if os.path.exists(ov):
            with open(ov, "rb") as f:
                old_ov = f.read()
        with zipfile.ZipFile(zip_path) as z:
            stage_real = os.path.abspath(stage) + os.sep
            for n in z.namelist():
                if n == "manifest.json" or n.endswith("/"):
                    continue
                out = os.path.abspath(os.path.join(stage, n.replace("/", os.sep)))
                if not out.startswith(stage_real):
                    raise ValueError("zip-slip")
                os.makedirs(os.path.dirname(out), exist_ok=True)
                with open(out, "wb") as f:
                    f.write(z.read(n))
        for rel, want in (man.get("files") or {}).items():
            p = os.path.join(stage, rel.replace("/", os.sep))
            if not os.path.isfile(p) or _sha(p) != want:
                raise ValueError(f"解包后校验失败：{rel}")
        with open(os.path.join(stage, "persona.yaml"), "rb") as f:
            pname = _read_profile_name(f.read())
        if not pname:
            raise ValueError("persona.yaml 缺 identity.name")
        
        import yaml
        d = {}
        if old_ov is not None:
            
            try:
                d = yaml.safe_load(old_ov.decode("utf-8")) or {}
            except Exception as e:  
                raise ValueError(f"config.override.yaml 解析失败，已拒绝写入以免覆盖：{e}") from e
            if not isinstance(d, dict):
                raise ValueError("config.override.yaml 不是键值结构，已拒绝写入")
        profs = d.setdefault("persona", {}).setdefault("profiles", {})
        profs[name] = {"label": str(man.get("label") or pname), "input_dir": f"persona/profiles/{name}",
                       "build_dir": f"persona/profiles/{name}/build", "status": "public"}
        ov_bytes = yaml.safe_dump(d, allow_unicode=True, sort_keys=False).encode("utf-8")

        if os.path.exists(backup):
            shutil.rmtree(backup, ignore_errors=True)
        if os.path.exists(dest):
            os.replace(dest, backup)
            moved_old = True
        os.replace(stage, dest)
        committed = True
        _write_atomic(ov, ov_bytes)
        ov_written = True

        out = {"ok": True, "name": name, "dir": dest, "built": False}
        if build:
            r = subprocess.run([sys.executable, os.path.join(ROOT, "tools", "build_profiles.py"), name],
                               cwd=ROOT, capture_output=True, text=True,
                               encoding="utf-8", errors="replace", timeout=180)
            out["built"] = r.returncode == 0
            out["output"] = ((r.stdout or "") + (r.stderr or ""))[-2000:]
            
            if r.returncode != 0:
                raise _ImportBuildFailed(out)
        if moved_old and os.path.exists(backup):
            shutil.rmtree(backup, ignore_errors=True)
            moved_old = False
        return out
    except Exception as e:  
        rollback_errors: list[str] = []
        if committed and os.path.exists(dest):
            try:
                shutil.rmtree(dest)
            except OSError as err:
                rollback_errors.append(f"清理新目录失败：{err}")
        if moved_old and os.path.exists(backup):
            try:
                os.replace(backup, dest)
                moved_old = False
            except OSError as err:
                rollback_errors.append(f"还原原目录失败：{err}（备份：{backup}）")
        if ov_written:
            try:
                if old_ov is not None:
                    _write_atomic(ov, old_ov)
                elif os.path.exists(ov):
                    os.remove(ov)
            except OSError as err:
                rollback_errors.append(f"还原 config.override.yaml 失败：{err}")
        if isinstance(e, _ImportBuildFailed):
            res = dict(e.result)
            res["ok"] = False
            res["error"] = "人格构建子进程失败（详见 output）"
            if rollback_errors:
                res["rollback_errors"] = rollback_errors
            return res
        msg = f"导入失败：{type(e).__name__}: {e}"
        if rollback_errors:
            msg += "；恢复问题：" + "；".join(rollback_errors)
        return {"ok": False, "error": msg}
    finally:
        if os.path.exists(stage):
            shutil.rmtree(stage, ignore_errors=True)


def rebuild_public() -> dict:
    """G3：重编所有 status=public 的档案（解决 persona/ 升级保护导致产物不更新）。"""
    import subprocess
    import sys
    import yaml
    
    
    from bridge.reader import load_config
    cfg = load_config(os.path.join(ROOT, "config.yaml")) or {}
    names = [k for k, v in ((cfg.get("persona") or {}).get("profiles") or {}).items()
             if str((v or {}).get("status") or "") == "public"]
    if not names:
        return {"ok": False, "error": "没有 status=public 的档案"}
    r = subprocess.run([sys.executable, os.path.join(ROOT, "tools", "build_profiles.py")] + names,
                       cwd=ROOT, capture_output=True, text=True,
                       encoding="utf-8", errors="replace", timeout=300)
    return {"ok": r.returncode == 0, "profiles": names,
            "output": ((r.stdout or "") + (r.stderr or ""))[-3000:]}
