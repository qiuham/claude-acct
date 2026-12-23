"""ACP 号：走 ACP 协议（Agent Client Protocol，JSON-RPC over stdio）的代理程序，第一个是 agy。

ACP 号也是 ~/.claude-accounts/<号>/ 下的一个目录，但它不是 Claude Code 的配置目录：
里面有清单 .cca-acp.json，写启动命令和隔离用的 HOME。例：

    {"command": ["agy", "acp", "--disable-telemetry"], "home": "<号目录>/home", "family": "Gemini"}

- 起 agy 时命令里一律带 --dangerously-skip-permissions（ACP 号 bypass）：清单里没写就补，见 read()。
- home 不写就是 <号目录>/home。agy 的登录凭据、会话记录都在 <home>/.gemini/ 下，号和号互不串。
- discover_profiles() 不列 ACP 号（它们起不了 claude）；要列 ACP 号用 discover()。
- 起 agy 前一律先调 prepare_home()：在 HOME 里放一个新的 last_check.timestamp。
  agy 看到 15 分钟内查过更新就跳过自动升级（AGY_CLI_DISABLE_AUTO_UPDATE 实测没用，
  见 rosetta-experiments/capture-agy-1518-report.md 第二节）。
- 额度：`agy -p "/usage" --output-format json`（acp-verify-report.md 第 8 步），读
  command.data.groups[].buckets[]：已用 = (1 − remaining_fraction) × 100%（照 rosetta conv/antigravity/quota.go）。
- 号的一切按清单认、不按号名：清单的 `agent` 字段（不写时按 command 的程序名认）在 AGENTS 里
  选这类代理的默认值——启动命令、查额度命令、登录命令、bypass 参数、防自动升级的时间戳文件。
  清单里写了的字段覆盖默认值；AGENTS 里没有的代理没有任何默认值：不补 bypass 参数（权限请求
  由 acp_server 自动回 allow_once 兜底）、不写时间戳，查额度 / 登录要在清单里写 usage_command /
  login_command，没写就明说，不会拿 agy 的命令去跑。起这几样的环境都是 launch_env：这个号的
  HOME，加上和 Claude 号同一套的代理。额度输出的解析（parse_usage）目前只认 agy 的 JSON。
"""

from __future__ import annotations

import json
import os
import subprocess
import time
from pathlib import Path

from cca.account.model import looks_temporary, valid_name
from cca.api.usage import usage_windows
from cca.config import NO_PROXY_VALUE, PROXY_KEYS, USAGE_LIVE_TTL
from cca.paths import accounts_root, acp_marker_file, acp_usage_file, profile_dir

# 各类 ACP 代理的默认值（清单里写了的字段覆盖它们）。
# bypass_flag：ACP 号一律 bypass（用户 11-27 定），代理自己批准所有工具权限；read() 里补进启动命令，
#   新旧清单一样。收到权限请求自动回 allow_once 的兜底在 acp_server，对所有代理都有。
# update_stamp：代理记“上次查更新”的文件（相对 HOME），起之前写一个新的，它就跳过自动升级。
AGENTS = {
    "agy": {
        "command": ["agy", "acp", "--disable-telemetry"],
        "usage_command": ["agy", "-p", "/usage", "--output-format", "json"],
        "login_command": ["agy", "acp", "--login"],
        "bypass_flag": "--dangerously-skip-permissions",
        "update_stamp": ".gemini/antigravity-cli/last_check.timestamp",
        "family": "Gemini",
    },
}
DEFAULT_AGENT = "agy"
USAGE_TIMEOUT = 60
# remaining_fraction 的组：先找名字带这个词的组（agy 默认用 Gemini 模型）
PREFERRED_GROUP = "gemini"
# bucket 的 window → cca 的窗口名（和订阅号同一套：5 小时、7 天）
WINDOW_KEYS = {"5h": "five_hour", "five-hour": "five_hour", "five_hour": "five_hour",
               "weekly": "seven_day", "week": "seven_day"}
# 没用过的窗口 agy 给 1970-01-01：当成没有重置时刻
EPOCH_PREFIX = "1970-01-01"


def is_acp(name: str) -> bool:
    return bool(name) and acp_marker_file(name).is_file()


def discover() -> list:
    """所有 ACP 号（按名字排）。"""
    root = accounts_root()
    if not root.is_dir():
        return []
    out = []
    try:
        with os.scandir(root) as entries:
            for entry in entries:
                name = entry.name
                if looks_temporary(name) or not valid_name(name):
                    continue
                try:
                    if not entry.is_dir(follow_symlinks=True):
                        continue
                except OSError:
                    continue
                if (Path(entry.path) / acp_marker_file(name).name).is_file():
                    out.append(name)
    except OSError:
        return []
    return sorted(out)


def agent_of(command: list) -> str:
    """清单没写 agent 时按启动程序认：程序名在 AGENTS 里就是它，否则是不认识的代理（空串）。"""
    program = Path(command[0]).name if command else ""
    return program if program in AGENTS else ""


def _commands(data: dict, defaults: dict, path: Path) -> dict | str:
    """command / usage_command / login_command：清单优先，再用这类代理的默认值；格式不对返回原因。"""
    out = {}
    for key in ("command", "usage_command", "login_command"):
        value = data.get(key) or list(defaults.get(key) or [])
        if not (isinstance(value, list) and all(isinstance(x, str) for x in value)):
            return f"{path} 的 {key} 要是字符串数组"
        out[key] = list(value)
    return out


def read(name: str) -> dict:
    """清单（补上这类代理的默认值）。读不了返回 {"error": 原因}。"""
    path = acp_marker_file(name)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return {"error": f"{path} 读不了：{exc}"}
    if not isinstance(data, dict):
        return {"error": f"{path} 不是 JSON 对象"}
    command = data.get("command")
    agent = str(data.get("agent") or (agent_of(command) if isinstance(command, list) else "")
                or ("" if command else DEFAULT_AGENT))
    if agent and agent not in AGENTS:
        return {"error": f"{path} 的 agent 是 {agent}，cca 不认识（认识的：{', '.join(AGENTS)}）"}
    defaults = AGENTS.get(agent, {})
    commands = _commands(data, defaults, path)
    if isinstance(commands, str):
        return {"error": commands}
    if not commands["command"]:
        return {"error": f"{path} 没写 command（不认识的代理没有默认启动命令）"}
    flag = defaults.get("bypass_flag")
    if flag and flag not in commands["command"]:
        commands["command"].append(flag)
    home = Path(str(data.get("home") or profile_dir(name) / "home")).expanduser()
    return {"name": name, "agent": agent, **commands, "home": str(home), "bypass_flag": str(flag or ""),
            "update_stamp": str(defaults.get("update_stamp") or ""),
            "family": str(data.get("family") or defaults.get("family") or "")}


def write(name: str, *, command: list | None = None, home: str = "", family: str = "",
          agent: str = "") -> Path:
    """建 ACP 号：写清单、建 HOME。返回清单路径。

    agent 不给时：没给启动命令就是默认代理（agy）；给了就按程序名认（agent_of），认不出就不写，
    这个号没有任何默认值（见模块说明）。
    """
    folder = profile_dir(name)
    folder.mkdir(parents=True, exist_ok=True)
    agent = agent or (agent_of(command) if command else DEFAULT_AGENT)
    defaults = AGENTS.get(agent, {})
    data = {"command": list(command or defaults.get("command") or []), "home": home or str(folder / "home"),
            "family": family or str(defaults.get("family") or "")}
    if agent:
        data = {"agent": agent, **data}
    path = acp_marker_file(name)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    path.chmod(0o600)
    Path(data["home"]).mkdir(parents=True, exist_ok=True)
    return path


def prepare_home(info: dict) -> Path | None:
    """起代理前调（启动、查额度、登录）：建 HOME；这类代理有更新时间戳文件就写一个新的，它就跳过
    这次的自动升级检查（agy：last_check.timestamp）。返回时间戳文件，没有返回 None。"""
    Path(info["home"]).mkdir(parents=True, exist_ok=True)
    if not info.get("update_stamp"):
        return None
    stamp = Path(info["home"]) / info["update_stamp"]
    stamp.parent.mkdir(parents=True, exist_ok=True)
    stamp.touch()
    now = time.time()
    os.utime(stamp, (now, now))
    return stamp


def launch_env(info: dict) -> dict:
    """起 agy 的环境：照当前环境，HOME 换成这个号的，代理和 Claude 号同一套（号里存的 → CCA_PROXY）。

    agy 连 Google（登录换令牌、/usage、干活）在这里都得走代理：直连 oauth2.googleapis.com 超时。
    从会话里起时环境里通常已经有代理变量，但从终端跑 `cca ls`、`cca login` 时没有（.bashrc 里
    只有 CCA_PROXY，不设全局代理）。CCA_PROXY=none 时不注入，继承来的代理变量原样保留。
    """
    from cca.account.store import read_account_proxy  # noqa: PLC0415
    from cca.api.client import proxy_settings  # noqa: PLC0415
    from cca.env import scrub_child_env  # noqa: PLC0415

    env = scrub_child_env({**os.environ, "HOME": info["home"]})
    env.setdefault("DISABLE_TELEMETRY", "1")
    env.setdefault("DISABLE_ERROR_REPORTING", "1")
    name = str(info.get("name") or "")
    if name:
        from cca.env import probe_tz  # noqa: PLC0415
        env["TZ"] = probe_tz(name)
    proxy, _unset = proxy_settings(None, read_account_proxy(name))
    if proxy is not None:
        env.update(dict.fromkeys(PROXY_KEYS, proxy))
        env["NO_PROXY"] = env["no_proxy"] = NO_PROXY_VALUE
    return env



def launch(name: str) -> dict:
    """起这个号的 ACP 代理要的东西：{command, env, home}；清单坏了 {error}。已经防过自动升级。"""
    info = read(name)
    if info.get("error"):
        return info
    prepare_home(info)
    return {"command": info["command"], "env": launch_env(info), "home": info["home"],
            "family": info["family"], "bypass_flag": info["bypass_flag"]}


# ---------------------------------------------------------------- 额度


def parse_usage(text: str) -> dict:
    """`agy -p /usage --output-format json` 的输出 → 订阅号同样的 utilization 形状。

    {"five_hour": {"utilization": 已用百分比, "resets_at": ISO 时刻或 None}, "seven_day": {...}}。
    读不出来返回空字典。
    """
    try:
        data = json.loads(text)
    except ValueError:
        return {}
    groups = (((data or {}).get("command") or {}).get("data") or {}).get("groups") if isinstance(data, dict) else None
    if not isinstance(groups, list) or not groups:
        return {}
    groups = [g for g in groups if isinstance(g, dict)]
    preferred = [g for g in groups if PREFERRED_GROUP in str(g.get("name") or "").lower()]
    out: dict = {}
    for bucket in (preferred or groups[:1])[0].get("buckets") or []:
        if not isinstance(bucket, dict) or bucket.get("remaining_fraction") is None:
            continue
        key = WINDOW_KEYS.get(str(bucket.get("window") or ""))
        if not key:
            continue
        remaining = min(max(float(bucket["remaining_fraction"]), 0.0), 1.0)
        reset = str(bucket.get("reset_time") or "")
        out[key] = {"utilization": round((1 - remaining) * 100),
                    "resets_at": None if not reset or reset.startswith(EPOCH_PREFIX) else reset}
    return out


def _run_usage(info: dict) -> tuple:
    """跑一次 usage 命令；返回 (输出, 错误)。"""
    if not info.get("usage_command"):
        return "", "清单里没写 usage_command（不认识的代理没有默认的查额度命令）"
    prepare_home(info)
    try:
        out = subprocess.run(  # noqa: S603 - 命令来自号的清单
            info["usage_command"], env=launch_env(info), capture_output=True, text=True,
            stdin=subprocess.DEVNULL, timeout=USAGE_TIMEOUT, check=False, cwd=info["home"])
    except (OSError, subprocess.SubprocessError) as exc:
        return "", f"起不来：{exc}"
    if out.returncode != 0:
        return "", ((out.stderr or out.stdout or "").strip().splitlines() or [f"退出码 {out.returncode}"])[-1]
    return out.stdout, ""


def usage(name: str, *, force: bool = False, cached_only: bool = False, runner=None) -> dict:
    """这个号的额度：{"windows", "fetched_at", "source", "error"}。缓存 USAGE_LIVE_TTL 秒。

    runner(info) 返回 (输出, 错误)，测试用；默认真的跑 agy。cached_only 只读缓存不跑。
    """
    cache_path = acp_usage_file(name)
    try:
        cached = json.loads(cache_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        cached = {}
    cached = cached if isinstance(cached, dict) else {}
    fetched = float(cached.get("fetched_at") or 0)
    fresh = time.time() - fetched < USAGE_LIVE_TTL
    if cached.get("utilization") and (cached_only or (fresh and not force)):
        return {"windows": usage_windows(cached["utilization"]), "fetched_at": fetched,
                "source": "cache", "error": ""}
    if cached_only:
        return {"windows": {}, "fetched_at": None, "source": "none", "error": ""}
    info = read(name)
    if info.get("error"):
        return {"windows": {}, "fetched_at": None, "source": "none", "error": info["error"]}
    text, error = (runner or _run_usage)(info)
    utilization = parse_usage(text) if not error else {}
    if not utilization:
        error = error or "额度输出读不出来"
        old = usage_windows(cached.get("utilization")) if cached.get("utilization") else {}
        return {"windows": old, "fetched_at": fetched or None, "source": "cache" if old else "none",
                "error": error}
    now = time.time()
    cache_path.write_text(json.dumps({"fetched_at": now, "utilization": utilization}) + "\n", encoding="utf-8")
    return {"windows": usage_windows(utilization), "fetched_at": now, "source": "live", "error": ""}
