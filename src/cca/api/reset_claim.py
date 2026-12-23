"""用一张重置卡：POST /api/organizations/{组织}/reset_rate_limits（照 Claude Code 自己用卡的请求）。

请求头、代理规则、不跟跳转、不刷新令牌，都和 `oauth_usage` 查卡时一样。令牌只在本进程内存里用，
不打印、不进失败原因。用卡扣的是真卡：本模块只发一次请求，不自动重试（重试由用户拿同一个
request_id 再跑一次）。
"""

from __future__ import annotations

import json
import os
import re
import secrets
import urllib.error
import urllib.request
from pathlib import Path

from cca.account.store import read_account_proxy
from cca.api.client import proxy_settings
from cca.api.oauth_usage import (
    AUTH_FAILED,
    RATE_LIMITED,
    _NoRedirect,
    claude_version,
    oauth_block,
    request_headers,
    token_expired,
)
from cca.config import OAUTH_RESET_CLAIM_URL, RESET_CLAIM_TIMEOUT, RESET_PROGRAM
from cca.paths import global_config_file

# 编号的写法照 Claude Code：不合规的编号它直接拒发，cca 也一样
GRANT_ID = re.compile(r"^[a-z0-9_-]{1,40}$")
REQUEST_ID = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_ORG_ID = re.compile(r"^[0-9a-fA-F-]{8,64}$")
# 服务端回的 result：只有这几种，别的一律当 unavailable（照 Claude Code）
RESULTS = ("reset", "already_used", "not_limited", "cooldown", "ineligible", "unavailable")


def new_request_id() -> str:
    """这次用卡的编号：`cca-` 加 32 个 URL 安全字符（不以 - 开头，命令行里不会被当成参数）。"""
    return "cca-" + secrets.token_urlsafe(24)


def organization_uuid(name: str) -> str:
    """这个号的组织编号（.claude.json 的 oauthAccount.organizationUuid）；取不到返回空串。"""
    f = global_config_file(name)
    try:
        data = json.loads(f.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return ""
    acct = data.get("oauthAccount") if isinstance(data, dict) else None
    org = str((acct or {}).get("organizationUuid") or "") if isinstance(acct, dict) else ""
    return org if _ORG_ID.match(org) else ""


def _post(request, proxy):
    """真的发请求（测试里替换掉这一个函数）。代理规则同 oauth_usage._open。"""
    handlers = [_NoRedirect()]
    if proxy is not None:
        handlers.append(urllib.request.ProxyHandler({"http": proxy, "https": proxy}))
    opener = urllib.request.build_opener(*handlers)
    with opener.open(request, timeout=RESET_CLAIM_TIMEOUT) as response:
        return response.read()


def _from_fixture(path: str, name: str) -> bytes:
    """测试/离线：`CCA_RESET_CLAIM_FILE` 是 `{号: 返回体}`；返回体写 `{"_http_status": 429}` 表示请求失败。"""
    payload = json.loads(Path(path).read_text(encoding="utf-8"))
    body = payload.get(name) if isinstance(payload, dict) else None
    if not isinstance(body, dict):
        msg = "桩文件里没有这个号"
        raise OSError(msg)
    status = body.get("_http_status")
    if status:
        msg = "fixture"
        raise urllib.error.HTTPError(msg, int(status), msg, None, None)
    return json.dumps(body).encode()


def _outcome(body: dict) -> dict:
    result = body.get("result")
    left = body.get("resets_left")
    cleared = body.get("cleared")
    return {
        "result": result if result in RESULTS else "unavailable",
        "reason": str(body.get("reason") or ""),
        "resets_left": left if isinstance(left, int) and not isinstance(left, bool) and left >= 0 else None,
        "cleared": [str(c) for c in cleared] if isinstance(cleared, list) else [],
        "weekly_resets_at": body.get("weekly_resets_at"),
        "cooldown_until": body.get("cooldown_until"),
    }


def claim_reset(name: str, grant_id: str, request_id: str) -> dict:  # noqa: PLR0911 - 每种失败各回一句原因
    """用一张卡。返回 `{"sent": bool, "known": bool, "status", "error", 以及 _outcome 的字段}`。

    - sent 为假：请求肯定没发出去（没令牌、令牌过期、没代理、编号不合规……），不会扣卡。
    - known 为假：发出去了但不知道结果（超时、网络断、5xx、回复读不懂）——要用同一个 request_id 重试。
    """
    base = {"sent": False, "known": False, "status": None, "error": "", **_outcome({})}
    if not GRANT_ID.match(grant_id) or not REQUEST_ID.match(request_id):
        return {**base, "error": "卡编号或请求编号的写法不对"}
    oauth = oauth_block(name)
    token = str(oauth.get("accessToken") or "")
    if not token:
        return {**base, "error": "凭据里没有令牌"}
    if token_expired(oauth):
        return {**base, "error": "令牌过期（先跑一次 cca ls：它会起 claude 让 Claude Code 续上令牌）"}
    org = organization_uuid(name)
    if not org:
        return {**base, "error": "读不到这个号的组织编号（.claude.json 里没有 oauthAccount.organizationUuid）"}
    override = os.environ.get("CCA_RESET_CLAIM_FILE")   # 测试/离线：不联网，读文件
    proxy, unset = proxy_settings(None, read_account_proxy(name))
    if not override and proxy is None and unset:
        return {**base, "error": "没有配置代理"}
    if not override:
        from cca.env import LaunchBlocked, check_subscription_egress  # noqa: PLC0415 - 避免顶层循环
        try:
            check_subscription_egress(name, action="用重置卡")
        except LaunchBlocked as exc:
            return {**base, "error": str(exc)}
    version = claude_version()
    if not override and not version:
        return {**base, "error": "取不到本机 claude 的版本号"}
    data = json.dumps({"program": RESET_PROGRAM, "grant_id": grant_id, "request_id": request_id}).encode()
    request = urllib.request.Request(  # noqa: S310 - 地址是常量 https
        OAUTH_RESET_CLAIM_URL.format(org=org), data=data, method="POST",
        headers=request_headers(token, version or "0"))
    sent = {**base, "sent": True}
    try:
        raw = _from_fixture(override, name) if override else _post(request, proxy)
    except urllib.error.HTTPError as exc:
        # 401/403/429 是服务端明确拒了：没扣卡。其余状态码不知道扣没扣
        known = exc.code in AUTH_FAILED or exc.code == RATE_LIMITED
        why = "令牌过期或失效" if exc.code in AUTH_FAILED else ("限流" if exc.code == RATE_LIMITED else "")
        return {**sent, "known": known, "status": exc.code, "error": f"HTTP {exc.code}{' ' + why if why else ''}"}
    except (OSError, ValueError) as exc:      # 只报类型名：异常文本里可能带请求细节
        return {**sent, "error": f"网络失败（{type(exc).__name__}）"}
    try:
        body = json.loads(raw.decode("utf-8", "replace"))
    except ValueError:
        body = None
    if not isinstance(body, dict):
        return {**sent, "status": 200, "error": "回复读不懂"}
    return {**sent, "known": True, "status": 200, **_outcome(body)}
