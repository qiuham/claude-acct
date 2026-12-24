"""开启 cca-translator：输入中文先译成英文，回复只在界面显示中文。

    cca translator install [--all|--profile 号] [--key-file 路径] [--proxy 地址|none]
    cca translator status  [--all|--profile 号]
    cca translator test    [--profile 号] [--key-file 路径] [--proxy 地址|none]

插件本身在仓库 mods/cca-translator，安装状态按号分开，和面板插件一样需要
逐个号装。所有翻译都调用插件自带的一次性 Python bridge（每次翻译跑一个
子进程），不需要常驻服务、端口或 socket。

DeepSeek key 默认读 ds 号的 ~/.claude-accounts/ds/.api-key，可用 --key-file 换。
key 只由子进程里的 bridge 读取，不写进插件或 Claude 会话环境。
bridge 默认 inherit，跟随 CCA 注入 Claude 进程的环境代理（动态变化也会跟随）；
插件 proxy 留空即继承，none 强制直连，URL 显式覆盖；含账号密码的 URL 不会写入 settings.json。
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
import urllib.parse
from pathlib import Path

from cca import accounts_api
from cca.config import KEY_FILE, PLUGIN_MARKETPLACE
from cca.dispatch import plugin
from cca.errors import die, say, warn
from cca.paths import repo_root

TRANSLATOR_NAME = "cca-translator"
TRANSLATOR_PACKAGE = f"{TRANSLATOR_NAME}@{PLUGIN_MARKETPLACE}"
DEFAULT_KEY_ACCOUNT = "ds"


def _options(args: list[str]) -> tuple[list[str], str, str | None]:
    """拆出 --key-file / --proxy；其余参数（--all / --profile）交给 plugin.profiles。

    proxy 返回 None 表示没指定（安装时用环境代理），空串表示显式直连。
    """
    rest: list[str] = []
    key_file = ""
    proxy: str | None = None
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
        elif arg.startswith("--proxy=") or arg == "--proxy":
            value = arg.split("=", 1)[1] if arg.startswith("--proxy=") else ""
            if arg == "--proxy":
                if index + 1 >= len(args):
                    die("--proxy 需要地址，或写 --proxy none")
                value = args[index + 1]
                index += 2
            else:
                index += 1
            proxy = "none" if value.strip().lower() in ("", "none", "off", "-") else value.strip()
        else:
            rest.append(arg)
            index += 1
    return rest, key_file, proxy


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


def _mask_proxy(value: str) -> str:
    """status/toast 中不显示代理 userinfo（user:pass@），并容忍无 scheme/IPv6/坏端口。"""
    raw = (value or "").strip()
    if not raw or raw.lower() == "inherit":
        return "跟随 CCA 环境代理"
    if raw.lower() in ("none", "off", "direct"):
        return "直连"
    try:
        has_scheme = "://" in raw
        parts = urllib.parse.urlsplit(raw if has_scheme else "http://" + raw)
        host = parts.hostname or ""
        port = parts.port  # 非法端口会抛 ValueError，必须在 try 内
    except ValueError:
        return "<invalid proxy>"
    has_userinfo = parts.username is not None or parts.password is not None
    if not has_userinfo:
        return raw
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    if port:
        host = f"{host}:{port}"
    scheme = parts.scheme if has_scheme else ""
    prefix = f"{scheme}://" if scheme else ""
    return f"{prefix}***@{host}{parts.path or ''}"


def _proxy_has_userinfo(value: str) -> bool:
    """代理 URL 是否含 user:pass@；这类凭据不允许写入 settings.json。"""
    raw = (value or "").strip()
    if not raw or raw.lower() in ("inherit", "none", "off", "direct"):
        return False
    try:
        parts = urllib.parse.urlsplit(raw if "://" in raw else "http://" + raw)
        return "@" in parts.netloc or parts.username is not None or parts.password is not None
    except ValueError:
        return "@" in raw


def install_account(name: str, key_file: str, proxy: str = "") -> bool:
    """给一个号装上插件并写入最小配置（enabled/key_file/proxy）。"""
    if _proxy_has_userinfo(proxy):
        say(f"{name}: 代理地址包含用户名/密码，拒绝写入 settings.json；请改用无凭据代理或 --proxy none")
        return False
    if not plugin.install_package(name, TRANSLATOR_PACKAGE, "翻译插件"):
        return False
    if not plugin.ensure_enabled(name, TRANSLATOR_PACKAGE):
        say(f"{name}: 启用翻译插件失败（读不到 settings.json）")
        return False
    values = {"enabled": True, "key_file": key_file, "proxy": proxy or ""}
    if not plugin.replace_options(name, TRANSLATOR_PACKAGE, values):
        say(f"{name}: 配置翻译插件失败（读不到 settings.json）")
        return False
    proxy_note = "代理覆盖已配置" if proxy and proxy != "none" else ("直连" if proxy == "none" else "跟随 CCA 环境代理")
    say(f"{name}: 翻译已开启（{proxy_note}；新开或重启这个号的会话后生效）")
    return True


def _status(name: str) -> None:
    path = accounts_api.settings_path(name)
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8")) if path else {}
    except (OSError, ValueError):
        data = {}
    raw_enabled = (data.get("enabledPlugins") or {}).get(TRANSLATOR_PACKAGE)
    options = ((data.get("pluginConfigs") or {}).get(TRANSLATOR_PACKAGE) or {}).get("options") or {}
    key_file = options.get("key_file") if isinstance(options.get("key_file"), str) else ""
    proxy = options.get("proxy") if isinstance(options.get("proxy"), str) else ""
    if raw_enabled is None:
        say(f"{name}: 翻译插件没装")
        return
    if raw_enabled is not True:
        say(f"{name}: 翻译插件已装但被禁用")
        return
    option_enabled = options.get("enabled", True)
    if option_enabled is False or (isinstance(option_enabled, str) and option_enabled.strip().lower() == "false"):
        say(f"{name}: 翻译插件已装但总开关 enabled=false")
        return
    key_state = "未配置"
    if key_file:
        key_state = f"{key_file}（{'存在' if Path(os.path.expanduser(key_file)).is_file() else '不存在'}）"
    say(f"{name}: 翻译插件已装；key_file={key_state}；proxy={_mask_proxy(proxy)}")


def _test_profile(args: list) -> str:
    names = plugin.profiles(args) if any(a == "--all" or a == "--profile" or a.startswith("--profile=") for a in args) else []
    if names:
        return names[0]
    current = accounts_api.current_account()
    if current:
        return current
    return DEFAULT_KEY_ACCOUNT


def _profile_translation_config(name: str) -> tuple[str, str | None]:
    """返回 (key_file, proxy)。proxy 为 None 表示未配置（test 时用环境默认），空串表示显式直连。"""
    path = accounts_api.settings_path(name)
    options = {}
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8")) if path else {}
        entry = ((data.get("pluginConfigs") or {}).get(TRANSLATOR_PACKAGE) or {})
        options = entry.get("options") or {}
    except (OSError, ValueError, AttributeError):
        options = {}
    key_file = options.get("key_file") if isinstance(options.get("key_file"), str) else ""
    proxy = options.get("proxy") if isinstance(options.get("proxy"), str) and "proxy" in options else None
    return key_file, proxy


def _bridge_proxy(value: str) -> str:
    raw = (value or "").strip()
    if not raw:
        return "inherit"
    if raw.lower() in ("none", "off", "direct"):
        return "none"
    return raw


def test_bridge(key_file: str, proxy: str, name: str = "") -> int:
    script = repo_root() / "mods" / "cca-translator" / "bridge" / "translator_bridge.py"
    request = {
        "protocol": 1,
        "target": "en",
        "purpose": "prompt",
        "proxy": _bridge_proxy(proxy),
        "segments": [{"id": "s0", "text": "请回复 OK"}],
    }
    started = time.monotonic()
    try:
        result = subprocess.run(  # noqa: S603 - 固定脚本与用户提供的 key/proxy
            [sys.executable, str(script), "--once", "--key-file", key_file, "--timeout", "18"],
            input=json.dumps(request, ensure_ascii=False), text=True, capture_output=True,
            timeout=25, check=False,
            env=accounts_api.helper_env(name) if name else accounts_api.child_env(),
        )
    except subprocess.TimeoutExpired:
        say("bridge: timeout")
        return 1
    elapsed = int((time.monotonic() - started) * 1000)
    if result.returncode != 0:
        code = "unknown"
        for line in reversed((result.stderr or "").strip().splitlines()):
            try:
                data = json.loads(line)
            except ValueError:
                continue
            if isinstance(data, dict) and isinstance(data.get("code"), str):
                code = data["code"]
                break
        say(f"bridge: failed ({code})")
        return 1
    try:
        data = json.loads(result.stdout)
        segments = data.get("segments")
        ok = isinstance(segments, list) and len(segments) == 1 and isinstance(segments[0].get("text"), str) and segments[0]["text"].strip()
    except (ValueError, TypeError, AttributeError):
        ok = False
    if not ok:
        say("bridge: failed (bad_response)")
        return 1
    say(f"bridge: ok ({elapsed} ms)")
    return 0


def cmd_translator(args: list) -> int:
    action = args[0] if args else "install"
    if action in ("-h", "--help"):
        say(__doc__ or "cca translator install [--all|--profile 号]")
        return 0
    rest, key_file, proxy_arg = _options(args[1:])
    if action == "install":
        names = plugin.profiles(rest)
        key = _resolve_key_file(key_file)
        proxy = proxy_arg if proxy_arg is not None else ""
        if proxy and _proxy_has_userinfo(proxy):
            die("代理地址包含用户名/密码，不能写入插件配置；请改用无凭据代理或 --proxy none")
        failed = [name for name in names if not install_account(name, key, proxy)]
        if failed:
            warn(f"翻译插件没有装成功：{', '.join(failed)}")
            return 1
        return 0
    if action == "status":
        for name in plugin.profiles(rest or ["--all"]):
            _status(name)
        return 0
    if action == "test":
        name = _test_profile(rest)
        configured_key, configured_proxy = _profile_translation_config(name)
        key = _resolve_key_file(key_file or configured_key)
        proxy = configured_proxy if configured_proxy is not None else ""
        if proxy_arg is not None:
            proxy = proxy_arg
        return test_bridge(key, proxy, name)
    return die(f"不认识的用法: {action}（可用 install / status / test）")
