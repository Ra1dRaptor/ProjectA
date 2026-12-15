# -*- coding: utf-8 -*-
"""bridge.delivery_kit.selfheal — 故障自救（D3）。

只做**安全动作**：启动/重启服务；其余给明确指引（微信登录、恢复备份、清理预览）。
不自动删数据、不自动登录微信、不自动改配置。
"""
from __future__ import annotations

import os

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def diagnose() -> dict:
    from bridge.delivery_kit import doctor
    d = doctor.run(network=False)
    by = {x["id"]: x for x in d["items"]}
    actions = []
    if by.get("service", {}).get("status") == "fail":
        actions.append({"id": "start_service", "label": "启动助手", "safe": True})
    if by.get("db", {}).get("status") == "fail":
        actions.append({"id": "restore_db", "label": "从备份恢复数据库", "safe": False,
                        "hint": "控制台 → 维护 → 恢复备份（会停服）"})
    if by.get("wechat", {}).get("status") == "fail":
        actions.append({"id": "login_wechat", "label": "登录微信 4.x", "safe": False,
                        "hint": "登录后点「重启助手」；3.x 不支持"})
    if by.get("disk", {}).get("status") in ("warn", "fail"):
        actions.append({"id": "cleanup_preview", "label": "清理预览", "safe": True,
                        "hint": "维护 → 清理预览（90 天前，只移动不删）"})
    
    try:
        import json
        st = json.load(open(os.path.join(ROOT, "data", "update_state.json"), encoding="utf-8"))
        lr = st.get("last_result") or {}
        if lr.get("ok") and lr.get("newer") and lr.get("eligible", True):
            actions.append({"id": "install_update", "label": f"有新版 {lr.get('version')}",
                            "safe": False, "hint": "维护 → 在线检查更新 → 下载后输入 UPDATE"})
    except Exception:  
        pass
    return {"ok": d.get("ok"), "items": d.get("items"), "actions": actions}


def repair(action: str) -> dict:
    a = str(action or "")
    if a not in ("start_service", "restart_service"):
        raise ValueError("只支持 start_service / restart_service；其余按 hint 手工处理")
    from bridge.web import service_ctl
    if a == "restart_service":
        service_ctl.stop()
        service_ctl.wait_dead(ROOT, 12)
    ok, msg = service_ctl.start()
    return {"ok": ok, "action": a, "detail": msg}
