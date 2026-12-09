"""`cca reset <号>`：用一张重置卡，清掉这个号撞到的额度窗口。

步骤：实时查一次卡（不用缓存）→ 列出卡 → 挑卡（默认服务端说的下一张）→ 现在不能用就说原因停下
→ 确认（卡用掉就回不来；`--yes` 跳过）→ 发用卡请求 → 报结果，顺手刷新额度和卡的缓存。
cca 不刷新令牌；用卡请求不自动重试，结果不明时提示拿同一个请求编号再跑一次。
"""

from __future__ import annotations

import sys
import time

from cca.account.model import require_profile
from cca.account.store import profile_kind
from cca.api.oauth_usage import _ts, fetch_oauth_usage, has_profile_scope, oauth_block, parse_resets
from cca.api.reset_claim import GRANT_ID, REQUEST_ID, claim_reset, new_request_id
from cca.api.usage import live_usage, merge_cache, read_cache, read_usage_cache
from cca.cli import merge_space_value_flags, parse_flags
from cca.config import RESET_USAGE, USAGE_WINDOWS
from cca.errors import die, say
from cca.paths import reset_cache_file, usage_cache_file
from cca.report import format_clock

_WINDOW = dict(USAGE_WINDOWS)
# 服务端说卡为什么现在不能用（unavailable_reason），照 Claude Code 的枚举翻成中文
_UNAVAILABLE = {
    "cooldown": "冷却中",
    "blocked_five_hour": "被 5 小时额度挡住",
    "blocked_seven_day": "被 7 天额度挡住",
    "blocked_opus": "被 Opus 额度挡住",
    "blocked_sonnet": "被 Sonnet 额度挡住",
    "blocked_other": "被别的额度挡住",
    "cannot_clear": "这张卡清不了现在撞到的窗口",
    "needs_limit": "还没撞到额度，这张卡要撞到才能用",
    "unavailable": "暂时不能用",
}
# 用卡请求回的 result
_RESULT = {
    "reset": "已清掉",
    "already_used": "这个请求编号已经用过卡（前一次其实成功了）",
    "not_limited": "现在没撞到额度，服务端没让用",
    "cooldown": "冷却中，服务端没让用",
    "ineligible": "这个号不能用重置卡",
    "unavailable": "服务端说现在不能用",
}


def _windows(names) -> str:
    return " + ".join(_WINDOW.get(str(n), str(n)) for n in names or []) or "-"


def _grant_line(grant: dict, mark: str) -> str:
    left, total = grant.get("resets_left"), grant.get("resets_total")
    label = str(grant.get("label") or grant.get("type") or "")
    ends = format_clock(_ts(grant.get("ends_at")))
    state = "能用" if grant.get("usable_now") else _UNAVAILABLE.get(
        str(grant.get("unavailable_reason") or ""), "现在不能用")
    if grant.get("paused"):
        state = "暂停"
    return (f"{mark} {grant.get('id')}  {label}  剩 {left}/{total} 次  到期 {ends}  "
            f"清 {_windows(grant.get('clears'))}  {state}")


def _pick(cedar: dict, grants: list, wanted: str) -> dict:
    """挑卡：写了 --grant 用它；否则用服务端说的下一张；再不然只有一张能用就用那张。"""
    if wanted:
        found = [g for g in grants if g.get("id") == wanted]
        if not found:
            die(f"这个号没有编号为 {wanted} 的卡")
        return found[0]
    found = [g for g in grants if g.get("id") == cedar.get("next_grant_id")]
    if not found:
        found = [g for g in grants if g.get("usable_now") and not g.get("paused")]
    if len(found) != 1:
        die("服务端没指定下一张卡，能用的卡不止一张；用 --grant <卡编号> 指定")
    return found[0]


def _why_not(cedar: dict, grant: dict) -> str:
    """这张卡现在不能用的原因；能用返回空串。"""
    if grant.get("paused"):
        return "这张卡暂停了"
    if int(grant.get("resets_left") or 0) <= 0:
        return "这张卡用完了"
    if grant.get("usable_now"):
        return ""
    reason = _UNAVAILABLE.get(str(grant.get("unavailable_reason") or ""), "服务端说现在不能用")
    cooldown = _ts(cedar.get("cooldown_until"))
    return f"{reason}（冷却到 {format_clock(cooldown)}）" if cooldown and cooldown > time.time() else reason


def _confirm(name: str, grant: dict) -> bool:
    if not sys.stdin.isatty():
        die("不在终端里，没法确认；确定要用卡就加 --yes")
    prompt = f"用 {name} 的卡 {grant.get('id')}（清 {_windows(grant.get('clears'))}）？卡用掉就回不来。输入 yes 确认: "
    return input(prompt).strip().lower() == "yes"


def _options(args: list) -> tuple:
    """`(号, 指定的卡编号, 请求编号, 是否跳过确认)`；写法不对直接报错。"""
    values = ("--grant", "--request-id")
    rest, flags = parse_flags(merge_space_value_flags(args, values), bool_flags=("--yes",), value_flags=values,
                              usage=RESET_USAGE)
    if rest[1:]:
        die(f"多余参数 {' '.join(rest[1:])}；用法: {RESET_USAGE}")
    name = require_profile(rest[0] if rest else None, usage=RESET_USAGE)
    wanted, request_id = str(flags.get("--grant") or ""), str(flags.get("--request-id") or "")
    if wanted and not GRANT_ID.match(wanted):
        die(f"卡编号 {wanted} 的写法不对")
    if request_id and not REQUEST_ID.match(request_id):
        die(f"请求编号 {request_id} 的写法不对")
    if profile_kind(name) == "api":
        die(f"{name} 是 API 号，没有重置卡")
    if not has_profile_scope(oauth_block(name)):
        die(f"{name} 的令牌没有 user:profile 权限，查不了重置卡；重新登录一次：cca login {name}")
    return name, wanted, request_id, bool(flags.get("--yes"))


def _live_cards(name: str) -> tuple:
    """实时查一次卡（不用缓存）：`(cedar_ember 段, 编号合规的卡)`；顺手写进 cca ls 的卡缓存。"""
    got = fetch_oauth_usage(name, with_resets=True)
    body = got["body"]
    if body is None:
        die(f"{name} 查卡失败：{got['reason']}")
    merge_cache(reset_cache_file(), {name: parse_resets(body, time.time())})
    cedar = body.get("cedar_ember")
    if not isinstance(cedar, dict):
        die(f"{name} 没有重置卡")
    if not cedar.get("eligible"):
        die(f"{name} 不能用重置卡（{cedar.get('ineligible_reason') or '服务端没说原因'}）")
    grants = [g for g in cedar.get("grants") or [] if isinstance(g, dict) and GRANT_ID.match(str(g.get("id") or ""))]
    if not grants:
        die(f"{name} 现在没有重置卡")
    return cedar, grants


def _claim(name: str, grant: dict, request_id: str) -> int:
    """发用卡请求并报结果。"""
    out = claim_reset(name, str(grant["id"]), request_id)
    if not out["sent"]:
        die(f"没发用卡请求，卡没动：{out['error']}")
    if not out["known"]:
        die(f"用卡请求发出去了，但不知道结果（{out['error']}）。不要换编号重发，用同一个请求编号再跑一次：\n"
            f"  cca reset {name} --grant={grant['id']} --request-id={request_id}")
    if out["error"]:
        die(f"服务端拒了，卡没动：{out['error']}")
    result = out["result"]
    reason = f"（{out['reason']}）" if out["reason"] and result != "reset" else ""
    say(f"结果：{_RESULT.get(result, result)}{reason}")
    if result == "reset":
        say(f"清掉了：{_windows(out['cleared'])}")
        if out["resets_left"] is not None:
            say(f"这张卡还剩 {out['resets_left']} 次")
    if result == "reset":
        _note_claim(name, grant, out)
    # 再强制刷新一次 cca ls 看到的额度和卡（同一个请求写两份缓存）；查不到（刚用完卡常撞 429）也不影响，
    # 上面已经按用卡的回复把两份缓存改对了
    live_usage([name], force=True)
    return 0 if result in ("reset", "already_used") else 1


def _note_claim(name: str, grant: dict, out: dict) -> None:
    """用卡成功后，按服务端的回复先把 cca ls 的两份缓存改对：清掉的窗口记成 0%（还没开始计时），
    用掉的那张卡扣一次。之后的实时刷新会覆盖它；刷新失败（刚用完卡常撞 429）时 cca ls 也不会还显示用卡前的数。
    """
    now = time.time()
    usage = read_usage_cache().get(name) or {}
    windows = dict(usage.get("windows") or {})
    for key in out.get("cleared") or []:
        if key in _WINDOW:
            windows[key] = {"percent": 0, "resets_at": None, "reset_passed": False}
    merge_cache(usage_cache_file(), {name: {"windows": windows, "fetched_at": now}})
    cards = read_cache(reset_cache_file()).get(name)
    if not isinstance(cards, dict):
        return
    ends, label = _ts(grant.get("ends_at")), str(grant.get("label") or "")
    left = out.get("resets_left")

    def spent(card: dict) -> dict:
        if card.get("ends_at") != ends or str(card.get("label") or "") != label:
            return card
        return {**card, "resets_left": left if left is not None else max(0, int(card.get("resets_left") or 0) - 1)}

    kept = [spent(card) for card in cards.get("cards") or []]
    merge_cache(reset_cache_file(), {name: {**cards, "cards": kept, "fetched_at": now}})


def cmd_reset(args: list) -> int:
    name, wanted, request_id, yes = _options(args)
    cedar, grants = _live_cards(name)
    grant = _pick(cedar, grants, wanted)
    say(f"{name} 的重置卡：")
    for g in grants:
        say(_grant_line(g, "→" if g is grant else " "))
    why = _why_not(cedar, grant)
    if why:
        die(f"卡 {grant.get('id')} 现在不能用：{why}")
    if not yes and not _confirm(name, grant):
        say("没用卡")
        return 1
    return _claim(name, grant, request_id or new_request_id())
