"""额度快用完时给会话的提醒：要不要换号、换到哪个号、怎么换。

面板插件每隔几分钟在会话里跑 `cca quota-hint --json`；命中时把 `text` 附在下一次工具结果后面
（模型读得到、人看不到、不另起一轮）。到点怎么搬由常驻的 cca watchdog 管（这一轮结束时搬走，见
watchdog.py），这里只是告知模型会搬去哪、不想搬时怎么留（`cca handoff --stay`）；
同一个号同一个窗口只提醒一次（`key` 给插件去重）。每次被调用时顺手保证 watchdog 在跑。

Claude Code 二进制里有一句给模型的「Usage limit approaching. Checkpoint now …」，但受服务端开关控制：
2026-11 在本机共享池里 311 个撞过额度的会话中一次都没出现过；界面上给人看的「已用 N%」模型看不到。
所以模型要知道额度快满，只能靠这里。

提醒点按窗口分：5 小时默认 95%，7 天默认 100%（用满再换）。5 小时窗口的余量折成 token 很少，提前一点
换号、让会话在一轮做完时干净地换过去更划算；周额度的余量大得多，而号在周阈值被换走后这一周不会再被
选作目标号，留下的部分直接作废，所以周额度用满、撞墙后由 watchdog 换号。离阈值不远时查得勤一点（2 分钟一问、额度超过 2 分钟就现取），免得提醒晚到；远的时候 5 分钟一问。
"""

from __future__ import annotations

import contextlib
import fcntl
import json
import os
import time
from pathlib import Path

# 用到多少开始换号（%），按窗口分。5 小时 95%：余量折成 token 很少，换来在一轮做完时干净地换号。
# 7 天 100%：周额度的 2% 相当于一个 5 小时窗口的一大块，号在周阈值被换走后这一周不会再被选作目标，
# 留下的直接作废（11-20 起改成用满）；撞墙由 watchdog 当场换号（11-13 以来 153 次换号里 20 次是撞墙，处理稳）。
DEFAULT_THRESHOLDS = {"five_hour": 95, "seven_day": 100}
THRESHOLD_ENV = {"five_hour": "CCA_QUOTA_HINT_PERCENT", "seven_day": "CCA_QUOTA_HINT_WEEKLY_PERCENT"}
WINDOWS = ("five_hour", "seven_day")
# 远的时候按 cca ls 的缓存规则（5 分钟），插件 5 分钟问一次就够：从 80% 涨到 95% 一般要几十分钟。
# 离阈值 15 个百分点以内查得勤一点：2 分钟一问、当前号的额度超过 2 分钟才现取，最坏落后约 4 分钟。
# 现取（请求一次 /usage 接口）按号共享：同一个号不管开着几个会话，2 分钟最多取一次。
NEAR_MARGIN = 15
# 同一个号上的会话一起到提醒点、一起换号时，分散到这么多个余量充足的号上（按周额度重置先后取前几个），
# 免得一窝蜂搬到同一个号、把它的 5 小时窗口几十分钟就打满、再集体搬一次。
NEAR_FRESH_SECONDS = 120
POLL_NEAR_SECONDS = 120
POLL_FAR_SECONDS = 300
POLL_API_SECONDS = 3600      # 按量 key 号不提醒；偶尔看一眼号有没有换就行
WINDOW_LABELS = {"five_hour": "5-hour", "seven_day": "7-day"}
FULL_PERCENT = 100
SECONDS_PER_MINUTE = 60
MINUTES_SHOWN = 90           # 超过这么多分钟改用小时说


def thresholds() -> dict:
    """每个窗口的换号阈值（%）：默认 5 小时 95、7 天 100，环境变量可调，夹在 50~100。"""
    limits = {}
    for key, default in DEFAULT_THRESHOLDS.items():
        raw = os.environ.get(THRESHOLD_ENV[key], "")
        try:
            value = int(raw) if raw else default
        except ValueError:
            value = default
        limits[key] = min(100, max(50, value))
    return limits


def live_windows(windows: dict, now: float) -> dict:
    """还没重置的窗口：{窗口名: 窗口}。"""
    return {key: w for key in WINDOWS if (w := live_window(windows.get(key), now))}


def _percent_of(window: dict) -> int:
    return int(window.get("percent") or 0)


def at_limit(windows: dict, limits: dict, now: float) -> list:
    """用到各自阈值的窗口：[(窗口名, 窗口)]。"""
    return [(key, w) for key in WINDOWS
            if (w := live_window(windows.get(key), now)) and _percent_of(w) >= limits[key]]


def live_window(window: dict | None, now: float) -> dict | None:
    """还没重置的窗口才算数：重置时刻已过的是旧值。"""
    if not window or window.get("reset_passed"):
        return None
    resets = window.get("resets_at")
    if resets and resets <= now:
        return None
    return window


def _hot_window(windows: dict, limits: dict, now: float) -> tuple:
    """用到阈值的窗口里最紧的那个：(窗口名, 窗口)；都没到返回 ("", None)。"""
    hot = at_limit(windows, limits, now)
    if not hot:
        return "", None
    return max(hot, key=lambda pair: _percent_of(pair[1]))


def _near(windows: dict, limits: dict, now: float) -> bool:
    """离提醒阈值不远了：该查得勤一点。"""
    return any(_percent_of(w) >= limits[key] - NEAR_MARGIN
               for key in WINDOWS if (w := live_window(windows.get(key), now)))


def pick_target(rows: list, account: str, *, limits: dict, shares, now: float,  # noqa: PLR0913 - 后四个都是关键字参数
                loads: dict | None = None) -> dict | None:
    """换到哪个号：ranked_targets 的第一个（按负载装箱，见 ranked_targets）。

    以前在排前面的 3 个号里按会话编号分散，不看各号上已经有多少会话：11-16~11-20 订阅号之间换号
    119 次，七成多落在 b004 / 006 / b008，30 分钟内最多 9 条会话挤进同一个号，5 小时很快打满又整批搬走，
    87 次再搬里 30 次隔不到 3 小时（每搬一次整段上下文在新号上重读一遍，缓存作废）。现在按负载挑：
    watchdog 一条一条地搬，搬过去的会话马上算进那个号的负载，下一条自然挑别的号。
    """
    ranked = ranked_targets(rows, account, limits=limits, shares=shares, now=now, loads=loads)
    return ranked[0] if ranked else None


# 5 小时窗口这么快就重置的号：按重置后的满额算空间。和 watchdog 的「快重置就不搬」同一个口径（15 分钟）：
# 再长的话，已经用得很满的号会被当成空号接一批会话，没等重置就又到提醒点、整批再搬
RESET_SOON_SECONDS = 15 * 60
# 每条会话至少能分到这么多个点的 5 小时空间，才算「装得下」。装得下的号里周额度先重置的先用
# （它剩下的周额度到点就作废）；一个号接的会话多了，每条分到的空间掉到这以下，就轮到下一个号。
# 95 点的空号大约能接 4 条（95 ÷ 5 = 19 < 20 时停）
MIN_SHARE = 20


def busy_loads(names: list) -> dict:
    """各号上正在干活的会话数（进程活着、登记不是 idle 的；读登记表，不起 claude）。"""
    from cca.proc import pid_alive  # noqa: PLC0415
    folder_of = {name: profile_dir_of(name) / "sessions" for name in names}
    loads = {}
    for name, folder in folder_of.items():
        count = 0
        for path in folder.glob("*.json") if folder.is_dir() else []:
            # 登记文件名就是进程号；死进程的登记文件不用读 JSON（注册表里会长期留着它们）。
            if path.stem.isdigit() and not pid_alive(int(path.stem)):
                continue
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if not isinstance(data, dict) or not data.get("sessionId") or data.get("status") == "idle":
                continue
            pid = int(data.get("pid") or 0)
            if pid > 0 and not pid_alive(pid):
                continue
            count += 1
        loads[name] = count
    return loads


def profile_dir_of(name: str) -> Path:
    from cca.paths import profile_dir  # noqa: PLC0415

    return profile_dir(name)


def headroom(row: dict, limits: dict, now: float) -> float:
    """5 小时窗口离提醒点还有几个点；15 分钟内就重置的按满额算。"""
    window = live_window(((row.get("usage") or {}).get("windows") or {}).get("five_hour"), now)
    if not window:
        return float(limits["five_hour"])
    resets = window.get("resets_at")
    if resets and float(resets) - now <= RESET_SOON_SECONDS:
        return float(limits["five_hour"])
    return max(0.0, limits["five_hour"] - _percent_of(window))


def capacity(row: dict, limits: dict, now: float, loads: dict) -> float:
    """再放一条会话进去，每条会话分到的 5 小时空间：空间 ÷（正在干活的会话数 + 1）。"""
    return headroom(row, limits, now) / (int(loads.get(row.get("profile"), 0)) + 1)


def roomy(row: dict, limits: dict, now: float) -> bool:
    """两个窗口离各自的提醒点都还差 NEAR_MARGIN 个点以上：搬一批会话过去也撑得住。

    只差几个点的号（例如周额度 89%、提醒点 100%）接一批会话，几小时就又到提醒点，会话得再搬一次；
    每搬一次都要把整段上下文重读一遍（不走缓存），代价付两次。
    """
    windows = (row.get("usage") or {}).get("windows") or {}
    return not any(_percent_of(w) >= limits[key] - NEAR_MARGIN
                   for key in WINDOWS if (w := live_window(windows.get(key), now)))


def move_problem(row: dict, source: dict | None, *, limits: dict, shares, now: float,  # noqa: PLR0913
                 stopped: dict) -> str:
    """会话从源号换到这个号行不行：行返回空串，不行返回原因。所有自动换号（watchdog、handoff 挑号框、
    唤醒、sideagent 接着开、fork）都按这一条判断。

    通用目标池：套餐号（Claude 订阅和 套餐 API 号）之间可以互搬，按量 key 号排在最后兜底；
    会话记录不变、只换跑它的号（模型换目标号的默认模型，派活的人显式指定模型时不受影响）。
    ACP 号的会话在代理自己那里、对话目录隔离，不能换；隔离号、停用的、没登录/没 key 的、额度到
    提醒点的不行。source 是源号那一行；没有源号（fork 新开）时每个可用的claude兼容号都能当目标。
    """
    name = row.get("profile")
    problem = ""
    if source is not None and name == source.get("profile"):
        problem = "这是源号"
    elif name in stopped:
        problem = "已停用"
    elif row.get("kind") not in ("oauth", "api"):
        problem = "这种号不换"
    elif not shares(name):
        problem = "隔离号，对话不和别的号共用"
    elif row.get("kind") == "api":
        problem = _api_move_problem(row, limits, now)
    elif not row.get("logged_in"):
        problem = "没登录"
    if problem or row.get("kind") != "oauth":
        return problem
    windows = (row.get("usage") or {}).get("windows") or {}
    # 两个窗口的数据都要有：不知道就别推荐；周窗口缺了也没法按「周额度最早重置」排
    if not all(key in windows for key in WINDOWS):
        return "额度读不到"
    return "额度到提醒点" if at_limit(windows, limits, now) else ""


def _api_move_problem(row: dict, limits: dict, now: float) -> str:
    """API 号能不能当换号目标：有 key；Coding Plan 套餐额度到了提醒点就不行。"""
    if not has_api_key(str(row.get("profile") or "")):
        return "没配 key"
    windows = (row.get("usage") or {}).get("windows") or {}
    return "额度到提醒点" if windows and at_limit(windows, limits, now) else ""


def has_api_key(name: str) -> bool:
    from cca.account.store import read_api_key  # noqa: PLC0415

    return bool(read_api_key(name))


def ranked_targets(rows: list, account: str, *, limits: dict, shares, now: float,  # noqa: PLR0913
                   loads: dict | None = None) -> list:
    """能换过去的号（move_problem 为空的），按先用谁排。

    分两层：**套餐号（Claude 订阅 + 套餐 API 号）全部排在前面，按量 key 号固定最后**。
    套餐号里：余量充足的（roomy）在前；其中「装得下」的（再放一条，每条会话还能分到 MIN_SHARE 个点的
    5 小时空间，见 `capacity`）在前；装得下的号里按 use_first_key：有重置卡的先用（卡越早到期越先），
    再是周额度最早重置的（剩下的周额度到点作废），同样的再看谁每条分得多。一个号接满了自然轮到下一个，不会整批挤进同一个号。
    都不充足时照样给出最好的那个，总比没有强。loads 不给就读各号登记表现数（busy_loads）。
    ACP 号不换。源号自己是隔离号（对话带不走）就没有能换的号。
    """
    from cca.account import off, tier  # noqa: PLC0415
    from cca.api.usage import use_first_key  # noqa: PLC0415

    source = next((row for row in rows if row.get("profile") == account), None) if account else None
    if source is not None and not shares(account):
        return []
    stopped = off.read()
    candidates = [row for row in rows
                  if not move_problem(row, source, limits=limits, shares=shares, now=now, stopped=stopped)]
    if not candidates:
        return []

    if loads is None:
        loads = busy_loads([row["profile"] for row in candidates])

    def key(row: dict) -> tuple:
        windows = (row.get("usage") or {}).get("windows") or {}
        fullness = max((int(w.get("percent") or 0) for w in windows.values()), default=0)
        share = capacity(row, limits, now, loads)
        return (not tier.is_plan_row(row), not bool(windows), not roomy(row, limits, now),
                share < MIN_SHARE, use_first_key(row, now), -share, fullness)

    return sorted(candidates, key=key)


def target_choices(rows: list, account: str, *, shares) -> list:
    """换号挑选框用：能换过去的号（和自动换号同一套排序），每个带两个窗口已用多少。

    `auto` 标出不指定号时会选哪个（和 watchdog / --current 不写号时一致）。
    """
    now = time.time()
    limits = thresholds()
    ranked = ranked_targets(rows, account, limits=limits, shares=shares, now=now)
    pick = ranked[0] if ranked else None
    out = []
    for row in ranked:
        windows = (row.get("usage") or {}).get("windows") or {}
        used = {key: int((live_window(windows.get(key), now) or {}).get("percent") or 0) for key in WINDOWS}
        out.append({"profile": row["profile"], "five_hour": used["five_hour"], "seven_day": used["seven_day"],
                    "roomy": roomy(row, limits, now), "auto": bool(pick) and pick["profile"] == row["profile"]})
    return out


def target_why(target: dict, limits: dict, now: float) -> str:
    """为什么挑这个号（一句，放进括号里、写进日志）：先后照套餐层、余量、use_first_key。"""
    from cca.account import tier  # noqa: PLC0415
    from cca.api.usage import card_expiry, weekly_reset_key  # noqa: PLC0415

    if tier.is_key_row(target):
        return "pay-as-you-go API key account (used only when plan accounts are insufficient)"
    windows = (target.get("usage") or {}).get("windows") or {}
    if not windows:
        return "plan account (usage unavailable)"
    weekly = weekly_reset_key(windows, now)
    cards = card_expiry(target, now)
    if cards < weekly:
        reason = "reset card expires soon"
    elif weekly < float("inf"):
        reason = "weekly quota resets earlier"
    else:
        reason = "no weekly reset time"
    if roomy(target, limits, now):
        return f"plenty of capacity; {reason}"
    return f"all accounts have low capacity; this account {reason}"


def _until(seconds: float) -> str:
    minutes = int(max(0, seconds) // SECONDS_PER_MINUTE)
    return f"in about {minutes} minutes" if minutes < MINUTES_SHOWN else f"in about {round(minutes / 60)} hours"


def _percent(row: dict, key: str, now: float) -> str:
    """窗口已用多少：没有数据写「未知」，重置时刻已过的算 0%（已经重置了）。"""
    window = ((row.get("usage") or {}).get("windows") or {}).get(key)
    if not window:
        return "unknown"
    live = live_window(window, now)
    return f"{int(live.get('percent') or 0)}%" if live else "0%"


def advise(account: str, session: str, *, rows: list, shares, kind: str) -> dict:
    """算这条会话该不该收到提醒、提醒什么。rows 是 `cca ls --json` 那样的每号一行。"""
    from cca.account import tier  # noqa: PLC0415
    from cca.report import format_clock  # noqa: PLC0415

    now = time.time()
    limits = thresholds()
    mine = next((row for row in rows if row.get("profile") == account), None)
    if mine is None:
        return {"account": account, "warn": False, "next_check_seconds": POLL_API_SECONDS}
    if not tier.is_plan_row(mine):
        return {"account": account, "warn": False, "next_check_seconds": POLL_API_SECONDS}
    windows = (mine.get("usage") or {}).get("windows") or {}
    if not windows:
        return {"account": account, "warn": False, "next_check_seconds": POLL_FAR_SECONDS}
    poll = POLL_NEAR_SECONDS if _near(windows, limits, now) else POLL_FAR_SECONDS
    name, window = _hot_window(windows, limits, now)
    if window is None:
        return {"account": account, "warn": False, "next_check_seconds": poll}
    resets = window.get("resets_at")
    percent = int(window.get("percent") or 0)
    when = f"resets at {format_clock(resets)} ({_until((resets or now) - now)})"
    target = pick_target(rows, account, limits=limits, shares=shares, now=now)
    facts = ""
    if target is not None:
        why = target_why(target, limits, now)
        target_windows = (target.get("usage") or {}).get("windows") or {}
        if target_windows:
            facts = (f"{target['profile']} ({why}; 5-hour used {_percent(target, 'five_hour', now)}, "
                     f"7-day used {_percent(target, 'seven_day', now)})")
        else:
            facts = f"{target['profile']} ({why})"
    used = f"{account} {WINDOW_LABELS[name]} usage is {percent}%, {when}."
    # 撞墙后要等到哪个点：到阈值的窗口里最晚重置的那个（两个都快满时，只等短窗口会再撞一次）
    wake_at = max(float(w.get("resets_at") or 0) for _key, w in at_limit(windows, limits, now))
    if kind == "cli":
        text = _text_for_person(account, used, target, facts, full=percent >= FULL_PERCENT)
    elif kind != "bg":
        text = _text_for_interactive(account, session, used, target, facts)
    else:
        text = _text_for_background(used, target, facts)
    return {"account": account, "session": session, "warn": True, "next_check_seconds": poll, "wake_at": wake_at,
            "key": f"{account}:{name}:{round((resets or 0) / 60)}", "target": (target or {}).get("profile", ""),
            "text": text}


def _text_for_background(used: str, target, facts: str) -> str:
    """Message for the model in a background session: informational; watchdog switches after this turn."""
    head = f"[cca quota hint] This account: {used}"
    if target is None:
        return (f"{head} No other plan account has capacity, so there is no account to switch to: keep working; "
                "if it hits the limit, cca will wake it after the quota resets.")
    return (f"{head} After this turn cca will switch the session to {facts} "
            "(same session id and name; background tasks stop and you will be notified after resume). "
            "If this turn finishes the work and nothing remains, run `cca handoff --stay` to stay on this account.")


def _text_for_interactive(account: str, session: str, used: str, target, facts: str) -> str:
    """Message for the model in an interactive session: it cannot switch itself; tell the user."""
    head = f"[cca quota hint] This account: {used} This is an interactive session; cca cannot switch it automatically."
    if target is None:
        return f"{head} No other plan account has capacity, so there is no account to switch to: keep working and wait for {account} quota to reset if it hits the limit."
    return (f"{head} If much work remains, tell the user: they can exit and resume with "
            f"`cca {target['profile']} --resume {session or '<full session id>'}` on {facts}.")


def _text_for_person(account: str, used: str, target, facts: str, *, full: bool) -> str:
    """Message for a person at the terminal (not inside a session)."""
    state = " The session on this account has stopped." if full else ""
    wait = f"You can also wait for reset and wake it: `cca wake {account} --only=<id>`."
    if target is None:
        return f"{used}{state} No other plan account has capacity; wait for reset: `cca wake {account} --only=<id>`."
    dest = target["profile"]
    return (f"{used}{state}\n"
            f"- Switch and continue: preferred {facts} -- `cca handoff {account} {dest} --only=<id>`"
            f" (inside a session it can also run `cca handoff {dest} --current`).\n"
            f"- {wait}")


def overview(rows: list, *, shares) -> dict:
    """不在哪个号的会话里、也没写号：给出现在要换号的话先用谁。"""
    now = time.time()
    ranked = ranked_targets(rows, "", limits=thresholds(), shares=shares, now=now)[:3]
    if not ranked:
        text = "Not inside an account session. No plan account has capacity in both windows. Check an account: cca quota-hint <account>."
    else:
        first, rest = ranked[0], [row["profile"] for row in ranked[1:]]
        text = (f"Not inside an account session (check an account: cca quota-hint <account>). To switch, preferred {first['profile']} "
                f"({target_why(first, thresholds(), now)}; 5-hour used {_percent(first, 'five_hour', now)}, "
                f"7-day used {_percent(first, 'seven_day', now)})"
                + (f", then {', '.join(rest)}." if rest else "."))
    return {"account": "", "warn": False, "targets": [row["profile"] for row in ranked],
            "next_check_seconds": POLL_FAR_SECONDS, "text": text}


def _slot_path(account: str) -> Path:
    return Path("~/.cca/quota-hint").expanduser() / f"{account}.lock"


@contextlib.contextmanager
def _refresh_slot(account: str):
    """同一个号同一时间只让一个会话去现取额度（请求一次 /usage 接口）；拿不到锁就用缓存。"""
    path = _slot_path(account)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            yield False
            return
        try:
            yield True
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


def _last_read(account: str, row: dict) -> float:
    """这个号的额度上次是什么时候读的：claude 的快照、cca 的缓存、上次去现取（成败都算）里最新的那个。

    只看快照不够：现取写的是 cca 的缓存；只看缓存也不够：现取失败时什么都不写，不记一笔就会每次都重试。
    """
    from cca.api.usage import read_usage_cache  # noqa: PLC0415

    stamp = _slot_path(account).with_suffix(".tried")
    tried = stamp.stat().st_mtime if stamp.exists() else 0.0
    cached = float((read_usage_cache().get(account) or {}).get("fetched_at") or 0)
    return max(float((row.get("usage") or {}).get("fetched_at") or 0), cached, tried)


def cached_rows() -> list:
    """每号一行，全部走缓存和本地快照（不起 claude，不现取）：每个号取两者里新的那份（_with_cache）。"""
    from cca.account.model import discover_profiles  # noqa: PLC0415
    from cca.report import _fetch_list_rows  # noqa: PLC0415

    return _with_cache(_fetch_list_rows(discover_profiles(), [], refresh=False, cached_only=True,
                                        with_background=False))


def account_rows(account: str, *, base_rows: list | None = None) -> list:
    """每号一行：别的号用缓存和快照，只有当前号在数据旧了时现取。

    「旧」的标准看离阈值远近：远的时候 5 分钟（和 cca ls 一样），近的时候 2 分钟。
    每个会话每隔一会儿就跑一次，所以现取按号共享：拿锁、拿到锁后再看一眼别人是不是刚取过、
    取之前记一笔（失败了也不会每次重试）；同一个号不管开着几个会话，一段时间里最多现取一次。
    `base_rows` 已经算好的全量基线（watchdog 一轮观察多个号时复用，避免每个号重复读全部号的缓存）。
    """
    from cca.account import tier  # noqa: PLC0415
    from cca.config import USAGE_LIVE_TTL  # noqa: PLC0415
    from cca.report import _fetch_list_rows  # noqa: PLC0415

    rows = list(base_rows) if base_rows is not None else cached_rows()
    mine = next((row for row in rows if row.get("profile") == account), None)
    if mine is None or not tier.is_plan_row(mine):
        return rows
    near = _near((mine.get("usage") or {}).get("windows") or {}, thresholds(), time.time())
    max_age = NEAR_FRESH_SECONDS if near else USAGE_LIVE_TTL
    if time.time() - _last_read(account, mine) <= max_age:
        return rows                                # 别人刚取过（或刚试过）：只读，不起 claude
    with _refresh_slot(account) as got:
        if not got or time.time() - _last_read(account, mine) <= max_age:
            return rows
        _slot_path(account).with_suffix(".tried").touch()   # 先记一笔：取失败了也不会每次重试
        # 近的时候强制现取（缓存还没过 5 分钟也取）；远的时候按缓存规则，过期才取
        # 订阅号走 claude 的 /usage（live_usage）；套餐 API 号走 report 里的套餐额度现取
        targets = [] if mine.get("kind") == "api" else [account]
        fresh = _fetch_list_rows([account], targets, refresh=near, with_background=False)
    return [fresh[0] if fresh and row.get("profile") == account else row for row in rows]


def _with_cache(rows: list) -> list:
    """每个号：本地快照之外，cca 现取写下的缓存要是更新，就用缓存那份（读文件，不起 claude）。

    **每个号都要看**，不能只看当前号：别的号的本地快照只在那个号上有会话启动 / 结束时才更新，
    可能是十几天前的（12-02 实测 b007 的快照是 11-19 的，重置时刻早过了，算成 0%），而 `cca ls`、
    watchdog 每隔几分钟把所有号现取进缓存。只看快照的话，换号挑选框里各号全是 0%、周额度已用满的
    b007 被标成「自动会选」，没快照的 005 干脆不出现；watchdog 选目标号也会选到撞墙的号。
    """
    from cca.api.usage import read_usage_cache  # noqa: PLC0415

    cache = read_usage_cache()

    def newer(row: dict) -> dict:
        usage = row.get("usage") or {}
        cached = cache.get(row.get("profile"))
        try:
            fresher = (isinstance(cached, dict) and isinstance(cached.get("windows"), dict)
                       and float(cached.get("fetched_at") or 0) > float(usage.get("fetched_at") or 0))
        except (TypeError, ValueError):
            fresher = False                     # 缓存里这一条坏了：只影响这个号，用快照
        if not fresher:
            return row
        return {**row, "usage": {**usage, "windows": cached["windows"],
                                 "fetched_at": cached["fetched_at"], "source": "cache"}}

    return [newer(row) for row in rows]


def _session_kind(account: str, session: str) -> str:
    """这条会话是后台会话（bg）还是交互会话：看原号登记表。认不出当后台。"""
    if not session:
        return "bg"
    from cca.session.native import registry_entry  # noqa: PLC0415

    return str(registry_entry(account, session).get("kind") or "bg")


def _ensure_watchdog(account: str) -> None:
    """每次提醒被调用（不分交互、后台、命令行）：保证常驻的看门狗在（它负责到点换号、撞墙叫醒）。

    探测是微秒级，真要起时只 fork 一个进程；出什么事都不该影响提醒本身。
    只有确实有活要它做（后台会话 / 意图 / 待叫醒 / 内存压力）才拉起：否则面板每 5 分钟一次的
    quota-hint 会让看门狗空转满启动宽限期，又被下一次提醒续上。
    """
    from cca.account import tier  # noqa: PLC0415
    from cca.session.watchdog import ensure_running  # noqa: PLC0415

    with contextlib.suppress(Exception):
        if tier.is_plan_profile(account):
            ensure_running(only_if_work=True)


def cmd_quota_hint(args: list) -> int:
    """cca quota-hint [<号>] [--json] [--session <编号>]"""
    from cca.account.model import require_profile  # noqa: PLC0415
    from cca.errors import say  # noqa: PLC0415
    from cca.session.push import shares_sessions  # noqa: PLC0415

    session, named = os.environ.get("CLAUDE_CODE_SESSION_ID") or "", ""
    words = iter(args)
    for arg in words:
        if arg.startswith("--session="):
            session = arg.split("=", 1)[1]
        elif arg == "--session":
            session = next(words, "")
        elif not arg.startswith("-"):
            named = require_profile(arg, usage="cca quota-hint [<号>] [--json]")
    from cca.session.native import current_account  # noqa: PLC0415

    account = named or current_account()
    if not account:
        result = overview(cached_rows(), shares=shares_sessions)
    else:
        # 点了号、或者不在会话里：是人在终端里看，不是会话里的模型
        kind = "cli" if named or not session else _session_kind(account, session)
        rows = account_rows(account)
        session = "" if kind == "cli" else session
        result = advise(account, session, rows=rows, shares=shares_sessions, kind=kind)
        result["targets"] = target_choices(rows, account, shares=shares_sessions)
        _ensure_watchdog(account)
    if "--json" in args:
        print(json.dumps(result, ensure_ascii=False))  # noqa: T201 - 给面板插件读的 JSON
    elif result.get("text"):
        say(result["text"])
    else:
        limits = thresholds()
        say(f"{account}: 额度还够（提醒阈值：5 小时 {limits['five_hour']}%、7 天 {limits['seven_day']}%），不用换号")
    return 0
