# -*- coding: utf-8 -*-
"""控制台可用配置项白名单（schema）。

只允许这里登记过的路径被网页修改——避免控制台变成"任意配置写入器"。
每个字段：
    path      点路径（写入 config.override.yaml）
    label     中文名
    type      bool / int / float / str / select / list / secret
    group     分组
    min/max   数值范围
    options   select 选项 [(value,label)]
    help      一行说明
    restart   是否需要重启助手才生效（默认 True）
    danger    危险项（前端二次确认）
"""
from __future__ import annotations

GROUPS = [
    ("llm", "模型与接口"),
    ("wechat", "微信与会话"),
    ("proactive", "主动聊天"),
    ("humanize", "拟人与节奏"),
    ("sender", "发送与限流"),
    ("persona", "人格与模式"),
    ("agent", "Agent"),
    ("memory", "记忆"),
    ("growth", "提升自己"),
    ("business", "商家模式"),
    ("other", "其他"),
]

FIELDS = [
    
    dict(path="llm.model", label="模型名", type="str", group="llm",
         help="例如 deepseek-chat / deepseek-flash"),
    dict(path="llm.base_url", label="接口地址", type="str", group="llm",
         help="OpenAI 兼容地址，例如 https://api.deepseek.com/v1"),
    dict(path="llm.api_key", label="API Key", type="secret", group="llm",
         help="留空表示不修改；保存后不回显"),
    dict(path="llm.temperature", label="温度", type="float", group="llm", min=0.0, max=1.5,
         help="聊天建议 0.8–0.9，太低会显得机械"),
    dict(path="llm.max_tokens", label="最大输出 token", type="int", group="llm", min=64, max=8192),
    dict(path="llm.timeout_seconds", label="请求超时（秒）", type="int", group="llm", min=10, max=300),

    
    dict(path="wechat.target_wxid", label="默认会话 wxid", type="str", group="wechat",
         help="单会话模式使用；多会话以「联系人」为准", restart=False),
    dict(path="wechat.send_name", label="默认会话显示名", type="str", group="wechat", restart=False),
    dict(path="wechat.groups.enabled", label="启用群聊", type="bool", group="wechat",
         help="只处理白名单群；触发条件按群配置（默认仅 @）；群内不能派任务"),
    dict(path="wechat.groups.require_mention", label="群内必须 @", type="bool", group="wechat",
         help="建议保持开启，避免群里每句都插话"),
    dict(path="wechat.groups.max_replies_per_hour", label="每群每小时上限", type="int",
         group="wechat", min=1, max=30),

    
    dict(path="proactive.enabled", label="主动聊天", type="bool", group="proactive",
         help="按话题供给与冷却规则主动发消息"),
    dict(path="proactive.max_per_day", label="每日上限", type="int", group="proactive", min=1, max=10),
    dict(path="proactive.min_gap_seconds", label="最小间隔（秒）", type="int", group="proactive",
         min=3600, max=86400, help="默认 10800（3 小时）"),
    dict(path="proactive.idle_hours_trigger", label="静默多久才考虑", type="int", group="proactive",
         min=1, max=72, help="对方多久没说话才可能主动，单位小时"),
    dict(path="proactive.quiet_hours", label="静默时段", type="str", group="proactive",
         help="例如 00:00-07:00，此区间绝不发"),
    dict(path="proactive.self_share_ratio", label="讲自己占比上限", type="float", group="proactive",
         min=0.0, max=0.6, help="0.33 = 不超过三分之一，且不能连着讲"),
    dict(path="proactive.topic_tags", label="关注话题标签", type="list", group="proactive",
         help="逗号分隔；用于筛选可主动提起的话题"),
    dict(path="proactive.topic_cooldown_days", label="同话题冷却（天）", type="int", group="proactive",
         min=1, max=90),
    dict(path="proactive.topic_blocklist", label="不主动提的词", type="list", group="proactive",
         help="逗号分隔；命中即不进主动池"),

    
    dict(path="humanize.enabled", label="拟人节奏", type="bool", group="humanize",
         help="关闭会让回复明显变快、也明显更像机器；不建议关"),
    dict(path="humanize.night_slowdown", label="深夜放慢倍数", type="float", group="humanize",
         min=1.0, max=5.0),
    dict(path="rounds.enabled", label="按轮聚合", type="bool", group="humanize",
         help="等对方说完再回；关闭后每条都立刻回"),
    dict(path="rounds.max_total_seconds", label="一轮最长等待（秒）", type="int", group="humanize",
         min=10, max=120),

    
    dict(path="sender.dry_run", label="干跑模式", type="bool", group="sender", restart=False,
         help="只记录不真正发送，首次部署建议先开"),
    dict(path="sender.min_interval_seconds", label="两条最小间隔（秒）", type="int", group="sender",
         min=3, max=60, help="低于 3 秒会增加风控暴露面"),
    dict(path="sender.max_per_hour", label="每小时上限", type="int", group="sender", min=10, max=200),
    dict(path="sender.verify", label="发送后回读校验", type="bool", group="sender",
         help="强烈建议开；关掉会无法确认是否真的发出"),
    dict(path="sender.max_retry", label="失败重试次数", type="int", group="sender", min=0, max=10),
    dict(path="sender.bubbles.enabled", label="多气泡", type="bool", group="sender",
         help="像真人一样一句一条，而不是一段塞一条"),
    dict(path="sender.bubbles.max_bubbles", label="最多拆几条", type="int", group="sender", min=1, max=5),

    
    
    
    dict(path="persona.engine", label="人格引擎", type="select", group="persona",
         options=[("v4", "v4（完整/精简记忆）"), ("v3", "v3（编译产物）"),
                  ("legacy", "legacy（旧直读）")],
         help="v4 的人格/记忆细项在「常用 → V4 人格记忆」里改"),
    dict(path="persona.pack", label="档案包", type="select", group="persona",
         options=[("private", "private（本机真实）"), ("public", "public（随包占位）")], danger=True),
    dict(path="relation.mode", label="相处模式", type="select", group="persona",
         options=[("friend", "好友（有下限）"), ("roleplay", "角色扮演（无下限）")], danger=True),
    dict(path="assessor.mode", label="评估器", type="select", group="persona",
         options=[("off", "关闭"), ("shadow", "影子（只记不用）"), ("apply", "启用")]),
    
    dict(path="persona.retrieve", label="记忆召回", type="select", group="persona",
         options=[("v3", "v3（记忆卡+FTS+RRF）"), ("off", "关闭（只用长期摘要）")],
         help="关掉后人格段不变，但不会按话题召回旧事"),
    dict(path="guard.friend_mode", label="好友护栏", type="select", group="persona",
         options=[("audit", "audit（只记不改）"), ("full", "full（改写后再发）")],
         help="full 会拦下不像她的句子并要求重写（enforce 是同义旧写法）；需要 style_profile 才生效"),

    
    dict(path="agent.enabled", label="启用 Agent", type="bool", group="agent",
         help="关闭后仍可聊天、查网页（研究功能上线后）"),
    dict(path="agent.selected", label="默认 Agent", type="select", group="agent",
         options=[("workbuddy", "WorkBuddy"), ("codex", "Codex"), ("dsh", "DeepSeek Harness")]),
    dict(path="agent.model", label="Agent 模型", type="str", group="agent"),
    dict(path="agent.timeout_seconds", label="单任务超时（秒）", type="int", group="agent",
         min=60, max=3600),
    dict(path="agent.max_concurrent", label="并发任务上限", type="int", group="agent", min=1, max=4,
         help="本机内存紧张，建议 1"),
    dict(path="agent.codex.executable", label="Codex 可执行文件", type="str", group="agent",
         help="留空自动探测（PATH 或 %LOCALAPPDATA%\\OpenAI\\Codex\\bin）"),
    dict(path="agent.codex.sandbox", label="Codex 沙箱", type="select", group="agent",
         options=[("workspace-write", "workspace-write（可写工作区）"),
                  ("read-only", "read-only（只读，最稳）")],
         help="Windows 上 workspace-write 实测可能被拒写（EPERM），写不进去就切只读"),
    dict(path="agent.dsh.executable", label="DSH 主程序", type="str", group="agent",
         help="留空自动探测；官方桌面版填 …\\DeepSeek Harness.exe，独立安装可填 dsh.cmd"),
    dict(path="agent.dsh.entry", label="DSH CLI 入口", type="str", group="agent",
         help="只有独立安装（node + bin.js）才需要；官方桌面版留空"),
    dict(path="agent.dsh.api_key", label="DSH 密钥", type="str", group="agent", danger=True,
         help="留空且 LLM 用官方 DeepSeek 时复用上面的 llm.api_key（headless 需要 DEEPSEEK_API_KEY）"),

    
    dict(path="memory.digest_refresh_hours", label="长期记忆刷新间隔（小时）", type="int",
         group="memory", min=1, max=48),
    dict(path="memory.digest_pending_trigger", label="积压多少条立即刷新", type="int",
         group="memory", min=4, max=200,
         help="新消息攒到这么多条就马上整理，不等刷新间隔"),
    dict(path="memory.rank", label="记忆检索重排", type="select", group="memory",
         options=[("v2", "v2 · 去虚词 + IDF（推荐）"), ("v1", "v1 · 旧三段召回")],
         help="v2 会先剔除“为什么/记得/以前”等虚词再按罕见词加权；v1 为回退档"),

    
    dict(path="growth.enabled", label="启用目标监督", type="bool", group="growth",
         help="到点用她的语气问一句；不列清单、不说教"),
    dict(path="growth.weekly_review", label="每周复盘", type="bool", group="growth",
         help="周日 20:00 发一次本周回顾"),

    
    
    dict(path="business.enabled", label="启用商家模式", type="bool", group="business",
         help="关闭后商家链路完全静默，个人陪伴场景不受影响；需重启"),
    dict(path="business.owner_title", label="拍板人称谓", type="str", group="business",
         help="谁做主：老板 / 主任 / 院长 / 校长 / 经理；所有对外文案统一用这个"),
    dict(path="business.guest_title", label="来客称谓", type="str", group="business",
         help="对面是谁：客户 / 客人 / 当事人 / 患者 / 家长 / 业主"),
    dict(path="business.role.enabled", label="启用店员身份段", type="bool", group="business",
         help="让助手知道自己是在替这家店接待，不是客人"),
    dict(path="business.role.shop_name", label="店名 / 机构名", type="str", group="business",
         help="例：海边小院民宿 / 明理律师事务所。与「我的职务」至少填一个身份段才生效（只填职务也会生效）"),
    dict(path="business.role.staff_title", label="我的职务", type="str", group="business",
         help="例：前台 / 律师助理 / 课程顾问"),
    dict(path="business.owner_name", label="汇报对象显示名", type="str", group="business",
         help="留空 = 第一个 mode=full 的联系人；填错会发不到人"),
    dict(path="business.report.live", label="实时提醒老板", type="bool", group="business",
         help="客人有需求/投诉/答不上来时立刻发一条"),
    dict(path="business.report.digest", label="每日汇总", type="bool", group="business",
         help="每天一条汇总，末尾列出「我答不上来的」"),
    dict(path="business.report.digest_at", label="汇总时间", type="str", group="business",
         help="HH:MM，例 21:00"),
    dict(path="business.report.quiet_hours", label="免打扰时段", type="str", group="business",
         help="例 23:00-08:00；投诉仍会照发"),
    dict(path="business.report.dedupe_minutes", label="同类事去重（分钟）", type="int",
         group="business", min=0, max=1440,
         help="同一客人同一类事，N 分钟内只报一次"),
    dict(path="business.hours", label="营业时间", type="str", group="business",
         help="例 08:00-23:00；留空 = 全天。非营业时间不发跟进"),
    dict(path="business.followup_catchup_hours", label="跟进补发窗口（小时）", type="int",
         group="business", min=0, max=168,
         help="停机/夜间错过的到期跟进，在这个窗口内补发"),
    dict(path="business.followup_persona", label="跟进消息过人格", type="bool", group="business",
         help="关掉则直接发模板，机器味更重"),
    dict(path="business.default_scope", label="默认知识库范围", type="str", group="business",
         help="留空 = 按会话 chat_id；单店可填统一范围（例 民宿A），让新客也能读到知识库"),
    dict(path="business.field_labels", label="字段别名映射", type="json", group="business",
         help='JSON 对象，例 {"case_no":"案号","course":"课程"}；绑定字段在提示里的中文名'),

    
    dict(path="weather.enabled", label="天气", type="bool", group="other"),
    dict(path="weather.city", label="天气城市", type="str", group="other"),
]

BY_PATH = {f["path"]: f for f in FIELDS}

V4_BUDGETS = {
    "chat_memory_chars": {"label": "聊天记忆上限", "min": 500, "max": 5_000_000, "default": 300_000},
    "persona_history_max_chars": {"label": "人格历史", "min": 1_000, "max": 5_000_000, "default": 600_000},
    "chat_full_max_chars": {"label": "完整聊天", "min": 500, "max": 5_000_000, "default": 300_000},
    "chat_compact_max_chars": {"label": "精简聊天", "min": 500, "max": 5_000_000, "default": 12_000},
    "full_max_messages": {"label": "完整记忆消息数", "min": 20, "max": 200_000, "default": 20_000},
    
    "history_soft_limit_chars": {"label": "历史软上限（字符）", "min": 0, "max": 5_000_000, "default": 12_000},
    "history_full_window_days": {"label": "私聊/角色全量天数", "min": 0, "max": 3650, "default": 7},
    "history_group_window_days": {"label": "群聊全量天数", "min": 0, "max": 3650, "default": 3},
    "history_business_window_days": {"label": "商家全量天数", "min": 0, "max": 3650, "default": 3},
    "history_digest_budget_seconds": {"label": "摘要同步等待（0=全后台/-1=不限时）",
                                      "min": -1, "max": 600, "default": 0},
}


class V4BudgetError(ValueError):
    def __init__(self, fields: dict[str, str]):
        self.fields = fields
        super().__init__("；".join(f"{V4_BUDGETS[k]['label']}：{msg}" for k, msg in fields.items()))


def v4_budget_values(data: dict) -> dict[str, int]:
    """预算字段必须是范围内的整数；未提供的字段不改。"""
    values, errors = {}, {}
    for key, field in V4_BUDGETS.items():
        if key not in data:
            continue
        raw = data[key]
        lo, hi = field["min"], field["max"]
        try:
            if type(raw) not in (int, str):
                raise ValueError
            n = int(raw)
            if lo <= n <= hi:
                values[key] = n
                continue
        except ValueError:
            pass
        errors[key] = f"请输入 {lo:,}–{hi:,} 之间的整数。"
    if errors:
        raise V4BudgetError(errors)
    return values


def get_path(obj: dict, path: str):
    cur = obj
    for part in path.split("."):
        if not isinstance(cur, dict):
            return None
        cur = cur.get(part)
    return cur


def set_path(obj: dict, path: str, value) -> None:
    parts = path.split(".")
    cur = obj
    for p in parts[:-1]:
        nxt = cur.get(p)
        if not isinstance(nxt, dict):
            nxt = {}
            cur[p] = nxt
        cur = nxt
    cur[parts[-1]] = value


def coerce_bool(value) -> bool:
    """严格布尔：只接受原生 bool 或明确的布尔词，其余（含 None/空串）一律拒绝。"""
    if isinstance(value, bool):
        return value
    word = str(value).strip().lower()
    if word in ("true", "1", "on", "yes"):
        return True
    if word in ("false", "0", "off", "no"):
        return False
    raise ValueError("需要布尔值")


def coerce(field: dict, value):
    """按 schema 校验并转换；不合法抛 ValueError。"""
    t = field["type"]
    if t == "bool":
        return coerce_bool(value)
    if t == "int":
        try:
            n = int(value)
        except (TypeError, ValueError):
            raise ValueError("需要整数") from None
        if "min" in field and n < field["min"]:
            raise ValueError(f"不能小于 {field['min']}")
        if "max" in field and n > field["max"]:
            raise ValueError(f"不能大于 {field['max']}")
        return n
    if t == "float":
        try:
            n = float(value)
        except (TypeError, ValueError):
            raise ValueError("需要数字") from None
        
        
        
        import math as _math
        if not _math.isfinite(n):
            raise ValueError("需要有限数字（不能是 NaN 或无穷）")
        if "min" in field and n < field["min"]:
            raise ValueError(f"不能小于 {field['min']}")
        if "max" in field and n > field["max"]:
            raise ValueError(f"不能大于 {field['max']}")
        return n
    if t == "select":
        allowed = {o[0] for o in field.get("options", [])}
        if value not in allowed:
            raise ValueError("不在可选值里")
        return value
    if t == "list":
        if isinstance(value, list):
            return [str(x).strip() for x in value if str(x).strip()]
        return [x.strip() for x in str(value).replace("，", ",").split(",") if x.strip()]
    if t == "json":
        
        
        import json as _json
        if isinstance(value, dict):
            return {str(k): str(v) for k, v in value.items()}
        raw = str(value or "").strip()
        if not raw:
            return {}
        try:
            parsed = _json.loads(raw)
        except Exception as e:
            raise ValueError(f"不是合法 JSON：{e}") from None
        if not isinstance(parsed, dict):
            raise ValueError("需要 JSON 对象（{...}）")
        return {str(k): str(v) for k, v in parsed.items()}
    if t == "secret":
        return str(value or "").strip()
    return str(value or "").strip()
