# -*- coding: utf-8 -*-
"""bridge.persona_core — v3 人格核心（S0 骨架）

★ 当前阶段：S0。只提供接口与状态查询，**不参与任何聊天路径**。
   `persona.engine` 默认 `legacy`，旧装配（persona.py/brain.py）完全照旧；
   切到 `v3` 由 S2 起逐阶段放开，S0 调用 v3 接口只会得到"未编译"的明确结果。

对外接口（方案 §7）：
    core(audience_id)        -> str        核心人设（≤1000 字）
    retrieve(query,k,aud)    -> list[dict] 记忆召回（≤667 字）
    report(audience_id)      -> dict       还原度报告
    validate()               -> list[str]  配置/材料自检，返回问题清单
    reload()                 -> dict       重载（S0 仅清缓存）

刻意不做的：
    · 不 import brain / loop / state_engine（避免循环依赖，也不让骨架影响主链）；
    · 不写任何文件（编译产物由 tools/persona_compile.py 在 S1 生成）；
    · 不在 engine=legacy 时被调用（调用方负责判断，S0 不主动接管）。

ROOT 计算：本文件位于 `bridge/persona_core/__init__.py`，项目根在上两级之上，
    所以 dirname 三次（只算两次会落到 `bridge/`，config.yaml 读不到，且异常被吞）。
"""
from __future__ import annotations

import logging
import os
import time

LOG = logging.getLogger("persona_core")


ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

ENGINE_LEGACY = "legacy"
ENGINE_V3 = "v3"
ENGINE_V4 = "v4"

_CFG_CACHE: dict | None = None
_CFG_MTIME: tuple = ()


def _mtime(path: str) -> float:
    try:
        return os.path.getmtime(path)
    except OSError:
        return 0.0


def _load_cfg() -> dict:
    """读配置（config.yaml + secret + override，带 mtime 缓存）。失败返回空 dict，不抛异常。

    ★ v4.0.5：原实现只读 config.yaml 且**永久缓存**，带来两个运行期问题：
      ① 控制台把 assessor.mode / persona.engine 写进 config.override.yaml，
         这里根本读不到 → 改开关必须重启助手；
      ② 就算直接改 config.yaml，也因为永久缓存不生效。
      现在按三个文件的 mtime 失效，改动一次就重新读一次。
    """
    global _CFG_CACHE, _CFG_MTIME
    base = os.path.join(ROOT, "config.yaml")
    files = (base,
             os.path.join(ROOT, "config.secret.yaml"),
             os.path.join(ROOT, "config.override.yaml"))
    try:
        
        
        sig = tuple(_mtime(f) for f in files)
        if _CFG_CACHE is not None and sig == _CFG_MTIME:
            return _CFG_CACHE
        from bridge.reader import load_config
        _CFG_CACHE = load_config(base) or {}
        _CFG_MTIME = sig
    except Exception:  
        if _CFG_CACHE is None:
            _CFG_CACHE = {}
    return _CFG_CACHE


def _pcfg() -> dict:
    return (_load_cfg().get("persona") or {})


def engine(chat_id: str = "") -> str:
    """当前人格引擎：legacy（旧）/ v3 / v4。

    优先级：环境变量 > 按会话覆盖 > 全局 `persona.engine`。
    环境变量 `PROJECTA_PERSONA_ENGINE` 优先于 config.yaml——自检需要在不改线上
    配置的情况下切换。`persona.engine_overrides = {chat_id: "v3"|"v4"}` 用于
    **按会话灰度与单会话回滚**（方案阶段 5/7），不影响其他会话。
    """
    env = os.environ.get("PROJECTA_PERSONA_ENGINE", "").strip().lower()
    if env in (ENGINE_LEGACY, ENGINE_V3, ENGINE_V4):
        return env
    c = _pcfg()
    cid = str(chat_id or "")
    if cid:
        ov = c.get("engine_overrides")
        if isinstance(ov, dict):
            v = str(ov.get(cid) or "").strip().lower()
            if v in (ENGINE_LEGACY, ENGINE_V3, ENGINE_V4):
                return v
    e = str(c.get("engine") or ENGINE_LEGACY).strip().lower()
    return e if e in (ENGINE_LEGACY, ENGINE_V3, ENGINE_V4) else ENGINE_LEGACY


def pack() -> str:
    """材料包：public（占位，随包）| private（真实，仅本机）。"""
    p = str(_pcfg().get("pack") or "private").strip().lower()
    return p if p in ("public", "private") else "private"


def profile_config(name: str = "") -> dict:
    """取某个 profile 的配置；空名回默认 profile。"""
    cfg = _pcfg()
    profiles = cfg.get("profiles") or {}
    key = str(name or cfg.get("default_profile") or "").strip()
    return dict(profiles.get(key) or {})


def _persona_cfg(cfg: dict | None = None) -> dict:
    """接受完整配置或 persona 段，统一取 persona 段（缺省读本机配置）。"""
    if isinstance(cfg, dict):
        if isinstance(cfg.get("persona"), dict):
            return cfg["persona"]
        if any(k in cfg for k in ("profiles", "bindings", "default_profile")):
            return cfg
    return _pcfg()


def scope_kind(chat_id: str = "", scope: str = "") -> str:
    """把作用域字符串归到四类，用于档案的 allowed_scopes/allowed_modes 校验。"""
    s = str(scope or "").strip()
    if s.startswith("rp:"):
        return "roleplay"
    if s.startswith("biz:"):
        return "business"
    if s.startswith("group:"):
        return "group"
    if str(chat_id or "").endswith("@chatroom"):
        return "group"
    return "chat"


def binding_issue(chat_id: str, profile: str, *, cfg: dict | None = None,
                  scope: str = "") -> str:
    """F-096：显式绑定只在档案存在、allowed_chats 与作用域都允许时有效。

    返回空串 = 允许；否则返回原因（unknown_profile / chat_not_allowed /
    scope_not_allowed / empty_profile）。只做判断，不抛异常。
    """
    pcfg = _persona_cfg(cfg)
    profiles = pcfg.get("profiles") or {}
    name = str(profile or "").strip()
    cid = str(chat_id or "")
    if not name:
        return "empty_profile"
    if profiles and name not in profiles:
        return "unknown_profile"
    meta = profiles.get(name) or {}
    if not isinstance(meta, dict):
        meta = {}
    allowed = [str(x) for x in (meta.get("allowed_chats") or [])]
    if allowed and cid and cid not in allowed:
        return "chat_not_allowed"
    scopes = meta.get("allowed_scopes")
    if scopes is None:
        scopes = meta.get("allowed_modes")
    if scopes and str(scope or "").strip():
        allowed_scopes = [str(x) for x in scopes]
        if str(scope) not in allowed_scopes and scope_kind(cid, scope) not in allowed_scopes:
            return "scope_not_allowed"
    return ""


def resolve_binding(chat_id: str = "", *, cfg: dict | None = None, scope: str = "") -> dict:
    """F-096 统一有效档案解析：运行期、控制台预览、体检共用同一份事实。

    规则：
      · 显式绑定只在档案存在且 allowed_chats / 作用域允许时生效；
        坏绑定只按该会话停用并记入 issues（不抛异常、不影响其他会话）；
      · 显式绑定被停用后，再按 allowed_chats 明确列出的档案分配；
      · 最后回落授权后的默认档案（默认档案也存在且允许该会话/作用域）。
    """
    pcfg = _persona_cfg(cfg)
    profiles = pcfg.get("profiles") or {}
    bind = pcfg.get("bindings") or {}
    default = str(bind.get("default") or pcfg.get("default_profile") or "").strip()
    cid = str(chat_id or "")
    out = {"chat_id": cid, "profile": "", "source": "none", "bound": "",
           "binding_status": "unbound", "issues": [], "default": default}
    try:
        if not cid:
            if default and not binding_issue("", default, cfg=pcfg, scope=scope):
                out.update(profile=default, source="default")
            elif default:
                out["issues"].append({"scope": "default", "chat_id": "", "profile": default,
                                      "reason": binding_issue("", default, cfg=pcfg, scope=scope)})
            return out
        raw = bind.get(cid)
        if raw:
            raw = str(raw).strip()
            out["bound"] = raw
            why = binding_issue(cid, raw, cfg=pcfg, scope=scope)
            if not why:
                out.update(profile=raw, source="binding", binding_status="ok")
                return out
            out["binding_status"] = "invalid:" + why
            out["issues"].append({"scope": "binding", "chat_id": cid,
                                  "profile": raw, "reason": why})
        
        for name2, meta in profiles.items():
            if not isinstance(meta, dict):
                continue
            allowed = [str(x) for x in (meta.get("allowed_chats") or [])]
            if cid in allowed and not binding_issue(cid, str(name2), cfg=pcfg, scope=scope):
                out.update(profile=str(name2), source="allowed_chats")
                return out
        
        if default:
            why = binding_issue(cid, default, cfg=pcfg, scope=scope)
            if not why:
                out.update(profile=default, source="default")
            else:
                out["issues"].append({"scope": "default", "chat_id": cid,
                                      "profile": default, "reason": why})
    except Exception as exc:  
        out["issues"].append({"scope": "resolver", "chat_id": cid,
                              "reason": type(exc).__name__})
    return out


def effective_profile(chat_id: str = "", *, cfg: dict | None = None, scope: str = "") -> str:
    """该会话当前授权的有效档案名；没有受权档案时返回空串（最低受权输出）。"""
    try:
        return str(resolve_binding(chat_id, cfg=cfg, scope=scope).get("profile") or "")
    except Exception:  
        return ""


def binding_report(cfg: dict | None = None, *, store=None, log: bool = True) -> dict:
    """F-096 体检/控制台接口：逐条校验显式绑定，坏绑定按会话列明并停用。

    不抛异常、不阻塞其他会话；store 传入时把坏绑定写入本地审计。
    """
    pcfg = _persona_cfg(cfg)
    bind = pcfg.get("bindings") or {}
    default = str(bind.get("default") or pcfg.get("default_profile") or "").strip()
    entries: list[dict] = []
    invalid: list[dict] = []
    try:
        for cid, name in bind.items():
            if str(cid) == "default":
                continue
            eff = resolve_binding(str(cid), cfg=pcfg)
            row = {"chat_id": str(cid), "bound": str(name or ""),
                   "status": "ok" if not eff["issues"] else "invalid",
                   "effective": eff["profile"], "source": eff["source"],
                   "reason": (eff["issues"][0]["reason"] if eff["issues"] else "")}
            entries.append(row)
            if row["status"] != "ok":
                invalid.append(row)
        d_why = binding_issue("", default, cfg=pcfg) if default else "empty_profile"
        default_ok = bool(default) and not d_why
    except Exception as exc:  
        return {"ok": False, "error": type(exc).__name__, "invalid": [], "entries": [],
                "default": default, "default_ok": False}
    out = {"ok": (not invalid) and default_ok, "default": default,
           "default_ok": default_ok, "default_reason": "" if default_ok else (d_why if default else "empty_profile"),
           "invalid": invalid, "entries": entries}
    if log:
        for row in invalid:
            try:
                LOG.warning("Persona 绑定已按会话停用：%s -> %s（%s），实际使用 %s",
                            row["chat_id"], row["bound"], row["reason"], row["effective"])
            except Exception:  
                pass
    if store is not None:
        for row in invalid:
            try:
                store.audit("persona_binding_invalid",
                            f"{row['chat_id']}->{row['bound']}:{row['reason']}->{row['effective']}")
            except Exception:  
                pass
    return out


def profile_for(chat_id: str = "", *, cfg: dict | None = None, scope: str = "") -> str:
    """按聊天对象取有效 profile 名；坏绑定按会话停用，未绑定回授权默认。"""
    try:
        return effective_profile(chat_id, cfg=cfg, scope=scope)
    except Exception:  
        return ""


def resolve_profile(audience_id: str = "", *, cfg: dict | None = None, scope: str = "") -> str:
    """按会话解析应该用哪个 profile（与 profile_for 同源，运行期与预览一致）。

    先看显式绑定（仅在 allowed_chats/作用域允许时），再看 allowed_chats，
    最后授权后的 default；不再各自实现一套导致运行期与控制台不一致。
    """
    return effective_profile(audience_id, cfg=cfg, scope=scope)


def input_dir(profile: str = "") -> str:
    """材料目录绝对路径；profile 优先，其次 pack 默认。"""
    cfg = _pcfg()
    pc = profile_config(profile)
    rel = pc.get("input_dir") or cfg.get("input_dir" if pack() == "private" else "public_dir") or ""
    if not rel:
        rel = "private/input" if pack() == "private" else "persona/input"
    return rel if os.path.isabs(str(rel)) else os.path.join(ROOT, str(rel))


def pack_root() -> str:
    """产物根目录：private pack 只在 private/ 下，public pack 才进 persona/。"""
    return os.path.join(ROOT, "private" if pack() == "private" else "persona")


def build_dir(profile: str = "") -> str:
    
    env = os.environ.get("PROJECTA_PERSONA_BUILD", "").strip()
    if env:
        return env if os.path.isabs(env) else os.path.join(ROOT, env)
    pc = profile_config(profile)
    rel = str(pc.get("build_dir") or _pcfg().get("build_dir") or "").strip()
    if rel and rel != "persona/build":
        return rel if os.path.isabs(rel) else os.path.join(ROOT, rel)
    return os.path.join(pack_root(), "build")


def _bd(profile: str = "") -> str:
    """兼容自检里 `build_dir = lambda: tmp` 的桩；正常路径带 profile。"""
    try:
        return build_dir(profile)
    except TypeError:
        return build_dir()


def _artifact(audience_id: str, mode: str = "friend", period: str = "",
              alter: str = "", profile: str = "") -> str:
    """编译产物路径：system.<aud>.friend[.<period>][.alter-<id>].md

    给了 alter 但该文件不存在时，**回落到基础产物**（并在 core() 里说明），
    避免"切了人格实例却没产物"导致整段人格丢失。

    ★ v4.0.4：这个会话没有专属产物时（群聊 id、新加的人）回落到 `default`。
      原实现直接返回不存在的路径 → core() 返回空串 → 上层回退 legacy 渲染，
      实测群聊产物里出现 8 处「（未设定）」。default 产物按 public 档编译，
      所以回落不会把私密记忆带进群里。
    """
    def _path(aud: str) -> str:
        base = os.path.join(_bd(profile), f"system.{aud}.{mode}")
        if period:
            base += f".{period}"
        if alter:
            p = f"{base}.alter-{alter}.md"
            if os.path.exists(p):
                return p
        return base + ".md"

    aud = audience_id or "default"
    p = _path(aud)
    if aud != "default" and not os.path.exists(p):
        return _path("default")
    return p


def core(audience_id: str = "", *, alter: str = "",
         mode: str = "friend", period: str = "", profile: str = "") -> str:
    """核心人设文本。产物不存在时返回空串（不抛异常、不编造）。

    mode/period（v3.0.4）：角色模式取 `system.<aud>.roleplay[.<period>].md`；
    period 为空时按"最新分期"取（编译产物按日期区间命名，排序末位即最新）。

    profile（v5.0.0）：未显式给定时按 `allowed_chats` 解析该会话该用哪个档案。
    """
    aud = audience_id or "default"
    if not profile:
        try:
            profile = resolve_profile(aud)
        except Exception:  
            profile = ""
    if not profile and str(audience_id or ""):
        
        return ""
    p = _artifact(aud, mode, period=period, alter=alter,
                  profile=profile)
    if not os.path.exists(p) and mode != "friend" and not period:
        import glob as _g
        aud = audience_id or "default"
        cands = sorted(_g.glob(os.path.join(_bd(profile), f"system.{aud}.{mode}*.md")))
        if not cands and aud != "default":      
            cands = sorted(_g.glob(os.path.join(_bd(profile), f"system.default.{mode}*.md")))
        if cands:
            p = cands[-1]
    try:
        with open(p, encoding="utf-8") as f:
            return f.read()
    except OSError:
        return ""




_PRIV_RANK = {"private": 3, "shared": 2, "public": 1}


def _bigrams(text: str) -> set[str]:
    t = "".join((text or "").split())
    return {t[i:i + 2] for i in range(len(t) - 1)}


_CARDS_CACHE: dict = {"key": None, "cards": [], "bg": {}}


def _load_cards(profile: str = "") -> list[dict]:
    """读记忆卡（编译产物）。**按 mtime 缓存**，并预计算每张卡的 bigram。

    为什么缓存：本函数在每条用户消息上都会被调用，原先每次都重新解析 YAML +
    对 47 张卡重算 bigram，实测 112ms/次，属明显的消息路径开销。
    """
    try:
        import yaml
        p = os.path.join(_bd(profile), "chronicle", "memories.yaml")
        if not os.path.exists(p):
            p = os.path.join(pack_root(), "chronicle", "memories.yaml")
        if not os.path.exists(p):
            return []
        mtime = os.path.getmtime(p)
        if _CARDS_CACHE["key"] == (p, mtime):
            return _CARDS_CACHE["cards"]
        with open(p, encoding="utf-8") as f:
            d = yaml.safe_load(f) or {}
        cards = list(d.get("cards") or [])
        bg = {}
        for c in cards:
            text = f"{c.get('fact') or ''}{c.get('detail') or ''}"
            trig = "".join(str(x) for x in (c.get("trigger") or []))
            bg[str(c.get("id") or id(c))] = _bigrams(text + trig)
        _CARDS_CACHE.update({"key": (p, mtime), "cards": cards, "bg": bg})
        return cards
    except Exception:  
        return []


def _audience_level(audience_id: str, profile: str = "") -> str:
    """对象的记忆披露级别。

    ⚠️ 未知对象默认按**最严**处理（public），不能按 private ——
    private 是"能看到最私密的卡"，默认给未知对象等于泄露。
    （2026-11-02 审核发现：原实现返回 private，属实为转发前置的安全默认反了。）

    ★ v4.0.5：如果 audience.yaml 里显式登记了 `id: default`，
      未登记的会话（群聊、新加的人）就按这条的 `memory_level` 走。
      这样"群里也用真实人格"是**配置里写清楚的**，不是代码里偷偷放宽；
      没有登记 default 的人格（其他用户）仍然回落到 public。
    """
    try:
        import yaml
        p = os.path.join(input_dir(profile), "audience.yaml")
        if os.path.exists(p):
            with open(p, encoding="utf-8") as f:
                d = yaml.safe_load(f) or {}
            rows = d.get("audience") or []
            fallback = ""
            for a in rows:
                aid = str(a.get("id") or "")
                if aid == "default":
                    lvl0 = str(a.get("memory_level") or "public").strip().lower()
                    fallback = lvl0 if lvl0 in ("public", "shared", "private") else "public"
                if aid == str(audience_id or ""):
                    
                    lvl = str(a.get("memory_level") or "public").strip().lower()
                    return lvl if lvl in ("public", "shared", "private") else "public"
            if fallback:
                return fallback
    except Exception:  
        pass
    return "public"


def retrieve_mode() -> str:
    """检索实现：v3（三段召回）| legacy（旧注入）。默认 v3，可一键回退。"""
    m = str(_pcfg().get("retrieve") or "v3").strip().lower()
    return m if m in ("v3", "legacy") else "v3"


def retrieve(query: str = "", k: int = 3, audience_id: str = "", *,
             store=None, chat_id: str = "", t: str | None = None,
             budget_chars: int = 667, alter_visibility: str = "all",
             alter_since: int = 0, profile: str = "") -> list[dict]:
    """三段召回（记忆卡 / FTS5 / episodes）+ RRF + 预算裁剪（方案 §6.6）。

    过滤顺序照 §6.15：先时间切片（按 known_at）→ 视角剔除（pov=unknown）
    → 披露级别（privacy ≤ 对象 memory_level），再排序。
    `store` 为空时只用记忆卡（便于自检与离线跑）。
    """
    if str(alter_visibility or "all").lower() == "none":
        return []                      
    segs: list[list[dict]] = []

    
    try:
        cards = _load_cards(profile)
    except TypeError:
        cards = _load_cards()
    if cards:
        try:
            lvl = _PRIV_RANK.get(_audience_level(audience_id, profile), 2)
        except TypeError:
            lvl = _PRIV_RANK.get(_audience_level(audience_id), 2)
        q = _bigrams(query)
        
        
        single = "" if q else "".join((query or "").split())
        pool: list[tuple[float, dict]] = []
        if not q and not single:
            cards = []
        for c in cards:
            src = c.get("source") or {}
            if str(src.get("pov") or "known") == "unknown":      
                continue
            ka = str(c.get("known_at") or c.get("when") or "")
            if t and ka and ka > t:                              
                continue
            if _PRIV_RANK.get(str(c.get("privacy") or "shared"), 3) > lvl:
                continue
            text = f"{c.get('fact') or ''}（{c.get('detail') or ''}）"
            card_bg = _CARDS_CACHE["bg"].get(str(c.get("id") or ""), None)
            if card_bg is None:
                card_bg = _bigrams(text + "".join(str(x) for x in (c.get("trigger") or [])))
            sc = len(q & card_bg) if q else (text.count(single) * 0.6 if single else 1.0)
            
            
            trig = [str(x) for x in (c.get("trigger") or []) if str(x).strip()]
            if q and trig:
                t_hit = sum(1 for t in trig if _bigrams(t) & q)
                sc += t_hit * 1.5
            if sc <= 0:
                continue
            pool.append((sc, {
                "src": "card",
                "text": (f"（{c['subject']}）" if c.get("subject") else "")
                        + str(c.get("fact") or ""),
                "ref": str(c.get("id") or ""), "when": ka, "score": sc,
            }))
        pool.sort(key=lambda x: (-x[0], x[1]["when"]), reverse=False)
        segs.append([x[1] for x in pool[:6]])

    
    if store is not None and query:
        try:
            hits = store.search(query[:40], limit=6, chat_id=chat_id or None)
        except Exception:  
            hits = []
        segs.append([{"src": "fts", "text": (h.get("content") or "")[:120],
                      "ref": str(h.get("msg_key") or ""),
                      "when": time.strftime("%Y-%m-%d", time.localtime(int(h.get("ts") or 0)))}
                     for h in hits if (h.get("content") or "").strip()])

    
    if store is not None and chat_id:
        try:
            eps = store.episodes(chat_id, limit=8)
        except Exception:  
            eps = []
        
        
        
        _qg = _bigrams(query)
        _hit = []
        for e in eps:
            _txt = f"{e.get('topic') or ''}{e.get('summary') or ''}"
            if not query or (_qg & _bigrams(_txt)):
                _hit.append(e)
        segs.append([{"src": "epi", "text": f"{e.get('topic')}：{e.get('summary')}",
                      "ref": f"epi:{e.get('id')}",
                      "when": time.strftime("%Y-%m-%d", time.localtime(int(e.get("when_ts") or 0)))}
                     for e in _hit if (e.get("summary") or "").strip()])

    
    
    
    if store is not None and chat_id:
        try:
            from bridge import memory_ledger as _ml
            _ledger = _ml.retrieve(store, chat_id, query, t=t, limit=6)
            if _ledger:
                segs.append(_ledger)
        except Exception as e:  
            LOG.debug("事件账本召回失败（忽略）: %r", e)

    
    if t:
        segs = [[x for x in seg if not x.get("when") or str(x["when"]) <= str(t)]
                for seg in segs]

    
    agg: dict[str, dict] = {}
    for seg in segs:
        for rank, item in enumerate(seg):
            key = f"{item['src']}::{item['ref'] or item['text'][:24]}"
            slot = agg.setdefault(key, {**item, "rrf": 0.0})
            slot["rrf"] += 1.0 / (60 + rank + 1)

    merged = sorted(agg.values(), key=lambda x: -x["rrf"])[:k]

    
    out, used = [], 0
    for m in merged:
        add = len(m["text"]) + 12
        
        
        if used + add > budget_chars:
            if not out:
                continue  
            break
        out.append(m)
        used += add
    return out


def retrieve_block(query: str = "", k: int = 3, audience_id: str = "",
                   *, store=None, chat_id: str = "", t: str | None = None,
                   alter_visibility: str = "all", alter_since: int = 0,
                   profile: str = "") -> str:
    """把召回结果渲染成注入块；无结果返回空串。"""
    items = retrieve(query, k=k, audience_id=audience_id, store=store,
                     chat_id=chat_id, t=t, alter_visibility=alter_visibility,
                     alter_since=alter_since, profile=profile)
    if not items:
        return ""
    _sd = time.strftime("%Y-%m-%d", time.localtime(int(alter_since))) if alter_since else ""
    if _sd:
        items = [m for m in items if str(m.get("when") or "") >= _sd]
        if not items:
            return ""
    lines = ["- 【你们的过往·只在相关时自然提起】"]
    for m in items:
        when = f"{m['when']}｜" if m.get("when") else ""
        lines.append(f"    · {when}{m['text']}")
    return "\n".join(lines)


def default_audience() -> str:
    """默认对象：audience.yaml 第一个 → config.wechat.target_wxid → default。"""
    idir = input_dir()
    try:
        import yaml
        with open(os.path.join(idir, "audience.yaml"), encoding="utf-8") as f:
            d = yaml.safe_load(f) or {}
        auds = d.get("audience") or []
        if auds:
            return str(auds[0].get("id") or "default")
    except Exception:  
        pass
    return str(((_load_cfg().get("wechat") or {}).get("target_wxid")) or "default")


def report(audience_id: str = "") -> dict:
    """当前状态报告（不含模型调用，纯本地信息）。"""
    audience_id = audience_id or default_audience()
    idir = input_dir()
    files = {}
    for name in ("bio.md", "memory_archive.md", "timeline.md", "persona.yaml", "audience.yaml"):
        f = os.path.join(idir, name)
        files[name] = os.path.getsize(f) if os.path.exists(f) else 0
    bdir = build_dir()
    built = []
    if os.path.isdir(bdir):
        built = sorted(x for x in os.listdir(bdir) if x.endswith(".md"))
    return {
        "engine": engine(),
        "pack": pack(),
        "input_dir": os.path.relpath(idir, ROOT).replace("\\", "/"),
        "build_dir": os.path.relpath(bdir, ROOT).replace("\\", "/"),
        "inputs": files,
        "artifacts": built,
        "core_chars": len(core(audience_id)),
        "stage": "S0-skeleton",
    }



def system_prompt(audience_id: str = "", *, rules_persona: dict | None = None,
                  context_blocks: list[str] | None = None, alter: str = "",
                  mode: str = "friend", period: str = "", profile: str = "") -> str:
    """v3 的完整 system prompt = 编译产物（人格段）+ 通用规则段（共用 legacy）。

    ⚠️ 只替换人格段，**不替换**运行规则：
       「像真人发微信／不许谎报结果／任务前缀判定」这些与人格无关，
       两边必须共用同一份，否则 v3 一上线就会丢掉"不许谎报"等硬约束。
    产物不存在时返回空串，由调用方回退 legacy（并记日志），不做静默降级。
    """
    core_text = core(audience_id, alter=alter, mode=mode, period=period, profile=profile)
    if not core_text.strip():
        return ""
    from bridge.persona import _rules_lines
    rules = "\n".join(_rules_lines(rules_persona or {}, context_blocks)).lstrip("\n")
    return core_text.rstrip() + "\n\n" + rules

def validate() -> list[str]:
    """配置与材料自检。返回问题清单（空 = 正常）。"""
    problems: list[str] = []
    cfg = _load_cfg()
    for sec in ("persona", "relation", "guard", "story", "assessor"):
        if sec not in cfg:
            problems.append(f"config.yaml 缺少 {sec} 段")
    p = _pcfg()
    if str(p.get("engine")) not in (ENGINE_LEGACY, ENGINE_V3, ENGINE_V4):
        problems.append(f"persona.engine 非法：{p.get('engine')!r}")
    if str(p.get("pack")) not in ("public", "private"):
        problems.append(f"persona.pack 非法：{p.get('pack')!r}")
    idir = input_dir()
    if not os.path.isdir(idir):
        problems.append(f"材料目录不存在：{os.path.relpath(idir, ROOT)}")
    else:
        for name in ("bio.md", "memory_archive.md", "timeline.md"):
            f = os.path.join(idir, name)
            if not os.path.exists(f):
                problems.append(f"材料缺失：{os.path.relpath(f, ROOT)}")
                continue
            try:
                with open(f, encoding="utf-8") as fh:
                    if not fh.read(1):
                        problems.append(f"材料为空：{name}")
            except UnicodeDecodeError:
                problems.append(f"材料非 UTF-8：{name}")
    if not os.path.isdir(build_dir()):
        problems.append("编译产物目录不存在：persona/build")
    ap = (cfg.get("assessor") or {})
    if ap.get("allow_numeric_output") is not False:
        problems.append("assessor.allow_numeric_output 必须为 false")
    if str(ap.get("backend") or "") != "llm":
        problems.append("assessor.backend 只允许 llm（禁止词表）")
    if str(ap.get("on_failure") or "") != "freeze":
        problems.append("assessor.on_failure 只允许 freeze")
    return problems


def reload() -> dict:
    """重载配置缓存（S0 只清缓存；S1 起会重读编译产物）。"""
    global _CFG_CACHE
    _CFG_CACHE = None
    return report()


def status_line() -> str:
    """一行摘要，供日志/自检使用。"""
    r = report()
    return (f"engine={r['engine']} pack={r['pack']} "
            f"inputs={sum(1 for v in r['inputs'].values() if v)} artifacts={len(r['artifacts'])} "
            f"core={r['core_chars']}字")







if not globals().get("_A3_WRAPPED"):
    _A3_WRAPPED = True
    _ORIG_RETRIEVE = retrieve

    
    _MEM_STOP = (
        "为什么", "是不是", "有没有", "还记得", "记得", "以前", "那次", "那个", "这个",
        "什么", "怎么", "我们", "你们", "他们", "你还", "不是", "后来", "现在", "当时",
        "吗", "呢", "吧", "啊", "呀", "的", "了", "过", "我", "你", "他", "她",
    )

    def _a3_strip(q: str) -> str:
        s = str(q or "")
        for w in sorted(_MEM_STOP, key=len, reverse=True):
            s = s.replace(w, " ")
        s = " ".join(s.split())
        return s or str(q or "")

    def _a3_grams(s: str) -> set:
        t = "".join(ch for ch in str(s or "") if ch.strip())
        return {t[i:i + 2] for i in range(len(t) - 1)} or ({t} if t else set())

    def _a3_rank(query: str, items: list, profile: str = "") -> list:
        """按 IDF 加权重排：罕见词命中的卡排前面，虚词已被剔除。

        IDF 用**当前卡片集**现算（N≈47，成本可忽略），不依赖外部语料，
        这样换人格/换库都不用重新标定。
        ★ F-162：profile 必须显式传入，让重排与原始召回用同一档案卡片集。
          原实现无参 `_load_cards()` 固定读默认档案，副格检索会串用主格 IDF。
        """
        import math
        try:
            cards = _load_cards(profile)
        except Exception:  
            cards = []
        df: dict = {}
        for c in cards:
            t = str(c.get("fact") or "") + str(c.get("detail") or "")
            for g in set(_a3_grams(t)):
                df[g] = df.get(g, 0) + 1
        n = max(len(cards), 1)
        qg = _a3_grams(query)
        idf = {g: math.log((n + 1) / (df.get(g, 0) + 0.5)) for g in qg}

        def score(it) -> float:
            t = "".join(str(it.get(k) or "") for k in ("fact", "detail", "text",
                                                       "summary", "content"))
            tg = _a3_grams(t)
            return sum(idf[g] for g in qg if g in tg)

        
        return sorted(items, key=lambda it: -score(it))

    def retrieve(query: str = "", k: int = 3, audience_id: str = "", **kw):  
        if kw.pop("_no_rerank", False):
            return _ORIG_RETRIEVE(query, k=k, audience_id=audience_id, **kw)
        try:
            mode = str((_load_cfg().get("memory") or {}).get("rank") or "v2").lower()
        except Exception:  
            mode = "v2"
        if mode != "v2":
            return _ORIG_RETRIEVE(query, k=k, audience_id=audience_id, **kw)
        q2 = _a3_strip(query)
        
        pool = _ORIG_RETRIEVE(q2, k=max(k * 3, k + 6), audience_id=audience_id, **kw)
        if not pool:
            
            pool = _ORIG_RETRIEVE(query, k=k, audience_id=audience_id, **kw)
            return pool[:k]
        
        try:
            _prof = resolve_profile(audience_id or "default")
        except Exception:  
            _prof = ""
        return _a3_rank(q2, list(pool), profile=_prof)[:k]
