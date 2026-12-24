"""启动环境：build_env、代理注入、API 号环境变量、会话窗口覆盖。"""

from __future__ import annotations

import os
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from cca.account.store import (
    api_env_vars,
    profile_kind,
    read_account_proxy,
    read_marker,
)
from cca.api import egress, regions
from cca.api.client import find_model, load_model_catalog, proxy_settings
from cca.config import (
    COMPACT_WINDOW_RATIO,
    GATEWAY_FIRST_BYTE_KEY,
    MANAGED_ENV_KEYS,
    NO_PROXY_VALUE,
    PROXY_KEYS,
    WINDOW_ENV_KEYS,
)
from cca.errors import die, note
from cca.paths import accounts_root, profile_dir

# 传给 claude 的时区：默认跟出口 IP 走；探测失败时用这个兜底。
CLAUDE_TZ = "Asia/Singapore"
LOCALE_ENV_KEYS = (
    "LC_CTYPE", "LC_NUMERIC", "LC_TIME", "LC_COLLATE", "LC_MONETARY", "LC_MESSAGES",
    "LC_PAPER", "LC_NAME", "LC_ADDRESS", "LC_TELEPHONE", "LC_MEASUREMENT", "LC_IDENTIFICATION",
)
# claude 的运行时 Bun 按 CPU 数开工作线程池（120 核 Workspace 上约 120 个）。几十个 claude 进程同时
# statx 共享 Home 上的 sessions/*.json、jobs/*/state.json 时，在内核目录项查找（d_alloc_parallel）上
# 互相阻塞，CPU 全耗在内核态（12-10 现场：sys 91%、节点负载 3000）。UV_THREADPOOL_SIZE 限住每个进程的
# 线程数。Coder Workspace 以 pod-image 的镜像 ENV 为准（它先于 cca 设好，这里不覆盖），调值改镜像；
# 这里只给没有该 ENV 的环境（旧镜像、Workspace 以外的机器）兜底，取值与镜像保持一致。
CLAUDE_THREADPOOL_SIZE = "8"
# cca 自己在终端里显示时刻用的时区：固定上海。
DISPLAY_TZ = "Asia/Shanghai"
# shell 里的 TZ 先存下来，供 CCA_TZ=auto 用。cca 自己不改进程的 TZ：
# 终端显示在 report.format_clock 里按 DISPLAY_TZ 换算，子进程拿到的就是原样的值。
SHELL_TZ = (os.environ.get("TZ") or "").strip()


def local_tz() -> str:
    """本机时区：shell 里写的 IANA 名优先，其次 /etc/timezone，最后退回 CLAUDE_TZ。"""
    if SHELL_TZ and "/" in SHELL_TZ:
        return SHELL_TZ
    try:
        name = Path("/etc/timezone").read_text(encoding="utf-8").strip()
    except OSError:
        name = ""
    return name or CLAUDE_TZ


def expected_session_tz(name: str) -> str | None:
    """这个号起会话会用的时区；出口探测失败返回 None。

    返回 None 时调用方不要据此做判断（比如强杀会话）：探测失败不等于时区不对。
    """
    choice = (os.environ.get("CCA_TZ") or "").strip().lower()
    if choice and choice != "egress":
        return launch_tz(None)
    marker = None
    if profile_kind(name) == "api":
        marker, _error = read_marker(name)
    proxy, _proxy_unset = proxy_settings(marker, read_account_proxy(name))
    info = egress.probe_cached(proxy)
    return launch_tz(info) if info else None


def probe_tz(name: str) -> str:
    """给"起一个会话"的路径用：经这个号的代理探测出口，按出口时区设 TZ（进程内缓存）。

    `CCA_TZ` 已经写死（不是 egress）时不必探测，省掉最多 3 秒的网络等待。
    探测失败时退回 CLAUDE_TZ，和以前的行为一致。
    """
    return expected_session_tz(name) or launch_tz(None)


def launch_tz(info: dict | None) -> str:
    """传给 claude 的 TZ。CCA_TZ=auto 跟本机、=egress 跟出口（默认）、或直接写 IANA 名。"""
    choice = (os.environ.get("CCA_TZ") or "").strip()
    lowered = choice.lower()
    if lowered == "auto":
        return local_tz()
    if choice and lowered != "egress":
        return choice
    return (info or {}).get("timezone") or CLAUDE_TZ


def is_openrouter(marker: dict) -> bool:
    """这个号是不是走 OpenRouter —— 按目录写会话窗口的逻辑只对它生效。

    别的中转（codex 那类）模型名不在 OpenRouter 目录里，套这套逻辑只会刷无用的提示；
    它们要窗口就自己 `--env CLAUDE_CODE_AUTO_COMPACT_WINDOW=…`。
    """
    if marker is None:
        return False
    if str(marker.get("provider") or "").lower() == "openrouter":
        return True
    host = (urllib.parse.urlsplit(str(marker.get("base_url") or "")).hostname or "").lower()
    return host == "openrouter.ai"

def model_flag_value(claude_args: list) -> str:
    """取本次启动 `--model X` / `--model=X` 的值；没写返回空串。"""
    args = list(claude_args)
    for index, arg in enumerate(args):
        if arg == "--model" and index + 1 < len(args):
            return str(args[index + 1])
        if str(arg).startswith("--model="):
            return str(arg).split("=", 1)[1]
    return ""

def compact_window_for(slug: str, catalog: list):
    """这次启动要不要写 `CLAUDE_CODE_AUTO_COMPACT_WINDOW`：整数或 None。

    三分支（顺序即优先级）：
    1. 目录里查不到这个 slug → None（不猜）；
    2. slug 去掉 `vendor/` 前缀后是 `claude-…` → None（CC 自己知道该模型的窗口）；
    3. 其余按 `context_length × 系数` **向下取整到千**（系数默认 0.9，见
       `config.COMPACT_WINDOW_RATIO`；`CCA_COMPACT_WINDOW_RATIO` 可覆盖）——
       1M 窗口 → 900000，200k → 180000。
    """
    model = find_model(catalog, slug)
    if model is None:
        return None
    tail = str(slug or "").strip().split("/")[-1].lower()
    if tail.startswith("claude-"):
        return None
    context = model.get("context_length")
    if not isinstance(context, int) or context <= 0:
        return None
    return int(context * _compact_ratio() // 1000 * 1000)


def _compact_ratio() -> float:
    """压缩窗口系数：`CCA_COMPACT_WINDOW_RATIO` 覆盖，夹在 0.5 ~ 0.98。"""
    raw = os.environ.get("CCA_COMPACT_WINDOW_RATIO")
    if raw:
        try:
            value = float(raw)
        except ValueError:
            value = COMPACT_WINDOW_RATIO
    else:
        value = COMPACT_WINDOW_RATIO
    return min(0.98, max(0.5, value))

def catalog_window_for_slug(slug: str):
    """按目录给某个 slug 算号级默认窗口（拿不到目录就 None —— 不猜）。"""
    catalog = load_model_catalog()
    if not catalog:
        return None
    return compact_window_for(slug, catalog)

def session_window_env(name: str, claude_args: list) -> dict:
    """本次会话的窗口覆盖（只有 OpenRouter 号 + 写了 `--model` 时才有内容）。

    号级 `settings.json` 一个字节都不动：`--model` 的语义就是"只作用于这次启动"。
    """
    slug = model_flag_value(claude_args)
    if not slug:
        return {}
    marker, _error = read_marker(name)
    if not is_openrouter(marker):
        return {}
    catalog = load_model_catalog()
    if not catalog:
        note(
            "拿不到 OpenRouter 目录（网络不通且没有可用缓存）：这次不设置上下文窗口。"
            "模型窗口拿不准时，可在会话里用 /autocompact 调，或设 CLAUDE_CODE_MAX_CONTEXT_TOKENS"
        )
        return {}
    if find_model(catalog, slug) is None:
        note(
            f"{slug} 不在 OpenRouter 目录里：这次不设置上下文窗口。"
            "模型窗口拿不准时，可在会话里用 /autocompact 调，或设 CLAUDE_CODE_MAX_CONTEXT_TOKENS"
        )
        return {}
    window = compact_window_for(slug, catalog)
    return {"CLAUDE_CODE_AUTO_COMPACT_WINDOW": str(window)} if window else {}

def _is_claude_process(proc: Path) -> bool:
    """这个进程是不是 Claude Code 本体。

    只按 `CLAUDE_CONFIG_DIR` 认进程会把别的号的后台脚本（`sleep`、看门狗 shell）当成
    会话：这些脚本从父 shell 继承了配置目录，还常自带 `TZ=Asia/Shanghai`，于是合法
    会话被误判成"时区不对"，handoff / attach 全被拦住。真会话的 argv 是
    `claude …`；npm 安装的老版本是 `node …/claude-code/cli.js`。
    """
    try:
        parts = (proc / "cmdline").read_bytes().split(b"\0")
    except OSError:
        return False
    argv = [part.decode(errors="replace") for part in parts if part]
    if not argv:
        return False
    if Path(argv[0]).name.lower().startswith("claude"):
        return True
    runtime = Path(argv[0]).name.lower()
    if runtime in ("node", "nodejs", "bun") and len(argv) > 1:
        script = argv[1].lower()
        return "claude-code" in script or Path(script).name == "claude"
    return False


def running_session_tz(name: str, proc_root: Path | None = None) -> list:
    """这个号正在跑的 claude 进程：`[(pid, TZ)]`。读不到的进程跳过。

    `proc_root` 只给测试用；默认扫 `/proc`。
    """
    wanted = f"CLAUDE_CONFIG_DIR={profile_dir(name)}".encode()
    root = Path("/proc") if proc_root is None else proc_root
    found = []
    for proc in root.iterdir():
        if not proc.name.isdigit() or not _is_claude_process(proc):
            continue
        try:
            raw = (proc / "environ").read_bytes()
        except OSError:
            continue
        entries = raw.split(b"\0")
        if wanted not in entries:
            continue
        tz = ""
        for item in entries:
            if item.startswith(b"TZ="):
                tz = item[3:].decode(errors="replace")
                break
        found.append((int(proc.name), tz or "(未设置)"))
    return sorted(found)


class LaunchBlocked(RuntimeError):  # noqa: N818 - 名字是“被拦住”，不是程序错误
    """现在不能起会话（出口地区不支持、没配代理）。消息可以直接给用户看。"""


def _pin_model(name: str) -> None:
    """起会话前把订阅号的默认模型和自动压缩窗口对回 cca 的设定（会话里的 /model、/autocompact 会改掉整个号的默认，见 model_pin）。"""
    from cca.account import model_pin  # noqa: PLC0415
    from cca.errors import note  # noqa: PLC0415

    old = model_pin.enforce(name)
    if old:
        note(f"{name}: 默认模型被会话里的 /model 改成了 {old}，已按 cca 设定改回 {model_pin.intended_model(name)}"
             f"（要改这个号的默认：cca model {name} --main <模型>）")
    window = model_pin.enforce_compact_window(name)
    if window:
        note(f"{name}: 自动压缩窗口被会话里的 /autocompact 改过（{window}），已按 cca 默认 settings 改回")


def check_subscription_egress(name: str, *, action: str = "启动") -> dict | None:
    """订阅号拿凭据连 Anthropic 前过这一关：没配代理（也没明说直连）、或出口在 Claude 不支持的地区，就抛
    LaunchBlocked。返回出口探测结果（探测失败是 None，不拦）。

    起会话走 session_env；登录（cca login / cca add）、查额度、用重置卡也拿这个号的凭据去连 Anthropic，
    一样要过这里，不然会从本机出口直连出去。API 号走自己的端点，不归这套规则管：直接返回 None。
    """
    if profile_kind(name) == "api":
        return None
    proxy, proxy_unset = proxy_settings(None, read_account_proxy(name))
    if proxy is None and proxy_unset:
        msg = ("没有配置代理：出口不明。先给这个号配代理："
               f"cca set proxy {name} http://host:port；或设全局：cca set proxy --global http://host:port。"
               "明确不注入代理（沿用 shell 代理环境）：cca set proxy <号> none。")
        raise LaunchBlocked(msg)
    info = egress.probe_cached(proxy)
    if info and info.get("country") and not regions.supported(info["country"]):
        msg = f"出口在 {info['country']}（{info.get('ip') or '?'}），Claude 不支持这个地区，已阻止{action}。"
        raise LaunchBlocked(msg)
    if info is None:
        # 探测失败/超时不能当成“出口在支持地区”：除非显式放行（离线测试用 CCA_OFFLINE）
        relaxed = (os.environ.get("CCA_OFFLINE") == "1"
                   or (os.environ.get("CCA_EGRESS_UNKNOWN") or "").strip().lower() in ("allow", "1", "true", "off"))
        if not relaxed:
            msg = ("出口探测失败：无法确认出口国家/地区，已阻止" + action
                   + "。确认网络/代理可用后重试；离线或明确接受未知出口可设 CCA_EGRESS_UNKNOWN=allow。")
            raise LaunchBlocked(msg)
    return info


def session_env(name: str) -> dict:
    """起 claude 会话用的完整环境：代理、地区检查、语言、时区、遥测。

    **所有起会话的路径都必须走这里。** 只走 build_env() 的路径既不拦不支持的地区、
    也不设出口时区：handoff / attach / wake / watchdog 以前就是这么漏掉的。

    探测按代理在进程内缓存，一个进程里同一个出口只查一次。
    """
    marker = None
    if profile_kind(name) == "api":
        marker, _error = read_marker(name)
        proxy, _proxy_unset = proxy_settings(marker, read_account_proxy(name))
        info = egress.probe_cached(proxy)
    else:
        info = check_subscription_egress(name)
    _pin_model(name)
    env = build_env(name)
    # 时区默认跟出口 IP 走；CCA_TZ=auto 跟本机、写 IANA 名则写死（见 launch_tz）
    env["TZ"] = launch_tz(info)
    # 有会话正在用别的时区跑，说明后台守护进程记着旧值：这时起新会话会继承旧时区。
    # 不静默起一个错的，直接拦住并说清怎么处理。
    wrong = [(pid, tz) for pid, tz in running_session_tz(name)
             if pid != os.getpid() and tz != env["TZ"]]
    if wrong:
        detail = "、".join(f"pid {pid}（{tz}）" for pid, tz in wrong[:3])
        msg = (f"{name} 有正在跑的会话时区不对：{detail}，出口是 {env['TZ']}。"
               "先运行 cca doctor 处理（它会列出这些会话并问是否强杀），再启动。")
        raise LaunchBlocked(msg)
    return env


def launch_env(name: str, claude_args: list) -> dict:
    """启动该号要用的环境：`session_env()` 的结果 + 本次会话的窗口覆盖。"""
    try:
        env = session_env(name)
    except LaunchBlocked as exc:
        die(str(exc))
    env.update(session_window_env(name, claude_args))
    return env


def _apply_first_party(env: dict, name: str) -> None:
    """订阅号强制标成 Anthropic 官方；API 号不设（连继承来的也清掉）。

    变量名开头有下划线，是 CLI 自己的隐藏开关，不是笔误。API 号走第三方端点，设了它 CLI
    会按官方目录认模型：自定义模型名匹配不上任何一档，`/model` 面板就停在最后一个 Haiku 上，
    看起来像新号默认跑 Haiku；不设时面板按第三方端点列出实际模型名并选中它。
    """
    if profile_kind(name) == "api":
        env.pop("_CLAUDE_CODE_ASSUME_FIRST_PARTY_BASE_URL", None)
        return
    env["_CLAUDE_CODE_ASSUME_FIRST_PARTY_BASE_URL"] = "1"


def _apply_locale(env: dict, *, detect: bool = True) -> None:
    """语言固定美式英语（不依赖出口探测是否成功），不把中文 locale 带进 claude 和它起的子进程。

    容器默认环境常带 LANGUAGE=zh_CN.UTF-8 和 LC_CTYPE 等中文设置；只改 LANG 不够（gettext 优先认
    LANGUAGE），所以删掉 LANGUAGE、统一已有的 LC_*，LC_ALL 直接删掉免得再盖过 LANG。
    """
    loc = egress.default_locale() if detect else "en_US.UTF-8"
    env["LANG"] = loc
    env.pop("LC_ALL", None)
    env.pop("LANGUAGE", None)
    for key in LOCALE_ENV_KEYS:
        if key in env:
            env[key] = loc


def _apply_telemetry(env: dict) -> None:
    """默认关遥测和错误上报；不碰非必要流量开关，自动更新照常。"""
    for key in ("DISABLE_TELEMETRY", "DISABLE_ERROR_REPORTING"):
        env.setdefault(key, "1")

# 父会话留给子进程的标记。从 claude 会话里启动新号时要清掉。
NESTED_ENV_KEYS = (
    "CLAUDECODE",
    "CLAUDE_CODE_CHILD_SESSION",
    "CLAUDE_CODE_SESSION_ID",
    "CLAUDE_CODE_SESSION_ATTENDED",
    "CLAUDE_CODE_MESSAGING_SOCKET",
    "CLAUDE_CODE_MESSAGING_TOKEN",
    "CLAUDE_CODE_ENTRYPOINT",
    "CLAUDE_CODE_CHILD_NOTES_DIR",
    "CLAUDE_CODE_EFFORT_LEVEL",
    "CLAUDE_EFFORT",
    "CLAUDE_PID",
    "CLAUDE_JOB_DIR",
    "CLAUDE_CODE_ARTIFACT_TOOLSET",
    "CLAUDE_CODE_STARTER_READS_FOLDER_SETTINGS",
    # 父会话的 OAuth / 会话令牌不能带进别的号
    "CLAUDE_CODE_OAUTH_TOKEN",
    "CLAUDE_CODE_OAUTH_REFRESH_TOKEN",
    "CLAUDE_CODE_OAUTH_CLIENT_ID",
    "CLAUDE_CODE_OAUTH_SCOPES",
    "CLAUDE_CODE_ORGANIZATION_UUID",
    "CLAUDE_CODE_SESSION_ACCESS_TOKEN",
    "CLAUDE_CODE_SESSIONS_OAUTH_TOKEN",
    "CLAUDE_CODE_SESSION_IDENTITY_TOKEN",
    "CLAUDE_CODE_GATEWAY_TOKEN_FILE_DESCRIPTOR",
    # sideagent 归属：子进程要是自己也派活，得算它自己的会话
    "CCA_OWNER_SESSION",
    "CCA_OWNER_ACCOUNT",
)

# spawn 出来的 sideagent 常驻进程环境里带着这些值；它再起目标号 claude/agy 时必须清掉，
# 不能靠 CLAUDECODE 判断（常驻进程的 CLAUDECODE 已经被 child_env 清掉了）。
SIDEAGENT_HANDOFF_ENV_KEYS = (
    "CCA_OWNER",
    "CCA_OWNER_SESSION",
    "CCA_OWNER_ACCOUNT",
    "CCA_LABEL",
    "CCA_DESCRIPTION",
    "CCA_CALLER_AGENT",
)


def _scrub_sideagent_handoff(env: dict) -> None:
    for key in SIDEAGENT_HANDOFF_ENV_KEYS:
        env.pop(key, None)


def _scrub_nested(env: dict) -> None:
    """从 claude 会话里启动时，把父会话留下的标记清掉。

    父会话的环境里有“我在 Claude 里”“我是子会话”“消息 socket 在哪”这些变量。
    原样带走的话，新起的 claude 会以为自己也在父会话里，行为跟着变。
    只在 `CLAUDECODE` 存在时才清：普通终端启动没有它，完全不受影响。
    """
    if not env.get("CLAUDECODE"):
        return
    for key in NESTED_ENV_KEYS:
        env.pop(key, None)


def scrub_child_env(env: dict) -> dict:
    """给非 Claude 的子进程（如 ACP 号）清理从 Claude 会话继承的标记、中文 locale 和配置目录。"""
    _scrub_nested(env)
    _scrub_sideagent_handoff(env)
    _apply_locale(env, detect=False)
    env.pop("CLAUDE_CONFIG_DIR", None)
    for key in [name for name in env if name.startswith(("ANTHROPIC_", "CLAUDE_CODE_USE_"))]:
        env.pop(key, None)
    for key in WINDOW_ENV_KEYS:
        env.pop(key, None)
    return env


def tui_mode() -> str:
    """渲染模式：`fullscreen`（默认）或 `default`（经典渲染）。

    fullscreen 用 alt-screen 渲染，面板里的鼠标点击只在它下面有效；
    想回到经典渲染：`cca set tui default`。
    """
    path = accounts_root() / "tui"
    try:
        return (path.read_text(encoding="utf-8").strip() or "fullscreen")
    except OSError:
        return "fullscreen"


def _no_proxy_for_marker(marker: dict | None) -> str:
    """生成该号使用的 NO_PROXY：账号自己的 API 端点不能被 NO_PROXY 的后缀留住而绕过代理。"""
    if not marker:
        return NO_PROXY_VALUE
    host = (urllib.parse.urlsplit(str(marker.get("base_url") or "")).hostname or "").lower()
    if not host:
        return NO_PROXY_VALUE
    kept = []
    for entry in NO_PROXY_VALUE.split(","):
        item = entry.strip()
        low = item.lower()
        # 只处理后缀匹配（.local / .svc 这类）；localhost/127.0.0.1 等精确项保持原样
        if low.startswith(".") and (host == low[1:] or host.endswith(low)):
            continue
        if item:
            kept.append(item)
    return ",".join(kept) or NO_PROXY_VALUE


def with_runtime_defaults(env: dict) -> dict:
    """所有 claude 进程共用的运行时默认值；调用方（镜像 ENV、shell）已经设了的不覆盖，空值当没设。"""
    if not (env.get("UV_THREADPOOL_SIZE") or "").strip():
        env["UV_THREADPOOL_SIZE"] = CLAUDE_THREADPOOL_SIZE
    return env


def build_env(name: str, *, strict: bool = True) -> dict:
    """构造运行 claude 所需的环境：代理按 proxy_settings()，配置目录按号设置。

    API 号（有清单）先清掉本号管理的环境键再注入清单值 —— 继承来的 `ANTHROPIC_*` 会造成
    "拿 A 家 key 打 B 家端点"这类最难查的故障。**密钥不进环境**：它走 settings.json 的
    `apiKeyHelper`（见 docs/specs/api-profiles.md §3.3），这样 agent 自己跑的 Bash 也读不到。
    `strict=False` 给辅助查询用：坏 API 清单不 `die()`，只跳过清单注入继续用基础环境。
    """
    env = with_runtime_defaults(dict(os.environ))
    _scrub_nested(env)
    _scrub_sideagent_handoff(env)
    _apply_locale(env)
    # 渲染模式：fullscreen 就开 alt-screen 渲染（等价 claude --tui fullscreen）；
    # default 时清掉，免得从别的 fullscreen 会话里继承下来。
    if tui_mode() == "fullscreen":
        env["CLAUDE_CODE_NO_FLICKER"] = "1"
    else:
        env.pop("CLAUDE_CODE_NO_FLICKER", None)
    # 父进程（另一个号的会话、sideagent 的守护进程）留下的接口和模型变量一律清掉：
    # 订阅号带着别人的密钥去请求是 401，带着别人的模型名是“模型不存在”。
    for key in [name for name in env if name.startswith(("ANTHROPIC_", "CLAUDE_CODE_USE_"))]:
        env.pop(key, None)
    # 窗口开关同理：父会话（另一个号）的值会把这个号的 settings 顶掉，
    # 表现成"压缩比配置里写的早"。清掉，让各号用自己的 settings / 清单。
    for key in WINDOW_ENV_KEYS:
        env.pop(key, None)
    marker = None
    if profile_kind(name) == "api":
        marker, error = read_marker(name)
        if marker is None and strict:
            die(error)
        for key in MANAGED_ENV_KEYS:
            env.pop(key, None)
        if marker is not None:
            for key in marker["env"]:
                env.pop(key, None)
    proxy, _proxy_unset = proxy_settings(marker, read_account_proxy(name))
    if proxy is not None:
        for key in PROXY_KEYS:
            env[key] = proxy
        no_proxy = _no_proxy_for_marker(marker)
        env["NO_PROXY"] = no_proxy
        env["no_proxy"] = no_proxy
    # proxy is None（CCA_PROXY=none）：不注入内建代理，也不动继承来的代理变量 ——
    # 语义是"代理这事别管"，而不是"禁用代理"，所以 shell 里已有的设置原样保留。
    # 时区和起会话一样跟出口走（launch_tz）。辅助命令（claude agents / auth status / -p /usage / stop）
    # 也起 claude，`claude agents` 还会顺手拉起这个号的常驻 daemon，之后后台会话都继承 daemon 的环境；
    # 不设的话就继承调用方的 TZ——会话里的脚本常 `export TZ=Asia/Shanghai`，于是 daemon 和它起的会话
    # 都成了上海时区，session_env 的时区检查随后拦下这个号的所有启动（12-09 ds、b008）。
    # CCA_TZ 写死时不探测（launch_tz 直接用它）；跟出口时按代理在进程内缓存，一个进程同一个出口只查一次。
    fixed = (os.environ.get("CCA_TZ") or "").strip().lower() not in ("", "egress")
    env["TZ"] = launch_tz(None if fixed else egress.probe_cached(proxy))
    if marker is not None:
        # 使用者在 shell 里自己设的首字节上限优先于 cca 的网关默认值；清单 env 里写了则以清单为准
        user_first_byte = env.get(GATEWAY_FIRST_BYTE_KEY)
        env.update(api_env_vars(marker))
        if user_first_byte and GATEWAY_FIRST_BYTE_KEY not in marker["env"]:
            env[GATEWAY_FIRST_BYTE_KEY] = user_first_byte
    _apply_first_party(env, name)
    _apply_telemetry(env)
    env["CLAUDE_CONFIG_DIR"] = str(profile_dir(name))
    return env
