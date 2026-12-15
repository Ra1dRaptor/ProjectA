# -*- coding: utf-8 -*-
"""tools/persona_import.py — 一键导入：检查 → 起草 → 编译 → 出审核件

给"不懂代码的人"用：只跑这一条，按提示走完就行。

    python tools/persona_import.py
    python tools/persona_import.py --dir D:\\我的角色

它做四件事，每步都会告诉你结果：
    1. 体检：材料在不在、YAML 有没有写错（写错会指到行和列）
    2. 起草：没有 persona.yaml 就先自动生成一份草稿（不覆盖手写的）
    3. 编译：产 system.*.md + report.json，有错就停下来说清楚
    4. 出审核件：记忆卡核对清单 + 人格验收清单（Word）

退出码：0=可用；1=有必须先修的问题（看输出里的 ❌）
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "tools"))

import persona_compile as pc  

NEED = ("bio.md",)
OPT = ("persona.yaml", "memory_archive.md", "timeline.md", "chapter_dates.yaml",
       "audience.yaml", "corpus.yaml")


def run(script: str, *args: str) -> int:
    return subprocess.run([sys.executable, os.path.join(ROOT, "tools", script), *args],
                          capture_output=True).returncode


def main() -> int:
    argv = sys.argv[1:]

    
    
    
    
    if "--doctor" in argv:
        from persona_pack import doctor
        return doctor(argv[argv.index("--doctor") + 1])
    if "--pack" in argv:
        from persona_pack import unpack, verify
        pfile = os.path.abspath(argv[argv.index("--pack") + 1])
        dest = (argv[argv.index("--dir") + 1] if "--dir" in argv
                else os.path.join(ROOT, "private", "input.imported-" + time.strftime("%Y%m%d-%H%M%S")))
        dest = os.path.abspath(dest)
        ok, man, errs = verify(pfile)
        print("=" * 62)
        print("ProjectA 人格包导入")
        print("=" * 62)
        print(f" 包：{pfile}")
        print(f" 名称：{(man or {}).get('name')}｜版本：{(man or {}).get('version')}")
        if not ok:
            print(f" ❌ 校验失败（{len(errs)} 项），拒绝导入：")
            for e in errs[:12]:
                print("   -", e)
            return 1
        if os.path.isdir(dest) and os.listdir(dest):
            bak = dest + ".bak-" + time.strftime("%Y%m%d-%H%M%S")
            shutil.copytree(dest, bak)
            print(f" 已备份原材料 → {bak}")
        try:
            unpack(pfile, dest)
        except Exception as e:  
            print(f" ❌ 解包失败：{e}")
            return 1
        print(f" ✅ 已解包到 {dest}")
        
        return _import_dir(dest)

    idir = (argv[argv.index("--dir") + 1] if "--dir" in argv else pc.input_dir())
    return _import_dir(os.path.abspath(idir))


def _import_dir(idir: str) -> int:
    
    external = idir != os.path.abspath(pc.input_dir())
    if external:
        os.environ["PROJECTA_PERSONA_BUILD"] = os.path.join(idir, "_build")

    print("=" * 62)
    print("ProjectA 人格导入 · 一键流程")
    print("=" * 62)
    print(f"材料目录：{idir}")

    
    print("\n[1/4] 检查材料")
    if not os.path.isdir(idir):
        print(f"  ❌ 目录不存在：{idir}")
        print("     先把材料放进去，再跑一次。最少需要一个 bio.md")
        return 1
    for n in NEED:
        ok = os.path.exists(os.path.join(idir, n))
        print(f"  {'✅' if ok else '❌'} {n}（必需）")
        if not ok:
            print("     没有 bio.md 就没有记忆卡；写 8 段以上正文再来")
            return 1
    for n in OPT:
        print(f"  {'✅' if os.path.exists(os.path.join(idir, n)) else '·'} {n}（可选）")

    
    artifacts = ("记忆卡核对清单.docx", "人格验收清单.docx", "report.json")
    bdir0 = pc.build_dir()
    before_art = {n: (os.path.getmtime(os.path.join(bdir0, n))
                      if os.path.exists(os.path.join(bdir0, n)) else None)
                  for n in artifacts}

    
    print("\n[2/4] 设定集")
    ppath = os.path.join(idir, "persona.yaml")
    if not os.path.exists(ppath):
        
        
        
        print("  没有 persona.yaml → 从原稿自动起草并启用")
        if run("persona_autodraft.py", "--dir", idir) != 0:
            print("  ❌ 起草子进程失败，导入中止")
            return 1
        draft = os.path.join(idir, "persona.autodraft.yaml")
        if os.path.exists(draft):
            try:
                body = open(draft, encoding="utf-8").read()
                if not body.lstrip().startswith("_draft"):
                    body = "_draft: true    # 自动起草；改完把这一行删掉即视为定稿\n" + body
                with open(ppath, "w", encoding="utf-8") as f:
                    f.write(body)
                print(f"  ✅ 已生成 persona.yaml（草稿）：{ppath}")
                print("     规则式起草：身份/外形/口癖/句长/修辞来自材料；"
                      "性格只给候选，values/never_say 需你补")
            except Exception as e:  
                print(f"  ❌ 起草文件写入失败：{e!r}")
                return 1
        else:
            print("  ❌ 起草失败：没生成 persona.autodraft.yaml（看上面报错）")
            return 1
    else:
        persona, ok, err = pc.load_persona_yaml(idir)
        if ok:
            print(f"  ✅ 读到了：{len(persona)} 个顶层段")
        else:
            print(f"  ❌ {err}")
            print("     修好 YAML 再跑；缩进错是最常见原因（同级对齐、子项多两个空格）")
            return 1

    
    print("\n[3/4] 编译")
    rep = pc.compile_all(input_dir_override=idir)
    print(f"  卡片 {rep['cards']}｜分期 {len(rep['periods'])}｜产物 {len(rep['artifacts'])}"
          f"｜评分 {rep['score']}（{rep['tier']}）")
    if rep.get("errors"):
        print("  ❌ 必须先修：")
        for e in rep["errors"]:
            print(f"     · {e}")
    if rep.get("next_actions"):
        print("  下一步：")
        for i, a in enumerate(rep["next_actions"], 1):
            print(f"     {i}. {a}")

    
    print("\n[4/4] 生成审核件")
    if run("persona_card_review.py", "--dir", idir) != 0:
        print("  ❌ 卡片审核子进程失败，导入中止")
        return 1
    if run("persona_accept.py", "--dir", idir) != 0:
        print("  ❌ 验收子进程失败，导入中止")
        return 1
    bdir = pc.build_dir()
    stale_art: list[str] = []
    for n in artifacts:
        p = os.path.join(bdir, n)
        m = os.path.getmtime(p) if os.path.exists(p) else None
        fresh = m is not None and (before_art[n] is None or m > before_art[n])
        print(f"  {'✅' if fresh else '❌'} {n}{'（本轮生成）' if fresh else '（缺失或未更新）'}")
        if not fresh:
            stale_art.append(n)

    print("\n" + "=" * 62)
    if rep.get("errors") or stale_art:
        print("结果：**还不能用**——按上面 ❌ 修完再来一次")
        return 1
    print("结果：可以用了。建议顺序：")
    print("  1) 打开 记忆卡核对清单.docx，把不该记的划掉（保留列写 ×）")
    print("  2) 打开 人格验收清单.docx，照着问助手，勾符合/不符")
    print("  3) 不符的按「依据字段」改 persona.yaml，然后重跑本脚本")
    return 0


if __name__ == "__main__":
    sys.exit(main())
