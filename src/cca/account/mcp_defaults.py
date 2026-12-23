"""所有号统一注册的 MCP 服务（除了 cca 自己的 sideagents）：清单在 `~/.cca/defaults/mcp.json`。

    {"mcpServers": {"web": {"type": "http", "url": "http://web-gateway.web-gateway.svc.cluster.local:8765/mcp"}}}

- 清单是本机、本人的（和 `~/.cca/defaults/settings.json` 一样不进仓库）：别人用 cca 没有这份清单就什么都不加，
  不会挂上一个他们连不上的服务。
- 写进号的全局配置 `.claude.json` 的 `mcpServers`（user scope，所有项目都有）。反复执行结果一样；
  清单里某项的值写 `null` = 从所有号上撤掉。
- 什么时候写：建号 / 登录后（和 sideagents 一起），以及 `cca mcp install [--all]`。改了清单跑一次
  `cca mcp install --all`；新起的会话才有，已在跑的要重启（`/mcp` 只重连已有的服务，不读新加的）。
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING

from cca.account.store import profile_kind
from cca.paths import state_dir
from cca.session import native

if TYPE_CHECKING:
    from pathlib import Path

RESERVED = frozenset({"sideagents"})   # cca 自己管的，清单里写了也不动


def manifest_file() -> Path:
    return state_dir() / "defaults" / "mcp.json"


def servers() -> dict:
    """清单里的服务：名字 → 配置（dict）或 None（撤掉）。没有清单或写坏了就是空。"""
    try:
        data = json.loads(manifest_file().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    entries = data.get("mcpServers") if isinstance(data, dict) else None
    if not isinstance(entries, dict):
        return {}
    return {str(name): value for name, value in entries.items()
            if name not in RESERVED and (value is None or isinstance(value, dict))}


def apply(name: str) -> list[str]:
    """把清单写进这个号的 .claude.json；返回改动了的服务名（没变化就是空）。ACP 号没有 Claude Code 配置，跳过。"""
    wanted = servers()
    if not wanted or profile_kind(name) == "acp":
        return []
    path = native.global_config(name)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        data = {}
    if not isinstance(data, dict):
        data = {}
    current = data.setdefault("mcpServers", {})
    changed = []
    for server, config in wanted.items():
        if config is None:
            if current.pop(server, None) is not None:
                changed.append(server)
        elif current.get(server) != config:
            current[server] = config
            changed.append(server)
    if changed:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return changed
