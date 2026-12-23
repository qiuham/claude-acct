"""开启 cca-translator：输入中文先译成英文，回复只在界面显示中文。

    cca translator install [--all|--profile 号] [--key-file 路径]
    cca translator status  [--all|--profile 号]

插件本身在仓库 mods/cca-translator，安装状态按号分开，和面板插件一样需要
逐个号装。默认调用插件自带的一次性 Python bridge（每次翻译跑一个子进程），
不需要常驻服务、端口或 socket；只有显式把插件选项 transport 改成 http 时
才需要单独启动 translator_bridge.py。

DeepSeek key 默认读 ds 号的 ~/.claude-accounts/ds/.api-key，可用 --key-file 换。
key 只由子进程里的 bridge 读取，不写进插件或 Claude 会话环境。
"""

from __future__ import annotations

import json
import os
from pathlib import Path

from cca import accounts_api
from cca.config import KEY_FILE, PLUGIN_MARKETPLACE
from cca.dispatch import plugin
from cca.errors import die, say, warn

TRANSLATOR_NAME = "cca-translator"
TRANSLATOR_PACKAGE = f"{TRANSLATOR_NAME}@{PLUGIN_MARKETPLACE}"
DEFAULT_KEY_ACCOUNT = "ds"


def _key_file(args: list[str]) -> tuple[list[str], str]:
    """拆出 --key-file；其余参数（--all / --profile）交给 plugin.profiles。"""
    rest: list[str] = []
    key_file = ""
    index = 0
    while index < len(args):
        arg = args[index]
        if arg.startswith("--key-file="):
            key_file = arg.split("=", 1)[1]
            index += 1
        elif arg == "--key-file":
            if index + 1 >= len(args):
                die("--key-file 需要路径")
            key_file = args[index + 1]
            index += 2
        else:
            rest.append(arg)
            index += 1
    return rest, key_file


def default_key_file() -> str:
    """ds 号目录下的 .api-key；没有就是空串（调用方会要求 --key-file）。"""
    folder = accounts_api.config_dir(DEFAULT_KEY_ACCOUNT)
    if folder is None:
        return ""
    candidate = Path(folder) / KEY_FILE
    return str(candidate) if candidate.is_file() else ""


def _resolve_key_file(value: str) -> str:
    path = value or default_key_file()
    if not path:
        die(f"找不到 DeepSeek key：{DEFAULT_KEY_ACCOUNT} 号没有 {KEY_FILE}；用 --key-file 指定")
    expanded = Path(os.path.expanduser(path))
    if not expanded.is_file():
        die(f"key 文件不存在：{expanded}")
    return str(expanded)


def install_account(name: str, key_file: str) -> bool:
    """给一个号装上插件并写入 command 方式和 key 路径。"""
    if not plugin.install_package(name, TRANSLATOR_PACKAGE, "翻译插件"):
        return False
    ok, message = plugin.configure(name, TRANSLATOR_PACKAGE, {
        "transport": "command",
        "key_file": key_file,
    })
    if not ok:
        say(f"{name}: 配置翻译插件失败 —— {message}")
        return False
    say(f"{name}: 翻译已开启（新开或重启这个号的会话后生效）")
    return True


def _status(name: str) -> None:
    path = accounts_api.settings_path(name)
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8")) if path else {}
    except (OSError, ValueError):
        data = {}
    enabled = bool((data.get("enabledPlugins") or {}).get(TRANSLATOR_PACKAGE))
    options = ((data.get("pluginConfigs") or {}).get(TRANSLATOR_PACKAGE) or {}).get("options") or {}
    transport = options.get("transport") or "command"
    key_file = options.get("key_file") or ""
    if not enabled:
        say(f"{name}: 翻译插件没装")
        return
    key_state = "未配置"
    if key_file:
        key_state = f"{key_file}（{'存在' if Path(os.path.expanduser(key_file)).is_file() else '不存在'}）"
    say(f"{name}: 翻译插件已装；方式={transport}；key_file={key_state}")


def cmd_translator(args: list) -> int:
    action = args[0] if args else "install"
    if action in ("-h", "--help"):
        say(__doc__ or "cca translator install [--all|--profile 号]")
        return 0
    rest, key_file = _key_file(args[1:])
    if action == "install":
        names = plugin.profiles(rest)
        key = _resolve_key_file(key_file)
        failed = [name for name in names if not install_account(name, key)]
        if failed:
            warn(f"翻译插件没有装成功：{', '.join(failed)}")
            return 1
        return 0
    if action == "status":
        for name in plugin.profiles(rest or ["--all"]):
            _status(name)
        return 0
    return die(f"不认识的用法: {action}（可用 install / status）")
