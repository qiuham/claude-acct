"""派活这边给号那边（cca.account、cca.session、cca.cli 等）的接口：号那边只经过这个模块碰派活。

反过来，派活只经过 cca.accounts_api 问号的事。tests/test_boundaries.py 检查这两条。
"""

from __future__ import annotations

import contextlib
import json
from typing import TYPE_CHECKING

from cca.dispatch import roster, sideagent, summary
from cca.dispatch.mcp_server import cmd_mcp
from cca.dispatch.plugin import cmd_plugin
from cca.dispatch.sideagent import cmd_sideagent
from cca.dispatch.translator import cmd_translator

if TYPE_CHECKING:
    from pathlib import Path

__all__ = ["DEFAULT_SUMMARY_MODEL", "cmd_mcp", "cmd_plugin", "cmd_sideagent", "cmd_translator", "install_panel", "register_mcp",
           "rename_account", "running_on", "summary_model", "summary_model_file"]

DEFAULT_SUMMARY_MODEL = summary.DEFAULT_MODEL


def install_panel(profile: str) -> None:
    """建号后装面板插件。"""
    from cca.dispatch.plugin import install  # noqa: PLC0415

    install(profile)


def register_mcp(profile: str):
    """建号后注册 sideagents MCP；返回写到的文件，找不到 cca 返回 None。"""
    from cca.dispatch.mcp_server import register  # noqa: PLC0415

    return register(profile)


def summary_model_file(folder: Path) -> Path:
    """号目录里记“进度短语用哪个模型”的文件。"""
    return summary.model_file(folder)


def summary_model(folder: Path) -> str:
    """这个号的进度短语模型；off 时是空串。"""
    return summary.configured_model(folder)


def running_on(account: str) -> int:
    """这个号上在跑几个 sideagent。"""
    return sum(1 for name in sideagent.agent_names(include_finished=False, account=account)
               if sideagent.account_of(name) == account and sideagent.running(name))


def rename_account(old: str, new: str) -> int:
    """把 `~/.cca/sideagents/<旧号>`、`<旧号>#…` 文件夹改成新名字，校正里面的 account 字段，
    并把各主会话名单（~/.cca/sessions/*.json）里指向它们的条目改过来。"""
    root = sideagent.SIDEAGENT_DIR
    if not root.is_dir():
        return 0
    renamed: dict = {}
    for path in sorted(root.iterdir()):
        if not path.is_dir() or not (path.name == old or path.name.startswith(old + "#")):
            continue
        target = root / (new + path.name[len(old):])
        if target.exists():
            continue
        path.rename(target)
        renamed[path.name] = target.name
        for inner in ("state.json", "result.json"):
            _fix_account_fields(target / inner, old, new)
    if renamed:
        for path in sorted(roster.sessions_dir().glob("*.json")):
            with contextlib.suppress(OSError, json.JSONDecodeError):
                data = json.loads(path.read_text(encoding="utf-8"))
                agents = data.get("agents") if isinstance(data, dict) else None
                if isinstance(agents, dict) and set(agents) & set(renamed):
                    data["agents"] = {renamed.get(name, name): entry for name, entry in agents.items()}
                    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return len(renamed)


def _fix_account_fields(target: Path, old: str, new: str) -> None:
    """state.json / result.json 里以旧号名开头的 account、owner_account 改成新号名。"""
    with contextlib.suppress(OSError, json.JSONDecodeError):
        data = json.loads(target.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return
        for key in ("account", "owner_account"):
            if isinstance(data.get(key), str) and data[key].startswith(old):
                data[key] = new + data[key][len(old):]
        for job in data.get("jobs") or []:
            if isinstance(job, dict) and isinstance(job.get("account"), str) \
                    and job["account"].startswith(old):
                job["account"] = new + job["account"][len(old):]
        target.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
