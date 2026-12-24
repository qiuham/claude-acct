"""表格渲染：ls / status / sessions 的文字输出与 Rich 辅助。"""

from __future__ import annotations

import concurrent.futures
import json
import sys
import time
from datetime import datetime
from importlib import metadata
from zoneinfo import ZoneInfo

from cca.account.model import (
    credential_oauth,
    discover_profiles,
    has_subscription_login,
    read_credentials,
    read_global_config,
    read_identity,
    require_profile,
)
from cca.account.store import (
    _settings_env,
    api_env_vars,
    credential_expiry,
    key_state,
    profile_kind,
    read_account_proxy,
    read_api_key,
    read_marker,
)
from cca.api.client import api_display, proxy_settings
from cca.api.oauth_usage import active_cards, has_profile_scope, oauth_block
from cca.api.usage import (
    cached_resets,
    live_subscriptions,
    live_usage,
    local_subscription,
    profile_subscription,
    read_reset_cache,
    read_subscription_cache,
    read_usage_cache,
    usage_roominess,
    usage_snapshot,
)
from cca.cli import parse_flags
from cca.config import (
    AGENTS_RECENT_DAYS,
    AGENTS_USAGE,
    EMAIL_MAX_WIDTH,
    EMAIL_MIN_WIDTH,
    LIST_COUNTDOWN_MIN_WIDTH,
    LIST_USAGE,
    RICH_VERSION,
    SESSIONS_DAYS,
    SESSIONS_USAGE,
    STATE_STYLES,
    STATUS_USAGE,
    SUBSCRIPTION_STATUS,
    USAGE_COLUMNS,
    USAGE_LIVE_TTL,
    USAGE_STALE_SECONDS,
    USAGE_WINDOWS,
    WIDE_CONSOLE_WIDTH,
)
from cca.env import DISPLAY_TZ
from cca.errors import die, say
from cca.paths import credentials_file, profile_dir
from cca.session import agents_view
from cca.session.push import (
    active_workers,
    all_states_index,
    background_summary,
    format_age,
    is_job,
    last_session_model,
    live_index,
    older_session_count,
    resumable_sessions,
    session_transcript,
    shares_sessions,
)

# 额度样式的分界；凭据刷新令牌剩余天数低于这个值就提醒。
USAGE_WARN_PERCENT = 80
USAGE_TIGHT_PERCENT = 50
REFRESH_WARN_DAYS = 7
SECONDS_PER_MINUTE = 60
MINUTES_PER_HOUR = 60
HOURS_PER_DAY = 24


def require_rich() -> None:
    """展示类命令要求固定的 Rich 版本（与 podjob / podgraph 一致）。"""
    try:
        installed = metadata.version("rich")
    except metadata.PackageNotFoundError:
        die(f"表格输出需要 rich=={RICH_VERSION}，请先 pip install rich=={RICH_VERSION}")
    if installed != RICH_VERSION:
        die(f"表格输出需要 rich=={RICH_VERSION}，当前为 rich=={installed}")

def rich_available() -> bool:
    """装着**钉住版本**的 Rich 吗？不带副作用、不会 die —— 展示可选时用它探路。"""
    try:
        from importlib import metadata  # noqa: PLC0415 - 探路函数，避免模块导入时就碰依赖

        return metadata.version("rich") == RICH_VERSION
    except Exception:                              # noqa: BLE001 —— 没有就没有
        return False

def make_console(**kwargs):
    """构造 Rich Console；Rich 只在真正渲染时导入。"""
    require_rich()
    from rich.console import Console  # noqa: PLC0415 - Rich 只在真正渲染时导入

    return Console(**kwargs)

def _plain(value="", *, style=None):
    from rich.text import Text  # noqa: PLC0415 - Rich 只在真正渲染时导入

    return Text(str(value), style=style)

def state_text(value):
    """状态 → 带样式的 Text；未知状态原样显示（dim）。"""
    label, style = STATE_STYLES.get(str(value), (str(value), "dim"))
    return _plain(label, style=style)

def _table(console, *, min_width=100):
    from rich.table import Table  # noqa: PLC0415 - Rich 只在真正渲染时导入

    return Table(
        box=None,
        collapse_padding=True,
        expand=True,
        pad_edge=False,
        header_style="bold",
        width=max(console.width, min_width),
    )

def _state_counts_text(counts: dict):
    """`busy 3 · blocked 2`，每个状态带自己的颜色。"""
    from rich.text import Text  # noqa: PLC0415 - Rich 只在真正渲染时导入

    if not counts:
        return _plain("-")
    order = ("busy", "working", "unknown", "blocked", "idle", "done", "failed")
    keys = [k for k in order if counts.get(k)] + sorted(k for k in counts if k not in order and counts[k])
    text = Text()
    for index, key in enumerate(keys):
        if index:
            text.append(" · ", style="dim")
        label, style = STATE_STYLES.get(key, (key, "dim"))
        text.append(f"{label} {counts[key]}", style=style)
    return text

# 终端显示固定上海：换算成目标时区再格式化，而不是改 os.environ["TZ"]。
# 改进程环境会让子进程（claude 的后台守护进程、cca 自己派生的 cca）也变成上海时区。
_DISPLAY_ZONE = ZoneInfo(DISPLAY_TZ)


def format_clock(ts) -> str:
    """epoch 秒 → 上海时刻 `09-24 18:00`。

    默认视图只给绝对时刻：`3 小时后` 要读的人自己做减法，还丢掉"跨没跨天"这类信息
    （重置窗口跨天与否直接决定这个号明天还能不能跑）。
    """
    if not ts:
        return "-"
    return datetime.fromtimestamp(float(ts), _DISPLAY_ZONE).strftime("%m-%d %H:%M")


def format_remaining(seconds) -> str:
    """从现在到重置还剩多久：`2h 13m`、`4d 03h`、`0h 43m`。

    严格等宽 7 列：第一段的数字用空格补到两位，第二段补零（` 2h 10m` / `10h 04m` /
    ` 3d 02h`）。单位位置上下对齐，扫一列就能比较谁先放开。
    不足 1 分钟给 `    <1m`（同样 7 列）。
    """
    if seconds is None:
        return ""
    minutes = max(0, int(seconds)) // SECONDS_PER_MINUTE
    days, rest = divmod(minutes, MINUTES_PER_HOUR * HOURS_PER_DAY)
    hours, minutes = divmod(rest, MINUTES_PER_HOUR)
    if days:
        return f"{days:>2}d {hours:02d}h"
    if hours or minutes:
        return f"{hours:>2}h {minutes:02d}m"
    return "    <1m"


def tz_label() -> str:
    """时区标签（`UTC+08:00`）。终端显示固定上海，见 env.DISPLAY_TZ。"""
    now = datetime.now(_DISPLAY_ZONE)
    offset = now.strftime("%z")
    if not offset:
        return now.tzname() or "本地"
    return f"UTC{offset[:3]}:{offset[3:]}" if offset != "+0000" else "UTC"

def display_width(value: str) -> int:
    """字符串占多少终端列（中文 / 全角按 2 列）—— 自己算列宽时必须用它，不能用 len()。"""
    import unicodedata  # noqa: PLC0415 - 只有算列宽时才需要

    return sum(2 if unicodedata.east_asian_width(ch) in "WF" else 1 for ch in value)

def usage_line(snap: dict, *, with_snapshot: bool = True) -> str:
    """额度摘要，给 `switch` / `status` 用（绝对时刻）。`with_snapshot=False` 只给窗口。"""
    if not snap["windows"]:
        return "无快照（claude 下次启动会刷新）"
    parts = []
    for w in snap["windows"].values():
        when = format_clock(w["resets_at"]) if w.get("resets_at") else ""
        if w["reset_passed"]:
            parts.append(f"{w['label']} {w['percent']}%*" + (f"（{when} 已重置，旧值）" if when else "（已重置，旧值）"))
        else:
            parts.append(f"{w['label']} {w['percent']}%" + (f"（{when} 重置）" if when else ""))
    if with_snapshot and snap["fetched_at"]:
        parts.append(f"快照 {format_clock(snap['fetched_at'])}")
    return " · ".join(parts)

def usage_style(percent: int, *, binding: bool = False) -> str:
    """百分比样式：越紧越红；`binding`（该号最紧的那个窗口）加粗 —— 瓶颈先看它。"""
    if percent >= USAGE_WARN_PERCENT:
        return "bold red"
    style = "green" if percent < USAGE_TIGHT_PERCENT else "yellow"
    return f"bold {style}" if binding else style

def usage_cell_text(window, *, binding: bool = False, stale: bool = False,
                    countdown: bool = True):
    """面板单元格：`99% 09-24 18:00 · 2h 13m`。

    绝对时刻和倒计时都给，中点后面是距重置还剩多久（`2h 13m` 这种紧凑写法）。
    重置已过的标 `*`（表尾解释）。百分比与时间放同一格：拆成两列会把表撑宽，
    窄终端下尾列就被裁掉了。
    """
    from rich.text import Text  # noqa: PLC0415 - Rich 只在真正渲染时导入

    if not window:
        return _plain("-", style="dim")
    text = Text()
    # 百分比补到 4 列（`100%` / ` 13%`）：不补齐的话后面的时间会左右参差。
    label = f"{window['percent']:>3}%"
    # `~` = 这个数不是刚取的实时值（用的是缓存或 claude 的本地快照）—— 不标出来的话，
    # 面板会"理直气壮"地显示几分钟前的旧数字（真机：005 缓存 79%，claude 快照已经是 100%）。
    if stale and not window["reset_passed"]:
        label = f"{label}~"
    elif window["reset_passed"]:
        label = f"{label}*"
    else:
        # 正常行补一个空格：和带 `~` / `*` 的行对齐，也正好当后面的分隔符。
        label = f"{label} "
    gap = "" if label.endswith(" ") else " "
    if window["reset_passed"]:
        # 已重置的旧值没有倒计时可说，照旧给绝对时刻 + `*`。
        text.append(label, style="dim")
        text.append(f"{gap}{format_clock(window['resets_at'])}", style="dim")
        return text
    text.append(label, style=usage_style(window["percent"], binding=binding))
    if not window.get("resets_at"):
        text.append(f"{gap}-", style="dim")
        return text
    clock = f"{gap}{format_clock(window['resets_at'])}"
    if not countdown:
        text.append(clock, style="dim")
        return text
    left = format_remaining(window["resets_at"] - time.time())
    text.append(f"{clock} · {left}", style="dim")
    return text


# 席位套餐按席位档给倍数：公开定价页写 Standard = 1.25× Pro、Premium = 6.25× Pro。
# Anthropic 没有公开 team_tier_1 / team_tier_2 分别对应哪一档；当前这个号是 Premium
# 席位（用户确认），所以按 6.25× 显示。对不上就在管理后台 Tier 列核对后改这里。
TEAM_SEAT_LABELS = {
    "team_tier_1": "6.25x",
}


def rate_tier_label(tier, org_type: str = "", seat_tier: str = "") -> str:
    """把 claude 的内部限流等级写成人能读的：`default_claude_max_5x` → `max 5x`。

    个人号看 `userRateLimitTier`（缺失时取 `organizationRateLimitTier`）；这个值
    决定 5 小时/周窗口的额度大小，不是我们编的。

    席位套餐（Team / Enterprise）的限流档和个人 Max 不是一回事，倍数由席位档决定，
    所以显示成 `team 6.25x`，前面带套餐名，一眼分得出不是个人号。
    """
    t = str(tier or "").strip()
    if t:
        t = t.replace("default_", "").replace("claude_", "")
        label = t.replace("_", " ")
    else:
        label = ""
    plan = str(org_type or "").strip().lower()
    if plan in ("claude_team", "claude_enterprise"):
        plan = plan.replace("claude_", "")
        seat = TEAM_SEAT_LABELS.get(str(seat_tier or "").strip())
        return f"{plan} {seat or label}" if (seat or label) else plan
    return label or "-"

def subscription_label(sub: dict) -> str:
    """表格里的一格：`max·apple·已取消·09-23`，缺的项自动省略。"""
    sub = sub or {}
    parts = []
    kind = str(sub.get("type") or "").replace("claude_", "")
    if kind:
        parts.append(kind)
    status = str(sub.get("status") or "")
    status = SUBSCRIPTION_STATUS.get(status, status)
    if status:
        parts.append(status)
    return "·".join(parts) or "-"

UNKNOWN_FAMILY = "其他"


def model_family(kind: str, model: str, provider: str) -> str:
    """号用的模型家族：订阅号一律 Claude；api 号先看模型名，认不出再看供应商；都认不出是 UNKNOWN_FAMILY
    （只用来显示，换号不会把两个认不出的号当成同一家族）。"""
    if kind != "api":
        return "Claude"
    for text in (model.lower(), provider.lower()):
        for word, family in (("deepseek", "DeepSeek"), ("gpt", "GPT"), ("claude", "Claude"),
                             ("gemini", "Gemini"), ("minimax", "MiniMax"), ("qwen", "Qwen"), ("kimi", "Kimi"),
                             ("moonshot", "Kimi"), ("glm", "GLM"), ("k3", "Kimi"), ("k2", "Kimi")):
            if word in text:
                return family
    return UNKNOWN_FAMILY


def _profile_row(name: str, *, with_background: bool = True) -> dict:
    config = read_global_config(name)
    ident = read_identity(name, config=config)
    credentials = read_credentials(name)
    oauth = credential_oauth(credentials)
    kind = profile_kind(name)
    marker = read_marker(name)[0] if kind == "api" else None
    model = str(((marker or {}).get("env") or {}).get("ANTHROPIC_MODEL") or "")
    return {
        "profile": name,
        "kind": kind,
        "model": model,
        "family": model_family(kind, model, (marker or {}).get("provider", "")),
        "provider": (marker or {}).get("provider", ""),
        "base_url": (marker or {}).get("base_url", ""),
        "api_label": api_display((marker or {}).get("provider", ""), (marker or {}).get("base_url", "")),
        "dir": str(profile_dir(name)),
        "config_dir_override": str(profile_dir(name)),
        "logged_in": has_subscription_login(name, credentials=credentials),
        # 隔离号：对话目录自己一份，别的号的对话搬不过去（handoff 面板不列它）
        "isolated": not shares_sessions(name),
        "email": ident.get("email", ""),
        "org_type": ident.get("org_type", ""),
        "seat_tier": ident.get("seat_tier", ""),
        "rate_tier": ident.get("rate_tier", ""),
        "extra_usage": ident.get("extra_usage"),
        "subscription": local_subscription(name, oauth=oauth),
        "usage": usage_snapshot(name, config=config),
        # background_summary 会为该号启一次 `claude agents --json`；额度提醒/换号挑目标不需要它，
        # 每个会话每分钟都跑，不能按号拉几十个 claude 进程。
        "background": background_summary(name) if with_background else {"running": 0, "total": 0, "sessions": []},
    }

def _background_sessions_text(sessions: list, profile: str = ""):
    """后台会话明细（id / 状态 / 名字 / 模型 / 目录）—— 面板只给在跑几个，明细在这里。"""
    from rich.text import Text  # noqa: PLC0415 - Rich 只在真正渲染时导入

    if not sessions:
        return _plain("-")
    text = Text()
    for index, item in enumerate(sessions):
        if index:
            text.append("\n")
        text.append_text(state_text(item.get("state", "unknown")))
        text.append(f"  {item.get('id', '')}  {item.get('name') or '(无标题)'}")
        model = ""
        if profile:
            transcript = session_transcript(profile_dir(profile), item.get("id", ""))
            if transcript is not None:
                model = last_session_model(transcript)
        if model:
            text.append(f"  [{model}]", style="dim")
        if item.get("cwd"):
            text.append(f"  {item['cwd']}", style="dim")
        if not is_job(item):
            text.append("（交互会话，claude stop 停不掉）", style="dim")
    return text

def cmd_status(args: list) -> int:
    """不带号 = 每个号一段摘要；带号 = 单号详情（身份 / 目录 / 额度 / 后台会话明细）。"""
    rest, flags = parse_flags(args, bool_flags=("--json",), usage=STATUS_USAGE)
    if rest[1:]:
        die(f"多余参数 {' '.join(rest[1:])}；用法: {STATUS_USAGE}")
    as_json = bool(flags.get("--json"))
    names = [require_profile(rest[0], usage=STATUS_USAGE)] if rest else discover_profiles()
    if not names:
        die("还没有任何号；先 cca add <name> --provider … 或 cca new <name>")
    if as_json:
        payload = [status_payload(n) for n in names]
        # 点名一个号仍是对象（脚本照旧）；不带号汇总才是数组。
        print(json.dumps(payload[0] if rest else payload, ensure_ascii=False, indent=2))  # noqa: T201 - CLI JSON 输出边界
        return 0
    for index, name in enumerate(names):
        if index:
            say("")
        render_status(name)
    return 0

def status_payload(name: str) -> dict:
    """一个号的 JSON 形态（`cca status --json` 与多号汇总共用）。"""
    if profile_kind(name) == "api":
        _marker, error = read_marker(name)
        if _marker is None:
            die(error)
    row = _with_plan_usage(_profile_row(name))
    row["subscription"] = profile_subscription(name)
    row["reset_cards"] = reset_cards_payload(name, row["kind"])
    sessions = active_workers(name)
    return {"profile": name, **row, "background": {**row["background"], "sessions": sessions}}

def _status_grid():
    """详情页的两列网格（标签 + 值）。"""
    from rich.table import Table  # noqa: PLC0415 - Rich 只在真正渲染时导入

    grid = Table.grid(padding=(0, 1))
    grid.add_column(style="dim", width=10, no_wrap=True)
    grid.add_column(overflow="fold")
    return grid

def _status_identity(grid, row: dict, name: str) -> None:
    """账号与目录两行。"""
    from rich.text import Text  # noqa: PLC0415 - Rich 只在真正渲染时导入

    is_api = row["kind"] == "api"
    identity = Text()
    identity.append(name, style="bold")
    identity.append(f"  {row['api_label'] if is_api else (row['email'] or '(未登录/无记录)')}")
    grid.add_row("账号", identity)
    grid.add_row("目录", _plain(row["dir"]))

def _api_proxy_label(marker: dict, name: str) -> str:
    """`cca status` 里给 API 号看的代理：空（builtin）是继承全局，不能显示成 none。"""
    raw = str(marker.get("proxy") or "").strip()
    low = raw.lower()
    if low in ("", "builtin"):
        effective, unset = proxy_settings(marker, read_account_proxy(name))
        if effective:
            return f"继承全局：{effective}"
        return "未配置（继承全局）" if unset else "直连（全局 CCA_PROXY=none）"
    if low in ("none", "off", "-"):
        return "直连（none）"
    if low == "inherit":
        return "继承 shell 原值（inherit）"
    return raw


def _add_api_status_rows(grid, row: dict, name: str) -> None:
    """API 号特有的端点/模型/密钥/代理/额度行。"""
    marker = read_marker(name)[0] or {}
    state = key_state(name)
    grid.add_row("端点", _plain(row["base_url"]))
    grid.add_row("模型", _plain(str(marker.get("env", {}).get("ANTHROPIC_MODEL") or "-")))
    grid.add_row("密钥", _plain(state, style="green" if state != "缺失" else "yellow"))
    grid.add_row("代理", _plain(_api_proxy_label(marker, name)))
    drift = {k: v for k, v in api_env_vars(marker).items() if _settings_env(name).get(k) != v}
    if drift:
        grid.add_row(
            "",
            _plain(
                f"→ settings.json 与清单不一致（{', '.join(sorted(drift))}）：cca sync {name}",
                style="yellow",
            ),
        )
    if state == "缺失":
        grid.add_row("", _plain(f"→ 修复: cca login {name} --key <key>", style="yellow"))
    from cca.api import plan_usage  # noqa: PLC0415

    usage = row.get("usage") or {}
    if usage.get("windows"):
        line = usage_line(usage, with_snapshot=False)
        if usage.get("fetched_at"):
            line += f"（{format_clock(usage['fetched_at'])} 取）"
        if usage.get("live_error"):
            line += f"；实时取失败：{usage['live_error']}"
        grid.add_row("额度", _plain(line))
    elif plan_usage.capable(name):
        grid.add_row("额度", _plain(f"取不到：{usage.get('live_error') or '供应商没有返回用量'}（Coding Plan 套餐用量接口）",
                                    style="yellow"))
    else:
        grid.add_row("额度", _plain("-（API 号按量计费，用量看供应商控制台）"))
    grid.add_row("后台会话", _background_sessions_text(active_workers(name), name))

def _add_subscription_rows(grid, sub: dict) -> None:
    """订阅状态行。计费和首订日已经去掉（不再自己请求平台接口）。"""
    if sub.get("status"):
        status_text = SUBSCRIPTION_STATUS.get(str(sub["status"]), str(sub["status"]))
        style = ("green" if sub["status"] == "active"
                 else "red" if sub["status"] in ("canceled", "expired", "past_due") else "")
        grid.add_row("订阅", _plain(status_text, style=style) if style else _plain(status_text))

def _add_extra_usage_row(grid, row: dict) -> None:
    """额外用量行：None=没有该字段，True=可用，False=已关闭。"""
    extra = row["extra_usage"]
    if extra is None:
        extra_text = _plain("-")
    elif extra:
        extra_text = _plain("可用", style="green")
    else:
        reason = row["usage"].get("extra_disabled_reason") or ""
        extra_text = _plain(f"已关闭（{reason}）" if reason else "已关闭", style="yellow")
    grid.add_row("额外用量", extra_text)

def _add_credential_rows(grid, name: str) -> None:
    """凭据有效期与刷新令牌到期行。"""
    cred = credential_expiry(name)
    now = time.time()
    if cred["access"] is None:
        grid.add_row("凭据", _plain("-"))
    elif cred["access"] > now:
        grid.add_row("凭据", _plain(f"{format_clock(cred['access'])} 到期（有效）"))
    else:
        grid.add_row(
            "凭据",
            _plain(
                f"{format_clock(cred['access'])} 已过期（claude 启动时会用刷新令牌自动续）",
                style="yellow",
            ),
        )
    if cred["refresh"] is None:
        grid.add_row("重新登录", _plain("-"))
        return
    days = (cred["refresh"] - now) / 86400
    label = format_clock(cred["refresh"])
    if days <= 0:
        grid.add_row("重新登录", _plain(f"{label} 已过期", style="bold red"))
    elif days <= REFRESH_WARN_DAYS:
        grid.add_row("重新登录", _plain(f"{label}（{days:.0f} 天内到期）", style="yellow"))
    else:
        grid.add_row("重新登录", _plain(f"{label}（刷新令牌到期时间）"))

def _add_oauth_status_rows(grid, row: dict, name: str, sessions: list) -> None:
    """订阅号特有的登录/档位/订阅/额外用量/凭据/额度行。"""
    grid.add_row(
        "登录",
        _plain("是" if row["logged_in"] else "否", style="green" if row["logged_in"] else "red"),
    )
    grid.add_row("档位", _plain(rate_tier_label(row["rate_tier"], row.get("org_type", ""), row.get("seat_tier", ""))))
    _add_subscription_rows(grid, profile_subscription(name))
    _add_extra_usage_row(grid, row)
    _add_credential_rows(grid, name)
    grid.add_row("额度", _plain(usage_line(row["usage"], with_snapshot=False)))
    grid.add_row("重置卡", _plain(reset_detail_text(reset_cards_payload(name, row["kind"]))))
    grid.add_row(
        "快照",
        _plain(
            f"{format_clock(row['usage']['fetched_at'])}（claude 下次启动会刷新）"
            if row["usage"]["fetched_at"]
            else "无（claude 启动一次后会有）"
        ),
    )
    grid.add_row("后台会话", _background_sessions_text(sessions, name))

def render_status(name: str, *, as_json: bool = False) -> None:
    """一个号的详情（给人看的那版）。"""
    if as_json:
        print(json.dumps(status_payload(name), ensure_ascii=False, indent=2))  # noqa: T201 - CLI JSON 输出边界
        return
    if profile_kind(name) == "api":
        _marker, error = read_marker(name)
        if _marker is None:
            die(error)
    row = _with_plan_usage(_profile_row(name))
    sessions = active_workers(name)
    console = make_console()
    grid = _status_grid()
    _status_identity(grid, row, name)
    if row["kind"] == "api":
        _add_api_status_rows(grid, row, name)
    else:
        _add_oauth_status_rows(grid, row, name, sessions)
    console.print(grid)

# ---- 重置卡（额度重置卡）：和额度同一个请求取，cca ls 一列、cca status 几行 ----------------

_CLEAR_LABELS = dict(USAGE_WINDOWS)


def card_kind(card: dict) -> str:
    """卡的种类：有 label 用 label，否则把清哪些窗口翻成中文（five_hour → 5 小时），再不行用 type。"""
    if card.get("label"):
        return str(card["label"])
    clears = [_CLEAR_LABELS.get(str(c), str(c)) for c in card.get("clears") or []]
    return " + ".join(clears) or str(card.get("type") or "-")


def _iso(ts):
    """epoch 秒 → 北京时间 ISO 串（--json 用）；没有返回 None。"""
    return datetime.fromtimestamp(float(ts), _DISPLAY_ZONE).isoformat(timespec="seconds") if ts else None


def _card_payload(card: dict) -> dict:
    """一张卡的输出：种类、张数、生效/到期时间和清哪些窗口；没有卡的编号。"""
    return {
        "kind": card_kind(card),
        "label": card.get("label") or "",
        "type": card.get("type") or "",
        "resets_left": card.get("resets_left"),
        "resets_total": card.get("resets_total"),
        "starts_at": _iso(card.get("starts_at")),
        "ends_at": _iso(card.get("ends_at")),
        "clears": list(card.get("clears") or []),
    }


def _reset_unknown_reason(name: str, kind: str) -> str:
    """查不了卡的原因：API 号、没登录、令牌没有 user:profile、1 小时内没查成功。"""
    if kind == "api":
        return "API 号没有重置卡"
    if not credentials_file(name).is_file():
        return "没登录"
    if not has_profile_scope(oauth_block(name)):
        return "令牌没有 user:profile 权限，查不了重置卡"
    return "1 小时内没有查成功（令牌过期、限流或网络失败）"


def reset_cards_payload(name: str, kind: str, now: float | None = None, *, cache: dict | None = None) -> dict:
    """一个号的重置卡（`cca ls --json` 的 reset_cards、`cca status`）。

    status：cards = 有能用的卡；none = 没有卡；ineligible = 没资格；unknown = 查不了（reason 说原因）。
    只算现在能用的卡（已生效、没到期、还剩张数）。不含令牌，也不含卡的编号。
    批量构建行时 cache 传一次读好的 reset 缓存，避免每号重读同一个文件。
    """
    now = time.time() if now is None else now
    entry = cached_resets(name, now, cache=cache) if kind != "api" else None
    if entry is None:
        return {"status": "unknown", "reason": _reset_unknown_reason(name, kind), "count": None,
                "first_expires_at": None, "eligible": None, "ineligible_reason": "", "fetched_at": None,
                "cards": []}
    cards = active_cards(entry, now)
    count = sum(int(c.get("resets_left") or 0) for c in cards)
    ends = [float(c["ends_at"]) for c in cards if c.get("ends_at")]
    eligible = entry.get("eligible")
    status = "cards" if count else ("ineligible" if eligible is False else "none")
    return {"status": status, "count": count, "first_expires_at": _iso(min(ends)) if ends else None,
            "eligible": eligible, "ineligible_reason": str(entry.get("ineligible_reason") or ""),
            "fetched_at": _iso(entry.get("fetched_at")), "cards": [_card_payload(c) for c in cards]}


# 重置卡剩余时间：8 天以上只写天（额度列不会出现这么长的剩余时间）
CARD_DAYS_ONLY = 8
# ineligible_reason 的简短中文说明（原文照写，后面括号里给说明；没收录的只写原文）
INELIGIBLE_REASONS = {"tenure": "开通时间不够", "not_max_plan": "不是 Max 套餐"}


def card_remaining(seconds) -> str:
    """重置卡到期还剩多久：`22d`（8 天以上）、`3d 04h`、`5h 23m`；写法同额度列，去掉对齐用的空格。"""
    days = max(0, int(seconds)) // (SECONDS_PER_MINUTE * MINUTES_PER_HOUR * HOURS_PER_DAY)
    if days >= CARD_DAYS_ONLY:
        return f"{days}d"
    return format_remaining(seconds).strip()


def reset_cell_text(info: dict, *, is_api: bool = False, countdown: bool = True):
    """ls 的「重置卡」一格：`2 · 22d`（张数 · 最早一张还剩多久）、窄表 `2 · 12-01`、`0`、`?`、`-`。

    格子里不放中文：没卡和没资格都是 `0`（没资格的原因在 cca status 和 --json 里）。
    """
    status = info.get("status")
    if is_api:
        return _plain("-", style="dim")
    if status == "cards":
        first = info.get("first_expires_at")
        when = "-"
        if first:
            stamp = datetime.fromisoformat(first)
            when = card_remaining(stamp.timestamp() - time.time()) if countdown else f"{stamp:%m-%d}"
        return _plain(f"{info['count']} · {when}", style="bold green")
    if status in ("none", "ineligible"):
        return _plain("0", style="dim")
    return _plain("?", style="dim")


def _card_when(ends) -> str:
    """到期时间：北京时间 `MM-DD HH:MM`，不在今年的带年份 `YYYY-MM-DD HH:MM`。"""
    if not ends:
        return "不过期"
    stamp = datetime.fromisoformat(ends)
    fmt = "%m-%d %H:%M" if stamp.year == datetime.now(_DISPLAY_ZONE).year else "%Y-%m-%d %H:%M"
    return f"{stamp.strftime(fmt)} 到期"


def reset_detail_text(info: dict) -> str:
    """cca status 的「重置卡」：每张卡一行（名字、剩几次、到期时间、能清的窗口）。"""
    status = info.get("status")
    if status == "unknown":
        return f"?（没查到：{info.get('reason') or '原因不明'}）"
    if status == "ineligible":
        reason = info.get("ineligible_reason") or ""
        note = INELIGIBLE_REASONS.get(reason)
        why = f"{reason}（{note}）" if note else (reason or "原因没给")
        return f"0（没资格：{why}）"
    if status == "none":
        return "0"
    lines = [f"共 {info['count']} 张"]
    for card in info["cards"]:
        name = card.get("label") or card.get("type") or "-"
        clears = " + ".join(_CLEAR_LABELS.get(str(c), str(c)) for c in card.get("clears") or []) or "-"
        lines.append(f"{name} ×{card['resets_left']} · {_card_when(card.get('ends_at'))} · 清 {clears}")
    return "\n".join(lines)


_LIST_HEADERS = {
    "five": USAGE_COLUMNS[0][1], "seven": USAGE_COLUMNS[1][1], "resets": "重置卡", "bg": "后台",
    "tier": "档位", "substate": "订阅",
    "login": "登录", "snap": "快照", "extra": "额外",
}
_LIST_ORDER = ("five", "seven", "resets", "bg", "tier", "substate", "login", "snap", "extra")


def _list_options(args: list) -> tuple:
    """解析 ls 的开关与"只看这些号"的位置参数。

    位置参数 = 号名（`cca ls 006 gpt`），只刷这几个号的实时额度、只画这几行；不认识的
    名字直接报错（以前会落到"多余参数"上，看不出是号名打错了）。
    """
    rest, flags = parse_flags(args, bool_flags=("--wide", "--json", "--cached", "--refresh", "--active"),
                              usage=LIST_USAGE)
    return (bool(flags.get("--json")), bool(flags.get("--wide")), bool(flags.get("--cached")),
            bool(flags.get("--refresh")), _pick_profiles(rest), bool(flags.get("--active")))


def _pick_profiles(words: list) -> list:
    """位置参数里的号：写全名，或者带通配符（`cca ls 'b*'` 只看 b 开头的号）。按号的原有顺序、去重。"""
    import fnmatch  # noqa: PLC0415

    from cca.account import acp  # noqa: PLC0415

    known = discover_profiles() + acp.discover()
    picked: list = []
    for word in words:
        hits = [n for n in known if fnmatch.fnmatchcase(n, word)] if any(c in word for c in "*?[") else \
            ([word] if word in known else [])
        if not hits:
            die(f"没有这个号: {word}；cca ls 看看有哪些号（可以写通配符，如 cca ls 'b*'）")
        picked += [n for n in hits if n not in picked]
    return [n for n in known if n in picked]


ACTIVE_STATUSES = ("active", "trialing")


def subscription_problem(row: dict) -> str:
    """这个号的订阅能不能用：能用返回空串，否则返回归哪一类（--active 时被藏起来的原因）。

    - API 号没有订阅；
    - 取到了订阅（实时或缓存）：状态是有效 / 试用，或者状态为空（正常在用的订阅 subscription_status
      常常是 null）都算能用；已取消、过期、欠费、暂停算无效；
    - 只有本地凭据里的套餐类型、没取到过实时订阅（没登录、取失败）：状态未知。
    """
    from cca.account import off  # noqa: PLC0415

    if off.why(row.get("profile") or ""):
        return "已停用"
    no_subscription = {"api": "API 号", "acp": "ACP 号"}.get(str(row.get("kind") or ""))
    if no_subscription:
        return no_subscription
    sub = row.get("subscription") or {}
    status = str(sub.get("status") or "")
    if not row.get("logged_in") or status == "logged_out":
        return "未登录"
    if sub.get("source") not in ("live", "cache"):
        return "状态未知"
    if not status or status in ACTIVE_STATUSES:
        return ""
    return "订阅无效"


CACHED_SUBSCRIPTION_MAX_AGE = 86400   # --cached 时，订阅缓存旧过这个就不信（当「状态未知」）


def _with_cached_subscriptions(rows: list) -> list:
    """--cached 时没去取实时订阅：用一天内取到的缓存补上；更旧的不用（几天前的「有效」会骗人）。"""
    cache = read_subscription_cache()
    now = time.time()
    for row in rows:
        entry = cache.get(row["profile"])
        if row.get("kind") != "oauth" or not isinstance(entry, dict):
            continue
        if now - float(entry.get("fetched_at") or 0) > CACHED_SUBSCRIPTION_MAX_AGE:
            continue
        if (row.get("subscription") or {}).get("source") not in ("live", "cache"):
            row["subscription"] = {**(row.get("subscription") or {}), **entry, "source": "cache"}
    return rows


def keep_active(rows: list, *, cached_only: bool = False) -> tuple[list, dict]:
    """只留订阅能用的号；返回 (留下的行, {原因: [被藏的号]})。"""
    kept, hidden = [], {}
    for row in (_with_cached_subscriptions(rows) if cached_only else rows):
        why = subscription_problem(row)
        if why:
            hidden.setdefault(why, []).append(row["profile"])
        else:
            kept.append(row)
    return kept, hidden

def _list_targets(names: list, *, cached_only: bool) -> list:
    """要实时拉额度的号：订阅号且已登录；--cached 时一个都不拉。"""
    if cached_only:
        return []
    return [n for n in names if profile_kind(n) != "api" and credentials_file(n).is_file()]

def _cached_for_failures(failures: dict) -> dict:
    """实时取失败的号（例如刚用完卡撞 429）：cca 上次取到的值，当旧值和本地快照比谁新，而不是整格「-」。

    只在列表显示这里兜底：watchdog 这类按「取不到就当不知道」做决定的调用方直接用 live_usage，不受影响。
    """
    if not failures:
        return {}
    cache = read_usage_cache()
    return {name: {"windows": entry["windows"], "fetched_at": entry.get("fetched_at"), "source": "cache"}
            for name in failures if isinstance(entry := cache.get(name), dict) and isinstance(entry.get("windows"), dict)}


def _apply_plan_usage(row: dict, quota: dict) -> None:
    """把套餐号（Coding Plan）的额度写进这一行的 usage。"""
    usage = row["usage"]
    if quota.get("windows"):
        usage["windows"] = quota["windows"]
        usage["fetched_at"] = quota.get("fetched_at")
        usage["source"] = quota.get("source") or "snapshot"
    if quota.get("error"):
        usage["live_error"] = str(quota["error"])


def _apply_plan_future(row: dict, future) -> None:
    try:
        quota = future.result()
    except Exception as exc:  # noqa: BLE001 - 取套餐额度出什么事都不许拖垮面板
        quota = {"windows": {}, "fetched_at": None, "source": "none", "error": f"{type(exc).__name__}: {exc}"}
    _apply_plan_usage(row, quota)


def _plan_names(names: list) -> list:
    """这些号里买了 Coding Plan、能查供应商套餐额度的 API 号。"""
    from cca.api import plan_usage  # noqa: PLC0415

    return [name for name in names if plan_usage.capable(name)]


def _with_plan_usage(row: dict) -> dict:
    """caa status 这类直接读一行的路径：套餐号补上 5 小时 / 周额度（有缓存用缓存，否则现取）。"""
    if row.get("kind") == "api":
        from cca.api import plan_usage  # noqa: PLC0415

        if plan_usage.capable(row["profile"]):
            try:
                _apply_plan_usage(row, plan_usage.usage(row["profile"]))
            except Exception as exc:  # noqa: BLE001 - 同上
                row["usage"]["live_error"] = f"{type(exc).__name__}: {exc}"
    return row


def _collect_live(rows: list, live_future, subs_future) -> tuple:
    """收订阅额度和订阅信息两个 future；失败降级成空，并挂上订阅信息。"""
    try:
        live, failures = live_future.result()
    except Exception:  # noqa: BLE001 - 取额度出任何事都不许拖垮面板
        live, failures = {}, {}
    try:
        subs = subs_future.result()
    except Exception:  # noqa: BLE001 - 取订阅同理：失败就只剩本地那两栏
        subs = {}
    for row in rows:
        if subs.get(row["profile"]):
            row["subscription"] = subs[row["profile"]]
    return live, failures


def _merge_live_usage(rows: list, live: dict, live_failures: dict, plan_futures: dict) -> None:
    """把实时额度、套餐额度和重置卡并进每一行。"""
    live = {**_cached_for_failures(live_failures), **live}
    reset_cache = read_reset_cache()
    for row in rows:
        name = row["profile"]
        got = live.get(name)
        # **谁新用谁**：claude 自己在会话启动/结束时会刷新本地快照，它可能比我们 5 分钟的缓存还新
        # （真机：005 的缓存 79%、claude 的快照 100%，面板端旧数字，和 CLI 里看到的不一致）。
        live_at = float(got.get("fetched_at") or 0) if got and got.get("windows") else 0.0
        snap_at = float(row["usage"].get("fetched_at") or 0)
        if got and got.get("windows") and live_at >= snap_at:
            row["usage"]["windows"] = got["windows"]
            row["usage"]["fetched_at"] = live_at
            row["usage"]["source"] = got["source"]
        elif got:
            row["usage"]["source"] = "snapshot-newer"
        else:
            row["usage"]["source"] = "snapshot"
        if live_failures.get(name):
            row["usage"]["live_error"] = str(live_failures[name])
        # 重置卡在额度那次请求里顺手写进了缓存：这里只读缓存，不另发请求
        row["reset_cards"] = reset_cards_payload(name, row["kind"], cache=reset_cache)
        if name in plan_futures:
            _apply_plan_future(row, plan_futures[name])


def _fetch_list_rows(names: list, targets: list, *, refresh: bool, cached_only: bool = False,
                     with_background: bool = True) -> list:
    """并发取每行的本地信息、实时额度、订阅信息；失败一律降级，不拖垮面板。

    行任务（每个号跑 claude agents）和网络任务（订阅额度、套餐额度）分两个池：
    网络任务先开始，互不挤占，慢的额度请求和快的行任务并行。
    `with_background=False` 跳过每号一次 `claude agents --json`（额度提醒等只要额度/目标列表的调用方用）。
    """
    plan_names = _plan_names(names)
    from cca.api import plan_usage  # noqa: PLC0415
    if refresh:
        sys.stderr.write("正在取实时额度（直接请求 /usage 接口，一个号不到 1 秒；没取到的号显示本地快照并标出；"
                         "--cached 可跳过）\n")
    row_workers = min(16, max(4, len(names)))
    net_workers = min(16, max(4, 2 + len(plan_names)))
    with concurrent.futures.ThreadPoolExecutor(max_workers=net_workers) as net_pool, \
            concurrent.futures.ThreadPoolExecutor(max_workers=row_workers) as row_pool:
        live_future = net_pool.submit(live_usage, targets, force=refresh)
        subs_future = net_pool.submit(live_subscriptions, targets, force=refresh)
        plan_futures = {name: net_pool.submit(plan_usage.usage, name, force=refresh, cached_only=cached_only)
                        for name in plan_names}
        row_futures = {name: row_pool.submit(_profile_row, name, with_background=with_background)
                       for name in names}
        rows = [row_futures[name].result() for name in names]
        live, live_failures = _collect_live(rows, live_future, subs_future)
    _merge_live_usage(rows, live, live_failures, plan_futures)
    return rows

def acp_list_row(name: str, *, cached_only: bool = False, refresh: bool = False) -> dict:
    """ACP 号在 cca ls 里的一行（和 report._profile_row 同一套键，订阅、登录、重置卡这些没有的给空）。"""
    from cca.account import acp  # noqa: PLC0415

    info = acp.read(name)
    quota = acp.usage(name, force=refresh, cached_only=cached_only) if not info.get("error") else \
        {"windows": {}, "fetched_at": None, "source": "none", "error": info["error"]}
    usage = {"profile": name, "email": "", "fetched_at": quota["fetched_at"], "windows": quota["windows"],
             "source": quota["source"], "extra_disabled_reason": ""}
    if quota["error"]:
        usage["live_error"] = quota["error"]
    command = info.get("command") or []
    return {"profile": name, "kind": "acp", "agent": command[0] if command else "acp",
            "family": info.get("family") or "", "error": info.get("error", ""),
            "provider": "", "base_url": "", "api_label": "acp:" + " ".join(command[:2]),
            "dir": str(profile_dir(name)), "home": info.get("home", ""), "logged_in": True, "isolated": True,
            "email": "", "org_type": "", "seat_tier": "", "rate_tier": "", "extra_usage": None,
            "subscription": {}, "usage": usage, "background": _acp_running(name), "reset_cards": {}}


def _acp_running(name: str) -> dict:
    """这个 ACP 号上在跑几个 sideagent（ACP 号没有 Claude Code 后台会话）。"""
    from cca.dispatch import api as dispatch  # noqa: PLC0415 - 号这边只经过 dispatch.api 碰派活

    running = dispatch.running_on(name)
    return {"running": running, "total": running, "sessions": []}


def list_rows(names: list, *, cached_only: bool = False, refresh: bool = False,
              with_background: bool = True) -> list:
    """每个号一行的数据（`cca ls --json` 的 profiles）；handoff 选择框和 cca ls 共用这一个函数。

    `with_background=False` 跳过每号一次 `claude agents --json`：默认表格和只按额度决策的调用方不需要。
    """
    return _fetch_list_rows(names, _list_targets(names, cached_only=cached_only), refresh=refresh,
                            cached_only=cached_only, with_background=with_background)

def _list_roomiest(rows: list):
    """最空闲的号；只有一个号时没有比较对象，返回 None。"""
    scored = [(usage_roominess(r["usage"]), r["profile"]) for r in rows
              if usage_roominess(r["usage"]) is not None]
    return min(scored)[1] if len(scored) > 1 else None

def _usage_value_is_fresh(snap: dict) -> bool:
    """这个额度值算不算"刚取的"：5 分钟内的快照/缓存都算（claude 自己也会刷同源数据）。"""
    fetched = snap.get("fetched_at")
    return bool(fetched) and time.time() - float(fetched) <= USAGE_LIVE_TTL


def _list_cells(row: dict, *, wide: bool, countdown: bool = True) -> tuple:
    """算一行的单元格；返回 `(cells, 是否出现已重置窗口)`。"""
    snap = row["usage"]
    windows = snap["windows"]
    roominess = usage_roominess(snap)
    cells = {}
    for idx, window_key in enumerate(("five_hour", "seven_day")):
        window = windows.get(window_key)
        # 该号最紧的窗口加粗：一眼看出瓶颈在短窗口还是周窗口。
        cells[("five", "seven")[idx]] = usage_cell_text(
            window, binding=bool(window) and window["percent"] == roominess,
            stale=not _usage_value_is_fresh(snap), countdown=countdown)
    cells["resets"] = reset_cell_text(row.get("reset_cards") or {}, is_api=row["kind"] != "oauth",
                                      countdown=countdown)
    if wide:
        # 后台会话数只在 --wide 里给：它不是"该用哪个号"的判断依据，
        # 默认视图放它只会挤掉档位和订阅。明细用 cca status <profile>。
        bg = row["background"]
        if not bg["total"]:
            cells["bg"] = _plain("-", style="dim")
        else:
            # 在跑/总数：只给在跑数的话，一个挂起的会话看起来像"没有会话"。
            cells["bg"] = _plain(f"{bg['running']}/{bg['total']}",
                                 style="yellow" if bg["running"] else "dim")
    sub = row.get("subscription") or {}
    # 档位决定额度大小，是选号的关键信息，默认视图就要有。
    cells["tier"] = _plain(
        rate_tier_label(row["rate_tier"], row.get("org_type", ""), row.get("seat_tier", "")) if row["kind"] == "oauth" else "-")
    sub_status = SUBSCRIPTION_STATUS.get(str(sub.get("status") or ""),
                                         str(sub.get("status") or ""))
    if row["kind"] == "oauth" and not row.get("logged_in"):
        sub, sub_status = {"status": "logged_out"}, SUBSCRIPTION_STATUS["logged_out"]   # 没有凭据：没登录
    sub_style = ("green" if sub.get("status") == "active"
                 else "red" if sub.get("status") in ("canceled", "expired", "past_due", "logged_out")
                 else "dim" if not sub_status else "")
    cells["substate"] = (_plain(sub_status or "-", style=sub_style) if sub_style
                         else _plain(sub_status or "-"))
    if wide:
        if row["kind"] == "acp":
            cells["login"] = _plain("-")
            cells["snap"] = _plain(format_clock(snap["fetched_at"]) if snap["fetched_at"] else "-")
            cells["extra"] = _plain("-")
        elif row["kind"] == "api":
            has_key = bool(read_api_key(row["profile"]))
            cells["login"] = _plain("是" if has_key else "否", style="green" if has_key else "yellow")
            cells["snap"] = _plain(format_clock(snap["fetched_at"]) if snap["fetched_at"] else "-")
            cells["extra"] = _plain("-")
        else:
            cells["login"] = _plain("是" if row["logged_in"] else "否",
                                    style="green" if row["logged_in"] else "red")
            cells["snap"] = _plain(format_clock(snap["fetched_at"]))
            cells["extra"] = _plain("可用" if row["extra_usage"] else "关闭",
                                    style="green" if row["extra_usage"] else "dim")
    return cells, any(w["reset_passed"] for w in windows.values())

def _collect_list_cells(rows: list, *, wide: bool, countdown: bool = True) -> dict:
    """把每行的单元格与表尾需要提示的事一起收集起来。"""
    stale, extra_on, missing_key, body = [], [], [], []
    cached_only, live_failed = [], []
    reset_seen = reset_unclear = resets_shown = False
    for row in rows:
        snap = row["usage"]
        if snap["fetched_at"] and time.time() - snap["fetched_at"] > USAGE_STALE_SECONDS:
            stale.append(f"{row['profile']}（{format_clock(snap['fetched_at'])}）")
        # `~` 只标"真的旧"的值：快照/缓存只要在 5 分钟内，就和实时值一样可信
        # （它本来就是 claude 自己刷的）。否则默认视图每行都挂个 `~`，反而变成噪音。
        if snap["windows"] and not _usage_value_is_fresh(snap):
            cached_only.append(row["profile"])
        if snap.get("live_error"):
            live_failed.append(f"{row['profile']}（{snap['live_error']}）")
        if row["extra_usage"]:
            extra_on.append(row["profile"])
        if row["kind"] == "api" and not read_api_key(row["profile"]):
            missing_key.append(row["profile"])
        cells, reset = _list_cells(row, wide=wide, countdown=countdown)
        reset_seen = reset_seen or reset
        resets_shown = resets_shown or row["kind"] == "oauth"
        reset_unclear = reset_unclear or (row["kind"] == "oauth" and (row.get("reset_cards") or {}).get(
            "status") == "unknown")
        body.append(cells)
    api_rows = [row for row in rows if row["kind"] == "api" and not (row.get("usage") or {}).get("windows")]
    plan_rows = [row["profile"] for row in rows if row["kind"] == "api" and (row.get("usage") or {}).get("windows")]
    return {"body": body, "stale": stale, "extra_on": extra_on, "missing_key": missing_key,
            "reset_seen": reset_seen, "reset_unclear": reset_unclear, "resets_shown": resets_shown,
            "api_rows": api_rows, "plan_rows": plan_rows,
            "acp_rows": [row["profile"] for row in rows if row["kind"] == "acp"], "wide": wide, "countdown": countdown,
            "cached_only": cached_only, "live_failed": live_failed}

def _column_width(key: str, body: list) -> int:
    return max([display_width(_LIST_HEADERS[key])] + [cells[key].cell_len for cells in body])

def _list_fixed_widths(rows: list, body: list) -> dict:
    """固定列宽：按实际内容算，写死宽度会把精确时刻截断。"""
    fixed = {"profile": max(7, *(len(r["profile"]) for r in rows))}
    for key in _LIST_HEADERS:
        if body and key in body[0]:
            fixed[key] = _column_width(key, body)
    return fixed

def _build_list_table(cols: list, fixed: dict, email: int, *, with_email: bool):
    """按选定列建表；邮箱列可选。"""
    from rich.table import Table  # noqa: PLC0415 - Rich 只在真正渲染时导入

    table = Table(box=None, collapse_padding=True, pad_edge=False,
                  header_style="bold", expand=False)
    table.add_column("PROFILE", width=fixed["profile"], no_wrap=True)
    if with_email:
        table.add_column("邮箱", width=email, overflow="ellipsis", no_wrap=True)
    for key in cols:
        table.add_column(_LIST_HEADERS[key], width=fixed[key], no_wrap=True)
    return table

def _needed_width(fixed: dict, keys: list, *, with_email: bool = False, email_width: int = 0) -> int:
    """表格真正需要的宽度。

    不能用 `console.measure()`：Rich 会把结果**夹到终端宽度**，
    超出部分看不见，判断就会误以为放得下（实测 60 列时返回 60，实际要 65）。
    列与列之间固定 1 个空格，所以按列宽加总即可。
    """
    widths = [fixed["profile"]] + ([email_width] if with_email else []) + [fixed[k] for k in keys]
    return sum(widths) + len(widths) - 1

def _fit_list_columns(cols: list, fixed: dict, width: int) -> tuple:
    """按"邮箱先省略 → 重置卡 → 订阅 → 档位"的顺序让位，绝不裁列。

    重置卡是新加的列，比原有的订阅、档位先让位：窄终端上原有的列照旧显示。
    """
    include_email = False
    while True:
        fit_email = _needed_width(fixed, cols, with_email=True, email_width=EMAIL_MIN_WIDTH) <= width
        if _needed_width(fixed, cols, with_email=fit_email, email_width=EMAIL_MIN_WIDTH) <= width:
            include_email = fit_email
            break
        drop = next((k for k in ("resets", "substate", "tier") if k in cols), None)
        if drop is None:
            include_email = fit_email
            break
        cols.remove(drop)
    email_width = EMAIL_MIN_WIDTH
    if include_email:
        spare = width - _needed_width(fixed, cols) - 1
        email_width = max(EMAIL_MIN_WIDTH, min(EMAIL_MAX_WIDTH, spare))
    return cols, include_email, email_width

def _print_list_json(rows: list, roomiest, *, hidden: dict | None = None) -> None:
    """--json 输出（机器可读）。--active 时多一个 hidden：{原因: [被藏的号]}。"""
    payload = {"now": format_clock(time.time()), "roomiest": roomiest, "profiles": rows}
    if hidden is not None:
        payload["hidden"] = hidden
    print(  # noqa: T201 - CLI JSON 输出边界
        json.dumps(
            payload,
            ensure_ascii=False,
            indent=2,
        )
    )

def _print_list_notes(console, data: dict) -> None:
    """表尾说明、图例与提示。"""
    console.print(_plain(""))
    console.print(
        _plain(
            f"额度默认实时取（claude 的 /usage 接口，{USAGE_LIVE_TTL // 60} 分钟缓存；"
            f"--cached 只看本地快照、--refresh 强制刷新），只用你已有的登录凭据读，不刷新也不上报；"
            f"表中百分比 = 已用，不是剩余；中点后面是距重置还剩多久"
            f"（终端窄于 {LIST_COUNTDOWN_MIN_WIDTH} 列时只显示时刻；时刻 = 上海时间 {tz_label()}）",
            style="dim",
        )
    )
    if data.get("resets_shown"):
        unclear = "；? = 没查到" if data.get("reset_unclear") else ""
        # 窄表时格子写的是最早一张的到期日（和额度列只显示时刻一致），说明跟着换
        tail = "最早一张还剩多久" if data.get("countdown", True) else "最早一张的到期日"
        console.print(_plain(f"重置卡 = 张数 · {tail}{unclear}；明细看 cca status <号>", style="dim"))
    if data["reset_seen"]:
        console.print(_plain("* = 重置时刻已过，百分比是重置前的旧值（claude 下次启动会刷新）", style="dim"))
    if data.get("live_failed"):
        console.print(_plain(
            f"实时额度没取到: {', '.join(data['live_failed'])}（显示的是上次取到的缓存或 claude 本地快照里较新的那份，旧值标 ~；都没有显示 -）",
            style="yellow"))
    if data.get("cached_only"):
        console.print(_plain(
            f"~ = 不是刚取的实时值（缓存或 claude 本地快照）: {', '.join(data['cached_only'])}",
            style="dim"))
    if data["stale"]:
        console.print(_plain(f"快照偏旧、仅供参考: {', '.join(data['stale'])}", style="yellow"))
    if data["extra_on"]:
        console.print(_plain(f"额外用量可用: {', '.join(data['extra_on'])}（其余号已关闭）", style="yellow"))
    if data["api_rows"]:
        console.print(_plain(f"api 号没有订阅额度缓存（按量计费，或供应商没有 API 可查）："
                             f"{', '.join(r['profile'] for r in data['api_rows'])}，用量看供应商控制台", style="dim"))
    if data.get("plan_rows"):
        console.print(_plain(f"Coding Plan 号（{', '.join(data['plan_rows'])}）：5 小时 / 周额度来自供应商的套餐用量接口"
                             f"（{USAGE_LIVE_TTL // 60} 分钟缓存）", style="dim"))
    if data.get("acp_rows"):
        console.print(_plain(f"ACP 号（{', '.join(data['acp_rows'])}）：额度用它自己的 /usage 查（{USAGE_LIVE_TTL // 60} 分钟缓存），"
                             "只能派活，不能 cca <号> 起会话", style="dim"))
    for profile in data["missing_key"]:
        console.print(_plain(f"key 缺失: {profile}（修复: cca login {profile} --key …）", style="yellow"))
    console.print(_plain("档位 = claude 的限流等级（max 5x = Max 5 倍额度）；"
                         "档位 = 限流等级（max 5x）；订阅状态来自 claude auth status（由 Claude Code 自己查询）",
                         style="dim"))
    console.print(_plain("claude 没有到期日接口，所以不显示续费日", style="dim"))
    if data.get("wide"):
        console.print(_plain("后台 = 在跑/全部后台会话；明细用 cca status <profile>", style="dim"))

def _render_list_table(rows: list, data: dict, console) -> None:
    """算列宽、建表、打印表头与表尾。"""
    body = data["body"]
    fixed = _list_fixed_widths(rows, body)
    cols = [k for k in _LIST_ORDER if body and k in body[0]]
    cols, include_email, email_width = _fit_list_columns(cols, fixed, console.width)
    # 重置卡列让位省掉了，说明行也不打（表尾说明只在需要时才打）
    data["resets_shown"] = data.get("resets_shown") and "resets" in cols
    table = _build_list_table(cols, fixed, email_width, with_email=include_email)
    for row, cells in zip(rows, body, strict=True):
        head = [_plain(row["profile"])]
        if include_email:
            head.append(
                _plain(row["api_label"] if row["kind"] != "oauth" else (row["email"] or "-"),
                       style="dim" if row["kind"] != "oauth" else "")
            )
        table.add_row(*head, *(cells[k] for k in cols))
    console.print(_plain("现在 " + format_clock(time.time()) + "（" + tz_label() + "）", style="dim"))
    console.print(table)
    _print_list_notes(console, data)

def cmd_list(args: list) -> int:
    """号面板：一行一个号 —— 身份 + 额度（5 小时 / 7 天）+ 后台在跑数。

    面板回答"现在该用哪个号"（额度是唯一卡脖子的约束），`cca status <profile>` 回答
    "这个号具体什么情况"。时间一律绝对时刻（`09-24 18:00`）；相对时间（`3 小时后`）
    要读的人自己做减法，还丢掉跨天信息 —— 重置窗口跨没跨天直接决定明天还能不能跑。

    列宽全部自己算：Rich 对 `no_wrap` 的列按"最长内容"取最小宽度，几列一撑超过终端宽度
    就**静默裁掉尾列**（实测 72~96 列下 `ls` 的登录/后台整列消失过）。窄的时候按
    "邮箱先省略 → 最空闲列让位 → 邮箱整列让位"的顺序牺牲，绝不裁列。
    """
    from cca.account import acp  # noqa: PLC0415

    as_json, wide, cached_only, refresh, only, active = _list_options(args)
    names = only or discover_profiles() + acp.discover()
    if not names:
        if as_json:
            print(json.dumps({"profiles": []}, ensure_ascii=False, indent=2))  # noqa: T201 - CLI JSON 输出边界
        else:
            make_console().print(_plain("没有发现任何 profile"))
        return 0
    # 两件慢事并发做：① 每个号要跑一次 `claude agents --json`（约 0.3s/号）；
    # ② 实时额度要打网络（每个号 0.6–1s）。它们互不依赖 —— 逐个等是 1.7s + 1.4s，
    # 并发之后只等最慢的那一个（实测 3.1s → 1.9s；缓存命中时 ~0.4s）。
    acp_names = [n for n in names if profile_kind(n) == "acp"]
    rows = list_rows([n for n in names if n not in acp_names], cached_only=cached_only, refresh=refresh,
                     with_background=wide or as_json) \
        + [acp_list_row(n, cached_only=cached_only, refresh=refresh) for n in acp_names]
    hidden: dict = {}
    if active:
        rows, hidden = keep_active(rows, cached_only=cached_only)
    roomiest = _list_roomiest(rows)
    if as_json:
        _print_list_json(rows, roomiest, hidden=hidden if active else None)
        return 0

    console = make_console(width=WIDE_CONSOLE_WIDTH) if wide else make_console()
    if not rows:
        console.print(_plain("没有订阅有效的号" if active else "没有号"))
    else:
        countdown = console.width >= LIST_COUNTDOWN_MIN_WIDTH
        _render_list_table(rows, _collect_list_cells(rows, wide=wide, countdown=countdown), console)
    if hidden:
        parts = "；".join(f"{why} {'、'.join(names)}" for why, names in hidden.items())
        console.print(_plain(f"--active 藏起来的：{parts}（去掉 --active 看全部）", style="dim"))
    return 0

def _sessions_payload(items: list, live: dict) -> list:
    """--json 的会话列表。"""
    return [
        {
            "id": s["id"],
            "short": s["short"],
            "mtime": s["mtime"],
            "age": format_age(s["mtime"]),
            "when": format_clock(s["mtime"]),
            "model": s.get("model", ""),
            "cwd": s["cwd"],
            "title": s["title"],
            "prompt": s["prompt"],
            "live": [{"profile": p, "state": st} for p, st in live.get(s["short"], [])],
        }
        for s in items
    ]

def _print_sessions_json(items: list, live: dict, window: str, older: int) -> None:
    """--json 输出（机器可读）。"""
    payload = _sessions_payload(items, live)
    print(  # noqa: T201 - CLI JSON 输出边界
        json.dumps(
            {
                "pool": "shared",
                "window": window,
                "total": len(payload),
                "older_not_shown": older,
                "sessions": payload,
            },
            ensure_ascii=False,
            indent=2,
        )
    )

def _session_table_kwargs(*, wide: bool) -> tuple:
    """标题/提问两列的宽度策略；--wide 不截断，其余按列宽省略。"""
    text_kwargs = {"min_width": 12, "ratio": 2}
    prompt_kwargs = {"min_width": 20, "ratio": 3}
    if wide:
        text_kwargs = {"no_wrap": True, "overflow": "ignore"}
        prompt_kwargs = {"no_wrap": True, "overflow": "ignore"}
    else:
        text_kwargs.update(no_wrap=True, overflow="ellipsis")
        prompt_kwargs.update(no_wrap=True, overflow="ellipsis")
    return text_kwargs, prompt_kwargs

def _owners_text(owners: list):
    """一格的归属列：`002 在跑、003 空闲`。"""
    from rich.text import Text  # noqa: PLC0415 - Rich 只在真正渲染时导入

    owners_text = Text()
    if owners:
        for index, (owner, state) in enumerate(owners):
            if index:
                owners_text.append("、", style="dim")
            owners_text.append(f"{owner} ", style="bold")
            owners_text.append_text(state_text(state))
    else:
        owners_text.append("归属未知", style="dim")
    return owners_text

SESSIONS_NARROW_WIDTH = 120
SESSIONS_ROWS_PER_PROJECT = 15      # 每个项目默认只列最近这些；--all 全列


def _render_session_lines(console, group: list, live: dict) -> None:
    """窄终端：一行一个会话，和 handoff 的选择框一个信息量（号/状态、标题、多久前）。"""
    from rich.text import Text  # noqa: PLC0415 - Rich 只在真正渲染时导入

    for s in group:
        line = Text()
        line.append(s["short"], style="bold")
        line.append("  ")
        line.append_text(_owners_text(live.get(s["short"])))
        line.append("  ")
        line.append((s["title"] or s.get("first") or "(无标题)").replace("\n", " "))
        line.append("  ")
        line.append(format_clock(s["mtime"]), style="dim")
        console.print(line, no_wrap=True, overflow="ellipsis")


def _render_session_group(console, cwd: str, group: list, live: dict, kwargs: tuple) -> None:
    """一个项目目录下的会话表；终端太窄就换成每行一条。"""
    text_kwargs, prompt_kwargs = kwargs
    console.print(_plain(""))
    console.print(_plain(f"{cwd}   （{len(group)} 条）", style="bold"))
    if console.width < SESSIONS_NARROW_WIDTH:
        _render_session_lines(console, group, live)
        return
    table = _table(console, min_width=120)
    table.add_column("SESSION", min_width=36, no_wrap=True, overflow="ignore")
    table.add_column("模型", min_width=14, no_wrap=True, overflow="ellipsis")
    table.add_column("最后活动", min_width=11, justify="right", no_wrap=True)
    table.add_column("归属", min_width=13, no_wrap=True)
    table.add_column("标题", **text_kwargs)
    table.add_column("最后提问", **prompt_kwargs)
    for s in group:
        table.add_row(
            _plain(s["id"]),
            _plain(s.get("model") or "-"),
            _plain(format_clock(s["mtime"])),
            _owners_text(live.get(s["short"])),
            _plain((s["title"] or s.get("first") or "(无标题)").replace("\n", " ")),
            _plain((s["prompt"] or "-").replace("\n", " ")),
        )
    console.print(table)

def _render_sessions(items: list, live: dict, meta: tuple, console) -> None:
    """按项目目录分组打印会话表与表尾。meta = (window, older, wide)。"""
    window, older, wide = meta
    groups = {}
    for s in items:
        groups.setdefault(s["cwd"], []).append(s)
    kwargs = _session_table_kwargs(wide=wide)
    console.print(_plain("可续会话（共享池：会话不绑号，任何号都能续；命令形如 cca <号> --resume <完整id>）"))
    for cwd, group in sorted(groups.items(), key=lambda kv: kv[1][0]["mtime"], reverse=True):
        shown = group if wide or window == "全部" else group[:SESSIONS_ROWS_PER_PROJECT]
        _render_session_group(console, cwd, shown, live, kwargs)
        if len(shown) < len(group):
            console.print(_plain(f"  …另有 {len(group) - len(shown)} 条：cca sessions --all", style="dim"))
    console.print(_plain(""))
    tail = f"共 {len(items)} 条（{window}）"
    if older:
        tail += f"；另有 {older} 条更早的：cca sessions --all"
    console.print(_plain(tail, style="dim"))

def cmd_sessions(args: list) -> int:
    """列出共享会话池里的可续会话（跨项目目录）。

    补的是 CLI 的一个空缺：`/resume` 的选择器和 `-c` 都只看**当前目录**，
    换到别的目录就"看不见"其它项目的会话（它们没丢，只是按项目分目录存着）；
    按 ID `-r <id>` 是跨目录可用的。
    """
    show_all = "--all" in args
    as_json = "--json" in args
    wide = "--wide" in args
    rest = [a for a in args if a not in ("--all", "--json", "--wide")]
    if rest:
        die(f"多余参数 {' '.join(rest)}；用法: {SESSIONS_USAGE}")

    window = "全部" if show_all else f"最近 {SESSIONS_DAYS} 天"
    items = resumable_sessions(days=0 if show_all else SESSIONS_DAYS)
    live = live_index()
    # 和 handoff 一样：已经 stopped / failed 的会话不列（人主动停的、起不来的）
    states = all_states_index()
    def keep(item: dict) -> bool:
        if live.get(item["short"]):
            return True                 # 有号在跑/挂着
        known = states.get(item["short"]) or []
        return not known or any(state not in ("stopped", "failed") for _account, state in known)

    items = [item for item in items if keep(item)]
    older = 0 if show_all else older_session_count()

    if as_json:
        _print_sessions_json(items, live, window, older)
        return 0

    console = make_console(width=WIDE_CONSOLE_WIDTH) if wide else make_console()
    if not items:
        hint = f"；另有 {older} 条更早的：cca sessions --all" if older else ""
        console.print(_plain(f"没有可续会话（{window}）{hint}"))
        return 0
    _render_sessions(items, live, (window, older, wide), console)
    return 0


def _agents_payload(view: dict) -> list:
    return [
        {
            "name": r["name"], "id": r["id"], "session_id": r["session_id"], "account": r["account"],
            "state": r["state"], "alive": r["alive"], "doing": r["doing"], "cwd": r["cwd"],
            "active_at": r["active_at"], "also_on": r["also_on"], "moved_from": r.get("moved_from", ""),
        }
        for r in view["rows"]
    ]

def _agent_groups(rows: list) -> list:
    """按号分组（对应「一个号一个终端开 cca <号> agents」的用法）：有要处理的号在前，再按条数。"""
    groups: dict = {}
    for row in rows:
        groups.setdefault(row["account"], []).append(row)
    def key(item):
        name, members = item
        urgent = sum(1 for r in members if r["state"] in agents_view.ATTENTION_STATES)
        return (-urgent, -len(members), name)
    return sorted(groups.items(), key=key)


def _render_agents(view: dict, console, *, show_all: bool) -> None:
    rows = view["rows"]
    if not rows:
        console.print(_plain("没有会话" + ("" if show_all else f"（活着的或 {AGENTS_RECENT_DAYS} 天内有活动的）")))
    else:
        # 窄终端：列不折行，名字和「在干什么」两列按比例省略
        table = _table(console, min_width=0)
        table.add_column("号 / 名字", min_width=6, ratio=2, no_wrap=True, overflow="ellipsis")
        table.add_column("编号", no_wrap=True)
        table.add_column("状态", no_wrap=True)
        table.add_column("在干什么 / 最近一句", min_width=8, ratio=5, no_wrap=True, overflow="ellipsis")
        table.add_column("多久前", justify="right", no_wrap=True)
        for index, (account, members) in enumerate(_agent_groups(rows)):
            if index:
                table.add_section()
            urgent = sum(1 for r in members if r["state"] in agents_view.ATTENTION_STATES)
            head = f"{account}  {len(members)} 条" + (f"，{urgent} 条要处理" if urgent else "")
            table.add_row(_plain(head, style="bold cyan"), _plain(""), _plain(""), _plain(""), _plain(""))
            for r in members:
                name = _plain("  ") + _plain(r["title"], style="bold")
                if r.get("moved_from"):
                    name += _plain(f" ← {r['moved_from']}", style="yellow")
                table.add_row(
                    name, _plain(r["id"]),
                    state_text(r["state"] or "unknown"),
                    _plain((r["doing"] or "-").replace("\n", " ")),
                    _plain(format_age(r["active_at"]) if r["active_at"] else "-", style="dim"),
                )
        console.print(table)
    console.print(_plain(""))
    tail = f"共 {len(rows)} 条"
    if view["hidden"]:
        tail += f"；另有 {view['hidden']} 条更早的已停会话：cca agents --all"
    console.print(_plain(tail, style="dim"))
    if view["failed"]:
        console.print(_plain(f"没取到：{'、'.join(view['failed'])}（已跳过，这几个号的会话可能不全）", style="yellow"))
    console.print(_plain("进入某条：cca <号> attach <短编号>", style="dim"))

def cmd_agents(args: list) -> int:
    """跨号会话总表：每个号取一次 claude agents，合并后看现在的会话在哪个号、什么状态。只读。"""
    rest, flags = parse_flags(args, bool_flags=("--all", "--json"), usage=AGENTS_USAGE)
    if rest:
        die(f"多余参数 {' '.join(rest)}；用法: {AGENTS_USAGE}")
    show_all = bool(flags.get("--all"))
    view = agents_view.build(show_all=show_all)
    if flags.get("--json"):
        print(  # noqa: T201 - CLI JSON 输出边界
            json.dumps(
                {"total": len(view["rows"]), "older_not_shown": view["hidden"],
                 "failed_accounts": view["failed"], "agents": _agents_payload(view)},
                ensure_ascii=False, indent=2,
            )
        )
        return 0
    _render_agents(view, make_console(), show_all=show_all)
    return 0

