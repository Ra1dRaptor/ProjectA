# -*- coding: utf-8 -*-
"""bridge.delivery_kit.industry — 行业模板（H1/H2）。

模板数据：bridge/data/industries.yaml（8 个业态，纯数据、可增删）。
apply() 只写 config.override.yaml 的 business 段 + 知识库，不碰现有对话/记忆；
重复应用按同一 scope+标题覆盖知识条目，不产生重复。
"""
from __future__ import annotations

import os
import time

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
DATA = os.path.join(ROOT, "bridge", "delivery_kit", "industries.yaml")


def _load() -> dict:
    import yaml
    return yaml.safe_load(open(DATA, encoding="utf-8")) or {}


def list_templates() -> list[dict]:
    d = _load()
    out = []
    for k, v in d.items():
        out.append({"id": k, "name": v.get("name") or k,
                    "fields": len(v.get("fields") or []),
                    "kb": len(v.get("kb") or []),
                    "followups": len(v.get("followups") or [])})
    return out


def preview(tid: str) -> dict:
    d = _load()
    if tid not in d:
        raise ValueError(f"行业不存在：{tid}")
    v = dict(d[tid])
    v["id"] = tid
    return v


def apply(tid: str, *, write_kb: bool = True) -> dict:
    import yaml
    d = _load()
    if tid not in d:
        raise ValueError(f"行业不存在：{tid}")
    v = d[tid]
    from bridge.reader import load_config
    cfg = load_config(os.path.join(ROOT, "config.yaml")) or {}
    old = (cfg.get("business") or {})

    fields = []
    labels = {}
    for f in (v.get("fields") or []):
        k = str(f.get("key") or "").strip()
        if not k:
            continue
        fields.append({"key": k, "label": str(f.get("label") or k),
                       "question": str(f.get("question") or f"请补充{k}"),
                       "required": bool(f.get("required", True))})
        labels[k] = str(f.get("label") or k)

    fups = []
    for i, f in enumerate(v.get("followups") or []):
        base = str(f.get("field") or "")
        if not base:
            continue
        fups.append({"name": f"{tid}-{i+1}", "base_field": base,
                     "offset_hours": int(float(f.get("offset_days") or 0) * 24),
                     "template": str(f.get("template") or "")})

    titles = v.get("titles") or {}
    patch = {
        "business": {
            "enabled": True,
            "owner_title": titles.get("owner") or old.get("owner_title") or "老板",
            "guest_title": titles.get("guest") or old.get("guest_title") or "客户",
            "role": {**(old.get("role") or {}), "enabled": True,
                     "staff_title": titles.get("staff") or (old.get("role") or {}).get("staff_title") or ""},
            "default_scope": tid,
            "field_labels": labels,
            "intake": {"fields": fields},
            "followups": fups,
        }
    }
    ov = os.path.join(ROOT, "config.override.yaml")
    cur = {}
    if os.path.exists(ov):
        
        
        try:
            cur = yaml.safe_load(open(ov, encoding="utf-8")) or {}
        except Exception as e:  
            raise ValueError(f"config.override.yaml 解析失败，已拒绝写入以免覆盖：{e}") from e
        if not isinstance(cur, dict):
            raise ValueError("config.override.yaml 不是键值结构，已拒绝写入")
    biz = cur.setdefault("business", {})
    for k, val in patch["business"].items():
        if isinstance(val, dict) and isinstance(biz.get(k), dict):
            biz[k] = {**biz[k], **val}
        else:
            biz[k] = val
    tmp = ov + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        yaml.safe_dump(cur, f, allow_unicode=True, sort_keys=False)
    os.replace(tmp, ov)

    added = 0
    if write_kb:
        from bridge.store import Store
        db = str(((cfg.get("storage") or {}).get("db_path")) or "data/bridge.db")
        p = db if os.path.isabs(db) else os.path.join(ROOT, db)
        st = Store(p)
        try:
            with st._lock:
                for k in (v.get("kb") or []):
                    title = str(k.get("title") or "").strip()
                    if not title:
                        continue
                    st.conn.execute("DELETE FROM kb WHERE scope=? AND title=?", (tid, title[:80]))
                    st.conn.execute(
                        "INSERT INTO kb(scope,title,content,tags,updated_at) VALUES(?,?,?,?,?)",
                        (tid, title[:80], str(k.get("content") or "")[:20000],
                         str(k.get("tags") or "")[:200], int(time.time())))
                    added += 1
                st.conn.commit()
        finally:
            st.close()
    return {"ok": True, "id": tid, "name": v.get("name"), "fields": len(fields),
            "followups": len(fups), "kb": added, "default_scope": tid,
            "note": "已写入 config.override.yaml；重启/下一轮生效"}


def import_kb(path: str, scope: str = "") -> dict:
    """H2：CSV/Excel 批量导入知识库。

    表头：title,content,tags（大小写不敏感；中文表头也认 标题/内容/标签）。
    """
    p = str(path or "")
    if not os.path.isfile(p):
        raise ValueError("文件不存在")
    rows = []
    ext = os.path.splitext(p)[1].lower()
    if ext in (".xlsx", ".xlsm"):
        import openpyxl
        wb = openpyxl.load_workbook(p, read_only=True, data_only=True)
        ws = wb.active
        it = ws.iter_rows(values_only=True)
        head = [str(x or "").strip().lower() for x in next(it)]
        for r in it:
            rows.append(dict(zip(head, ["" if x is None else str(x) for x in r])))
    else:
        import csv
        with open(p, encoding="utf-8-sig", newline="") as f:
            rows = list(csv.DictReader(f))
    def pick(r, *names):
        for n in names:
            for k in r:
                if str(k).strip().lower() == n:
                    return str(r[k] or "").strip()
        return ""
    items = []
    for r in rows:
        title = pick(r, "title", "标题")
        content = pick(r, "content", "内容")
        tags = pick(r, "tags", "标签")
        if title and content:
            items.append((title[:80], content[:20000], tags[:200]))
    if not items:
        return {"ok": False, "error": "没有可导入的行（需要 title/content 列）"}
    from bridge.reader import load_config
    cfg = load_config(os.path.join(ROOT, "config.yaml")) or {}
    scope = scope or str(((cfg.get("business") or {}).get("default_scope")) or "")
    if not scope:
        return {"ok": False, "error": "没有 scope，也没有 business.default_scope"}
    from bridge.store import Store
    db = str(((cfg.get("storage") or {}).get("db_path")) or "data/bridge.db")
    dbf = db if os.path.isabs(db) else os.path.join(ROOT, db)
    st = Store(dbf)
    added = replaced = 0
    try:
        with st._lock:
            for title, content, tags in items:
                cur = st.conn.execute("SELECT id FROM kb WHERE scope=? AND title=?",
                                      (scope, title)).fetchone()
                if cur:
                    st.conn.execute("UPDATE kb SET content=?,tags=?,updated_at=? WHERE id=?",
                                    (content, tags, int(time.time()), cur["id"]))
                    replaced += 1
                else:
                    st.conn.execute(
                        "INSERT INTO kb(scope,title,content,tags,updated_at) VALUES(?,?,?,?,?)",
                        (scope, title, content, tags, int(time.time())))
                    added += 1
            st.conn.commit()
    finally:
        st.close()
    return {"ok": True, "scope": scope, "added": added, "replaced": replaced, "total": len(items)}
