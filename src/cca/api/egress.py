"""出口探测：每次启动查一次出口 IP、国家、时区。

用这个号的代理去问 ipinfo.io（HTTPS），返回的是代理出口看到的信息。
探测失败由调用方（check_subscription_egress）按严格模式处理，避免未知出口放行。

"""

from __future__ import annotations

import json
import os
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

API = "https://ipinfo.io/json"

# 语言固定美式英语；时区跟出口 IP 走，探测失败才回落新加坡（见 env.launch_env）。
_available: set[str] | None = None
_PROBE_CACHE: dict = {}      # 代理 → (探测时刻, 结果)
_PROBE_INFLIGHT: dict = {}   # 代理 → Event：同一代理同时只发一次探测，等待者共用这一次的结果
_PROBE_LOCK = threading.Lock()
PROBE_TTL = 300.0            # 常驻进程（watchdog）活很久：失败的探测和旧的出口信息都不能永远沿用


def _proxy_key(proxy: str | None) -> str:
    """代理字符串归一化成缓存/单飞的键：None 和空串相同，忽略尾部斜杠。"""
    if proxy is None:
        return ""
    return str(proxy).strip().rstrip("/")


def probe_cached(proxy: str | None) -> dict | None:
    """同一个进程里按代理缓存探测结果 PROBE_TTL 秒：搬会话要连着起好几个子进程，不必每次都查。

    同一代理同时来多个调用时只让一个线程去 probe，其余线程等这次的结果（成功或失败都共享）。
    不加新的缓存：失败的探测照样按现有语义记在进程内 PROBE_TTL，下一批调用仍会重查。
    """
    key = _proxy_key(proxy)
    now = time.monotonic()
    with _PROBE_LOCK:
        cached = _PROBE_CACHE.get(key)
        if cached is not None and now - cached[0] < PROBE_TTL:
            return cached[1]
        slot = _PROBE_INFLIGHT.get(key)
        leader = slot is None
        if leader:
            slot = {"event": threading.Event(), "result": None, "error": False}
            _PROBE_INFLIGHT[key] = slot
    if leader:
        clean = str(proxy).strip() if proxy is not None else ""
        try:
            result = probe(clean or None)
        except BaseException:  # 记下失败让等待者走 None，不让锁留在表里
            with _PROBE_LOCK:
                slot["error"] = True
                _PROBE_INFLIGHT.pop(key, None)
                slot["event"].set()
            raise
        with _PROBE_LOCK:
            _PROBE_CACHE[key] = (now, result)
            slot["result"] = result
            _PROBE_INFLIGHT.pop(key, None)
            slot["event"].set()
        return result
    slot["event"].wait()
    return None if slot["error"] else slot["result"]


def probe(proxy: str | None, *, timeout_s: float = 3.0) -> dict | None:
    """经代理查一次出口信息；失败返回 None。CCA_OFFLINE=1 时不查（测试用）。"""
    if os.environ.get("CCA_OFFLINE") == "1":
        return None
    # proxy=None 表示不注入代理、沿用环境代理（与 build_env/oauth/reset 一致）
    opener = urllib.request.build_opener(
        urllib.request.ProxyHandler() if proxy is None else urllib.request.ProxyHandler({"http": proxy, "https": proxy})
    )
    try:
        with opener.open(API, timeout=timeout_s) as response:
            data = json.loads(response.read().decode("utf-8", "replace"))
    except (OSError, ValueError, urllib.error.URLError):
        return None
    if not isinstance(data, dict) or not data.get("ip"):
        return None
    return {
        "ip": str(data.get("ip") or ""),
        "country": str(data.get("country") or "").upper(),
        "timezone": str(data.get("timezone") or ""),
    }


def system_locales() -> set[str]:
    global _available  # noqa: PLW0603 - 进程内只查一次
    if _available is None:
        try:
            out = subprocess.run(["locale", "-a"], capture_output=True, text=True,  # noqa: S607
                                 check=False, timeout=5).stdout
            _available = {line.strip() for line in out.splitlines()}
        except (OSError, subprocess.SubprocessError):
            _available = set()
    return _available


def _norm_locale(name: str) -> str:
    """locale 名字大小写和编码写法不统一：en_US.UTF-8 / en_US.utf8 是同一个。"""
    return str(name or "").strip().lower().replace("utf-8", "utf8")


def default_locale() -> str:
    """固定美式英语：本机装了就用本机写法，没装也照样写标准名。

    用户要求语言不跟环境走；装不装语言包都不影响结果。
    """
    installed = {_norm_locale(name): name for name in system_locales()}
    return installed.get(_norm_locale("en_US.UTF-8"), "en_US.UTF-8")
