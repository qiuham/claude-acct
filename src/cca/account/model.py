"""账号数据：名字规则、发现、身份元数据。"""

from __future__ import annotations

import json
import os
import re
import time

from cca.config import PROFILE_RE, RESERVED_NAMES
from cca.errors import die
from cca.paths import (
    accounts_root,
    acp_marker_file,
    credentials_file,
    global_config_file,
    profile_dir,
)


def valid_name(name: str) -> bool:
    # `<号>.lock` 是 Claude Code 刷新登录凭据时临时建的锁目录（建在配置目录旁边）：不是号。
    # 当成号的话，cca ls 会在里面跑 claude，写进文件，锁目录就删不掉了（11-16 006/b001~b003）。
    return bool(re.match(PROFILE_RE, name)) and name not in RESERVED_NAMES and not name.endswith(".lock")

def looks_temporary(name: str) -> bool:
    """账号根目录里的原子写临时文件：`<文件>.tmp.<随机>` / `<文件>.tmp`。

    Claude Code 和 cca 都会在配置根目录留下这类临时文件（并发/异常退出时成了孤儿）；
    它们名字本身可能符合 PROFILE_RE（如 policy-limits.json.stamp.json.tmp.abc），
    发现账号时必须先用字符串排除，不能对每个垃圾文件 lstat/isdir。
    """
    return ".tmp." in name or name.endswith(".tmp")


def discover_profiles() -> list:
    """~/.claude-accounts 下每个合法目录就是一个 Claude Code 号（订阅号、API 号），没有内置号。

    ACP 号（目录里有 .cca-acp.json）不算：它不是 Claude Code 的配置目录，起不了 claude；
    要它们用 account.acp.discover()。
    """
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
                if acp_marker_file(name).is_file():
                    continue
                out.append(name)
    except OSError:
        return []
    return sorted(out)

def require_profile(name, *, usage: str) -> str:
    """要落到某个号的命令都从这里取号：没写号直接报错，不做隐式选择。"""
    if not name:
        die(f"要写清哪个号。用法: {usage}")
    name = str(name)
    if acp_marker_file(name).is_file():
        die(f"{name} 是 ACP 号（agy 等），起不了 claude、也不能当换号的目标；"
            '派活在对话里用 sideagent_send {account: "' + name + '"}')
    if not profile_dir(name).is_dir():
        die(f"profile {name} 不存在（{profile_dir(name)}）；先运行 cca add {name} 或 cca new {name}")
    return name

def read_global_config(name: str) -> dict:
    """读这个号的 `.claude.json`；缺失、损坏或不是对象时返回空 dict。

    同一个号常常要同时取身份、额度快照等多项数据，读一次把原始 dict 传给带可选 `config` 参数的
    辅助函数，避免重复打开解析同一个文件。
    """
    f = global_config_file(name)
    if not f.is_file():
        return {}
    try:
        data = json.loads(f.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def identity_from_config(data: dict) -> dict:
    """从已读出的 `.claude.json` dict 提取账号元数据。"""
    acct = (data.get("oauthAccount") or {}) if isinstance(data, dict) else {}
    if not isinstance(acct, dict):
        acct = {}
    return {
        "email": acct.get("emailAddress", ""),
        "org_type": acct.get("organizationType", ""),
        # 席位套餐（Team / Enterprise）的席位档：决定 Pro 的多少倍，见 report.TEAM_SEAT_LABELS。
        "seat_tier": acct.get("seatTier", ""),
        # 先取 userRateLimitTier：席位（Team/Enterprise）账号的 organizationRateLimitTier
        # 可能是登录瞬间的旧代号（如 default_raven），而 userRateLimitTier 与上游
        # /api/oauth/profile 返回的 rate_limit_tier 一致；个人号两者或只填后者。
        "rate_tier": acct.get("userRateLimitTier") or acct.get("organizationRateLimitTier") or "",
        # 计费渠道（apple_subscription / stripe_subscription / prepaid）：本地就有，不用联网。
        "billing_type": acct.get("billingType", ""),
        # 首次订阅时间：claude 自己写在 .claude.json 里，取不到接口也能显示。
        "subscription_created_at": acct.get("subscriptionCreatedAt", ""),
        "extra_usage": acct.get("hasExtraUsageEnabled"),
        "display_name": acct.get("displayName", ""),
    }


def read_identity(name: str, *, config: dict | None = None) -> dict:
    """从 .claude.json 读账号元数据；文件缺失或损坏时返回空 dict。"""
    return identity_from_config(read_global_config(name) if config is None else config)


def read_credentials(name: str) -> dict:
    """读这个号的 `.credentials.json`；缺失或损坏时返回空 dict。只在进程内用，不输出。"""
    f = credentials_file(name)
    if not f.is_file():
        return {}
    try:
        data = json.loads(f.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def credential_oauth(credentials: dict) -> dict:
    """凭据文件里的 `claudeAiOauth` 块；没有就是空 dict。"""
    oauth = credentials.get("claudeAiOauth") if isinstance(credentials, dict) else None
    return oauth if isinstance(oauth, dict) else {}


def has_subscription_login(name: str, *, credentials: dict | None = None) -> bool:
    """凭据文件里有没有订阅登录的 accessToken。

    Claude Code 也往同一个 `.credentials.json` 里写 `mcpOAuth`（MCP 服务器授权），
    那种文件只有几十字节、没有 `claudeAiOauth`。只看文件在不在会把它误当成登录。
    """
    oauth = credential_oauth(read_credentials(name) if credentials is None else credentials)
    if not oauth:
        return False
    # 刷新令牌在、没过期才算登录着：刷新失败时 Claude Code 会把两个令牌都清成空串（11-26 b005），
    # 刷新令牌到了自己的有效期也就掉了（001 / 002）。读文件就能判断，不用为此起 claude auth status。
    refresh = str(oauth.get("refreshToken") or "").strip()
    if "refreshToken" in oauth:
        expires = float(oauth.get("refreshTokenExpiresAt") or 0)
        return bool(refresh) and (not expires or expires / 1000 > time.time())
    return bool(str(oauth.get("accessToken") or "").strip())
