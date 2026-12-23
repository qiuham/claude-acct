"""Coding Plan（套餐订阅）API 号的 5 小时 / 周额度：按供应商的用量接口现取，缓存 USAGE_LIVE_TTL 秒。

订阅号（OAuth）的额度走 claude 的 /usage 接口（api/usage.py）；这个模块是给按量计费的 API 号里
**买了套餐**的那几家用的，只看号自己的 API key，不读别的凭据：

- Kimi Code：GET <base>/v1/usages，取 usages.limit_5h / limit_7d 的 used_ratio（0–1）和 reset_time；
  老格式是 limits[] 里 300 分钟窗口 + 顶层 usage（周）。
- MiniMax Token Plan：GET https://<host>/backend/account/token_plan/remains_percent，
  取 model_remains[] 里 general 那项：current_interval_used_percent "4%" / end_time(ms)，
  current_weekly_used_percent / weekly_end_time(ms)；status=3 表示该窗口不限量，不显示。
- GLM Coding Plan：GET https://<host>/api/monitor/usage/quota/limit，data.limits[] 里
  unit 3 且 number 5 是 5 小时窗口，unit 6 且 number 1 是周窗口；percentage 是已用 %，nextResetTime 是 ms。
- 阿里云 Token Plan（qwen）没有能用 API key 查额度的接口（要控制台 AK/SK 登录态），不做；
  但它仍是 Coding Plan 号（is_plan_marker 认端点），选号时归套餐层、排在按量 key 号前面。

结果写进和订阅号同一份额度缓存（_usage-cache.json，键是号名，不冲突），cca ls / cca status /
sideagent_accounts 都从那里读。缓存条目：{号: {"windows": {five_hour / seven_day}, "fetched_at"}}。
"""

from __future__ import annotations

import contextlib
import json
import time
import urllib.error
import urllib.request
from datetime import datetime
from urllib.parse import urlsplit

from cca.account.store import read_account_proxy, read_api_key, read_marker
from cca.api.client import proxy_settings
from cca.api.usage import merge_cache, read_usage_cache, usage_cache_file
from cca.config import USAGE_LIVE_TTL, USAGE_WINDOWS

TIMEOUT = 10.0
LABELS = dict(USAGE_WINDOWS)
MILLIS_THRESHOLD = 1e12
KIMI_LEGACY_MINUTES = 300
NO_LIMIT_STATUS = 3
GLM_WINDOWS = {(3, 5): "five_hour", (6, 1): "seven_day"}


def provider_of(marker: dict | None) -> str:
    """按端点认是哪家的套餐用量接口；认不出返回空串（按量号，没有套餐窗口）。"""
    if not isinstance(marker, dict):
        return ""
    base = str(marker.get("base_url") or "").rstrip("/")
    host = (urlsplit(base).hostname or "").lower()
    if host == "api.kimi.com" and "/coding" in base:
        return "kimi"
    if host.endswith(("minimaxi.com", "minimax.cn", "minimax.io")):
        return "minimax"
    if host in ("open.bigmodel.cn", "api.z.ai"):
        return "glm"
    return ""


def is_plan_marker(marker: dict | None) -> bool:
    """这个 API 号是不是 Coding Plan 套餐号（不是按量 key 号）。

    能查套餐额度的三家用 provider_of 认；阿里云 Token Plan（qwen）没有额度接口，
    但端点 host 带 token-plan，也属于套餐层。
    """
    if not isinstance(marker, dict):
        return False
    if provider_of(marker):
        return True
    host = (urlsplit(str(marker.get("base_url") or "").rstrip("/")).hostname or "").lower()
    return "token-plan" in host


def capable(name: str) -> str:
    """这个号有没有能查的套餐额度：有返回供应商名，没有返回空串。"""
    marker, _error = read_marker(name) if _is_api(name) else (None, "")
    return provider_of(marker)


def _is_api(name: str) -> bool:
    try:
        from cca.account.store import profile_kind  # noqa: PLC0415

        return profile_kind(name) == "api"
    except Exception:  # noqa: BLE001
        return False


def _url_for(provider: str, marker: dict) -> str:
    base = str(marker.get("base_url") or "").rstrip("/")
    parts = urlsplit(base)
    origin = f"{parts.scheme}://{parts.netloc}"
    if provider == "kimi":
        return base + "/v1/usages"
    if provider == "minimax":
        return origin + "/backend/account/token_plan/remains_percent"
    if provider == "glm":
        return origin + "/api/monitor/usage/quota/limit"
    return ""


def _get_json(url: str, key: str, marker: dict, name: str) -> tuple:
    proxy, _unset = proxy_settings(marker, read_account_proxy(name))
    opener = urllib.request.build_opener(
        urllib.request.ProxyHandler({} if proxy is None else {"http": proxy, "https": proxy})
    )
    headers = {"authorization": f"Bearer {key}", "accept": "application/json"}
    request = urllib.request.Request(url, headers=headers)  # noqa: S310 - 地址来自该号清单
    try:
        with opener.open(request, timeout=TIMEOUT) as response:
            return json.loads(response.read().decode("utf-8", "replace")), ""
    except urllib.error.HTTPError as exc:
        detail = f"HTTP {exc.code}"
        try:
            snippet = exc.read().decode("utf-8", "replace").strip().replace("\n", " ")[:100]
            if snippet:
                detail += f" {snippet}"
        except OSError:
            pass
        return None, detail
    except (urllib.error.URLError, OSError, ValueError) as exc:
        return None, str(exc)[:120] or type(exc).__name__


def _ts_millis(value) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if number <= 0:
        return None
    return number / 1000 if number > MILLIS_THRESHOLD else number


def _ts_iso(value) -> float | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(str(value)).timestamp()
    except ValueError:
        return None


def _pct(value) -> float | None:
    if value is None:
        return None
    if isinstance(value, str):
        value = value.strip().rstrip("%")
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _window(percent, resets_at) -> dict | None:
    if percent is None:
        return None
    now = time.time()
    pct = max(0, min(100, round(float(percent))))
    return {"label": "", "percent": pct, "resets_at": resets_at,
            "reset_passed": resets_at is not None and resets_at <= now}


def _finish(windows: dict) -> dict:
    for key, window in windows.items():
        if window is not None:
            window["label"] = LABELS.get(key, key)
    return {k: v for k, v in windows.items() if v is not None}


def _parse_kimi(data) -> dict:
    usages = (data or {}).get("usages") if isinstance(data, dict) else None
    out = {}
    if isinstance(usages, dict):
        for key, name in (("five_hour", "limit_5h"), ("seven_day", "limit_7d")):
            item = usages.get(name)
            if isinstance(item, dict):
                ratio = item.get("used_ratio")
                if ratio is not None:
                    with contextlib.suppress(TypeError, ValueError):
                        out[key] = _window(float(ratio) * 100, _ts_iso(item.get("reset_time")))
    if out:
        return _finish(out)
    # 老格式：limits[] 里 300 分钟窗口是 5 小时，顶层 usage 是周
    if not isinstance(data, dict):
        return {}
    limits = data.get("limits") if isinstance(data.get("limits"), list) else []
    for block in limits:
        if not isinstance(block, dict):
            continue
        window = block.get("window") if isinstance(block.get("window"), dict) else {}
        detail = block.get("detail") if isinstance(block.get("detail"), dict) else {}
        if (str(window.get("timeUnit") or "").upper() == "TIME_UNIT_MINUTE"
                and window.get("duration") == KIMI_LEGACY_MINUTES):
            limit, remaining = _pct(detail.get("limit")), _pct(detail.get("remaining"))
            if limit:
                out["five_hour"] = _window((limit - (remaining or 0)) / limit * 100, _ts_iso(detail.get("resetTime")))
    top = data.get("usage") if isinstance(data.get("usage"), dict) else {}
    limit, remaining = _pct(top.get("limit")), _pct(top.get("remaining"))
    if limit:
        out["seven_day"] = _window((limit - (remaining or 0)) / limit * 100, _ts_iso(top.get("resetTime")))
    return _finish(out)


def _parse_minimax(data) -> tuple:
    if not isinstance(data, dict):
        return {}, "回复读不懂"
    base_resp = data.get("base_resp") if isinstance(data.get("base_resp"), dict) else {}
    if base_resp.get("status_code") not in (0, "0", None):
        return {}, f"status {base_resp.get('status_code')} {base_resp.get('status_msg') or ''}".strip()
    remains = data.get("model_remains") if isinstance(data.get("model_remains"), list) else []
    items = [one for one in remains if isinstance(one, dict)]
    item = next((one for one in items if one.get("model_name") == "general"), items[0] if items else None)
    if item is None:
        return {}, "回复里没有 model_remains"
    out = {}
    if item.get("current_interval_status") != NO_LIMIT_STATUS:      # 3 = 该窗口不限量
        out["five_hour"] = _window(_pct(item.get("current_interval_used_percent")),
                                   _ts_millis(item.get("end_time")))
    if item.get("current_weekly_status") != NO_LIMIT_STATUS:
        out["seven_day"] = _window(_pct(item.get("current_weekly_used_percent")),
                                   _ts_millis(item.get("weekly_end_time")))
    return _finish(out), ""


def _parse_glm(data) -> dict:
    if not isinstance(data, dict) or data.get("code") not in (200, None):
        return {}
    inner = data.get("data") if isinstance(data.get("data"), dict) else {}
    limits = inner.get("limits") if isinstance(inner.get("limits"), list) else []
    out = {}
    for item in limits:
        if not isinstance(item, dict):
            continue
        key = GLM_WINDOWS.get((item.get("unit"), item.get("number")), "")
        if not key:
            continue
        percent = _pct(item.get("percentage"))
        if percent is None:
            usage, current = _pct(item.get("usage")), _pct(item.get("currentValue"))
            percent = (current or 0) / usage * 100 if usage else None
        out[key] = _window(percent, _ts_millis(item.get("nextResetTime")))
    return _finish(out)


def parse(provider: str, data) -> tuple:
    """供应商的回复 → (windows, 错误)。"""
    if provider == "kimi":
        windows = _parse_kimi(data)
        return (windows, "") if windows else ({}, "回复里没有用量")
    if provider == "minimax":
        return _parse_minimax(data)
    if provider == "glm":
        windows = _parse_glm(data)
        return (windows, "") if windows else ({}, "回复里没有用量")
    return {}, ""


def _stale(windows: dict, fetched_at: float, error: str = "") -> dict:
    return {"windows": windows, "fetched_at": fetched_at or None,
            "source": "cache" if windows else "none", "error": error}


def _fetch_live(name: str, runner) -> tuple:
    """现取一次：返回 (windows, 错误)。不是套餐号 / 没配 key 时 windows 为空。"""
    if not _is_api(name):
        return {}, ""
    marker, error = read_marker(name)
    if marker is None:
        return {}, error
    provider = provider_of(marker)
    if not provider:
        return {}, ""
    key = read_api_key(name)
    if not key:
        return {}, "没配 key"
    data, error = (runner or _get_json)(_url_for(provider, marker), key, marker, name)
    windows = {}
    if not error:
        windows, error = parse(provider, data)
    return (windows, "") if windows else ({}, error or "额度输出读不出来")


def usage(name: str, *, force: bool = False, cached_only: bool = False, runner=None) -> dict:
    """这个号的套餐额度：{"windows", "fetched_at", "source", "error"}。缓存 USAGE_LIVE_TTL 秒。

    runner(url, key, marker, name) 返回 (data, 错误)，测试用；默认真的请求。cached_only 只读缓存不请求。
    """
    cache = read_usage_cache().get(name)
    cache = cache if isinstance(cache, dict) else {}
    cached_windows = cache.get("windows") if isinstance(cache.get("windows"), dict) else {}
    try:
        cached_at = float(cache.get("fetched_at") or 0)
    except (TypeError, ValueError):
        cached_at = 0.0
    fresh = time.time() - cached_at < USAGE_LIVE_TTL
    if cached_windows and (cached_only or (fresh and not force)):
        return {"windows": cached_windows, "fetched_at": cached_at, "source": "cache", "error": ""}
    if cached_only:
        return _stale(cached_windows, cached_at)
    windows, error = _fetch_live(name, runner)
    if not windows:
        return _stale(cached_windows, cached_at, error)
    now = time.time()
    merge_cache(usage_cache_file(), {name: {"windows": windows, "fetched_at": now}})
    return {"windows": windows, "fetched_at": now, "source": "live", "error": ""}
