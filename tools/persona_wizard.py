# -*- coding: utf-8 -*-
"""tools/persona_wizard.py — 人格构建器（多途径 · 可叠加）

设计目标（按用户要求）：
  · **简单易操作**：全部为编号选择题 + 短填空，不需要懂 YAML
  · **分情况创建**：凭空创造 / 还原真人 / 已有文本，三种入口
  · **多途径叠加**：问卷 + 自述 + 聊天记录导入，用得越多人格越完整

三条输入途径：
  1. survey   问卷 —— 交互式问答，适合"我心里大概有个样子"
  2. describe 自述 —— 一段自由文字，由模型拆解成人设字段
  3. import   语料 —— 真实聊天记录，自动提炼说话风格（最像真人）

所有途径产出都写进 `persona/draft.json`（累积，不互相覆盖），
最后 `merge` 合成 `persona/persona.yaml`。

用法：
    python tools\\persona_wizard.py              # 交互式主菜单
    python tools\\persona_wizard.py status       # 看完整度与还缺什么
    python tools\\persona_wizard.py survey       # 只做问卷
    python tools\\persona_wizard.py describe persona/my_desc.txt
    python tools\\persona_wizard.py import       # 语料导入（需先配 corpus_import.yaml）
    python tools\\persona_wizard.py merge        # 合成正式人设
"""
from __future__ import annotations

import json
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

DRAFT = os.path.join(ROOT, "persona", "draft.json")


DIMENSIONS = [
    ("identity", "身份", "姓名/年龄/性别", "survey"),
    ("relationship", "关系", "你和它的关系与距离", "survey"),
    ("personality", "性格", "关键词 + 不像什么", "survey"),
    ("flaws", "缺点", "让它不完美的那些点", "survey"),
    ("language", "说话方式", "句长/标点/口头禅", "import"),
    ("style", "风格画像", "量化指标（句长/emoji/标点率）", "import"),
    ("emotion", "情绪基线", "常态心情与波动", "survey"),
    ("interests", "喜好", "喜欢什么、讨厌什么", "survey"),
    ("examples", "示例对话", "真实对话片段（权重最高）", "import"),
    ("memory_hooks", "记忆锚点", "不能忘的人/事/约定", "describe"),
    ("taboos", "禁忌", "绝不能说的话与事", "survey"),
]



def hr(title: str = "") -> None:
    print("=" * 62)
    if title:
        print(" " + title)
        print("=" * 62)


def ask(prompt: str, default: str = "") -> str:
    tip = f"（回车用默认：{default}）" if default else "（可留空）"
    try:
        v = input(f"{prompt} {tip}\n> ").strip()
    except (EOFError, KeyboardInterrupt):
        print()
        return default
    return v or default


def choose(prompt: str, options: list[str], default: int = 1) -> int:
    """编号选择，返回 1 起的序号。最省事的输入方式。"""
    print(prompt)
    for i, o in enumerate(options, 1):
        print(f"   {i}. {o}")
    try:
        v = input(f"请输入序号（回车 = {default}）: ").strip()
    except (EOFError, KeyboardInterrupt):
        print()
        return default
    if not v:
        return default
    try:
        n = int(v)
        return n if 1 <= n <= len(options) else default
    except ValueError:
        return default





def load_draft() -> dict:
    try:
        with open(DRAFT, encoding="utf-8") as f:
            return json.load(f)
    except Exception:  
        return {"sources": [], "data": {}}


def save_draft(d: dict) -> None:
    os.makedirs(os.path.dirname(DRAFT), exist_ok=True)
    with open(DRAFT, "w", encoding="utf-8") as f:
        json.dump(d, f, ensure_ascii=False, indent=2)


def merge_into_draft(source: str, patch: dict) -> None:
    """把某途径的产出并入草稿（深合并，不覆盖已有非空值）。"""
    d = load_draft()
    if source not in d["sources"]:
        d["sources"].append(source)

    def deep(a: dict, b: dict) -> dict:
        for k, v in b.items():
            if isinstance(v, dict) and isinstance(a.get(k), dict):
                deep(a[k], v)
            elif isinstance(v, list) and isinstance(a.get(k), list):
                a[k] = a[k] + [x for x in v if x not in a[k]]
            else:
                a[k] = v
        return a

    deep(d["data"], patch)
    save_draft(d)
    print(f"\n  ✅ 已并入草稿（来源：{source}）")
    print(f"     当前已使用途径：{'、'.join(d['sources'])}")





SURVEY_CASES = {
    1: ("凭空创造一个（理想型 / 陪我的人）", "survey_create"),
    2: ("还原一个真人（朋友、亲人、在意的人）", "survey_real"),
    3: ("先随便填填，以后再慢慢调", "survey_quick"),
}


def survey() -> dict:
    hr("问卷式人设（全部选择题或短填空，可随时回车跳过）")
    print()
    case = choose("先选一个情况：", [v[0] for v in SURVEY_CASES.values()])
    mode = SURVEY_CASES[case][1]

    d: dict = {}
    print()
    print("—— 第 1 部分：基本信息 ——")
    name = ask("它叫什么名字？")
    if name:
        d.setdefault("identity", {})["name"] = name
    age = ask("多大？", "22")
    d.setdefault("identity", {})["age"] = age
    gender = choose("性别：", ["女", "男", "不设定"], 1)
    d["identity"]["gender"] = ["女", "男", "中性"][gender - 1]

    
    print()
    print("—— 第 2 部分：你和它的关系 ——")
    print("   ⚠️ 这一步最重要：**开口像不像，取决于这里**。")
    print("      关系同时是「下行地板」——好朋友不会被冷落成陌生人。")
    if mode == "survey_real":
        rel = choose("它是你的：", ["朋友", "好朋友", "亲人", "恋人 / 伴侣",
                                 "同事 / 同学", "刚认识", "其他"], 2)
        rel_txt = ["朋友", "好朋友", "亲人", "恋人", "同事", "刚认识", "其他"][rel - 1]
    else:
        rel = choose("你希望它是你的：", ["朋友", "好朋友", "恋人 / 伴侣",
                                    "倾听者（好朋友）", "刚认识", "其他"], 2)
        rel_txt = ["朋友", "好朋友", "恋人", "好朋友", "刚认识", "其他"][rel - 1]

    
    REL_MAP = {
        "朋友": "friend", "好朋友": "close_friend", "亲人": "family",
        "家人": "family", "恋人": "lover", "恋人 / 伴侣": "lover",
        "同事": "colleague", "同事 / 同学": "colleague", "刚认识": "acquaintance",
        "陌生人": "stranger", "挚友": "best_friend", "崇拜的人": "idol",
    }
    rel_key = REL_MAP.get(rel_txt, "acquaintance")
    d["relationship"] = {"type": rel_txt, "default_relation": rel_key}
    print(f"   → 已记为关系「{rel_txt}」（预设 {rel_key}）")
    d["relationship"]["address"] = {
        "you_call_me": "你",
        "i_call_you": ask("它怎么称呼你？", "你"),
    }

    
    print()
    print("—— 第 3 部分：性格 ——")
    p1 = choose("整体是哪种感觉？",
                ["安静、话不多", "温和、好相处", "活泼、话多", "有点酷、不热情"], 2)
    p2 = choose("对不感兴趣的话题会：",
                ["直接说不想聊", "敷衍两句", "还是会陪着聊", "换个话题"], 2)
    p3 = ask("用三五个词形容它（逗号分隔）", "")
    d["personality"] = {
        "keywords": [w.strip() for w in p3.replace("，", ",").split(",") if w.strip()] or
                    [["安静", "话少"], ["温和", "好相处"], ["活泼", "话多"], ["有点酷", "不热络"]][p1 - 1],
        "not": [["不热情", "不说教"], ["不装", "不糊弄"], ["不冷场", "不敷衍"],
                ["不讨好", "不话痨"]][p1 - 1],
        "flaws": [["偶尔回得慢"], ["有时候答非所问", "记性一般"],
                  ["偶尔太吵", "容易跑题"], ["偶尔冷淡", "不太主动"]][p2 - 1],
    }

    
    print()
    print("—— 第 4 部分：说话方式 ——")
    ln = choose("回复通常多长？", ["很短（几个字）", "一两句", "三五行", "看情况"], 2)
    d.setdefault("language", {})["reply_length"] = \
        ["很短", "一到两句", "三五行", "看情况"][ln - 1]
    em = choose("爱用表情吗？", ["几乎不用", "偶尔用", "经常用"], 2)
    d["language"]["emoji_habit"] = ["几乎不用", "偶尔用几个", "经常用"][em - 1]
    cp = ask("它的口头禅（逗号分隔）", "")
    if cp:
        d["language"]["catchphrases"] = [w.strip() for w in cp.replace("，", ",").split(",") if w.strip()]

    
    print()
    print("—— 第 5 部分：情绪 ——")
    b = choose("大多数时候的心情：", ["平静", "温和偏暖", "偏高冷", "活泼跳脱"], 1)
    d["emotion"] = {"baseline": {
        "mood": ["平静", "温和", "高冷", "活泼"][b - 1],
        "valence": [0.1, 0.35, -0.1, 0.45][b - 1],
        "arousal": [0.3, 0.35, 0.25, 0.65][b - 1],
    }}

    
    print()
    print("—— 第 6 部分：喜好 ——")
    likes = ask("它喜欢什么？（逗号分隔）", "")
    dislikes = ask("它不喜欢什么？（逗号分隔）", "")
    d["interests"] = {
        "likes": [w.strip() for w in likes.replace("，", ",").split(",") if w.strip()],
        "dislikes": [w.strip() for w in dislikes.replace("，", ",").split(",") if w.strip()],
    }

    
    print()
    print("—— 第 7 部分：禁忌 ——")
    d["taboos"] = {
        "never_say": ["作为AI语言模型", "很高兴为您服务", "我是助手"],
        "never_do": ["替对方做决定", "装懂"],
    }
    extra = ask("还有什么是它绝对不能说的？（可留空）", "")
    if extra:
        d["taboos"]["never_say"] += [w.strip() for w in extra.replace("，", ",").split(",") if w.strip()]

    merge_into_draft("问卷", d)
    return d





DESCRIBE_PROMPT = """下面是一段关于某个人的描述。请把它拆解成人设字段。

描述：
---
{text}
---

严格以 JSON 返回，只填描述里**明确提到**的内容，没提到的一律留空（不要编）：
{{
  "identity": {{"name": "", "age": "", "gender": ""}},
  "personality": {{"keywords": [], "not": [], "flaws": []}},
  "language": {{"tone": "", "catchphrases": [], "punctuation": "",
                "reply_length": "", "emoji_habit": ""}},
  "interests": {{"likes": [], "dislikes": []}},
  "emotion": {{"baseline": {{"mood": "", "valence": 0, "arousal": 0}}}},
  "memory_hooks": {{"never_forget": [], "important_people": [], "promises": []}},
  "relationship": {{"type": ""}}
}}
只输出 JSON。"""


def describe(path: str) -> dict:
    hr("自述文本导入")
    if not os.path.exists(path):
        print(f" 找不到文件：{path}")
        return {}
    with open(path, encoding="utf-8") as f:
        text = f.read().strip()
    if not text:
        print(" 文件为空。")
        return {}
    print(f" 已读取 {len(text)} 字，正在拆解…")

    from bridge.brain import Brain
    from bridge.reader import load_config
    from bridge.store import Store
    cfg = load_config(os.path.join(ROOT, "config.yaml"))
    st = Store(os.path.join(ROOT, cfg["storage"]["db_path"]))
    b = Brain(cfg, st)
    try:
        d = b.llm.chat_json([{"role": "user",
                              "content": DESCRIBE_PROMPT.format(text=text[:6000])}],
                            max_tokens=1200, temperature=0.3)
    except Exception as e:  
        print(f" 拆解失败：{e!r}")
        st.close()
        return {}
    st.close()
    if d.get("_parse_error"):
        print(" 模型返回无法解析，请重试或换一种写法。")
        return {}
    d.pop("_parse_error", None)
    
    def clean(o):
        if isinstance(o, dict):
            return {k: clean(v) for k, v in o.items() if clean(v) not in ("", [], {}, 0, None)}
        if isinstance(o, list):
            return [clean(x) for x in o if clean(x) not in ("", [], {}, None)]
        return o
    d = clean(d)
    print(json.dumps(d, ensure_ascii=False, indent=2)[:800])
    merge_into_draft("自述文本", d)
    return d





def corpus_import() -> dict:
    hr("聊天记录导入（最像真人）")
    cfgp = os.path.join(ROOT, "persona", "corpus_import.yaml")
    if not os.path.exists(cfgp):
        print(" 未找到配置：persona/corpus_import.yaml")
        print(" 请先复制 persona/corpus_import_template.yaml 为 corpus_import.yaml 并填写。")
        return {}
    try:
        from tools.import_corpus import run as run_import
    except Exception as e:  
        print(f" 导入模块不可用：{e!r}")
        return {}
    res = run_import(cfgp)
    if res:
        merge_into_draft("聊天记录", {"style_profile": {"enabled": True,
                                                    "file": "persona/style_profile.yaml"}})
    return res or {}





REL_CHOICES = [
    ("stranger", "陌生人", "客气、简短、有距离"),
    ("acquaintance", "刚认识", "礼貌但放松，有点好奇"),
    ("colleague", "同事/同学", "随和、就事论事"),
    ("friend", "朋友", "随意、会开玩笑、不用客套"),
    ("close_friend", "好朋友", "很随便、不用客气、会主动关心"),
    ("best_friend", "挚友", "无所不谈、可以突然说心里话"),
    ("lover", "恋人", "亲昵、会撒娇、会表达想念"),
    ("family", "家人", "家人式关心、会唠叨"),
    ("idol", "崇拜的人", "有点拘谨又高兴"),
]


def relation_cmd(args: list[str]) -> None:
    """查看 / 设置每个联系人的初始关系（写入 config.override.yaml）。"""
    import yaml
    cfgp = os.path.join(ROOT, "config.yaml")
    ovp = os.path.join(ROOT, "config.override.yaml")
    try:
        with open(cfgp, encoding="utf-8") as f:
            base = yaml.safe_load(f) or {}
    except Exception:  
        base = {}
    contacts = ((base.get("wechat") or {}).get("contacts") or [])
    if not contacts:
        print(" config.yaml 里还没有联系人（wechat.contacts）。")
        return

    hr("联系人初始关系")
    print(" 可选关系：")
    for i, (k, label, tone) in enumerate(REL_CHOICES, 1):
        print(f"   {i:>2}. {label:<8}（{k}）—— {tone}")
    print()

    
    try:
        with open(ovp, encoding="utf-8") as f:
            ov = yaml.safe_load(f) or {}
    except Exception:  
        ov = {}
    ov_contacts = ((ov.get("wechat") or {}).get("contacts") or [])
    cur = {c.get("wxid"): c.get("relation") for c in contacts}
    for c in ov_contacts:
        if c.get("relation"):
            cur[c.get("wxid")] = c["relation"]

    print(" 当前设置：")
    for c in contacts:
        print(f"   · {c.get('name')}（{c.get('wxid')}）→ "
              f"{cur.get(c.get('wxid')) or '（未设置，用默认）'}")

    if args:
        wxid = args[0]
        if len(args) < 2:
            print("\n 用法：python tools\\persona_wizard.py relation <wxid> <关系名>")
            return
        rel = args[1]
        if rel not in [k for k, _, _ in REL_CHOICES]:
            print(f"\n 未知关系：{rel}")
            return
        
        entry = {"wxid": wxid, "relation": rel}
        ov.setdefault("wechat", {})
        lst = ov["wechat"].setdefault("contacts", [])
        for e in lst:
            if e.get("wxid") == wxid:
                e["relation"] = rel
                break
        else:
            lst.append(entry)
        with open(ovp, "w", encoding="utf-8") as f:
            yaml.safe_dump(ov, f, allow_unicode=True, sort_keys=False)
        print(f"\n ✅ 已设置 {wxid} → {rel}（写入 config.override.yaml）")
        print("    重启服务后生效：结束 python.exe → 双击 run_bridge.bat")
        return

    print("\n 设置方式：")
    print("   python tools\\persona_wizard.py relation <wxid> <关系名>")
    print("   例： python tools\\persona_wizard.py relation wxid_placeholder lover")



def status(verbose: bool = True) -> dict:
    d = load_draft()
    data = d.get("data") or {}

    def has(path: str) -> bool:
        cur = data
        for p in path.split("."):
            if not isinstance(cur, dict) or p not in cur:
                return False
            cur = cur[p]
        return bool(cur)

    checks = {
        "identity": has("identity.name"),
        "relationship": has("relationship.type") or has("relationship.intimacy"),
        "personality": has("personality.keywords"),
        "flaws": has("personality.flaws"),
        "language": has("language.catchphrases") or has("language.tone"),
        "style": has("style_profile"),
        "emotion": has("emotion.baseline"),
        "interests": has("interests.likes"),
        "examples": has("examples") or has("examples_file"),
        "memory_hooks": has("memory_hooks"),
        "taboos": has("taboos.never_say"),
    }
    done = sum(1 for v in checks.values() if v)
    total = len(checks)
    pct = round(done / total * 100)

    if verbose:
        hr("人格完整度")
        print(f" 已使用途径：{'、'.join(d.get('sources') or []) or '（无）'}")
        print(f" 完整度：{done}/{total}　{pct}%\n")
        for key, label, desc, best in DIMENSIONS:
            mark = "✅" if checks.get(key) else "⬜"
            hint = "" if checks.get(key) else f"　← 建议用「{best}」补"
            print(f"  {mark} {label:<6} {desc}{hint}")
        print()
        if pct < 100:
            print("  提示：**用得越多，人格越完整**。")
            print("        聊天记录导入对「像不像」贡献最大，其次是自己写的示例对话。")
        print(f"\n  草稿：{DRAFT}")
        print("  满意后执行：python tools\\persona_wizard.py merge")
    return {"done": done, "total": total, "pct": pct, "checks": checks}





DEFAULTS = {
    "technical": {"isolate_from_workbuddy": True, "codebuddy_config_dir": ".cbconfig",
                  "allow_unknown": True, "task_routing": True,
                  "style_guard": {"enabled": False, "pass_score": 0.75,
                                  "retry_score": 0.5, "max_rewrites": 1}},
    "proactive": {"frequency": "很少", "max_per_day": 2,
                  "quiet_hours": "00:00-08:00"},
    "memory": {"episodes": True, "relationship": True, "emotion": True,
               "decay": True, "decay_halflife_days": 30, "inject_top_n": 8},
}


def merge(apply: bool = True) -> str:
    import yaml
    d = load_draft()
    data = d.get("data") or {}

    
    tpl_path = os.path.join(ROOT, "persona", "persona_template_v2.yaml")
    try:
        with open(tpl_path, encoding="utf-8") as f:
            persona = yaml.safe_load(f) or {}
    except Exception:  
        persona = {}

    def deep(a, b):
        for k, v in b.items():
            if isinstance(v, dict) and isinstance(a.get(k), dict):
                deep(a[k], v)
            else:
                a[k] = v
        return a

    deep(persona, data)
    for k, v in DEFAULTS.items():
        persona.setdefault(k, {})
        deep(persona[k], v)

    out = os.path.join(ROOT, "persona", "persona.yaml")
    hr("合成正式人设")
    if not apply:
        print(yaml.safe_dump(persona, allow_unicode=True, sort_keys=False)[:1500])
        return ""
    
    if os.path.exists(out):
        bak = out + ".bak"
        with open(out, encoding="utf-8") as f:
            old = f.read()
        with open(bak, "w", encoding="utf-8") as f:
            f.write(old)
        print(f" 原人设已备份 → {os.path.basename(bak)}")
    with open(out, "w", encoding="utf-8") as f:
        yaml.safe_dump(persona, f, allow_unicode=True, sort_keys=False)
    ident = persona.get("identity") or {}
    print(f" ✅ 已写入 {out}")
    print(f"    名字：{ident.get('name')}　年龄：{ident.get('age')}")
    print("\n 生效方式（微信里发）：")
    print("     python tools\\build_profiles.py   （或控制台「人格 → 编译人格」）")
    return out



def main() -> None:
    args = sys.argv[1:]
    cmd = args[0] if args else ""

    if not cmd:
        hr("ProjectA 人格构建器")
        print(" 三种途径可叠加使用，**用得越多，人格越完整**：\n")
        print("   1. 问卷      —— 编号选择题，最快上手")
        print("   2. 自述文本   —— 写一段话，自动拆解")
        print("   3. 聊天记录   —— 最像真人（需先配 corpus_import.yaml）")
        print()
        c = choose("现在做哪一步？", ["先看完整度", "做问卷", "导入自述文本",
                                 "导入聊天记录", "设置联系人关系", "合成正式人设"], 2)
        cmd = ["status", "survey", "describe", "import", "relation", "merge"][c - 1]
        if cmd == "describe" and len(args) < 2:
            p = ask("自述文本文件路径", "persona/my_desc.txt")
            args = ["describe", p]

    if cmd == "status":
        status()
    elif cmd == "relation":
        relation_cmd(args[1:])
    elif cmd == "survey":
        survey()
        print()
        status()
    elif cmd == "describe":
        p = args[1] if len(args) > 1 else "persona/my_desc.txt"
        describe(p)
        print()
        status()
    elif cmd == "import":
        corpus_import()
        print()
        status()
    elif cmd == "merge":
        merge()
    elif cmd == "preview":
        merge(apply=False)
    else:
        print(__doc__)


if __name__ == "__main__":
    main()
