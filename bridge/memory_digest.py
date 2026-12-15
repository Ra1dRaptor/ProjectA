# -*- coding: utf-8 -*-
"""bridge.memory_digest — 长期记忆（由过往聊天记录生成）

需求对应：
  · 需求 2 的延伸——不只是"能查到"，而是**能记住并主动用起来**
  · 需求 5——主动问候时用长期记忆 cue 话题

与 FTS5 检索的区别：
  · FTS5 是**逐条原文检索**（回答"我们哪天聊过 X"）
  · 长期记忆是**提炼后的画像**（回答"这个人是谁、在意什么、有什么没聊完的事"）

产出结构（data/memory_digest.json）：
  {
    "updated_at": ...,
    "user_profile": [...],      # 关于对方的稳定事实
    "preferences": [...],       # 喜好/习惯
    "ongoing_threads": [...],   # 悬而未决的话题（主动 cue 的首选）
    "recurring_topics": [...],  # 常聊话题
    "important_dates": [...],   # 重要日期
    "open_questions": [...]     # 对方问过但没下文的
  }
"""
from __future__ import annotations

import json
import logging
import os
import time

LOG = logging.getLogger("memory_digest")

PROMPT = """你在为一段长期聊天关系整理"长期记忆"。

下面是最近的聊天记录（时间正序）：
{dialogue}

请提炼出关于**对方**的稳定信息，严格以 JSON 返回，不要多余文字：
{{
  "user_profile": ["关于对方的稳定事实，如职业、住处、家庭成员、宠物、正在做的事"],
  "preferences": ["对方的喜好、习惯、讨厌的东西"],
  "ongoing_threads": ["**悬而未决**的话题——说过但还没结果的事，这是最重要的字段"],
  "recurring_topics": ["经常聊到的话题"],
  "important_dates": ["提到过的日期或时间节点，如'下周要去测试'"],
  "open_questions": ["对方问过但没有下文的问题"]
}}

规则：
- 只写**聊天记录里真实出现过**的信息，**不要推测、不要脑补**。
- 每条不超过 30 字，条数不限，宁少勿滥。
- 若某字段没有内容，返回空数组。
- JSON 字符串内不要使用英文双引号；需要引用时用中文引号。
- ongoing_threads 要特别留意"未完成"的状态（如"还没到家""下周再看"）。"""


class MemoryDigest:
    def __init__(self, cfg: dict, store, brain):
        self.cfg = cfg
        self.store = store
        self.brain = brain
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        self.path = os.path.join(root, "data", "memory_digest.json")
        self.target = (cfg.get("wechat", {}) or {}).get("target_wxid", "")
        self._cache: dict | None = None

    
    def load(self) -> dict:
        if self._cache is not None:
            return self._cache
        try:
            with open(self.path, encoding="utf-8") as f:
                self._cache = json.load(f)
        except Exception:  
            self._cache = {}
        return self._cache

    def save(self, d: dict, *, reason: str = "rebuild") -> dict:
        """保存长期记忆。

        ★ v3 S1.5：**不再覆盖历史**——
          ① 仍写 `memory_digest.json`（当前视图，兼容旧读口与人工查看）；
          ② 同时往 `memory_snapshots` 表追加一条快照（只增不改）；
          ③ 内容与上一条相同则不重复写（幂等），避免每 6 小时刷一条一样的。
        返回快照写入结果，供日志/审计使用。
        """
        
        
        snap = {"created": False, "reason": "no-store"}
        if self.store is not None:
            try:
                snap = self.store.add_memory_snapshot(
                    d, reason=reason,
                    source_count=int(d.get("source_messages") or 0))
                if snap.get("created"):
                    LOG.info("记忆快照 #%s 已写入（supersedes=%s，原因=%s）",
                             snap.get("id"), snap.get("supersedes"), reason)
                else:
                    LOG.info("记忆内容与快照 #%s 相同，未重复写入", snap.get("id"))
            except Exception as e:  
                LOG.warning("记忆快照写入失败，保留旧视图（不覆盖）: %r", e)
                return {"created": False, "reason": f"snapshot_failed:{e!r}"}
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(d, f, ensure_ascii=False, indent=2)
        os.replace(tmp, self.path)
        self._cache = d
        return snap

    def migrate(self) -> dict:
        """把已有 `memory_digest.json` 补成第一条快照（幂等，只做一次）。"""
        if self.store is None:
            return {"created": False, "reason": "no-store"}
        try:
            if self.store.count_memory_snapshots() > 0:
                return {"created": False, "reason": "already-has-snapshots"}
        except Exception as e:  
            return {"created": False, "reason": f"count-failed:{e!r}"}
        d = self.load()
        if not d:
            return {"created": False, "reason": "no-existing-digest"}
        snap = self.store.add_memory_snapshot(
            d, reason="migrated", source_count=int(d.get("source_messages") or 0))
        LOG.info("已把现有 memory_digest.json 迁移为快照 #%s", snap.get("id"))
        return snap

    
    def build(self, limit: int = 200, chat_id: str | None = None) -> dict:
        """从最近消息提炼长期记忆。需要一次 LLM 调用。"""
        
        
        try:
            self.migrate()
        except Exception as e:  
            LOG.debug("记忆快照迁移跳过: %r", e)
        chat = chat_id or self.target
        msgs = self.store.recent_messages(chat, limit=limit)
        if len(msgs) < 4:
            LOG.info("消息太少（%d 条），暂不生成长期记忆", len(msgs))
            return self.load()

        lines = []
        for m in msgs:
            who = "对方" if m.get("direction") == "in" else "我"
            t = time.strftime("%m-%d %H:%M", time.localtime(int(m.get("ts") or 0)))
            txt = (m.get("content") or "").strip()
            if not txt:
                continue
            lines.append(f"[{t}] {who}：{txt[:200]}")
        dialogue = "\n".join(lines[-limit:])

        try:
            d = self.brain.llm.chat_json(
                [{"role": "user", "content": PROMPT.format(dialogue=dialogue)}],
                max_tokens=5000, temperature=0.3, thinking="disabled")
        except Exception as e:  
            
            LOG.error("长期记忆生成失败: %r", e)
            return {"_failed": True, "reason": f"llm_error:{type(e).__name__}"}

        if d.get("_parse_error"):
            LOG.warning("长期记忆 JSON 解析失败")
            return {"_failed": True, "reason": "parse_error"}

        d["updated_at"] = int(time.time())
        d["source_messages"] = len(msgs)
        self.save(d)
        LOG.info("长期记忆已更新：画像 %d / 偏好 %d / 未完结话题 %d",
                 len(d.get("user_profile") or []), len(d.get("preferences") or []),
                 len(d.get("ongoing_threads") or []))
        return d

    
    def context_for_chat(self) -> str | None:
        """给聊天上下文注入"你记得的事"。注意：**不要主动提**，除非相关。"""
        d = self.load()
        if not d:
            return None
        prof = d.get("user_profile") or []
        pref = d.get("preferences") or []
        if not (prof or pref):
            return None
        parts = ["- 【长期记忆·仅供理解对方，不要主动罗列】"]
        if prof:
            parts.append("    · 你记得的关于对方的事：" + "；".join(prof[:8]))
        if pref:
            parts.append("    · 对方的偏好：" + "；".join(pref[:6]))
        return "\n".join(parts)

    def suggest_topics(self) -> list[str]:
        """给主动引擎提供"可以捡起来的话题"。"""
        d = self.load()
        out: list[str] = []
        out += [f"（未完结）{x}" for x in (d.get("ongoing_threads") or [])]
        out += [f"（悬置提问）{x}" for x in (d.get("open_questions") or [])]
        out += [f"（时间节点）{x}" for x in (d.get("important_dates") or [])]
        out += [f"（常聊）{x}" for x in (d.get("recurring_topics") or [])]
        
        
        if self.store is not None:
            try:
                eps = self.store.episodes(self.target, limit=40)
                for e in eps:
                    if e.get("status") == "unfinished":
                        cue = (e.get("follow_up") or e.get("summary") or "").strip()
                        if cue:
                            out.append(f"（未完结事件）{cue[:40]}")
            except Exception as e:  
                LOG.debug("情景记忆话题池获取失败: %r", e)
        return out[:12]

    def render_markdown(self) -> str:
        d = self.load()
        if not d:
            return "# 长期记忆\n\n（尚未生成）"
        lines = [f"# 长期记忆（更新于 {time.strftime('%Y-%m-%d %H:%M', time.localtime(d.get('updated_at', 0)))}）", ""]
        titles = [("user_profile", "关于对方"), ("preferences", "偏好习惯"),
                  ("ongoing_threads", "未完结话题"), ("recurring_topics", "常聊话题"),
                  ("important_dates", "时间节点"), ("open_questions", "悬置提问")]
        for k, t in titles:
            items = d.get(k) or []
            if items:
                lines.append(f"## {t}")
                lines += [f"- {x}" for x in items]
                lines.append("")
        return "\n".join(lines)


if __name__ == "__main__":
    import sys
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
    from bridge.brain import Brain
    from bridge.reader import load_config
    from bridge.store import Store

    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    cfg = load_config(os.path.join(root, "config.yaml"))
    st = Store(os.path.join(root, cfg["storage"]["db_path"]))
    d = MemoryDigest(cfg, st, Brain(cfg, st))
    print("=== 生成长期记忆 ===")
    res = d.build()
    print(json.dumps(res, ensure_ascii=False, indent=2)[:1200])
    print()
    print("=== 可 cue 的话题 ===")
    for t in d.suggest_topics():
        print("  -", t)
    st.close()
