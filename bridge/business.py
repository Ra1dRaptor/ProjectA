# -*- coding: utf-8 -*-
"""bridge.business — 商家底座（B1 知识库 / B2 会话绑定）

范围（v4 最后阶段的第一块）：
  · 知识库：按“门店/业务”存 FAQ、流程、政策；按查询词召回片段注入；
  · 会话绑定：客户 → 任意字段（房间/案号/课程/项目…），回答时带上具体信息；
  · 不做：OTA 对接、支付、自动退款承诺。

默认关闭（config.business.enabled），避免影响个人陪伴场景。
"""
from __future__ import annotations

import json
import logging
import re
import time
from datetime import date, datetime, timedelta

from bridge.text_sim import lcs_len as _lcs_len  

LOG = logging.getLogger("business")


def ensure(store) -> None:
    with store._lock:
        store.conn.executescript("""
        CREATE TABLE IF NOT EXISTS kb(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            scope TEXT NOT NULL DEFAULT '',
            title TEXT NOT NULL,
            content TEXT NOT NULL,
            tags TEXT DEFAULT '',
            updated_at INTEGER);
        CREATE TABLE IF NOT EXISTS bindings(
            chat_id TEXT PRIMARY KEY,
            scope TEXT DEFAULT '',
            guest_name TEXT DEFAULT '',
            room TEXT DEFAULT '',
            checkin TEXT DEFAULT '',
            checkout TEXT DEFAULT '',
            guests INTEGER DEFAULT 0,
            note TEXT DEFAULT '',
            fields TEXT DEFAULT '{}',
            updated_at INTEGER);
        """)
        cols = [r[1] for r in store.conn.execute("PRAGMA table_info(bindings)")]
        if "fields" not in cols:
            store.conn.execute("ALTER TABLE bindings ADD COLUMN fields TEXT DEFAULT '{}'")
        store.conn.commit()


def add_kb(store, scope: str, title: str, content: str, tags: str = "") -> int:
    ensure(store)
    with store._lock:
        cur = store.conn.execute(
            "INSERT INTO kb(scope,title,content,tags,updated_at) VALUES(?,?,?,?,?)",
            (scope or "", title[:80], content[:20000], tags[:200], int(time.time())))
        store.conn.commit()
        return int(cur.lastrowid)


def list_kb(store, scope: str = "") -> list[dict]:
    """列出知识库条目（**正文完整**，不截断）。

    ★ v4.0.2（审核 P1-14）：原来列表把 content 截到 200 字，控制台编辑页
      拿这个截断值回存 → 正文被静默截断。列表是编辑的数据源，必须给全文。
    """
    ensure(store)
    with store._lock:
        if scope:
            rows = store.conn.execute(
                "SELECT id,scope,title,content,tags,updated_at "
                "FROM kb WHERE scope=? ORDER BY id DESC", (scope,)).fetchall()
        else:
            rows = store.conn.execute(
                "SELECT id,scope,title,content,tags,updated_at "
                "FROM kb ORDER BY id DESC LIMIT 200").fetchall()
    return [dict(r) for r in rows]


def update_kb(store, kid: int, title: str, content: str, tags: str = "") -> bool:
    ensure(store)
    with store._lock:
        cur = store.conn.execute(
            "UPDATE kb SET title=?, content=?, tags=?, updated_at=? WHERE id=?",
            (title[:80], content[:20000], tags[:200], int(time.time()), int(kid)))
        store.conn.commit()
        return cur.rowcount > 0


def delete_kb(store, kid: int) -> bool:
    ensure(store)
    with store._lock:
        cur = store.conn.execute("DELETE FROM kb WHERE id=?", (int(kid),))
        store.conn.commit()
        return cur.rowcount > 0


def search_kb(store, scope: str, query: str, limit: int = 3,
              min_ratio: float = 0.4) -> list[dict]:
    """极简召回：整串命中优先，否则按"最长公共子串占查询比例"判定。

    ★ v4.0.2：原来"任一 2 字切片命中即召回"，"今天天气怎么样"会命中"入住须知"
      （正文含"天天"）→ 答非所问。改为整串优先 + 子串占比阈值。
    ★ v4.0.3（交叉审核 P1-07）：阈值 0.5 过严，真实问法几乎都是改写：
      "空调不制冷" vs KB"空调怎么开" → lcs=2/5=0.4 被判不命中，功能静默失效。
      降到 0.4（仍能挡住"今天天气怎么样"：lcs=2/7≈0.29），并保持整串优先。
    """
    ensure(store)
    q = re.sub(r"\s+", "", query or "").lower()
    if not q:
        return []
    grams = list(dict.fromkeys(q[i:i + 2] for i in range(max(0, len(q) - 1))))[:12]
    if not grams:
        grams = [q]
    with store._lock:
        rows = store.conn.execute(
            "SELECT id,title,content,tags FROM kb WHERE scope=? ORDER BY id DESC LIMIT 200",
            (scope or "",)).fetchall()
    scored = []
    for r in rows:
        text = f"{r['title']} {r['content']} {r['tags']}".lower()
        if q in text:
            sc = 1.0 + min(0.5, len(q) / 200.0)      
        else:
            lcs = _lcs_len(q, text)
            hit = sum(1 for g in grams if g and g in text)
            sc = max(lcs / float(len(q)), hit / float(len(grams)))
            if lcs < 2:
                sc = 0.0
        if sc >= min_ratio:
            _it = dict(r)
            _it["_score"] = float(sc)       
            scored.append((sc, _it))
    scored.sort(key=lambda x: -x[0])
    return [x[1] for x in scored[:limit]]


_SPLIT_Q = re.compile(r"[？?！!。；;，,\n]+|还有|另外|以及|顺便(?:问|说一下|说下)")


def split_questions(text: str) -> list[str]:
    """把一句话拆成子问题（用于复合问召回）。

    ★ v6.5.14（三次审核 P1-01）：实测「同一知识含单价和取货方式，短问能用、
      复合问报知识不相关」。原因是 `search_kb` 拿**整句**算最长公共子串占比：
      「大床房多少钱，停车怎么取」里没有任何一条 KB 能覆盖整句，比例被摊薄到
      阈值以下 → 判"无关" → 转人工。拆成子问分别召回再合并即可。
    """
    out = []
    for p in _SPLIT_Q.split(str(text or "")):
        p = p.strip(" 　，,。.？?！!")
        if len(p) >= 3:                     
            out.append(p)
    return out or ([str(text or "").strip()] if str(text or "").strip() else [])






SLOT_SYNONYMS = {
    "价格": ("多少钱", "收费", "费用", "报价", "贵不贵", "价钱", "学费", "课时费", "房价"),
    "营业": ("几点开门", "营业时间", "几点关门", "开到几点", "上班时间", "开门"),
    "地址": ("在哪", "位置", "怎么走", "地址在哪", "导航", "停车"),
    "预约": ("订位", "预定", "约一下", "排期", "档期", "什么时候有空",
             "空位", "有位", "位子", "排得上", "约满"),
    "资质": ("证书", "资质", "执照", "有没有证", "正规吗"),
    "退改": ("退款", "退货", "改期", "取消", "违约金"),
    "配送": ("送货", "包邮", "快递", "多久到", "运费"),
}


def slot_queries(text: str) -> list[str]:
    """按问题槽位补出同义问法（纯函数，可单测）。"""
    q = str(text or "")
    if not q:
        return []
    out: list[str] = []
    for slot, words in SLOT_SYNONYMS.items():
        if slot in q or any(w in q for w in words):
            out.append(slot)
            out.extend(w for w in words[:3] if w not in q)
    return list(dict.fromkeys(out))


def search_kb_multi(store, scope: str, query: str, limit: int = 3,
                    min_ratio: float = 0.4) -> list[dict]:
    """复合问逐子问召回，按最高分合并去重。"""
    seen: dict = {}
    
    _subs = list(split_questions(query)[:6])
    for _sub in list(_subs):
        _subs.extend(slot_queries(_sub)[:4])
    for sub in list(dict.fromkeys(_subs))[:16]:
        try:
            hits = search_kb(store, scope, sub, limit=limit, min_ratio=min_ratio)
        except Exception:  
            hits = []
        for it in hits:
            k = it.get("id")
            if k is None:
                continue
            cur = seen.get(k)
            if cur is None or float(it.get("_score") or 0) > float(cur.get("_score") or 0):
                seen[k] = it
    return sorted(seen.values(), key=lambda x: -float(x.get("_score") or 0))[:limit]


def get_binding(store, chat_id: str) -> dict:
    ensure(store)
    with store._lock:
        r = store.conn.execute("SELECT * FROM bindings WHERE chat_id=?",
                               (chat_id,)).fetchone()
    return dict(r) if r else {}


def set_binding(store, chat_id: str, fields: dict | None = None, **kw) -> dict:
    """通用绑定：fields 可为任意行业字段（房号/案号/课程/项目…）。"""
    ensure(store)
    cur = get_binding(store, chat_id)
    try:
        merged = json.loads(cur.get("fields") or "{}")
        if not isinstance(merged, dict):
            merged = {}
    except Exception:  
        merged = {}
    if isinstance(fields, dict):
        merged.update({str(k): str(v) for k, v in fields.items() if v is not None})
    cur.update({k: v for k, v in kw.items() if v is not None})
    with store._lock:
        store.conn.execute(
            "INSERT INTO bindings(chat_id,scope,guest_name,room,checkin,checkout,guests,note,fields,updated_at)"
            " VALUES(?,?,?,?,?,?,?,?,?,?) ON CONFLICT(chat_id) DO UPDATE SET"
            " scope=excluded.scope, guest_name=excluded.guest_name, room=excluded.room,"
            " checkin=excluded.checkin, checkout=excluded.checkout, guests=excluded.guests,"
            " note=excluded.note, fields=excluded.fields, updated_at=excluded.updated_at",
            (chat_id, cur.get("scope", ""), cur.get("guest_name", ""), cur.get("room", ""),
             cur.get("checkin", ""), cur.get("checkout", ""), int(cur.get("guests") or 0),
             cur.get("note", ""), json.dumps(merged, ensure_ascii=False), int(time.time())))
        store.conn.commit()
    return get_binding(store, chat_id)


def ensure_binding(store, chat_id: str, scope: str = "") -> dict:
    """新客没有绑定 → 按 default_scope 建一条空绑定，让 intake/KB 能工作。"""
    b = get_binding(store, chat_id)
    if b:
        return b
    return set_binding(store, chat_id, scope=scope or "")


def capture_intake(store, cfg: dict, chat_id: str, text: str, llm) -> dict:
    """从客人这一句里抽取缺失资料，写进 bindings.fields（尽力而为，失败不抛）。"""
    if not llm or not str(text or "").strip():
        return {}
    b = get_binding(store, chat_id)
    miss = intake_missing(b, cfg)
    if not miss:
        return {}
    fields = [{"key": m["key"], "label": m["label"]} for m in miss[:6]]
    prompt = (
        "从客人这句话里抽取下列资料，只输出 JSON 对象，键用给定的 key；"
        "没有提到的键不要输出，不要猜。\n"
        f"资料项：{json.dumps(fields, ensure_ascii=False)}\n"
        f"客人原话：{str(text)[:500]}")
    try:
        d = llm.chat_json([{"role": "user", "content": prompt}],
                          max_tokens=300, temperature=0.1, thinking="disabled")
    except Exception as e:  
        LOG.debug("intake 抽取失败: %r", e)
        return {}
    if not isinstance(d, dict):
        return {}
    vals = {}
    for k, v in d.items():
        if k not in {m["key"] for m in miss}:
            continue
        s = str(v or "").strip()
        if not s or s in ("未知", "不知道", "不清楚", "null", "None"):
            continue
        vals[k] = s[:80]
    if not vals:
        return {}
    out = set_binding(store, chat_id, fields=vals)
    try:
        store.audit("business_intake", f"{chat_id} {json.dumps(vals, ensure_ascii=False)[:200]}")
    except Exception:  
        pass
    return out


def render_binding(b: dict, labels: dict | None = None) -> str:
    """通用渲染：不假设行业。labels 可把字段名换成中文。"""
    if not b:
        return ""
    labels = labels or {}
    parts = []
    if b.get("guest_name"):
        parts.append(f"{labels.get('guest_name', '姓名')}：{b['guest_name']}")
    try:
        fields = json.loads(b.get("fields") or "{}")
    except Exception:  
        fields = {}
    for k, v in (fields or {}).items():
        if str(v).strip():
            parts.append(f"{labels.get(k, k)}：{v}")
    if b.get("note"):
        parts.append(f"{labels.get('note', '备注')}：{b['note']}")
    return ("- 【这位客户的档案】" + "；".join(parts)) if parts else ""


def render_kb(items: list[dict]) -> str:
    if not items:
        return ""
    lines = ["- 【业务知识库·只按这里回答，不要编】"]
    for i, it in enumerate(items, 1):
        lines.append(f"  [{i}] {it['title']}：{it['content'][:300]}")
    return "\n".join(lines)


def render_kb_full(store, scope: str, max_chars: int = 3000,
                   query: str = "") -> tuple[str, str]:
    """把整个 scope 的知识库塞进上下文，返回 (文本, 模式)。

    ★ 2026-11-19：为什么不再只靠检索——
      实测 7 个真实客人问法只有 2 个能被 search_kb 召回（其中 1 个还是错的），
      原因是字符级匹配：客人问「空调怎么开」、知识写「遥控器在床头柜抽屉」，
      公共子串只有"空调"两个字，占问句比例远低于阈值 → 召回为空 → 模型只能编。
      商家知识库通常只有十几条、两三千字，**全量给模型**比"猜哪条相关"准确得多。

    超过 max_chars 才退回检索，避免把上下文撑爆。
    """
    items = list_kb(store, scope) if scope else []
    if not items:
        return "", "empty"
    total = sum(len(str(x.get("title") or "")) + len(str(x.get("content") or "")) for x in items)
    if total <= max_chars:
        lines = [f"- 【本店业务知识（共 {len(items)} 条，全部列出）·只按这里回答，不要编】"]
        for it in items:
            lines.append(f"  · {it.get('title')}：{str(it.get('content') or '').strip()}")
        return "\n".join(lines), "full"
    picked = search_kb_multi(store, scope, query or "", limit=5)
    if not picked:
        
        
        
        
        return ("- 【本店业务知识】知识库条目较多，这次没找到与问题对应的内容。"
                "不要给具体价格、政策、时间或承诺；如实说需要核实，"
                "或表示请能拍板的人确认。",
                "miss")
    return render_kb(picked), "search"


def role_block(cfg: dict) -> str:
    """商家身份段：让导入的人格知道"自己是这家店的店员"。

    ★ 2026-11-19（用户定调）：不新建独立客服人格，沿用用户导入的人格，
      只补一段身份认知。缺这段时实测会把客人当成"你"——
      客人说"充电器落房间了"，助手回"我真进不去房间，你跟前台说一声"，
      把自己当成了住客。
    """
    biz = cfg.get("business") or {}
    role = biz.get("role") or {}
    if not (biz.get("enabled") and (role.get("enabled", True))):
        return ""
    shop = str(role.get("shop_name") or "").strip()
    title = str(role.get("staff_title") or "").strip()
    owner = str(role.get("owner_title") or biz.get("owner_title") or "老板").strip()
    if not shop and not title:
        return ""
    who = f"「{shop}」的{title or '店员'}" if shop else f"这家店的{title or '店员'}"
    
    
    
    
    lines = [f"- 【你的身份】你是{who}，正在微信上接客人。",
             "  · 客人提到的本店设施、岗位和地点都属于你这边，不是你自己住的地方；"
             "不要说自己进不去、也不要让客人另找他人——**你就是负责接待、能查能办的人**。",
             f"  · 知识库里有答案就用自己的话说清楚，别整段照念；"
             f"没有答案、或者涉及{owner}才能定的（价格例外、特殊要求、投诉、退款、赔偿），"
             f"说「我帮您问一下{owner}」，不要自己拍板。",
             "  · 说话短、准、像微信，别写小标题和条目。"]
    return "\n".join(lines)


def titles(cfg: dict) -> dict:
    """统一称谓：所有对外文案都从这里取，杜绝“老板/客户”写死。

    ★ 2026-11-19（多行业审核）：商家模式要能套任何行业，称谓是第一个撞墙点。
      同一句「这个我让老板看一下」，放在律所（主任）、诊所（院长）、
      教培（校长）、物业（经理）里都别扭，当事人听着也不专业。
      配置项：
        business.owner_title  谁拍板：老板 / 主任 / 院长 / 校长 / 经理
        business.guest_title  对面是谁：客户 / 客人 / 当事人 / 患者 / 家长 / 业主
        business.role.staff_title  我是谁：前台 / 助理 / 客服 / 顾问
      都不配时退回通用词，不影响个人陪伴场景（那边 business.enabled=false，走不到这）。
    """
    biz = cfg.get("business") or {}
    role = biz.get("role") or {}
    return {
        "owner": str(biz.get("owner_title") or role.get("owner_title") or "老板").strip() or "老板",
        "guest": str(biz.get("guest_title") or "客户").strip() or "客户",
        "staff": str(role.get("staff_title") or "店员").strip() or "店员",
        "shop": str(role.get("shop_name") or "").strip(),
    }


def pause(store, chat_id: str, minutes: int = 120) -> None:
    """暂停该会话的自动回复（转人工期间）。"""
    store.set_state(f"auto:pause:{chat_id}", {"until": int(time.time()) + int(minutes) * 60})


def paused(store, chat_id: str) -> bool:
    st = store.get_state(f"auto:pause:{chat_id}") or {}
    return int(st.get("until") or 0) > time.time()


def open_now(cfg: dict) -> bool:
    """营业时间判断；未配置视为全天。格式 "09:00-22:00"，支持跨夜。"""
    h = str((cfg.get("business") or {}).get("hours") or "").strip()
    if not h or "-" not in h:
        return True
    try:
        a, b = h.split("-", 1)
        cur = time.strftime("%H:%M")
        return (a <= cur <= b) if a <= b else (cur >= a or cur <= b)
    except Exception:  
        return True


def render_template(tpl: str, binding: dict, labels: dict | None = None) -> str:
    """把 {字段} 占位符换成绑定字段值；没有的保留原样。"""
    import json as _json
    
    
    vals = {"姓名": binding.get("guest_name", ""), "备注": binding.get("note", ""),
            "guest_name": binding.get("guest_name", ""),
            "room": binding.get("room", ""), "checkin": binding.get("checkin", ""),
            "checkout": binding.get("checkout", ""), "guests": binding.get("guests", "")}
    try:
        fields = _json.loads(binding.get("fields") or "{}")
    except Exception:  
        fields = {}
    for k, v in (fields or {}).items():
        vals[str(k)] = str(v)
        if labels and k in labels:
            vals[str(labels[k])] = str(v)
    out = tpl or ""
    for k, v in vals.items():
        out = out.replace("{" + k + "}", str(v))
    return out


def resume(store, chat_id: str) -> None:
    """恢复自动回复（老板接管完成后调用）。"""
    store.set_state(f"auto:pause:{chat_id}", {"until": 0})


def intake_missing(binding: dict, cfg: dict) -> list[dict]:
    """按配置返回还缺哪些资料；不假设行业。"""
    fields = ((cfg.get("business") or {}).get("intake") or {}).get("fields") or []
    try:
        vals = json.loads(binding.get("fields") or "{}")
    except Exception:  
        vals = {}
    vals = dict(vals or {})
    if binding.get("guest_name"):
        vals.setdefault("姓名", binding["guest_name"])
    out = []
    for f in fields:
        if not isinstance(f, dict) or not f.get("key"):
            continue
        k = str(f["key"])
        if str(vals.get(k) or "").strip():
            continue
        out.append({"key": k, "label": str(f.get("label") or k),
                    "question": str(f.get("question") or f"请补充{k}"),
                    "required": bool(f.get("required", True))})
    return out


def _parse_day(s: str) -> "date | None":
    t = str(s or "").strip()
    for fmt in ("%Y-%m-%d", "%Y/%m/%d", "%m-%d", "%m/%d"):
        try:
            d = datetime.strptime(t, fmt).date()
            if fmt in ("%m-%d", "%m/%d"):
                d = d.replace(year=date.today().year)
                if d < date.today():
                    d = d.replace(year=d.year + 1)
            return d
        except Exception:  
            continue
    return None


def followups_due(store, cfg: dict, within_hours: int = 24, past_minutes: int = 0) -> list[dict]:
    """通用跟进计划：按绑定字段日期 + 偏移，列出未来 N 小时内该发的提醒。

    只计算与返回，不发送；发送由主循环接（下一步）。
    """
    biz = cfg.get("business") or {}
    rules = biz.get("followups") or []
    if not rules:
        return []
    now = datetime.now()
    out = []
    ensure(store)
    with store._lock:
        rows = store.conn.execute("SELECT * FROM bindings").fetchall()
    for b in rows:
        b = dict(b)
        try:
            fields = json.loads(b.get("fields") or "{}")
        except Exception:  
            fields = {}
        for r in rules:
            if not isinstance(r, dict):
                continue
            base = _parse_day(str(fields.get(str(r.get("base_field") or "")) or ""))
            if not base:
                continue
            try:
                due = datetime.combine(base, datetime.min.time()) + \
                    timedelta(hours=float(r.get("offset_hours") or 0))
            except Exception:  
                continue
            lo = now - timedelta(minutes=max(0, int(past_minutes)))
            if lo <= due <= now + timedelta(hours=within_hours):
                key = f"followup:{b['chat_id']}:{r.get('name')}:{due:%Y%m%d%H}"
                if not store.get_state(key):
                    out.append({"chat_id": b["chat_id"], "name": r.get("name") or "跟进",
                                "due": due.strftime("%Y-%m-%d %H:%M"),
                                "template": render_template(str(r.get("template") or ""), b,
                                                            biz.get("field_labels") or {}),
                                "key": key})
    return out
