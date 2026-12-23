"""号这边给派活（cca.dispatch）的接口：派活只经过这个模块问号的事，不直接 import 号的内部模块。

反过来，号这边只经过 cca.dispatch.api 碰派活。tests/test_boundaries.py 检查这两条。

三件事，也各有命令行（给以后搬出去的派活程序、给人调试用）：

| 函数 | 命令行 | 做什么 |
|---|---|---|
| accounts() | cca accounts --json | 每个号：类型、模型家族、额度、能不能用、为什么不能用，按推荐顺序 |
| find_session() | cca session find <编号或标题> [--account=号] --json | 会话在哪个号、在不在跑 |
| wake_and_deliver() | cca session wake <编号或标题> [--account=号] --deliver=- | 没在跑就在原号续上，再投一句话 |

另外几样派活要用的号知识也从这里拿：在号上起 claude 的参数和环境（claude_launch）、
起 ACP 代理的命令和 HOME（acp_launch）、续会话前清历史（clean_for_resume），
以及读 Claude Code 会话记录的几个函数（挂上会话、画卡片用）。
"""

from __future__ import annotations

import json
import sys
import time

from cca.account import acp
from cca.account.model import discover_profiles
from cca.account.store import profile_kind
from cca.config import ACCOUNTS_USAGE, SESSION_USAGE
from cca.errors import die
from cca.paths import continued_cache_file as _continued_cache_file
from cca.session import native
from cca.session.push import session_name

# 订阅号某个窗口用到这么多就算满，派不了活
FULL_PERCENT = 100

# ---------------------------------------------------------------- 会话（号上的 Claude Code 原生会话）

RUNNING_STATES = native.RUNNING_STATES


def candidates(*args, **kwargs):
    """各号能挂上的会话（后台会话和在跑的交互会话），一个号失败不影响别的号。见 session.native。"""
    return native.candidates(*args, **kwargs)


def find(*args, **kwargs):
    """在 candidates 的结果里按编号前缀、完整编号或名字找。见 session.native。"""
    return native.find(*args, **kwargs)


def narrow_by_name(*args, **kwargs):
    """按名字对上了几段对话时挑出现在要找的那段：(登记, 还分不清时的说明)。见 session.native。"""
    return native.narrow_by_name(*args, **kwargs)


def registration_rank(*args, **kwargs):
    """同一会话的几条登记里哪条是它现在挂的号（排序键）。见 session.native。"""
    return native.registration_rank(*args, **kwargs)


def from_transcript(*args, **kwargs):
    """哪个号都没登记的会话：按对话记录找，号用调用方给的。见 session.native。"""
    return native.from_transcript(*args, **kwargs)


def registry_entry(*args, **kwargs):
    """会话现在的登记条目（在跑才有）：status、套接字；先看原号再看别的号。见 session.native。"""
    return native.registry_entry(*args, **kwargs)


def wake(*args, **kwargs):
    """没在跑的会话在原号接着跑。返回错误，空串是成功。见 session.native。"""
    return native.wake(*args, **kwargs)


def deliver(*args, **kwargs):
    """往在跑会话的消息套接字投一条原生跨会话消息。返回错误，空串是成功。见 session.native。"""
    return native.deliver(*args, **kwargs)


def transcript(*args, **kwargs):
    """会话的对话记录文件（共享池里）；没有是 None。见 session.native。"""
    return native.transcript(*args, **kwargs)


def transcript_index(*args, **kwargs):
    """共享会话记录的批量索引：会话编号 -> 路径。见 session.native。"""
    return native.transcript_index(*args, **kwargs)


def continued_cache_file():
    """continued-in 接力查询的跨进程缓存文件路径。"""
    return _continued_cache_file()


def transcript_in(*args, **kwargs):
    """这个号自己看得见的对话记录（不给号是当前会话的）；没有是 None。见 session.native。"""
    return native.transcript_in(*args, **kwargs)


def link_transcript(*args, **kwargs):
    """让一个号看得见这份对话记录（隔离号补链接）；返回补的链接或 None。见 session.native。"""
    return native.link_transcript(*args, **kwargs)


def subagent_transcript(*args, **kwargs):
    """会话里工作流子代理的对话记录；没有是 None。见 session.native。"""
    return native.subagent_transcript(*args, **kwargs)


# ---------------------------------------------------------------- 号的配置目录（Claude Code 的文件放在哪）


def current_account(*args, **kwargs):
    """当前会话的号；不在 cca 起的会话里是空串。见 session.native。"""
    return native.current_account(*args, **kwargs)


def config_dir(*args, **kwargs):
    """号的配置目录：在这个号上起 claude 时 CLAUDE_CONFIG_DIR 填它。见 session.native。"""
    return native.config_dir(*args, **kwargs)


def settings_path(*args, **kwargs):
    """号的 settings.json。见 session.native。"""
    return native.settings_path(*args, **kwargs)


def apply_default_mcp(name: str) -> list:
    """把本机清单 ~/.cca/defaults/mcp.json 里的 MCP 服务写进这个号（sideagents 以外的）。见 account.mcp_defaults。"""
    from cca.account import mcp_defaults  # noqa: PLC0415

    return mcp_defaults.apply(name)


def global_config(*args, **kwargs):
    """号的全局配置 .claude.json（MCP 服务注册在这里）。见 session.native。"""
    return native.global_config(*args, **kwargs)


def registry_dir(*args, **kwargs):
    """号上在跑的会话的登记表目录。见 session.native。"""
    return native.registry_dir(*args, **kwargs)


def installed_plugins(*args, **kwargs):
    """号上装了哪些插件：{插件@市场: [范围...]}。见 session.native。"""
    return native.installed_plugins(*args, **kwargs)


def recap(*args, **kwargs):
    """Claude Code 自己写的回顾（away_summary）。见 session.native。"""
    return native.recap(*args, **kwargs)


def recent_rounds(*args, **kwargs):
    """最近几轮问答的原话 [(问, 答)]。见 session.native。"""
    return native.recent_rounds(*args, **kwargs)


def last_line(*args, **kwargs):
    """它最后说的一句话。见 session.native。"""
    return native.last_line(*args, **kwargs)


def last_ask(*args, **kwargs):
    """人最后交给它的那句话。见 session.native。"""
    return native.last_ask(*args, **kwargs)


def one_per_session(*args, **kwargs):
    """一个会话只留一行登记。见 session.native。"""
    return native.one_per_session(*args, **kwargs)


__all__ = [
    "RUNNING_STATES",
    "accounts",
    "acp_launch",
    "candidates",
    "claude_launch",
    "clean_for_resume",
    "config_dir",
    "continued_cache_file",
    "current_account",
    "deliver",
    "find",
    "find_session",
    "from_transcript",
    "global_config",
    "installed_plugins",
    "kind",
    "last_ask",
    "last_line",
    "link_transcript",
    "move_target",
    "narrow_by_name",
    "one_per_session",
    "profiles",
    "recap",
    "recent_rounds",
    "registration_rank",
    "registry_dir",
    "registry_entry",
    "session_name",
    "settings_path",
    "stopped_reason",
    "subagent_transcript",
    "transcript",
    "transcript_in",
    "transcript_index",
    "unusable_reason",
    "wake",
    "wake_and_deliver",
]


def find_session(key: str, *, account: str = "", fallback: str = "") -> dict:
    """会话的全部登记，按「现在挂的号」排好：{"hits": [...], "error": ""}。"""
    hits, error = native.locate(key, fallback, account=account)
    return {"hits": hits, "error": error}


def wake_and_deliver(hits: list, text: str, sender: dict, *, account: str = "") -> dict:
    """给 find_session 找到的会话投一句：在跑直接投，没在跑挑一个能用的号唤醒再投（号用满就换号）。"""
    return native.deliver_or_wake(hits, text, sender, account=account, usable=unusable_reason, move=move_target)


def move_target(account: str) -> str:
    """号 account 上的会话起不来时换到哪个号接着跑：和 watchdog 换号同一条规则
    （quota_hint.move_problem / ranked_targets：套餐号优先，按量 key 号最后）。没有能换的返回空串。"""
    from cca.session.push import shares_sessions as shares  # noqa: PLC0415
    from cca.session.quota_hint import pick_target, thresholds  # noqa: PLC0415

    if not shares(account):
        return ""                                  # 隔离号（ACP 号都是）：对话带不走
    # ACP 号不能接 Claude Code 会话，不列；其余号按通用规则过滤和排序
    rows = _rows(discover_profiles(), with_background=False, cached_only=True)
    target = pick_target(rows, account, limits=thresholds(), shares=shares, now=time.time())
    return str(target["profile"]) if target else ""


def clean_for_resume(account: str, session: str):
    """在 account 上续 session 前：按目标号清掉历史里它不认的内容（会话还活着不动）。返回 Cleaned。"""
    from cca.session.transcript import clean_for_resume as _clean  # noqa: PLC0415

    return _clean(account, session)


# ---------------------------------------------------------------- 号


def profiles() -> list:
    """Claude Code 号（订阅号、API 号）的名字。"""
    return discover_profiles()


def kind(name: str) -> str:
    """oauth / api / acp。"""
    return profile_kind(name)


def child_env() -> dict:
    """给 cca 自己起的常驻 Python 子进程用的干净基础环境。

    不带父会话的代理、嵌套 Claude 标记、中文 locale 和 ANTHROPIC_*；真正启动目标号的
    Claude/ACP 子进程时仍会按目标号重新走 launch_env/session_env。
    """
    import os  # noqa: PLC0415

    from cca.config import PROXY_KEYS  # noqa: PLC0415
    from cca.env import scrub_child_env  # noqa: PLC0415

    env = scrub_child_env(dict(os.environ))
    for key in (*PROXY_KEYS, "NO_PROXY", "no_proxy"):
        env.pop(key, None)
    return env


def helper_env(name: str) -> dict:
    """在号 name 上跑 claude 辅助命令（plugin 等）要的环境：走 build_env(strict=False)。

    带代理、出口时区、英文 locale、关遥测、first-party，清掉父环境里的 ANTHROPIC_* / 模型；
    不走地区检查；坏清单不 die。
    """
    from cca.env import build_env  # noqa: PLC0415

    return build_env(name, strict=False)


def summary_env(name: str) -> tuple[dict, str]:
    """挂上会话 / ACP sideagent 写进度短语（claude -p）的环境：先过订阅出口检查再 build_env。

    返回 (env, 原因)；不能发（没代理、出口在不支持地区、坏号）时返回 ({}, 原因)，调用方跳过。
    """
    from cca.env import LaunchBlocked, build_env, check_subscription_egress  # noqa: PLC0415

    try:
        check_subscription_egress(name, action="写进度短语")
    except LaunchBlocked as exc:
        return {}, str(exc)
    return build_env(name, strict=False), ""


def claude_launch(name: str, claude_args: list) -> tuple[list, dict]:
    """在号 name 上起 claude 要的 (参数, 环境)：API 号的端点和工具开关、代理、出口时区都算好了。"""
    from cca.api.client import api_launch_args  # noqa: PLC0415 - 只有起进程要
    from cca.env import launch_env  # noqa: PLC0415

    args = api_launch_args(name, list(claude_args))
    return args, launch_env(name, args)


def acp_launch(name: str) -> dict:
    """起 ACP 号代理要的 {command, env, home, family}；清单坏了 {error}。已经防过自动升级。"""
    return acp.launch(name)


def _windows_fields(entry: dict, windows: dict) -> bool:
    """5 小时、7 天已用和重置时刻写进 entry；返回有没有窗口用满。"""
    from cca.report import format_clock  # noqa: PLC0415

    full = False
    for key, label in (("five_hour", "five_hour_used"), ("seven_day", "seven_day_used")):
        window = windows.get(key)
        if not window:
            continue
        percent = 0 if window.get("reset_passed") else int(window.get("percent") or 0)
        entry[label] = f"{percent}%"
        entry[label.replace("_used", "_resets")] = format_clock(window.get("resets_at"))
        full = full or percent >= FULL_PERCENT
    return full


def _account_entry(row: dict) -> dict:
    """`cca ls` 的一行 → 给模型看的一条：只留挑号要用的字段。"""
    from cca.account import tier  # noqa: PLC0415
    from cca.account.store import read_api_key  # noqa: PLC0415 - 只在列号时用

    name = row["profile"]
    kind_ = row["kind"]
    if kind_ == "acp":
        return _acp_entry(row)
    model = str(row.get("model") or "")
    if kind_ == "api":
        kind_label = "api plan" if tier.is_api_plan_row(row) else "api pay-as-you-go"
    else:
        kind_label = "claude subscription"
    entry = {"name": name, "kind": kind_label, "family": row["family"]}
    if model:
        entry["model"] = model
    if kind_ == "api":
        entry["endpoint"] = row.get("api_label") or row.get("base_url") or ""
        windows = (row.get("usage") or {}).get("windows") or {}
        full = _windows_fields(entry, windows)
        entry["usable"] = bool(read_api_key(name)) and not full
        if not read_api_key(name):
            entry["why"] = "missing key"
        elif full:
            entry["why"] = "plan quota full, wait for reset"
    else:
        full = _windows_fields(entry, (row.get("usage") or {}).get("windows") or {})
        entry["usable"] = bool(row.get("logged_in")) and not full
        if not row.get("logged_in"):
            entry["why"] = "not logged in"
        elif full:
            entry["why"] = "quota full, wait for reset"
    background = row.get("background") or {}
    entry["running"] = int(background.get("running") or 0)
    return _mark_stopped(entry)


def _acp_entry(row: dict) -> dict:
    entry = {"name": row["profile"], "kind": "acp subscription (" + str(row.get("agent") or "acp") + ")",
             "family": str(row.get("family") or "")}
    full = _windows_fields(entry, (row.get("usage") or {}).get("windows") or {})
    entry["usable"] = not row.get("error") and not full
    if row.get("error"):
        entry["why"] = str(row["error"])
    elif full:
        entry["why"] = "quota full, wait for reset"
    entry["running"] = int((row.get("background") or {}).get("running") or 0)
    return _mark_stopped(entry)


def _mark_stopped(entry: dict) -> dict:
    """`cca set off` 停用的号：标成用不了，原因写停用原因。"""
    stopped = stopped_reason(entry["name"])
    if stopped:
        entry["usable"] = False
        entry["why"] = f"Disabled: {stopped}"
    return entry


def _rows(names: list, *, with_background: bool = True, cached_only: bool = False) -> list:
    from cca.report import _fetch_list_rows, _list_targets, acp_list_row  # noqa: PLC0415

    claude = [n for n in names if profile_kind(n) != "acp"]
    rows = _fetch_list_rows(claude, _list_targets(claude, cached_only=cached_only), refresh=False,
                            cached_only=cached_only, with_background=with_background) if claude else []
    return rows + [acp_list_row(n, cached_only=cached_only) for n in names if profile_kind(n) == "acp"]


def stopped_reason(name: str) -> str:
    """这个号被 `cca set off` 停用了就返回原因，没停用返回空串。停用的号不派新活。"""
    from cca.account import off  # noqa: PLC0415

    return off.why(name)


def note_banned(name: str, text: str) -> str:
    """派活的回复 / 报错说这个号被服务商停用了：自动 `cca set off`（写明原因），返回原因；不是返回空串。"""
    from cca.account import off  # noqa: PLC0415

    reason = off.banned_reason(text)
    if reason and not off.why(name):
        off.turn_off(name, reason)
    return reason


def unusable_reason(name: str) -> str:
    """这个号现在能不能起会话：能用返回空串，不能用返回原因（额度用满、没登录、没配 key）。"""
    rows = _rows([name], with_background=False, cached_only=True)
    if not rows:
        return "cannot read this account"
    entry = _account_entry(rows[0])
    return "" if entry.get("usable") else str(entry.get("why") or "unusable")


def accounts() -> list:
    """本机能派活的号，按推荐顺序（见 _by_priority）。和 cca ls 同一套数据：额度走它的 5 分钟缓存。"""
    names = discover_profiles() + acp.discover()
    return _by_priority([(_account_entry(row), row) for row in _rows(names)])


def _by_priority(pairs: list) -> list:
    """能用的套餐号（Claude 订阅 + api 套餐）排最前，按 use_first_key（有重置卡的先用，再按
    周额度早重置）标 priority（1 最先用）；再是 ACP 号；按量 key 号最后；用不了的最后。
    和换号挑目标号是同一个先后。分类看行的 kind / 套餐端点（`account.tier`），不看显示标签。
    """
    from cca.account import tier  # noqa: PLC0415
    from cca.api.usage import use_first_key  # noqa: PLC0415

    def group(row: dict) -> int:
        kind = row.get("kind")
        if kind == "acp":
            return 1
        return 0 if kind == "oauth" or tier.is_api_plan_row(row) else 2

    def key(pair: tuple) -> tuple:
        entry, row = pair
        bucket = group(row)
        return (not entry.get("usable"), bucket,
                use_first_key(row) if bucket == 0 else (float("inf"), float("inf")))

    ordered = sorted(pairs, key=key)
    rank = 0
    for entry, row in ordered:
        if entry.get("usable") and group(row) == 0:
            rank += 1
            entry["priority"] = rank
    return [entry for entry, _ in ordered]


# ---------------------------------------------------------------- 命令行


def _print_json(data) -> None:
    print(json.dumps(data, ensure_ascii=False, indent=2))  # noqa: T201 - CLI JSON 输出边界


def cmd_accounts(args: list) -> int:
    """`cca accounts --json`：给模型、给派活程序挑号用。"""
    if "--json" not in args:
        die(f"只有 JSON 输出（给程序用；人看用 cca ls）。用法: {ACCOUNTS_USAGE}")
    _print_json(accounts())
    return 0


def _session_args(args: list) -> tuple:
    from cca.cli import parse_flags  # noqa: PLC0415

    rest, flags = parse_flags(args, ("--json",), ("--account", "--deliver"), usage=SESSION_USAGE)
    return rest, flags


def cmd_session(args: list) -> int:
    """`cca session find|wake`：会话在哪个号；没在跑就在原号续上再投一句。"""
    action, rest = (args[0], args[1:]) if args else ("", [])
    words, flags = _session_args(rest)
    if action not in ("find", "wake") or len(words) != 1:
        die(f"用法:\n{SESSION_USAGE}")
    account = str(flags.get("--account") or "")
    found = find_session(words[0], account=account)
    if action == "find":
        _print_json(found)
        return 1 if found["error"] else 0
    if flags.get("--deliver") != "-":
        die(f"wake 要用 --deliver=-，从标准输入读要投的话。用法:\n{SESSION_USAGE}")
    if found["error"]:
        die(found["error"])
    text = sys.stdin.read().strip()
    if not text:
        die("标准输入是空的：没有要投的话")
    result = wake_and_deliver(found["hits"], text, {"name": "cca", "account": account}, account=account)
    _print_json(result)
    return 1 if result.get("error") else 0
