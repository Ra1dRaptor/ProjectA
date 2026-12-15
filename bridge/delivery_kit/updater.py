# -*- coding: utf-8 -*-
"""bridge.delivery_kit.updater — 签名检查 + 下载 + 调用现有升级器（C1–C4）。

清单格式（manifest.json）：
{
  "channel": "stable", "version": "6.0.1", "min_version": "5.2.0",
  "url": "https://.../ProjectA_v6.0.1_20261122.zip",
  "sha256": "...", "notes": "...", "published_at": "2026-11-22",
  "signature": "base64(Ed25519(canonical_json_without_signature))"
}
公钥：config.update.public_key（base64 raw 32B）。没有公钥 → 拒绝更新（不裸信 HTTPS）。

下载：支持 Range 续传；最终必须校验 sha256。
安装：停服 → tools/update.py --from <zip> → 启动；失败保留 .upgrade_tmp 备份，可 rollback。
"""
from __future__ import annotations

import base64
import hashlib
import json
import platform
import uuid
import os
import re
import subprocess
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def _canonical(m: dict) -> bytes:
    d = {k: v for k, v in m.items() if k != "signature"}
    return json.dumps(d, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")


def verify_manifest(m: dict, pub_b64: str) -> tuple[bool, str]:
    if not isinstance(m, dict):
        return False, "清单不是对象"
    if not str(m.get("signature") or "").strip():
        return False, "清单没有签名"
    if not str(pub_b64 or "").strip():
        return False, "没有配置更新公钥（拒绝更新）"
    try:
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
        pub = Ed25519PublicKey.from_public_bytes(base64.b64decode(pub_b64))
        pub.verify(base64.b64decode(m["signature"]), _canonical(m))
        return True, ""
    except Exception as e:  
        return False, f"签名校验失败：{type(e).__name__}"


def _vt(s: str):
    m = re.search(r"(\d+)\.(\d+)\.(\d+)", str(s or ""))
    return tuple(int(x) for x in m.groups()) if m else (0, 0, 0)


def _local_version() -> str:
    try:
        raw = open(os.path.join(ROOT, "VERSION.txt"), encoding="utf-8").read()
        m = re.search(r"version\s*=\s*([0-9.]+)", raw)
        return m.group(1) if m else "0.0.0"
    except Exception:  
        return "0.0.0"


def machine_id() -> str:
    """稳定机器标识（不联网、不上报）：主机名 + MAC。"""
    raw = platform.node() + "|" + str(uuid.getnode())
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _bucket() -> int:
    return int(machine_id()[:8], 16) % 100


def _update_cfg() -> dict:
    try:
        from bridge.reader import load_config
        cfg = load_config(os.path.join(ROOT, "config.yaml")) or {}
        return cfg.get("update") or {}
    except Exception:  
        try:
            import yaml
            cfg = yaml.safe_load(open(os.path.join(ROOT, "config.yaml"), encoding="utf-8")) or {}
            return cfg.get("update") or {}
        except Exception:  
            return {}


def check(url: str = "") -> dict:
    import requests
    cfg = _update_cfg()
    url = url or str(cfg.get("manifest_url") or "").strip()
    if not url:
        return {"ok": False, "error": "未配置 update.manifest_url"}
    try:
        r = requests.get(url, timeout=10)
        r.raise_for_status()
        m = r.json()
    except Exception as e:  
        return {"ok": False, "error": f"获取清单失败：{type(e).__name__}"}
    ok, why = verify_manifest(m, str(cfg.get("public_key") or ""))
    if not ok:
        return {"ok": False, "error": why, "manifest": m}
    want_ch = str(cfg.get("channel") or "stable")
    got_ch = str(m.get("channel") or "stable")
    if got_ch != want_ch:
        return {"ok": True, "current": _local_version(), "manifest": m,
                "newer": False, "eligible": False,
                "reason": f"通道不符（客户端 {want_ch} / 清单 {got_ch}）"}
    cur = _local_version()
    newer = _vt(m.get("version")) > _vt(cur)
    roll = int(m.get("rollout") if m.get("rollout") is not None else 100)
    eligible = _bucket() < max(0, min(100, roll))
    return {"ok": True, "current": cur, "manifest": m, "newer": newer,
            "eligible": eligible, "bucket": _bucket(), "rollout": roll,
            "notes": str(m.get("notes") or ""),
            "min_ok": _vt(cur) >= _vt(m.get("min_version")) if m.get("min_version") else True}


def _sha(p: str) -> str:
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for b in iter(lambda: f.read(1 << 20), b""):
            h.update(b)
    return h.hexdigest()


def download(m: dict, out_dir: str = "") -> dict:
    import requests
    url = str(m.get("url") or "")
    want = str(m.get("sha256") or "").lower()
    if not url or not want:
        return {"ok": False, "error": "清单缺少 url/sha256"}
    out_dir = out_dir or os.path.join(ROOT, "dist")
    os.makedirs(out_dir, exist_ok=True)
    name = os.path.basename(url.split("?")[0]) or f"ProjectA_v{m.get('version')}.zip"
    if not re.match(r"^ProjectA_v[\d.]+.*\.zip$", name):
        return {"ok": False, "error": "包名不合法（必须是 ProjectA_v*.zip）"}
    dst = os.path.join(out_dir, name)
    part = dst + ".part"
    if os.path.exists(dst) and _sha(dst) == want:
        return {"ok": True, "path": dst, "file": name, "cached": True}
    try:
        have = os.path.getsize(part) if os.path.exists(part) else 0
        headers = {"Range": f"bytes={have}-"} if have else {}
        with requests.get(url, stream=True, timeout=30, headers=headers) as r:
            if have and r.status_code != 206:
                have = 0
            r.raise_for_status()
            mode = "ab" if have else "wb"
            with open(part, mode) as f:
                for chunk in r.iter_content(1 << 20):
                    if chunk:
                        f.write(chunk)
        if _sha(part) != want:
            os.remove(part)
            return {"ok": False, "error": "sha256 不符（已删除下载文件）"}
        os.replace(part, dst)
        return {"ok": True, "path": dst, "file": name, "bytes": os.path.getsize(dst)}
    except Exception as e:  
        return {"ok": False, "error": f"下载失败：{type(e).__name__}: {e}"}


def apply(zip_path: str, confirm: str = "") -> dict:
    """停服 → update.py → 启动；必须输入 UPDATE。"""
    if str(confirm or "").strip() != "UPDATE":
        raise ValueError("确认词不对（需要 UPDATE）")
    zp = os.path.abspath(zip_path)
    if not os.path.exists(zp) or not os.path.basename(zp).startswith("ProjectA_v"):
        raise ValueError("升级包不存在")
    from bridge.web import service_ctl
    ok_stop, msg_stop = service_ctl.stop()
    left = service_ctl.wait_dead(ROOT, timeout=12)
    killed = 0
    if left:
        killed = service_ctl.kill_loop(ROOT)
        try:
            service_ctl.kill_wx(ROOT)
        except Exception:  
            pass
        left = service_ctl.wait_dead(ROOT, timeout=10)
    if left:
        service_ctl.start()
        return {"ok": False, "error": "仍有进程存活，未替换文件", "left": left}
    
    
    r = None
    upd_err = ""
    try:
        r = subprocess.run([sys.executable, os.path.join(ROOT, "tools", "update.py"),
                            "--from", zp],
                           capture_output=True, text=True, encoding="utf-8",
                           errors="replace", timeout=300)
    except subprocess.TimeoutExpired:
        upd_err = "update_timeout"
    except Exception as exc:  
        upd_err = "update_error:" + type(exc).__name__
    finally:
        try:
            ok_start, msg_start = service_ctl.start()
        except Exception:  
            ok_start, msg_start = False, "start_failed"
    ok_upd = r is not None and r.returncode == 0
    out = ((r.stdout or "") + (r.stderr or ""))[-6000:] if r else upd_err
    return {"ok": ok_upd and ok_start, "stop": ok_stop, "start": ok_start,
            "killed": killed, "output": out}


def check_and_download(url: str = "") -> dict:
    c = check(url)
    
    if (not c.get("ok") or not c.get("newer")
            or not c.get("eligible", True) or c.get("min_ok") is False):
        return c
    d = download(c["manifest"])
    return {**c, "download": d}


def _state_path() -> str:
    return os.path.join(ROOT, "data", "update_state.json")


def auto_check(url: str = "", force: bool = False) -> dict:
    """定时只检查/下载，**不自动安装**；安装仍要人输入 UPDATE。

    间隔：update.check_interval_hours（默认 24h）。状态写 data/update_state.json。
    """
    cfg = _update_cfg()
    if not bool(cfg.get("enabled")):
        return {"ok": True, "enabled": False, "skipped": True}
    st = {}
    try:
        st = json.load(open(_state_path(), encoding="utf-8"))
    except Exception:  
        st = {}
    now = int(time.time())
    gap = max(1, int(cfg.get("check_interval_hours") or 24)) * 3600
    if not force and now - int(st.get("last_check") or 0) < gap:
        return {"ok": True, "skipped": True, "last_check": st.get("last_check")}
    r = check_and_download(url)
    st.update({"last_check": now, "last_result": {
        "ok": r.get("ok"), "newer": r.get("newer"), "eligible": r.get("eligible"),
        "version": (r.get("manifest") or {}).get("version"),
        "notes": r.get("notes") or "", "error": r.get("error") or ""}})
    try:
        os.makedirs(os.path.dirname(_state_path()), exist_ok=True)
        open(_state_path(), "w", encoding="utf-8").write(json.dumps(st, ensure_ascii=False, indent=2))
    except Exception:  
        pass
    return {**r, "last_check": now}
