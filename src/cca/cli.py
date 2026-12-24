"""命令行入口：参数解析、帮助、分发。业务逻辑都在别的模块。"""

from __future__ import annotations

import contextlib
import difflib
import importlib
import os
import shutil
import subprocess
import sys
import unicodedata
from pathlib import Path

from cca.config import COMMAND_USAGE, REMOVED_COMMANDS
from cca.errors import die, note, say, warn


def did_you_mean(word: str, options) -> str:
    """给拼错的 flag 猜一个最接近的候选（stdlib difflib），猜不出返回空串。"""
    hits = difflib.get_close_matches(word, list(options), n=1, cutoff=0.6)
    return hits[0] if hits else ""

def parse_flags(args: list, bool_flags: tuple, value_flags: tuple = (), usage: str = "",
                multi_flags: tuple = ()) -> tuple:
    """拆 `--flag` / `--flag=值` 两种写法，返回 (位置参数, {flag: True 或 值})。

    **未知 flag 一律报错**，不静默忽略 —— 静默忽略是最坏的失败方式：`cca switch 002 --cary`
    看着像成功了，其实什么都没接管。只有 `=` 形式带值，所以 `--only` 裸写仍是它自己的含义
    （进交互选择），不会把后面的位置参数吃掉。

    `multi_flags` 里的参数可重复，值按出现顺序收进列表（`--only=a --only=b` → `["a", "b"]`）。
    """
    rest, flags = [], {}
    for arg in args:
        head, _, value = arg.partition("=")
        if head in multi_flags:
            flags.setdefault(head, []).append(value)
        elif head in value_flags:
            flags[head] = value
        elif arg in bool_flags:
            flags[arg] = True
        elif arg.startswith("-") and arg != "-":
            hint = did_you_mean(arg, tuple(bool_flags) + tuple(value_flags) + tuple(multi_flags))
            die(
                f"未知参数 {arg}"
                + (f"；是想用 {hint} 吗？" if hint else "")
                + (f"\n用法: {usage}" if usage else "")
            )
        else:
            rest.append(arg)
    return rest, flags

def merge_space_value_flags(args: list, value_flags: tuple) -> list:
    """把 `--flag value` 合成 `--flag=value`（`parse_flags` 只认 `=` 形式）。

    只给 `cca model` 用：它要收 slug，写成 `--main openrouter/free` 最自然。
    """
    out, index = [], 0
    while index < len(args):
        arg = str(args[index])
        if arg in value_flags and index + 1 < len(args) and not str(args[index + 1]).startswith("-"):
            out.append(f"{arg}={args[index + 1]}")
            index += 2
            continue
        out.append(arg)
        index += 1
    return out

# 总帮助：按"要干什么"分组，一行一条。加命令只改这张表，对齐交给 usage()。
HELP_SECTIONS = (
    ("启动（号写在命令里，后面的参数原样交给 claude）", (
        ("cca <号> [claude 参数…]", "例：cca ds · cca 002 -c · cca 002 -r <完整id>"),
        ("cca <号> --bg '<任务>'", "在这个号上起一个后台会话"),
    )),
    ("看", (
        ("cca ls [--active] [--wide]", "号面板：每个号的额度（已用 % + 重置时刻）和重置卡；--active 只看订阅有效的"),
        ("cca reset <号> [--yes]", "用一张重置卡清掉这个号撞到的额度（先列卡、再确认）"),
        ("cca status [<号>]", "每个号一段摘要；带号 = 单号详情和后台会话"),
        ("cca agents [--all]", "跨号会话总表：现在每条会话在哪个号、什么状态（只看）"),
        ("cca sessions [--all]", "能续的会话（会话不绑号，任何号都能续）"),
        ("cca which <号>", "这个号是谁：目录 / 类型 / 端点"),
        ("cca accounts --json", "能派活的号（类型、模型家族、额度、能不能用），按推荐顺序"),
        ("cca session find|wake <会话>", "会话在哪个号；wake --deliver=- 没在跑就在原号续上再投一句"),
    )),
    ("会话与额度", (
        ("cca handoff <源号> <目标号>", "把后台会话搬到另一个号接着跑"),
        ('cca fork <名字> --from <会话> "<交办>"', "从一条会话分出一条独立的后台会话接手一块活（会话里不用 --from，模型自己就能敲）"),
        ("cca wake <号>", "额度重置后在原号叫醒选中的会话（睡前排上）"),
        ("cca watchdog [status]", "常驻的额度看门狗：到提醒点的后台会话换号、撞墙的叫醒（自动起）"),
        ("cca quota-hint [<号>]", "额度快满时换不换、换到哪；不写号 = 现在先用哪个号"),
        ("cca stop-bg <号>|--all", "停掉后台会话（只停不删）；--all 换 workspace 前用，会记下清单"),
        ("cca resume-bg", "换 workspace 后照 stop-bg --all 的清单在原号续上"),
        ("cca trim <会话id>", "把超限会话的历史裁到窗口内（先备份）"),
        ("cca reset-session-id <会话id> | --all", "替换一条或全部会话的 session id（同步插件缓存，默认备份）"),
    )),
    ("号", (
        ("cca add <号>", "建订阅号并登录"),
        ("cca add <号> --provider deepseek --key-stdin", "建 API 号；自备端点用 --url"),
        ("cca add <号> --acp", "建 ACP 号（默认 agy acp，HOME 隔离在号目录里），只能派活"),
        ("cca login <号> · cca logout <号>", "登录 / 登出；API 号用 login 换 key"),
        ("cca model [<号>] · cca models <号>", "看或改模型映射 · 看端点上有哪些模型"),
        ("cca mv <旧号> <新号> · cca rm <号>", "改名 · 删本地配置（对话留在共享池）"),
        ("cca new <号> [--isolated]", "只建目录；--isolated 不共享会话，用 cca import 导入"),
    )),
    ("sideagent（另一个号上的会话帮你干活；派活在对话里用 sideagent_* 工具）", (
        ("cca mcp install --all", "注册 MCP 工具（新建的号会自动注册）"),
        ("cca plugin install --all", "装面板插件"),
        ("cca translator install --all", "开启中/英翻译显示插件（不需要常驻服务）"),
        ("cca sideagent hook install --all", "挂上会话的「请确认」转到面板上点"),
    )),
    ("设置与维护", (
        ("cca set proxy <号>|--global <url|none>", "代理，单号优先；其余设置见 cca set --help"),
        ("cca prompt [replace|restore]", "把系统提示里那段“两用工具要授权”等长换成空格"),
        ("cca sync <号>", "按默认 settings 重新播种（~/.cca/defaults/settings.json）"),
        ("cca doctor [--online]", "体检"),
        ("cca clean [--dry-run]", "清理账号根目录遗留的原子写临时文件"),
        ("cca version", "版本"),
    )),
)


def _display_width(text: str) -> int:
    return sum(2 if unicodedata.east_asian_width(ch) in "WF" else 1 for ch in text)


HELP_COLUMN_MAX = 40   # 命令列最宽多少；更长的命令说明另起一行


def usage() -> str:
    width = max(w for _, rows in HELP_SECTIONS for cmd, _ in rows
                if (w := _display_width(cmd)) <= HELP_COLUMN_MAX)
    lines = ["cca — 一台机器上管多个 Claude Code 号（订阅号 / API 号），会话在号之间互通"]
    for title, rows in HELP_SECTIONS:
        lines += ["", title]
        for cmd, desc in rows:
            pad = width - _display_width(cmd)
            # 太长的命令（建 API 号那条）单独一行，说明另起一行缩进对齐
            lines.append(f"  {cmd}{' ' * (pad + 2)}{desc}" if pad >= 0
                         else f"  {cmd}\n  {' ' * (width + 2)}{desc}")
    lines += ["", ("每个子命令都有 cca <命令> --help。没有默认号：写谁就是谁；"
                   "不经 cca 直接跑 claude 用的是 ~/.claude。")]
    return "\n".join(lines) + "\n"

def _ensure_prompt_patch(exe: str) -> None:
    """启动前确保系统提示补丁在这份文件上。

    幂等：指纹（路径+大小+mtime）没变就直接返回，不读那 366MB。升级换了新文件才会真正动手。
    任何异常都只提示一行，绝不拦住启动。
    """
    try:
        from cca import prompt_patch as pp  # noqa: PLC0415 - 只在不命中缓存时才需要
        from cca.paths import prompt_patch_cache_file, prompt_rules_file  # noqa: PLC0415

        cache_file = prompt_patch_cache_file()
        if not pp.enabled(cache_file):
            return
        path = Path(exe).resolve()
        if not pp.needs_work(path, cache_file):
            return
        result = pp.apply_to(path, pp.load_rules(prompt_rules_file()), cache_file)
        if result["status"] == "patched":
            note(f"系统提示补丁：{path.name} 改了 {result['hits']} 处")
        elif result["status"] == "nomatch":
            note(f"系统提示里没匹配到要删的那句（{path.name}），可能这版改过措辞；文件没动")
    except Exception as exc:  # noqa: BLE001 - 补丁失败不该影响起会话
        note(f"系统提示补丁跳过：{exc}")


def cmd_run(name_or_none, claude_args: list) -> int:
    from cca.account.lifecycle import (  # noqa: PLC0415 - lifecycle 顶部导入本模块，延迟破环
        no_browser_env,
    )
    from cca.account.model import require_profile  # noqa: PLC0415 - 启动路径才需要，保持惰性导入
    from cca.account.store import ensure_onboarding_flag  # noqa: PLC0415
    from cca.api.client import (  # noqa: PLC0415
        api_launch_args,
        check_api_profile,
        identity_banner,
        models_banner,
    )
    from cca.env import launch_env  # noqa: PLC0415
    from cca.session.push import (  # noqa: PLC0415 - push 顶部导入本模块，延迟破环
        background_guard,
        clear_stale_resume_job,
    )

    name = require_profile(name_or_none, usage="cca <profile> [claude 参数…]")
    check_api_profile(name)
    from cca.account import tier  # noqa: PLC0415
    if tier.is_plan_profile(name):
        # 套餐号（订阅号 / 套餐 API 号）起会话：顺手保证额度看门狗在（全机一个，没事可做自己退出）；
        # 它出什么事都不该拦住启动
        from cca.session.watchdog import ensure_running  # noqa: PLC0415 - 用到才导入

        with contextlib.suppress(Exception):
            ensure_running()
    background_guard(name)
    from cca.account import off  # noqa: PLC0415

    if off.why(name):
        note(f"{name} 已停用（{off.why(name)}）：照样起，只是 sideagent / 换号不会选它；恢复用 cca set on {name}")
    if sys.stderr.isatty():
        print(f"→ 账号 {name} [{identity_banner(name)}]{models_banner(name)}", file=sys.stderr)  # noqa: T201 - CLI 输出边界
    if ensure_onboarding_flag(name):
        note(f"{name}: 已补上 hasCompletedOnboarding —— 该号首次交互启动不会再走引导")
    exe = shutil.which("claude")
    if not exe:
        die("找不到 claude 可执行文件，请确认已安装且在 PATH 中")
    _ensure_prompt_patch(exe)
    claude_args, pending = _keep_name_on_bg_resume(name, claude_args)
    claude_args = api_launch_args(name, claude_args)
    clear_stale_resume_job(name, claude_args)
    _sanitize_resume(name, claude_args)
    env = launch_env(name, claude_args)
    env.update(no_browser_env(name))          # 界面里用 /login 时也只打链接，不去 open 浏览器
    if pending:
        return _bg_resume_then_deliver(name, exe, claude_args, env, pending)
    os.execvpe(exe, [exe, *claude_args], env)  # noqa: S606 - 这里就是要用 claude 可执行文件替换当前进程
    return 0  # 不会到达

# 不带值的 claude 选项：位置参数紧跟在它们后面时，一定是提示词而不是选项的值
_BOOL_FLAGS = frozenset({"--bg", "--background", "--verbose", "--dangerously-skip-permissions",
                         "--fork-session", "--ide", "--debug"})


def _trailing_prompt(claude_args: list) -> str:
    """参数最后的提示词；认不准（最后一个可能是某个选项的值）就当没有，原样放过。"""
    if len(claude_args) < 2:  # noqa: PLR2004
        return ""
    last, prev = str(claude_args[-1]), str(claude_args[-2])
    if last.startswith("-"):
        return ""
    return last if prev in _BOOL_FLAGS or not prev.startswith("-") else ""


def _keep_name_on_bg_resume(name: str, claude_args: list) -> tuple[list, tuple]:
    """`cca <号> --bg -r <编号> "<提示>"`：有名字的会话把启动提示换成 `/rename <原名>`，提示等登记好再投。

    直接把提示当启动提示，CC 会按提示给会话另起名字、盖掉原名（11-14 closed-loop-engine 被别的会话
    这样叫醒，变成 golden-block-digest-runfields）。返回 (改好的参数, (完整编号, 待投的话))；不用改返回原参数和空元组。
    """
    from cca.paths import profile_dir  # noqa: PLC0415
    from cca.session.native import resume_launch  # noqa: PLC0415
    from cca.session.transcript import find_transcript, resume_id  # noqa: PLC0415

    session = resume_id(claude_args)
    if not session or not any(a in ("--bg", "--background") for a in claude_args):
        return claude_args, ()
    prompt = _trailing_prompt(claude_args)
    # 斜杠命令（如 /rename）只有当启动提示才执行，当消息送进去不执行：原样放过
    if not prompt or prompt == session or prompt.startswith("/"):
        return claude_args, ()
    path = find_transcript(session, profile_dir(name) / "projects")
    if path is None:
        return claude_args, ()
    launch, pending = resume_launch(name, path.stem, prompt, path=path)
    if not pending:
        return claude_args, ()
    return [*claude_args[:-1], *launch], (path.stem, pending)


def _bg_resume_then_deliver(name: str, exe: str, claude_args: list, env: dict, pending: tuple) -> int:
    """后台续跑：先起（启动提示是 /rename），登记好以后把原提示作为消息送进去。"""
    from cca.session.native import deliver_after_resume  # noqa: PLC0415

    r = subprocess.run([exe, *claude_args], env=env, check=False)  # noqa: S603 - exe 来自 shutil.which
    if r.returncode != 0:
        return r.returncode
    full, text = pending
    error = deliver_after_resume(name, full, text)
    if error:
        warn(f"会话已续上，但提示没送进去：{error}；可以用 cca {name} attach {full[:8]} 自己发")
        return 1
    note(f"保留了原名，提示已作为消息送到 {full[:8]}")
    return 0

def _sanitize_resume(name: str, claude_args: list) -> None:
    """续会话前按目标号清掉历史里它不认的内容（Gemini 签名 / GLM 内建工具块）。

    会话还活着就不动记录：进程手里是改写前的历史，覆盖会丢新回合（停了再续就会清）。
    """
    from cca.paths import profile_dir  # noqa: PLC0415
    from cca.session.transcript import (  # noqa: PLC0415 - 只在续会话时需要
        resume_id,
        session_live,
        strip_session,
    )

    session = resume_id(claude_args)
    if not session:
        return
    if session_live(session):
        note("这条会话还有进程在跑，这次不改写记录（停了再续就会清）")
        return
    cleaned = strip_session(session, profile_dir(name) / "projects", account=name)
    if cleaned:
        note(f"清掉了 {cleaned.describe()}，接着跑")


def cmd_version() -> int:
    from cca.paths import repo_root  # noqa: PLC0415 - 用到才导入

    vf = repo_root() / "VERSION"
    ver = vf.read_text(encoding="utf-8").strip() if vf.is_file() else "unknown"
    say(f"claude-acct {ver}")
    return 0

# 子命令 -> (模块, 函数名)：只在真的命中时才 import，避免每个 `cca version` / `sideagent latest`
# 子进程都加载整棵业务模块树（0.2 秒级固定启动成本）。
_LAZY_COMMANDS = {
    "new": ("cca.account.lifecycle", "cmd_new"),
    "import": ("cca.account.lifecycle", "cmd_import"),
    "add": ("cca.account.lifecycle", "cmd_add"),
    "login": ("cca.account.lifecycle", "cmd_login"),
    "logout": ("cca.account.lifecycle", "cmd_logout"),
    "status": ("cca.report", "cmd_status"),
    "list": ("cca.report", "cmd_list"),
    "ls": ("cca.report", "cmd_list"),
    "reset": ("cca.account.reset", "cmd_reset"),
    "rm": ("cca.account.lifecycle", "cmd_rm"),
    "mv": ("cca.account.lifecycle", "cmd_rename"),
    "rename": ("cca.account.lifecycle", "cmd_rename"),   # 别名：文档与旧脚本还用 rename
    "handoff": ("cca.account.lifecycle", "cmd_handoff"),
    "watchdog": ("cca.session.watchdog", "cmd_watchdog"),
    "wake": ("cca.session.wake", "cmd_wake"),
    "quota-hint": ("cca.session.quota_hint", "cmd_quota_hint"),
    "model": ("cca.account.lifecycle", "cmd_model"),
    "models": ("cca.account.lifecycle", "cmd_models"),
    "sideagent": ("cca.dispatch.api", "cmd_sideagent"),
    "mcp": ("cca.dispatch.api", "cmd_mcp"),
    "plugin": ("cca.dispatch.api", "cmd_plugin"),
    "translator": ("cca.dispatch.api", "cmd_translator"),
    "trim": ("cca.session.trim", "cmd_trim"),
    "reset-session-id": ("cca.session.reset_session_id", "cmd_reset_session_id"),
    "stop-bg": ("cca.session.push", "cmd_stop_bg"),
    "resume-bg": ("cca.session.push", "cmd_resume_bg"),
    "sessions": ("cca.report", "cmd_sessions"),
    "agents": ("cca.report", "cmd_agents"),
    "accounts": ("cca.accounts_api", "cmd_accounts"),
    "session": ("cca.accounts_api", "cmd_session"),
    "fork": ("cca.session.fork", "cmd_fork"),
    "which": ("cca.account.lifecycle", "cmd_which"),
    "set": ("cca.account.lifecycle", "cmd_set"),
    "prompt": ("cca.account.lifecycle", "cmd_prompt"),
    "sync": ("cca.account.lifecycle", "cmd_sync"),
    "doctor": ("cca.doctor", "cmd_doctor"),
    "clean": ("cca.maintenance", "cmd_clean"),
}

def _run_command(head: str, rest: list, dispatch=None):
    """按子命令分发；不是已知命令时返回 None（留给调用方当号名处理）。

    dispatch 保留参数兼容旧调用；默认按 _LAZY_COMMANDS 惰性加载对应处理函数。
    """
    if head in REMOVED_COMMANDS:
        die(f"{head} 已移除 —— {REMOVED_COMMANDS[head]}")
    if dispatch is None:
        dispatch = _LAZY_COMMANDS
    if head in dispatch:
        if any(a in ("-h", "--help") for a in rest):
            say(COMMAND_USAGE.get(head, usage()))
            return 0
        target = dispatch[head]
        if callable(target):
            return target(rest)
        module_name, attr = target
        return getattr(importlib.import_module(module_name), attr)(rest)
    if head == "version":
        return cmd_version()
    if head.startswith("-"):
        # 参数写在号名前面是最常见的手误（`cca -c`）：说清正确写法，别让它去找名为 "-c" 的号。
        tail = " ".join([head, *rest]).strip()
        die(f"参数 {head} 要跟在号名后面：cca <profile> {tail}\n  例: cca 002 {tail}    看帮助: cca --help")
    return None

def main(argv=None) -> int:
    # 终端显示固定上海，但只在格式化时换算（report.format_clock），不改 os.environ：
    # 改了会把上海时区传给子进程，claude 的后台守护进程会把它固化下来。
    # 传给 claude 的时区跟出口 IP 走（见 env.launch_env）。
    argv = list(sys.argv[1:] if argv is None else argv)
    invoked = Path(sys.argv[0]).name

    if invoked == "ccl":  # ccl 是 list 的别名
        from cca.report import cmd_list  # noqa: PLC0415

        return cmd_list(argv)

    if not argv:
        # 裸跑 = 没想好要干什么，不是错误：直接给帮助，退出码 0（与 kubectl 一致）。
        say(usage())
        return 0
    if argv[0] in ("-h", "--help", "help"):
        say(usage())
        return 0

    head, rest = argv[0], argv[1:]
    handled = _run_command(head, rest)
    if handled is not None:
        return handled

    # 其余情况：第一个参数是 profile，后面全部透传给 claude
    return cmd_run(head, rest)
