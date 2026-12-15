# -*- coding: utf-8 -*-
"""ProjectA 安装、只读环境体检和首次配置。"""
from __future__ import annotations

import argparse
from getpass import getpass
import json
import os
from pathlib import Path
import platform
import shutil
import subprocess
import sys
import sysconfig
import tempfile

ROOT = Path(__file__).resolve().parent
CORE = {
    "wechatauto": "微信自动化", "win32api": "Windows 接口", "pyperclip": "剪贴板",
    "PIL": "图像处理", "psutil": "进程信息", "colorama": "终端输出", "cryptography": "加密支持",
    "yaml": "配置解析", "cv2": "图像识别", "pyautogui": "键鼠兜底", "zstandard": "压缩",
    "openpyxl": "Excel", "pptx": "PPT", "xlrd": "旧版 Excel", "pypdf": "PDF",
    "uiautomation": "界面自动化", "comtypes": "COM 接口",
}
OPTIONAL = {
    "faster_whisper": "语音转写", "onnxruntime": "声音事件", "imageio_ffmpeg": "增强视频解码",
    "playwright": "浏览器补抓", "winsdk": "Windows OCR 兜底",
}


def ask(prompt: str, default: str = "", *, required: bool = False) -> str:
    tip = f"（默认 {default}）" if default else ""
    while True:
        value = input(f"{prompt}{tip}：").strip() or default
        if value or not required:
            return value
        print("此项必填。")


def ask_yes(prompt: str, default: bool = False) -> bool:
    value = input(f"{prompt} [{'Y/n' if default else 'y/N'}]：").strip().lower()
    return value in ("y", "yes", "是", "1") if value else default


def platform_status() -> tuple[bool, str]:
    target = sysconfig.get_platform().lower()
    host = platform.machine()
    label = f"{platform.python_version()} / Python {target} / 主机 {host}"
    if sys.platform != "win32" or target not in {"win-amd64", "win-arm64"} or sys.version_info < (3, 12):
        return False, f"{label}；需要 Windows 64 位及 Python 3.12+"
    if target == "win-arm64":
        return True, f"{label}；原生 ARM64 兼容性待实机复验，核心依赖必须有匹配构建"
    return True, f"{label}；Windows x64 解释器，ARM 主机上按 x64 目标检查，不等同原生 ARM64"


def _probe_paths() -> dict:
    """只探路径是否存在，不创建目录/缓存，也不打开微信会话。"""
    root = Path(ROOT)
    home = Path.home()
    try:
        cache = json.loads((root / "data/paths.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        cache = {}
    if not isinstance(cache, dict):
        cache = {}
    local = Path(os.environ.get("LOCALAPPDATA") or home / "AppData/Local")
    program = Path(os.environ.get("ProgramFiles") or "C:/Program Files")

    def first(paths, is_dir=False):
        for val in paths:
            if val and isinstance(val, (str, Path)):
                p = Path(val)
                if p.is_dir() if is_dir else p.is_file():
                    return str(p)
        return None

    node = first([cache.get("node"), os.environ.get("PROJECTA_NODE"), shutil.which("node"),
                  *sorted(home.glob(".workbuddy/binaries/node/versions/*/node.exe"), reverse=True)])
    cli = first([cache.get("cli"), os.environ.get("PROJECTA_CLI"),
                 *(base / "WorkBuddy/resources/app.asar.unpacked/cli/bin/codebuddy"
                   for base in (local / "Programs", program))])
    wechat = first([cache.get("wechat_data"), os.environ.get("PROJECTA_WECHAT_DATA"),
                    home / "Documents/xwechat_files", home / "Documents/WeChat Files"], True)
    return {"node": node, "cli": cli, "wechat_data": wechat}


def _probe_dependencies() -> tuple[list[str], list[str]]:
    
    modules = CORE | OPTIONAL
    command = (
        "import importlib,json,sys,contextlib,io\n"
        "fail={}\n"
        "with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):\n"
        " for name in sys.argv[1:]:\n"
        "  try: importlib.import_module(name)\n"
        "  except Exception as exc: fail[name]=type(exc).__name__\n"
        "print(json.dumps(fail))\n"
    )
    try:
        with tempfile.TemporaryDirectory(prefix="projecta-deps-") as work:
            proc = subprocess.run([sys.executable, "-IB", "-c", command, *modules], cwd=work,
                                  capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=90)
        if proc.returncode:
            return [f"依赖导入探测进程退出码 {proc.returncode}"], []
        failures = json.loads(proc.stdout.splitlines()[-1])
    except (OSError, ValueError, IndexError, subprocess.TimeoutExpired) as exc:
        return [f"依赖导入探测失败（{type(exc).__name__}）"], []
    return tuple([f"{mod}（{label}，{failures[mod]}）" for mod, label in group.items() if mod in failures]
                 for group in (CORE, OPTIONAL))


def _load_yaml_file(path: Path) -> dict:
    import yaml
    if not path.is_file():
        raise FileNotFoundError(path.name)
    data = yaml.safe_load(path.read_bytes())
    if not isinstance(data, dict):
        raise ValueError("配置必须是 YAML 映射")
    return data


def _merge(base: dict, patch: dict) -> dict:
    for name, value in patch.items():
        if isinstance(value, dict) and isinstance(base.get(name), dict):
            _merge(base[name], value)
        else:
            base[name] = value
    return base


def configuration_status() -> tuple[str, dict, list[str]]:
    root = Path(ROOT)
    try:
        cfg = _load_yaml_file(root / "config.yaml")
        for name in ("config.secret.yaml", "config.override.yaml"):
            path = root / name
            if path.exists():
                _merge(cfg, _load_yaml_file(path))
    except FileNotFoundError:
        return "unconfigured", {}, ["缺少公开基础配置"]
    except Exception as exc:
        return "invalid", {}, [f"配置读取或解析失败（{type(exc).__name__}）"]

    def nonempty(value):
        return isinstance(value, str) and bool(value.strip())

    llm, wechat = cfg.get("llm"), cfg.get("wechat")
    if not isinstance(llm, dict) or not isinstance(wechat, dict):
        return "invalid", cfg, ["llm 或 wechat 配置段不是映射"]
    contacts = wechat.get("contacts", [])
    if not isinstance(contacts, list) or any(not isinstance(c, dict) for c in contacts):
        return "invalid", cfg, ["联系人配置不是列表映射"]
    problems = []
    if not all(nonempty(llm.get(k)) for k in ("base_url", "model", "api_key")):
        problems.append("模型接口、模型名或访问密钥未配置")
    targets = [c.get("wxid") for c in contacts] if contacts else [wechat.get("target_wxid")]
    deleted = set(w for w in wechat.get("contact_deletes", []) if isinstance(w, str)) if isinstance(wechat.get("contact_deletes", []), list) else set()
    if not any(nonempty(w) and w.strip() != "wxid_placeholder" and w not in deleted for w in targets):
        problems.append("未配置有效的自测或使用会话")
    return ("unconfigured" if problems else "ready"), cfg, problems


def check_env(verbose: bool = True) -> dict:
    supported, architecture = platform_status()
    if supported:
        info = _probe_paths()
        core_missing, opt_missing = _probe_dependencies()
    else:
        info = {"node": None, "cli": None, "wechat_data": None}
        core_missing, opt_missing = [], []
    deps_ok = supported and not core_missing
    agent_ok = bool(info.get("node") and info.get("cli"))
    config_state, cfg, problems = configuration_status() if deps_ok else ("unchecked", {}, [])
    agent = cfg.get("agent") if isinstance(cfg.get("agent"), dict) else {}
    info.update(supported=supported, architecture=architecture, deps_ok=deps_ok, agent_ok=agent_ok,
                deps_core_missing=core_missing, deps_opt_missing=opt_missing,
                config_state=config_state, config_problems=problems,
                ok=bool(deps_ok and info.get("wechat_data") and config_state == "ready"))
    if verbose:
        print(f"[{'OK' if supported else 'FAIL'}] 平台：{architecture}")
        print(f"[{'OK' if info['wechat_data'] else 'FAIL'}] 微信数据目录：" +
              ("已发现（未访问会话）" if info["wechat_data"] else "未发现或未检查"))
        print(f"[{'OK' if deps_ok else 'FAIL'}] 核心依赖：" +
              ("未检查" if not supported else "、".join(core_missing) or "导入通过"))
        print("[选配] 可选组件：" + ("未检查" if not supported else "、".join(opt_missing) or "导入通过"))
        if agent.get("enabled") is not True:
            print("[模式] 无 Agent：聊天、记忆、人格和商家功能不依赖 Agent；任务派发关闭。")
        elif agent.get("selected", "workbuddy") == "workbuddy" and not agent_ok:
            print("[选配] WorkBuddy 的 Node 或 CLI 未找到；聊天不受影响，不能使用该 Agent 派发任务。")
        else:
            print("[选配] 配置启用了任务代理；体检未验证代理登录或任务派发。")
        if config_state == "ready":
            print("[OK] 已找到有效配置字段；未验证微信送达或模型接口连通。")
            sender = cfg.get("sender") or {}
            print("[发送] " + ("真实发送开关已启用。" if isinstance(sender, dict) and sender.get("dry_run") is False
                              else "干跑：不会真实发送。"))
        elif config_state == "unconfigured":
            print("[待配置] 尚未完成首次向导（清洁机安装前属正常状态）：" + "；".join(problems))
            print("        安装前诊断请用 --check；完成 python install.py 向导后再用 --check-ready 做完整检查。")
        else:
            print("[FAIL] 配置：" + ("；".join(problems) or "核心环境不就绪，未检查"))
    return info


def install_deps(offline: bool = False) -> bool:
    root = Path(ROOT)
    try:
        req = (root / "requirements-core.txt").read_text(encoding="utf-8").splitlines()
        packages = [s.strip() for s in req if s.strip() and not s.lstrip().startswith("#")]
        packages.remove("wechatauto-replica")
        flags = ["--no-cache-dir"]
        if offline:
            wheels = root / "vendor/wheels"
            if not wheels.is_dir() or not any(wheels.glob("*.whl")):
                print("[FAIL] 缺少 vendor/wheels；离线模式不会回退到网络。")
                return False
            flags.extend(["--only-binary=:all:", "--no-index", "--find-links", str(wheels)])
        steps = (("微信自动化主体", ["--no-deps", "wechatauto-replica"]), ("其余核心依赖", packages))
        for label, args in steps:
            proc = subprocess.run([sys.executable, "-m", "pip", "--isolated", "install", *flags, *args],
                                  cwd=root, capture_output=True, text=True, errors="replace", timeout=900)
            if proc.returncode:
                print(f"[FAIL] {label}安装失败（pip 退出码 {proc.returncode}）。"
                      "检查对应 Python 版本、架构和依赖来源是否兼容。")
                return False
            print(f"[OK] {label}安装步骤已完成。")
    except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
        print(f"[FAIL] 核心依赖安装异常（{type(exc).__name__}）。")
        return False
    return True


def _save_config(name: str, patch: dict) -> None:
    import yaml
    root = Path(ROOT)
    path = root / name
    previous = _load_yaml_file(path) if path.exists() else {}
    fd, temporary = tempfile.mkstemp(prefix=".projecta-", suffix=".installing", dir=root)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            yaml.safe_dump(_merge(previous, patch), f, allow_unicode=True, sort_keys=False)
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)


def wizard(agent_available: bool) -> bool:
    print("首次配置；留空项不会被当作成功。默认只干跑。")
    url = ask("模型接口地址", "https://api.deepseek.com", required=True)
    model = ask("模型名", required=True)
    key = getpass("模型访问密钥（不回显）：").strip()
    if not key:
        print("[FAIL] 访问密钥未输入，未写入配置。")
        return False
    wxid = ask("自测会话的 wxid", required=True)
    if wxid == "wxid_placeholder":
        print("[FAIL] 占位会话不是有效的自测会话，未写入配置。")
        return False
    name = ask("微信中显示的会话名（用于发送）", required=True)
    tasks = agent_available and ask_yes("启用 WorkBuddy 任务派发（仍需在控制台设置执行词）")
    profile = "public_b" if ask("公开人格：1=默认，2=书店店员", "1") == "2" else "public_a"
    
    
    try:
        existing = _load_yaml_file(Path(ROOT) / "config.override.yaml")
    except (FileNotFoundError, ValueError):
        existing = {}
    contacts = existing.get("wechat", {}).get("contacts") or []
    contacts = [c for c in contacts if isinstance(c, dict) and c.get("wxid") != wxid]
    contacts.append({"wxid": wxid, "name": name,
                     "mode": "full" if tasks else "chat_only"})
    _save_config("config.secret.yaml", {"llm": {"base_url": url, "model": model, "api_key": key}})
    _save_config("config.override.yaml", {
        "wechat": {"contacts": contacts, "send_channel": "keymouse",
                   "allow_memory_write": False},
        "agent": {"enabled": tasks, **({"selected": "workbuddy"} if tasks else {})},
        "persona": {"default_profile": profile},
        "sender": {"dry_run": True},
    })
    print("[OK] 已保存配置；未发送任何消息，未验证模型连通。")
    return True


def setup_autostart() -> bool:
    root = Path(ROOT)
    bat = root / "run_bridge.bat"
    appdata = os.environ.get("APPDATA")
    if not appdata:
        print("[FAIL] APPDATA 未设置，无法配置开机自启。")
        return False
    startup = Path(appdata) / "Microsoft/Windows/Start Menu/Programs/Startup"
    if not bat.is_file() or not startup.is_dir():
        print("[FAIL] 缺少启动脚本或当前用户启动文件夹。")
        return False
    try:
        import win32com.client
        link = startup / "ProjectA.lnk"
        shell = win32com.client.Dispatch("WScript.Shell")
        shortcut = shell.CreateShortcut(str(link))
        shortcut.TargetPath = str(bat)
        shortcut.WorkingDirectory = str(root)
        shortcut.WindowStyle = 7
        shortcut.Description = "ProjectA"
        shortcut.Save()
        if not link.is_file():
            raise OSError("快捷方式未落盘")
    except Exception as exc:
        print(f"[FAIL] 未能配置开机自启（{type(exc).__name__}）。")
        return False
    print("[OK] 已配置当前用户开机自启；未启动服务。")
    return True


def path_warnings() -> list[str]:
    path = str(Path(ROOT).absolute())
    return [msg for condition, msg in ((" " in path, "路径含空格"),
                                       (not path.isascii(), "路径含非 ASCII 字符"),
                                       ("Program Files" in path, "路径可能需要额外写权限"),
                                       ("OneDrive" in path, "同步目录可能造成写入冲突"),
                                       (len(path) > 120, "路径较长")) if condition]


def _compile_profiles(cfg: dict) -> bool:
    prof = cfg.get("persona") or {}
    script = "build_profiles.py" if prof.get("profiles") else "persona_compile.py"
    root = Path(ROOT)
    proc = subprocess.run([sys.executable, str(root / "tools" / script)], cwd=root,
                          capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=300)
    if proc.returncode or "必须修的问题" in (proc.stdout or ""):
        print(f"[FAIL] 人格编译未通过（{script}，退出码 {proc.returncode}）。")
        return False
    print("[OK] 人格编译步骤通过。")
    return True


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    mode = ap.add_mutually_exclusive_group()
    mode.add_argument("--check", action="store_true",
                      help="安装前只读诊断：平台/微信目录/核心依赖通过即退出 0（未配置不算失败）")
    mode.add_argument("--check-ready", action="store_true",
                      help="安装后完整检查：环境与有效配置均就绪才退出 0")
    mode.add_argument("--autostart", action="store_true", help="只设置当前用户开机自启")
    ap.add_argument("--yes", "--silent", action="store_true", help="仅复用现有有效配置")
    deps = ap.add_mutually_exclusive_group()
    deps.add_argument("--offline", action="store_true", help="只从 vendor/wheels 安装核心依赖")
    deps.add_argument("--skip-deps", action="store_true", help="不安装依赖，仍要求核心导入通过")
    args = ap.parse_args(argv)
    for warning in path_warnings():
        print(f"[提示] {warning}")

    try:
        if args.autostart:
            return 0 if setup_autostart() else 1
        env = check_env()
        if args.check:
            pre_ok = bool(env["supported"] and env["deps_ok"] and env.get("wechat_data")
                          and env.get("config_state") in ("unconfigured", "ready"))
            if pre_ok:
                print("[OK] 安装前诊断通过；下一步运行 python install.py 完成首次配置。")
            else:
                print("[FAIL] 安装前诊断未通过：请先解决平台、微信目录、核心依赖或无效配置问题。")
            return 0 if pre_ok else 1
        if args.check_ready:
            if env["ok"]:
                print("[OK] 完整检查通过：环境与有效配置均就绪；未验证微信送达或模型连通。")
            else:
                print("[FAIL] 完整检查未通过：请完成安装向导并确认平台/依赖/配置均就绪。")
            return 0 if env["ok"] else 1
        if not env["supported"] or not env["wechat_data"]:
            print("[FAIL] 平台或微信目录不符合安装前提；未开始安装。")
            return 1
        if not env["deps_ok"]:
            if args.skip_deps or (not args.yes and not ask_yes("是否安装缺少的核心依赖", True)):
                print("[FAIL] 核心依赖缺失，安装未完成。")
                return 1
            if not install_deps(args.offline):
                return 1
            
            result = subprocess.run([sys.executable, str(Path(ROOT) / "install.py"), "--skip-deps",
                                     *(["--yes"] if args.yes else [])], cwd=ROOT)
            return result.returncode
        config_state, cfg, problems = configuration_status()
        if config_state == "invalid":
            print("[FAIL] 配置不可解析，未覆盖既有配置：" + "；".join(problems))
            return 1
        if config_state != "ready" and not args.yes:
            if not (Path(ROOT) / "config.yaml").is_file():
                print("[FAIL] 缺少基础配置；请确认公开候选包完整解压。")
                return 1
            if not wizard(env["agent_ok"]):
                return 1
            config_state, cfg, problems = configuration_status()
        if config_state != "ready":
            print("[FAIL] 未达到首次配置条件：" + "；".join(problems))
            return 1
        if not _compile_profiles(cfg):
            return 1
        from tools import supervisor
        ok, _ = supervisor.healthcheck(verbose=False)
        if not ok:
            print("[FAIL] 启动前自检未通过；服务未启动。")
            return 1
        print("[OK] 安装与启动前自检通过；未启动服务，也未验证送达。"
              " 使用安装时的同一个 Python 解释器运行 tools/supervisor.py。")
        return 0
    except (EOFError, KeyboardInterrupt):
        print("[FAIL] 安装取消，未宣称完成。")
    except Exception as exc:
        print(f"[FAIL] 安装未完成（{type(exc).__name__}）。")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
