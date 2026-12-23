"""换号续会话时，把会话沿用下来的旧模型换成目标号认的模型。

Claude Code 把一条会话最后用的模型记在 transcript 里，`--bg --resume` 时继续沿用，不看新号的
配置。一条会话从 minimax 换到 002（或反过来）后，旧模型名在新号上不存在，第一轮就报
"The selected model (MiniMax-M4) may not exist or you may not have access to it"。

所以所有续会话的启动参数（api_launch_args）都会在带 `--resume` 时看一次：transcript 最后用的
模型目标号认不认；认就不动（同号续跑保留会话里 `/model` 的选择），不认就显式 `--model <目标号
默认模型>` 覆盖掉。目标号默认模型：API 套餐号看清单的 `ANTHROPIC_MODEL`；订阅号看 cca 设定的
默认模型（`model_pin`）。
"""

from __future__ import annotations

from cca.config import MODEL_ALIAS_FLAGS

ALIASES = frozenset({"default", "opusplan", *(flag.lstrip("-") for flag in MODEL_ALIAS_FLAGS)})
MODEL_ENV_KEYS = ("ANTHROPIC_MODEL", "CLAUDE_CODE_SUBAGENT_MODEL", *MODEL_ALIAS_FLAGS.values())


def _norm(model: str) -> str:
    """比较模型名时不区分大小写，`[1m]` 后缀只是窗口标记不算模型名的一部分。"""
    return str(model or "").strip().lower().replace("[1m]", "")


def default_model(name: str) -> str:
    """该号的主模型：API 号看清单的 `ANTHROPIC_MODEL`，订阅号看 cca 设定的默认模型。"""
    from cca.account import model_pin  # noqa: PLC0415 - 用到才需要
    from cca.account.store import _settings, _settings_env, profile_kind, read_marker  # noqa: PLC0415

    settings = _settings(name)
    if profile_kind(name) == "api":
        marker, _error = read_marker(name)
        env = {str(k): str(v) for k, v in ((marker or {}).get("env") or {}).items()}
        return (env.get("ANTHROPIC_MODEL") or str(settings.get("model") or "")
                or _settings_env(name).get("ANTHROPIC_MODEL", ""))
    pinned = model_pin.intended_model(name)
    if pinned:
        return pinned
    return str(settings.get("model") or _settings_env(name).get("ANTHROPIC_MODEL") or "")


def known_api_models(name: str) -> set[str]:
    """API 号的配置里出现过的模型名（小写并去掉 `[1m]`）：这些名字在它自己的端点上认。"""
    from cca.account.store import _settings, _settings_env, read_marker  # noqa: PLC0415

    marker, _error = read_marker(name)
    env = {str(k): str(v) for k, v in ((marker or {}).get("env") or {}).items()}
    env.update(_settings_env(name))
    values = [env.get(key, "") for key in MODEL_ENV_KEYS]
    settings_model = str(_settings(name).get("model") or "")
    if settings_model and _norm(settings_model) not in ALIASES:
        values.append(settings_model)
    return {_norm(value) for value in values if value}


def model_supported(name: str, model: str) -> bool:
    """目标号认不认这个模型名；认别名（opus/sonnet/haiku/fable…）和它自己的模型。"""
    if not str(model or "").strip():
        return True
    normalized = _norm(model)
    if normalized in ALIASES:
        return True
    from cca.account.store import profile_kind  # noqa: PLC0415

    if profile_kind(name) == "api":
        return normalized in known_api_models(name)
    # 订阅号认 Anthropic 的 Claude 模型名（opus/sonnet/haiku/fable 各代）。
    return normalized.startswith("claude-")


def resume_model(name: str, last_model: str) -> str:
    """续会话时该显式传的 `--model`：目标号不认会话沿用的模型才返回目标号默认模型，否则空串。"""
    if not last_model or model_supported(name, last_model):
        return ""
    return default_model(name)


def resume_model_arg(name: str, session: str) -> str:
    """按会话 transcript 最后用的模型算 `resume_model`；找不到记录或读不到模型返回空串。"""
    if not session:
        return ""
    from cca.paths import profile_dir  # noqa: PLC0415 - 用到才需要
    from cca.session.push import last_session_model  # noqa: PLC0415 - push 顶部导入本模块族，延迟破环
    from cca.session.transcript import find_transcript  # noqa: PLC0415

    path = find_transcript(str(session), profile_dir(name) / "projects")
    if path is None:
        return ""
    return resume_model(name, last_session_model(path))
