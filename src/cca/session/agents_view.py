"""cca agents 的数据层：各号的 `claude agents` 合并成一张跨号总表（只读，不碰会话）。

取数、同一会话的合并都复用 attach（candidates_checked / one_per_session / last_line / last_ask），
这里只加三件事：判断活没活着、排序与默认范围、给每行补「在干什么」和「多久前」。
"""

from __future__ import annotations

import json
import time
from contextlib import suppress

from cca.config import AGENTS_RECENT_DAYS, AGENTS_TIMEOUT
from cca.session import native
from cca.session.watchdog import hits_limit, last_assistant_in

DEAD_STATES = ("stopped", "failed", "ended")
# 要人处理的状态：排最前
ATTENTION_STATES = ("blocked", "waiting", "quota")
DAY_SECONDS = 86400
# status 字段里只是状态词的不算「在干什么」
STATE_WORDS = ("busy", "idle", "working", "blocked", "waiting", "done", "stopped", "failed", "unknown")


def is_alive(row: dict) -> bool:
    """进程还在：登记里有 pid 且没停；或状态本身就是在跑 / 等人。done 且没 pid 只是历史。"""
    state = str(row.get("state") or "")
    if state in DEAD_STATES:
        return False
    # 没有 pid 的 blocked / waiting / idle 是早就没进程的旧登记（如 4 天前的 Login expired），不算活着
    return bool(row.get("pid")) or state in native.RUNNING_STATES


def merge(rows: list) -> list:
    """同一会话在几个号上的记录合成一行。

    活着的那份为准（号 = 它现在所在的号）；都没活着的取最近的那份。
    `also_on` 记其余登记所在的号（旧号上的 stopped 之类），方便对照。
    """
    # 新的在前；都没活着时 stopped 的排后（多半是换号、误搬留下的旧登记，别拿它盖住真正挂着的那份）
    ordered = sorted(rows, key=lambda one: (one.get("state") != "stopped", one.get("started_at") or 0),
                     reverse=True)
    groups: dict = {}
    for row in ordered:
        groups.setdefault(row["session_id"] or f"{row['account']}:{row['id']}", []).append(row)
    out = []
    for group in groups.values():
        alive = [one for one in group if is_alive(one)]
        chosen = native.one_per_session(alive)[0] if alive else group[0]   # 活着的里挑最像在用的那条
        others = sorted({one["account"] for one in group if one["account"] != chosen["account"]})
        out.append({**chosen, "alive": bool(alive), "also_on": others})
    return out


MOVED_RECENT_SECONDS = 6 * 3600   # 换号后这么久内在总表里标「← 旧号」


def recent_moves(now: float | None = None) -> dict:
    """{完整会话编号: (从哪个号, 到哪个号)}：最近 MOVED_RECENT_SECONDS 内每条会话最后一次换号。

    读 cca 自己的换号记录（record_move）：搬走后源号面板里的旧条目会被清掉，登记表里已经看不出来源。
    """
    from cca.paths import moves_file  # noqa: PLC0415

    now = time.time() if now is None else now
    out: dict = {}
    with suppress(OSError):
        for line in moves_file().read_text(encoding="utf-8").splitlines():
            try:
                item = json.loads(line)
            except ValueError:
                continue
            if isinstance(item, dict) and now - float(item.get("at") or 0) <= MOVED_RECENT_SECONDS:
                out[str(item.get("session") or "")] = (str(item.get("from") or ""), str(item.get("to") or ""))
    return out


def _moved_from(row: dict, moves: dict) -> str:
    """刚换过号、而且换到的就是它现在所在的号 → 从哪个号来；否则空串。"""
    source, target = moves.get(row.get("session_id") or "", ("", ""))
    return source if source and target == row.get("account") else ""


def _active_at(row: dict, cutoff: float = 0.0) -> float:
    """最后活动：最后一次真有人说话或模型回话的时刻；找不到就用对话记录修改时间、再不行用登记的起始时间。

    修改时间比 cutoff 还早的不用细读（真正的活动只会更早），省得每条都读文件末尾。
    """
    path = native.transcript(row["session_id"]) if row.get("session_id") else None
    if path is not None:
        with suppress(OSError):
            mtime = path.stat().st_mtime
            if mtime < cutoff:
                return mtime
            return native.last_activity(row["session_id"]) or mtime
    return float(row.get("started_at") or 0)


def _priority(row: dict) -> int:
    if row["state"] in ATTENTION_STATES:
        return 0
    if row["state"] in native.RUNNING_STATES:
        return 1
    return 2


def _doing(row: dict) -> str:
    """在干什么：登记里的状态说明，没有就是它最后说的一句，再没有就是人最后交给它的话。"""
    text = row.get("status_text") or ""
    if text and text not in STATE_WORDS:
        return " ".join(text.split())
    sid = row.get("session_id") or ""
    return native.last_line(sid) or native.last_ask(sid)


def build(*, show_all: bool = False, now: float | None = None, accounts: list | None = None) -> dict:
    """总表：{"rows": [...], "failed": [取不到的号], "hidden": 默认范围外被略去的条数}。"""
    now = time.time() if now is None else now
    rows, failed = native.candidates_checked(accounts, timeout=AGENTS_TIMEOUT)
    merged = merge(rows)
    moves = recent_moves(now)
    cutoff = now - AGENTS_RECENT_DAYS * DAY_SECONDS
    for row in merged:
        row["active_at"] = _active_at(row, cutoff)
        row["moved_from"] = _moved_from(row, moves)
    shown = [row for row in merged if show_all or row["alive"] or row["active_at"] >= cutoff]
    for row in shown:
        # 撞额度：活着但停在额度错误上，要人换号，算「要处理」
        if row["alive"] and row["state"] not in native.RUNNING_STATES and row["session_id"]:
            path = native.transcript(row["session_id"])
            if hits_limit(last_assistant_in(path)):
                row["state"] = "quota"
        row["title"] = row["name"] or row["id"]
        row["doing"] = _doing(row)
    shown.sort(key=lambda one: (_priority(one), -one["active_at"]))
    return {"rows": shown, "failed": failed, "hidden": len(merged) - len(shown)}
