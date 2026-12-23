"""号的计费/配额档位：套餐号（plan）优先，按量 key 号最后。

- 套餐号：Claude 订阅（oauth）、Coding Plan / Token Plan API 号（按端点认，含 qwen）、
  以及内网网关号（共用网关套餐，没有单独额度接口也算套餐）。
- 按量 key 号：其余直接按 token 计费的 API 号（例如 deepseek），只在没有可用的套餐号时才用。
- ACP 号（agy）是别家代理订阅，只能用于 sideagent：不接 Claude Code 会话（不能 handoff / 换号）。
"""

from __future__ import annotations

from cca.account.store import is_gateway_marker
from cca.api import plan_usage


def marker_is_plan(marker: dict | None) -> bool:
    """清单/端点是不是套餐号：Coding Plan 端点或内网网关号。"""
    if not isinstance(marker, dict):
        return False
    return plan_usage.is_plan_marker(marker) or is_gateway_marker(marker)


def is_api_plan_row(row: dict) -> bool:
    """这一行（`cca ls --json` 的行）是不是套餐层的 API 号。"""
    if row.get("kind") != "api":
        return False
    if "plan" in row:
        return bool(row["plan"])
    return marker_is_plan({"provider": row.get("provider", ""),
                           "base_url": row.get("base_url", "")})


def is_key_row(row: dict) -> bool:
    """按量 key 号：不是套餐的 API 号。"""
    return row.get("kind") == "api" and not is_api_plan_row(row)


def is_plan_row(row: dict) -> bool:
    """套餐号：Claude 订阅或套餐层 API 号（ACP 不算，单独一类）。"""
    return row.get("kind") == "oauth" or is_api_plan_row(row)


def is_plan_profile(name: str) -> bool:
    """这个号（按名字）是不是套餐号：Claude 订阅或套餐层 API 号。"""
    from cca.account import store  # noqa: PLC0415

    kind = store.profile_kind(name)
    if kind == "oauth":
        return True
    if kind != "api":
        return False
    marker, _error = store.read_marker(name)
    return marker_is_plan(marker)
