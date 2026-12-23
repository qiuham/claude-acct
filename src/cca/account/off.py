"""把一个号暂时停用：`cca set off <号> [原因]` / `cca set on <号>`。

停用的号仍然在，配置、对话都不动，只是 cca 不再往它上面派活：sideagent_accounts 报 usable: false、
派新活直接拒、追问时原号停用就换号接着开、watchdog 换号和 cca fork 不选它。人自己 `cca <号>` 照样能起
（方便排查），只打一行提示。记在 ~/.cca/off.json。
"""

from __future__ import annotations

import json
import os
import time

from cca.paths import state_dir


def _path():
    return state_dir() / "off.json"


def read() -> dict:
    try:
        data = json.loads(_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def why(name: str) -> str:
    """停用了返回原因（没写原因也返回「已停用」），没停用返回空串。"""
    entry = read().get(name)
    if not isinstance(entry, dict):
        return ""
    return str(entry.get("why") or "Disabled")


# 服务商停用了这个账号（封号）时，代理回的话里会有这些字样（小写比较）。碰到就自动停用并写明原因，
# 不再往它派活；申诉、恢复由人决定（cca set on <号>）。
BANNED_MARKERS = ("has been disabled in this account", "violation of terms of service", "account_on_hold",
                  "your account has been suspended", "account is suspended",
                  "has disabled claude subscription access")    # 团队组织关掉了 Claude Code 的订阅使用


def banned_reason(text: str) -> str:
    """一句回复 / 报错是不是「账号被服务商停用」：是就返回写进停用原因的一句，不是返回空串。"""
    lowered = str(text or "").lower()
    if not any(marker in lowered for marker in BANNED_MARKERS):
        return ""
    first = " ".join(str(text).split())[:160]
    return f"Provider disabled this account (auto-detected, {time.strftime('%m-%d %H:%M')}): {first}"


def _write(data: dict) -> None:
    path = _path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)


def turn_off(name: str, reason: str) -> None:
    data = read()
    data[name] = {"why": reason or "Disabled", "at": int(time.time())}
    _write(data)


def turn_on(name: str) -> bool:
    data = read()
    if name not in data:
        return False
    del data[name]
    _write(data)
    return True
