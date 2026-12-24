"""把面板插件装进每个号，省得用户自己敲两条 claude 命令。

插件的安装状态是**按号**的（每个号一个配置目录），所以 `cca plugin install --all`
逐个号装。装的是这个仓库自带的 marketplace（`.claude-plugin/marketplace.json`）。

    cca plugin install              # 当前号
    cca plugin install --all        # 所有号
    cca plugin install --profile 002
    cca plugin list                 # 看哪些号装上了
"""

from __future__ import annotations

import json
import os
import stat
import subprocess

from cca import accounts_api
from cca.config import (
    LEGACY_MARKETPLACES,
    LEGACY_PLUGINS,
    PLUGIN_MARKETPLACE,
    PLUGIN_NAME,
)
from cca.errors import die, say
from cca.paths import repo_root


def _claude() -> str:
    import shutil  # noqa: PLC0415

    exe = shutil.which("claude")
    if not exe:
        die("找不到 claude 可执行文件，装不了插件")
    return exe


def _run(name: str, args: list, cwd: str | None = None,
         stdin_text: str | None = None) -> tuple[bool, str]:
    """在这个号的配置目录里跑一条 claude 命令；cwd 给项目范围的命令用。"""
    env = accounts_api.helper_env(name)
    kwargs = {}
    if stdin_text is None:
        kwargs["stdin"] = subprocess.DEVNULL
    else:
        kwargs["input"] = stdin_text
    result = subprocess.run(  # noqa: S603 - 参数由本模块拼好
        [_claude(), *args], env=env, capture_output=True, text=True, check=False, cwd=cwd,
        **kwargs,
    )
    ok = result.returncode == 0
    message = (result.stdout or result.stderr or "").strip().splitlines()
    return ok, (message[-1] if message else "")


def _load_settings(path):
    """读 settings.json；不存在返回 {}，读取/解析失败返回 None（绝不覆写坏文件）。"""
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {}
    except OSError:
        return None
    try:
        data = json.loads(text)
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


def _write_settings(path, data: dict) -> bool:
    """原子写 settings.json，保留原权限，避免写一半或并发读时清空用户配置。"""
    tmp = path.with_name(f".{path.name}.tmp.{os.getpid()}")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            mode = stat.S_IMODE(path.stat().st_mode)
        except OSError:
            mode = None
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        if mode is not None:
            os.chmod(tmp, mode)
        os.replace(tmp, path)
        return True
    except OSError:
        try:
            tmp.unlink()
        except OSError:
            pass
        return False


def _drop_legacy_settings(name: str) -> bool:
    """从这个号的 settings.json 里直接删掉旧名字的插件和 marketplace 键。

    各号的 plugins 目录都链到同一个 ~/.claude/plugins：`claude plugin uninstall`
    只在第一个号上成功，后面的号报 not found，settings.json 里的旧键就一直留着。
    所以照 `cca mcp install` 清旧 MCP 键的做法，直接改文件。返回有没有改。
    """
    path = accounts_api.settings_path(name)
    if path is None:
        return False
    data = _load_settings(path)
    if data is None:
        return False
    changed = False
    enabled = data.get("enabledPlugins")
    if isinstance(enabled, dict):
        for key in list(enabled):
            plugin, _, market = key.partition("@")
            if plugin in LEGACY_PLUGINS or market in LEGACY_MARKETPLACES:
                del enabled[key]
                changed = True
    markets = data.get("extraKnownMarketplaces")
    if isinstance(markets, dict):
        for market in LEGACY_MARKETPLACES:
            if market in markets:
                del markets[market]
                changed = True
    if changed:
        return _write_settings(path, data)
    return False


def _drop_legacy(name: str) -> None:
    """旧名字（cca- 前缀）装过的话卸掉，免得同一份插件加载两遍。"""
    for old in LEGACY_PLUGINS:
        _run(name, ["plugin", "uninstall", f"{old}@{PLUGIN_MARKETPLACE}", "--keep-data"])
        for market in LEGACY_MARKETPLACES:
            _run(name, ["plugin", "uninstall", f"{old}@{market}", "--keep-data"])
    for market in LEGACY_MARKETPLACES:
        _run(name, ["plugin", "marketplace", "remove", market])
    # 上面的命令在共用插件目录的号上会报 not found，留下旧键：直接从文件里删
    _drop_legacy_settings(name)


def _installed_scopes(name: str, package: str) -> list[tuple[str, str | None]]:
    """这个号把插件装在了哪些范围：[(范围, 项目目录或 None)]；读不到就只更新 user。"""
    entries = accounts_api.installed_plugins(name).get(package)
    entries = entries if isinstance(entries, list) else []
    scopes = [(str(item.get("scope") or "user"), item.get("projectPath")) for item in entries
              if isinstance(item, dict)]
    return scopes or [("user", None)]


def install_package(name: str, package: str, label: str = "插件") -> bool:
    """给这个号装上仓库自带的 marketplace 和指定插件；已经装过也重跑一次（幂等）。"""
    repo = str(repo_root())
    ok, message = _run(name, ["plugin", "marketplace", "add", repo])
    if not ok:
        say(f"{name}: 加 marketplace 失败 —— {message}")
        return False
    ok, message = _run(name, ["plugin", "install", package])
    if not ok:
        say(f"{name}: 装插件失败 —— {message}")
        return False
    # 已经装过的号，install 不会重拷文件；再跑一次 update，把仓库里的新版拿进来。
    # 每个装过的范围都要更新：只更新 user 范围时，项目范围里的旧版会盖住新版
    for scope, project in _installed_scopes(name, package):
        _run(name, ["plugin", "update", "--scope", scope, package], cwd=project)
    say(f"{name}: {label}已装（{package}）")
    return True


def ensure_enabled(name: str, package: str) -> bool:
    """确保这个号的 settings.json 里插件是启用状态（install 不会把已禁用的重新启用）。"""
    path = accounts_api.settings_path(name)
    if path is None:
        return False
    data = _load_settings(path)
    if data is None:
        return False
    plugins = data.get("enabledPlugins")
    if not isinstance(plugins, dict):
        plugins = {}
        data["enabledPlugins"] = plugins
    if plugins.get(package) is True:
        return True
    plugins[package] = True
    return _write_settings(path, data)


def replace_options(name: str, package: str, values: dict) -> bool:
    """直接替换某个号的 pluginConfigs[package].options，清掉旧配置残留字段。"""
    path = accounts_api.settings_path(name)
    if path is None:
        return False
    data = _load_settings(path)
    if data is None:
        return False
    configs = data.get("pluginConfigs")
    if not isinstance(configs, dict):
        configs = {}
        data["pluginConfigs"] = configs
    entry = configs.get(package)
    if not isinstance(entry, dict):
        entry = {}
        configs[package] = entry
    options = {}
    for key, value in values.items():
        if isinstance(value, (bool, int, float)):
            options[str(key)] = value
        elif value is None:
            options[str(key)] = ""
        else:
            options[str(key)] = str(value)
    entry["options"] = options
    return _write_settings(path, data)


def install(name: str) -> bool:
    """给这个号装上 marketplace 和面板插件；已经装过也重跑一次（幂等）。"""
    # 先把旧名字卸掉：同一个仓库路径的旧 marketplace 留着，会挡住新名字的安装
    _drop_legacy(name)
    return install_package(name, f"{PLUGIN_NAME}@{PLUGIN_MARKETPLACE}", "面板")


def profiles(args: list) -> list[str]:
    """要装哪些号：--all、--profile=<号>，默认当前号。"""
    if "--all" in args:
        # 和 cca ls 同一套列号方式：不把 .cache、wait 这类不是号的目录算进来
        return accounts_api.profiles()
    for index, item in enumerate(args):
        if item.startswith("--profile="):
            return [item.split("=", 1)[1]]
        if item == "--profile" and index + 1 < len(args):
            return [args[index + 1]]
    name = accounts_api.current_account()
    if not name:
        die("不知道是哪个号：用 --profile <号>，或在某个号的会话里运行")
    return [name]


def cmd_plugin(args: list) -> int:
    action = args[0] if args else "install"
    if action in ("-h", "--help"):
        say(__doc__ or "cca plugin install [--all] [--profile 号]")
        return 0
    if action == "install":
        failed = [name for name in profiles(args[1:]) if not install(name)]
        return 1 if failed else 0
    if action == "list":
        import json  # noqa: PLC0415

        for name in profiles(args[1:] or ["--all"]):
            config = accounts_api.settings_path(name)
            try:
                data = json.loads(config.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                say(f"{name}: 读不到配置")
                continue
            plugins = (data.get("enabledPlugins") or {})
            flag = "已装" if plugins.get(f"{PLUGIN_NAME}@{PLUGIN_MARKETPLACE}") else "没装"
            say(f"{name}: {flag}")
        return 0
    return die(f"不认识的用法: {action}（可用 install / list）")
