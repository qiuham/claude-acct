"""订阅号的默认模型和自动压缩窗口由 cca 管，不由会话里的 `/model`、`/autocompact` 改。

Claude Code 的 `/model` 会把选择存成**整个号**的默认（settings.json 的 `model`）；`/autocompact`
会把自动压缩窗口存成整个号的 `modelSettings.<模型>.autoCompactWindow`。cca 让会话在号之间换来换去，
于是一条会话里的选择会传给之后换到这个号上的所有会话：
- 11-19：portfolio-base 里选了 Fable，b001 的默认跟着变成 Fable，watchdog 换过去的会话全成了 Fable；
- 12-18：002 的 `autoCompactWindow` 变成 `"auto"`（约 367k tokens 就压缩），而其它号是 `1000000`
  （约 967k），每次 handoff 到 002 的长会话立刻被自动压缩。

所以每次起会话前（`env.session_env`，所有起会话的路径都走它），把这个号的默认模型和自动压缩窗口
对回 cca 的设定：
- 模型：用 `cca model <号> --main <模型>` 给这个号单独定过的，按它（记在 ~/.cca/model-pins.json）；
  否则按 ~/.cca/defaults/settings.json 的 `model`；那里也没写就不管。
- 自动压缩窗口：按 ~/.cca/defaults/settings.json 的 `modelSettings.<模型>.autoCompactWindow`；
  只恢复默认里写了的模型，不动每个号自己的 `effortLevel`。
`/model`、`/autocompact` 只对当前这条会话的当前进程有效；API 号的模型在清单里，不归这里管。
"""

from __future__ import annotations

import json
import os
from typing import TYPE_CHECKING

from cca.paths import default_settings_file, profile_dir, state_dir

if TYPE_CHECKING:
    from pathlib import Path


def pins_file() -> Path:
    return state_dir() / "model-pins.json"


def _read_json(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _write_json(path: Path, data: dict, *, indent) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=indent) + "\n", encoding="utf-8")
    tmp.chmod(0o600)
    tmp.replace(path)


def record_pin(name: str, model: str) -> None:
    """`cca model <订阅号> --main X`：记下这个号单独定的默认模型。"""
    pins = _read_json(pins_file())
    pins[name] = model
    _write_json(pins_file(), pins, indent=2)


def intended_model(name: str) -> str:
    """cca 设定的这个号的默认模型；没有设定返回空串。"""
    pinned = _read_json(pins_file()).get(name)
    if pinned:
        return str(pinned)
    return str(_read_json(default_settings_file()).get("model") or "")


def _load_settings(path: Path) -> tuple[str, dict] | None:
    """读一个号的 settings.json；没有 / 坏了 / 不是对象返回 None。"""
    if not path.is_file():
        return None
    try:
        raw = path.read_text(encoding="utf-8")
        data = json.loads(raw)
    except (OSError, ValueError):
        return None
    return (raw, data) if isinstance(data, dict) else None


def enforce(name: str) -> str:
    """把订阅号的默认模型对回 cca 的设定；改了返回原来的值，没改返回空串。出任何错都不拦起会话。"""
    from cca.account.store import profile_kind  # noqa: PLC0415

    want = intended_model(name)
    if profile_kind(name) == "api" or not want:
        return ""
    path = profile_dir(name) / "settings.json"
    loaded = _load_settings(path)
    if loaded is None:
        return ""
    raw, data = loaded
    if data.get("model") == want:
        return ""
    old = str(data.get("model") or "（未设）")
    data["model"] = want
    try:
        _write_json(path, data, indent=2 if '\n  "' in raw else None)
    except OSError:
        return ""
    return old


def enforce_compact_window(name: str) -> str:
    """把订阅号 modelSettings 的 autoCompactWindow 对回默认 settings 里的值。

    返回改动说明（没改返回空串）。只恢复默认 settings 里写了 autoCompactWindow 的模型，其它字段
    （例如每个号自己的 effortLevel）原样保留。出任何错都不拦起会话。
    """
    from cca.account.store import profile_kind  # noqa: PLC0415

    defaults = _read_json(default_settings_file()).get("modelSettings")
    wanted = {model: conf["autoCompactWindow"] for model, conf in defaults.items()
              if isinstance(conf, dict) and "autoCompactWindow" in conf} if isinstance(defaults, dict) else {}
    if profile_kind(name) == "api" or not wanted:
        return ""
    path = profile_dir(name) / "settings.json"
    loaded = _load_settings(path)
    if loaded is None:
        return ""
    raw, data = loaded
    settings_map = data.get("modelSettings")
    if not isinstance(settings_map, dict):
        return ""
    changed = []
    for model, want in wanted.items():
        conf = settings_map.get(model)
        if not isinstance(conf, dict) or "autoCompactWindow" not in conf:
            continue
        if conf.get("autoCompactWindow") == want:
            continue
        changed.append(f"{model}: {conf.get('autoCompactWindow')} → {want}")
        conf["autoCompactWindow"] = want
    if not changed:
        return ""
    try:
        _write_json(path, data, indent=2 if '\n  "' in raw else None)
    except OSError:
        return ""
    return "；".join(changed)
