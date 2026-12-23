"""订阅与用量缓存：live_subscriptions / live_usage；重置卡缓存：cached_resets。"""

from __future__ import annotations

import concurrent.futures
import fcntl
import json
import os
import shutil
import subprocess
import time
from datetime import datetime
from pathlib import Path

from cca.account.model import read_global_config, read_identity
from cca.account.store import profile_kind, read_marker
from cca.api.oauth_usage import (
    fetch_oauth_usage,
    has_profile_scope,
    oauth_block,
    parse_resets,
    token_expired,
)
from cca.config import (
    RESETS_TTL,
    SNAPSHOT_PREFER_SECONDS,
    SUBSCRIPTION_LIVE_TTL,
    USAGE_LIVE_TTL,
    USAGE_RENEW_ENV,
    USAGE_RENEW_FLAGS,
    USAGE_RENEW_RETRY,
    USAGE_RENEW_TIMEOUT,
    USAGE_WINDOWS,
)
from cca.paths import (
    renew_cache_file,
    renew_lock_file,
    reset_cache_file,
    state_dir,
    subscription_cache_file,
    usage_cache_file,
)


def _parse_ts(value):
    """ISO 时间串 → epoch 秒；缺失或解析不了返回 None。"""
    if not value:
        return None
    try:
        return datetime.fromisoformat(str(value)).timestamp()
    except ValueError:
        return None

def usage_windows(utilization) -> dict:
    """把 `{"five_hour": {"utilization":…, "resets_at":…}}` 规整成渲染用的窗口表。

    快照（`.claude.json` 的 `cachedUsageUtilization.utilization`）与实时接口
    （`/api/oauth/usage`）返回的是**同一种形状**，所以两条路共用这一份解析。
    """
    now = time.time()
    windows = {}
    for key, label in USAGE_WINDOWS:
        w = (utilization or {}).get(key) or {}
        percent = w.get("utilization")
        if percent is None:
            continue
        resets_at = _parse_ts(w.get("resets_at"))
        windows[key] = {
            "label": label,
            "percent": int(percent),
            "resets_at": resets_at,
            "reset_passed": resets_at is not None and resets_at <= now,
        }
    return windows

def read_cache(f: Path) -> dict:
    if not f.is_file():
        return {}
    try:
        data = json.loads(f.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}

def merge_cache(f: Path, updates: dict) -> None:
    """把这次刷新到的号并进缓存文件；别的号原样保留。

    `cca ls`（可能好几个终端同时开）和 watchdog 都在刷这两份缓存：整份读、整份写会让
    后写的人拿自己开头读到的旧条目盖掉别人刚刷的新条目。所以写之前加锁重读，每个号只在
    更新时才替换，再用临时文件 + rename 落盘，读的人不会读到写了一半的文件。
    """
    if not updates:
        return
    try:
        f.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with f.with_name(f.name + ".lock").open("a", encoding="utf-8") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            data = read_cache(f)
            for name, entry in updates.items():
                old = data.get(name)
                if not isinstance(old, dict) \
                        or float(entry.get("fetched_at") or 0) >= float(old.get("fetched_at") or 0):
                    data[name] = entry
            tmp = f.with_name(f"{f.name}.{os.getpid()}.tmp")
            tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            tmp.chmod(0o600)
            tmp.replace(f)
    except OSError:
        pass                      # 缓存写不了不影响显示

def read_usage_cache() -> dict:
    return read_cache(usage_cache_file())

def local_subscription(name: str, *, oauth: dict | None = None) -> dict:
    """不联网能拿到的订阅信息：只有凭据里的套餐类型。

    计费方式和首订日来自平台的非公开接口；为了不自己发请求，这两项去掉了。
    调用方已经读好凭据时可以把 oauth 块传进来，少读一次 `.credentials.json`。
    """
    block = oauth_block(name) if oauth is None else oauth
    return {
        "type": str(block.get("subscriptionType") or ""),
        "status": "",
        "source": "local",
    }

def _has_subscription_data(sub: dict) -> bool:
    """响应里有没有可用的订阅信息。

    **不能只看 status**：老 fixture 里 `subscription_status` 可能是 null，只看它会把整条响应丢掉。
    """
    return any(str((sub or {}).get(k) or "") for k in ("type", "status"))

def _subscription_from_profile(body) -> dict:
    """fixture 兼容：还接受旧的 profile 形状，只取套餐类型和状态。"""
    org = (body or {}).get("organization") if isinstance(body, dict) else None
    org = org if isinstance(org, dict) else {}
    return {
        "type": str(org.get("organization_type") or ""),
        "status": str(org.get("subscription_status") or ""),
        "source": "live",
    }

def _subscription_from_fixture(override: str, name: str) -> tuple:
    """从测试/离线文件取一条订阅；读不了或没有该号都带原因返回。"""
    try:
        payload = json.loads(Path(override).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return {}, f"读不了 {override}：{exc}"
    data = payload.get(name) if isinstance(payload, dict) else None
    if not isinstance(data, dict):
        return {}, f"{override} 里没有 {name}"
    sub = _subscription_from_profile(data)
    return (sub, "") if _has_subscription_data(sub) else (sub, "fixture 里没有订阅字段")

def _run_claude(name: str, args: list, *, timeout: float = 20.0, extra_env: dict | None = None):
    """用这个号的配置目录和代理跑一次 claude；返回 (CompletedProcess 或 None, 原因)。"""
    from cca.env import LaunchBlocked, build_env, check_subscription_egress  # noqa: PLC0415 - 避免顶层循环

    try:
        check_subscription_egress(name, action="查询额度")
    except LaunchBlocked as exc:
        return None, str(exc)
    exe = shutil.which("claude")
    if not exe:
        return None, "找不到 claude"
    try:
        env = {**build_env(name), **(extra_env or {})}
        return subprocess.run([exe, *args], capture_output=True, text=True, stdin=subprocess.DEVNULL,  # noqa: S603
                              timeout=timeout, env=env, check=False), ""
    except subprocess.TimeoutExpired:
        return None, "claude 超时"
    except OSError as exc:
        return None, str(exc)


def fetch_subscription_live(name: str) -> tuple:
    """订阅信息：跑 `claude auth status --json`，不自己请求接口。"""
    override = os.environ.get("CCA_SUBSCRIPTION_LIVE_FILE")   # 测试/离线：直接读文件
    if override:
        return _subscription_from_fixture(override, name)
    result, reason = _run_claude(name, ["auth", "status", "--json"], timeout=15)
    if result is None:
        return {}, reason
    # 没登录（或登录失效）时 claude 退出码是 1，但照样打出 {"loggedIn": false, ...}：先看输出，
    # 不能一见非 0 就当「取不到」——那样会一直沿用几天前缓存里的「有效」（11-12 002/004 就是这样）。
    try:
        data = json.loads(result.stdout)
    except ValueError:
        return {}, f"退出码 {result.returncode}" if result.returncode else "输出不是 JSON"
    if not isinstance(data, dict):
        return {}, "输出不是对象"
    sub = {
        "type": str(data.get("subscriptionType") or ""),
        "status": "active" if data.get("loggedIn") else "logged_out",
        "source": "live",
    }
    return (sub, "") if _has_subscription_data(sub) else (sub, "没有订阅字段")


def read_subscription_cache() -> dict:
    return read_cache(subscription_cache_file())

def _subscription_slot(name: str):
    """同一个号同一时间只让一个进程去跑 claude auth status：拿不到锁返回 None（别人正在查，用缓存）。

    每条会话的面板每几分钟跑一次 cca quota-hint，会话一多，同一个号会有好几个 claude 进程同时查；
    令牌快过期时它们一起去刷新，刷新令牌一用就换，后到的被拒、Claude Code 随即清空凭据（11-26 b005 掉登录）。
    """
    path = state_dir() / "locks" / f"subscription-{name}.lock"
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        handle = path.open("a", encoding="utf-8")
    except OSError:
        return None
    try:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        handle.close()
        return None
    return handle


def _fetch_subscription_once(name: str, *, force: bool, now: float) -> dict:
    """拿到这个号的锁才查；拿到锁后再看一眼缓存（别人可能刚查过）。查不了返回空。"""
    handle = _subscription_slot(name)
    if handle is None:
        return {}
    try:
        entry = read_subscription_cache().get(name)
        if not force and isinstance(entry, dict) and _has_subscription_data(entry) \
                and now - float(entry.get("fetched_at") or 0) < SUBSCRIPTION_LIVE_TTL:
            return {**entry, "source": "cache"}
        sub, _why = fetch_subscription_live(name)
        return sub
    finally:
        handle.close()


def live_subscriptions(names: list, *, force: bool) -> dict:
    """取订阅信息：TTL（6 小时）内用缓存，过期的并行刷新；同一个号同时只有一个进程在查。

    凭据文件里已经看得出没登录的号不去查（起 claude auth status 只会白白触发一次刷新）。
    """
    from cca.account.model import has_subscription_login  # noqa: PLC0415

    cache = read_subscription_cache()
    now = time.time()
    result, need, updates = {}, [], {}
    for name in names:
        if not has_subscription_login(name):
            continue
        entry = cache.get(name)
        fresh = isinstance(entry, dict) and _has_subscription_data(entry) \
            and now - float(entry.get("fetched_at") or 0) < SUBSCRIPTION_LIVE_TTL
        if fresh and not force:
            result[name] = {**entry, "source": "cache"}
        else:
            need.append(name)
    if need:
        with concurrent.futures.ThreadPoolExecutor(max_workers=len(need)) as pool:
            futures = {name: pool.submit(_fetch_subscription_once, name, force=force, now=now) for name in need}
            for name, future in futures.items():
                try:
                    sub = future.result()
                except Exception:  # noqa: BLE001 - 线程里出什么事都不许拖垮面板
                    sub = {}
                if sub.get("source") == "cache":
                    result[name] = sub
                elif _has_subscription_data(sub):
                    result[name] = updates[name] = {**sub, "fetched_at": now}
                elif isinstance(cache.get(name), dict) and _has_subscription_data(cache[name]):
                    result[name] = {**cache[name], "source": "cache"}   # 别人正在查：先用旧的
        merge_cache(subscription_cache_file(), updates)
    return result

def profile_subscription(name: str) -> dict:
    """单个号的订阅：本地打底，实时覆盖；任何失败都退回本地。"""
    sub = local_subscription(name)
    try:
        got = live_subscriptions([name], force=False).get(name)
    except Exception:  # noqa: BLE001 - 订阅只是装饰信息，失败就只用本地数据
        got = None
    if got:
        sub.update(got)
    return sub

def read_reset_cache() -> dict:
    return read_cache(reset_cache_file())


def cached_resets(name: str, now: float | None = None, *, cache: dict | None = None) -> dict | None:
    """这个号缓存里的重置卡条目；没有或旧过 RESETS_TTL 返回 None（显示成「查不了」）。

    卡只在额度走 HTTP 成功时顺手写进缓存；没取到的那次不更新卡，缓存里的旧卡 1 小时内照用。
    批量构建很多号的行时，调用方可以一次性读好 reset 缓存通过 cache 传入。
    """
    entries = read_reset_cache() if cache is None else cache
    entry = entries.get(name) if isinstance(entries, dict) else None
    now = time.time() if now is None else now
    if not isinstance(entry, dict) or now - float(entry.get("fetched_at") or 0) >= RESETS_TTL:
        return None
    return entry


def _wants_resets(name: str, reset_cache: dict | None = None) -> bool:
    """快照比缓存新、本来可以不查额度时，要不要还是查一次：令牌能查卡、没过期、卡的缓存已经旧了。"""
    oauth = oauth_block(name)
    return has_profile_scope(oauth) and not token_expired(oauth) and cached_resets(name, cache=reset_cache) is None


def _usage_via_http(name: str) -> tuple:
    """直接请求 /api/oauth/usage：`(windows, 原因)`。

    令牌有 user:profile 时同一个请求带上重置卡，顺手写进 reset 缓存（不另发请求）。
    """
    with_resets = has_profile_scope(oauth_block(name))
    got = fetch_oauth_usage(name, with_resets=with_resets)
    body = got["body"]
    if body is None:
        return {}, got["reason"]
    if with_resets:
        merge_cache(reset_cache_file(), {name: parse_resets(body, time.time())})
    windows = usage_windows(body)
    return windows, ("" if windows else "返回里没有额度窗口")


def _renew_token(name: str) -> str:
    """令牌过期：起一次 `claude -p /usage`，让 Claude Code 自己续上令牌。续上返回空串，没续上返回原因。

    cca 不调刷新接口：刷新会换掉刷新令牌，只让 Claude Code 换，免得和这个号上的会话抢。
    同一个号同时只有一个 cca 在续：拿到锁以后先再看一次，别人已经续上就不起。
    续不上的号 USAGE_RENEW_RETRY 秒内不再起（看门狗每一轮都会来取额度）。
    """
    tried = read_cache(renew_cache_file()).get(name)
    if isinstance(tried, dict) and time.time() - float(tried.get("fetched_at") or 0) < USAGE_RENEW_RETRY:
        return "令牌过期（1 小时内起 claude 续过，没续上）"
    try:
        renew_lock_file(name).parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with renew_lock_file(name).open("a", encoding="utf-8") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            if not token_expired(oauth_block(name)):
                return ""
            result, reason = _run_claude(name, ["-p", "/usage", *USAGE_RENEW_FLAGS],
                                         timeout=USAGE_RENEW_TIMEOUT, extra_env=USAGE_RENEW_ENV)
            if not token_expired(oauth_block(name)):
                return ""
    except OSError as exc:
        return f"令牌过期（续令牌的锁打不开：{exc}）"
    merge_cache(renew_cache_file(), {name: {"fetched_at": time.time()}})
    if result is not None and result.returncode != 0:
        reason = f"退出码 {result.returncode}"
    return f"令牌过期，起 claude 也没续上（{reason or '凭据没有更新'}）"


def fetch_usage_live(name: str, *, renew: bool = True) -> tuple:
    """实时额度：直接请求 /api/oauth/usage（一个号不到 1 秒）：`(windows, 失败原因)`。

    令牌过期且 `renew`：先起一次 `claude -p /usage` 让 Claude Code 续上令牌（_renew_token），再直接请求一次；
    续上的令牌能用大约 8 小时，这期间这个号又只走快的那条路。
    限流（429）、网络失败、返回体解析不了、没配代理、凭据里没有令牌：不退回别的取法，
    这个号这次就算"实时额度没取到"，原因照实带回，调用方显示本地快照并标出来（失败时不拿旧缓存兜底）。
    测试/离线：`CCA_OAUTH_USAGE_FILE` 是 HTTP 那一步的桩。
    """
    marker = read_marker(name)[0] if profile_kind(name) == "api" else None
    if marker is not None:
        return {}, "API 号不查额度"
    windows, why = _usage_via_http(name)
    if not windows and renew and token_expired(oauth_block(name)):
        why = _renew_token(name)
        if not why:
            windows, why = _usage_via_http(name)
    return (windows, "") if windows else ({}, why)


def live_usage(names: list, *, force: bool) -> tuple:
    """给这些号取额度：`({号: {"windows", "fetched_at", "source"}}, {号: 失败原因})`。

    缓存 TTL 内直接用缓存（`cca ls` 平时因此仍是瞬时的）；过期的并行刷新一轮，
    失败的号不写缓存 —— 但**把原因带出去**，否则面板会静默端着旧数字（真机踩过：
    005 的实时接口 403，面板却一直显示 4 分钟前的缓存值，和 CLI 里看到的 100% 对不上）。
    """
    cache = read_usage_cache()
    reset_cache = read_reset_cache()
    now = time.time()
    result, need, failures, updates = {}, [], {}, {}
    cards_only = set()   # 快照比缓存新、只为补重置卡才查的号：查不到就让调用方读快照，不算失败
    for name in names:
        entry = cache.get(name)
        fresh = isinstance(entry, dict) and isinstance(entry.get("windows"), dict) \
            and now - float(entry.get("fetched_at") or 0) < USAGE_LIVE_TTL
        # 本地快照（claude 自己在会话启动/结束时刷新）可能比缓存还新：这种情况直接用它，
        # 不再发请求。
        snapshot_at = float((usage_snapshot(name) or {}).get("fetched_at") or 0)
        if not force and snapshot_at > float((entry or {}).get("fetched_at") or 0) \
                and now - snapshot_at < SNAPSHOT_PREFER_SECONDS:
            # 例外：重置卡的缓存旧了、令牌又能查卡，就补查一次（卡只从这个请求来）。
            # 绝不把比快照旧的缓存条目放进返回值。
            if _wants_resets(name, reset_cache):
                need.append(name)
                cards_only.add(name)
            continue
        if fresh and not force:
            result[name] = {"windows": entry["windows"], "fetched_at": entry["fetched_at"],
                            "source": "cache"}
        else:
            need.append(name)
    if need:
        with concurrent.futures.ThreadPoolExecutor(max_workers=len(need)) as pool:
            # 只补卡的号不为补卡去起 claude 续令牌（_wants_resets 已经排除了令牌过期的号）
            futures = {name: pool.submit(fetch_usage_live, name, renew=name not in cards_only) for name in need}
            for name, future in futures.items():
                try:
                    windows, why = future.result()
                except Exception as exc:  # noqa: BLE001 - 线程里出什么事都不许拖垮面板
                    windows, why = {}, f"{type(exc).__name__}"
                if windows:
                    result[name] = {"windows": windows, "fetched_at": now, "source": "live"}
                    updates[name] = {"windows": windows, "fetched_at": now}
                elif why and name not in cards_only:   # 只补卡的号失败了：调用方照旧读快照，不算失败
                    failures[name] = why
    merge_cache(usage_cache_file(), updates)
    return result, failures

def usage_snapshot(name: str, *, config: dict | None = None) -> dict:
    """读 `.claude.json` 里缓存的额度快照（`cachedUsageUtilization`）。

    这是 Claude Code 自己刷新的缓存，本工具**不联网、不读凭据**：额度只在 claude 启动或
    结束会话时更新，所以每条都带 `fetched_at`，过期的缓存要能看出来。`resets_at` 已经过去
    的窗口单独标 `reset_passed` —— 那时的百分比是重置前的旧值（实测踩过：缓存里写着
    5 小时 98%，其实窗口刚重置，实际是满血）。
    调用方已经读过 `.claude.json` 时把 config 传进来，复用同一次解析。
    """
    data = read_global_config(name) if config is None else config
    if not isinstance(data, dict):
        data = {}
    cached = data.get("cachedUsageUtilization") or {}
    windows = usage_windows(cached.get("utilization"))
    fetched = cached.get("fetchedAtMs")
    return {
        "profile": name,
        "email": read_identity(name, config=data).get("email", ""),
        "fetched_at": (fetched / 1000) if isinstance(fetched, (int, float)) else None,
        "windows": windows,
        "extra_disabled_reason": str(data.get("cachedExtraUsageDisabledReason") or ""),
    }

def weekly_reset_key(windows: dict, now: float | None = None) -> float:
    """在几个都能用的订阅号里挑哪个：**周额度越早重置越先用**。

    快重置的那个号，剩下的周额度到点就作废；晚重置的号留着，额度不会跑。
    周窗口已经过了重置时刻（缓存是旧值，新的一周从下次使用才开始计时）或没有数据的排最后。
    """
    week = (windows or {}).get("seven_day") or {}
    resets = week.get("resets_at")
    now = time.time() if now is None else now
    if not resets or week.get("reset_passed") or resets <= now:
        return float("inf")
    return float(resets)


def card_expiry(row: dict, now: float | None = None) -> float:
    """这个号最早一张能用的重置卡什么时候到期；没卡（或已过期）是 inf。"""
    now = time.time() if now is None else now
    cards = row.get("reset_cards") or {}
    expires = float("inf")
    if cards.get("status") == "cards" and cards.get("count"):
        try:
            expires = datetime.fromisoformat(str(cards.get("first_expires_at"))).timestamp()
        except ValueError:
            expires = float("inf") - 1          # 有卡但到期时间读不出：仍排在没卡的号前面
        if expires <= now:
            expires = float("inf")
    return expires


def use_first_key(row: dict, now: float | None = None) -> tuple:
    """几个都能用的订阅号先用谁（越小越先）：**谁手上的额度最先作废，就先用谁**。

    会作废的有两样：周额度（到重置时刻作废，weekly_reset_key）和重置卡（到期作废，而且要等号撞到额度
    才能用，所以先把有卡的号用满，卡才用得上）。取两者里早的那个时刻比；同样早再看周额度。
    只比「有没有卡」会让到期还远的卡（几个月后）压过两天后就重置的周额度，整批会话挤进有卡的几个号。
    row 是 `cca ls --json` 那样的一行（reset_cards、usage.windows）。
    """
    now = time.time() if now is None else now
    weekly = weekly_reset_key((row.get("usage") or {}).get("windows") or {}, now)
    return (min(card_expiry(row, now), weekly), weekly)


def usage_roominess(snap: dict):
    """该号还剩多少余量：取最紧的窗口（数值越大越紧），重置已过的窗口按 0 算。

    "最空闲"必须按这个比，不能直接比缓存里的百分比 —— 见 `usage_snapshot` 里的例子。
    没有窗口数据（从没刷新过）返回 None，不参与比较。
    """
    if not snap["windows"]:
        return None
    return max(0 if w["reset_passed"] else w["percent"] for w in snap["windows"].values())
