"""挂上 Claude Code 原生后台会话（`claude --bg`），挂到主会话的 sideagent 面板上。

和 `cca sideagent` 的常驻进程不同：这里不包着 claude 跑，后台会话由 Claude Code 自己管，
我们只做三件事：

1. 挂上（attach）：经 cca.accounts_api 找到会话在哪个号；没在跑就让号那边在原号接着跑；
   在 ~/.cca/sideagents/<名字>/ 写 state.json（kind=attached），在主会话的名单
   ~/.cca/sessions/<编号>.json 里加一条，面板照常显示。同一个会话可以被好几个主会话挂上（M 对 N）：
   文件夹只有一份、同步只有一份，各主会话的名单里各有一条。
2. 同步（sync）：主会话的 MCP 服务后台线程每 2 秒同步一次（见 backends.sync_loop；
   MCP 不在时面板兜底调 `cca sideagent bg-sync <主会话>`），按上次读到的位置
   增量读它的对话记录（~/.claude/projects/<目录>/<会话编号>.jsonl，各号共用），
   翻译成面板认得的事件和进度行；状态从原号的登记表取。
3. 发话：走原生的跨会话消息（和 sideagent 回报主会话同一个套接字协议）。

总控（主会话）退出时不停这些会话，拿掉用 detach（只从我的名单里删，最后一个主人放手才算停）。
找会话、续会话、投话都是号那边的事（cca.session.native），这里只经过 cca.accounts_api 用。
"""

from __future__ import annotations

import fcntl
import json
import os
import threading
import time
from contextlib import suppress
from pathlib import Path

from cca import accounts_api as accounts
from cca.config import (
    ATTACH_CARD_TOTAL_CHARS,
    ATTACH_CARD_TURN_CHARS,
    TAKEN_BY_ASK_CHARS,
)
from cca.dispatch import inbox, roster, sideagent, summary

# 第一次接上时只读对话记录最后这么多字节：详情页看最近的就够了
FIRST_READ_BYTES = 256_000
# 一次同步最多读这么多字节，免得一次读几十 MB
SYNC_READ_BYTES = 2_000_000
BG_PREFIX = "bg-"


def record_name(account: str, session_id: str, job_id: str = "") -> str:
    """面板里的名字：<号>#bg-<短编号>，号取 # 前面那段，和 sideagent 实例一样。"""
    return f"{account}#{BG_PREFIX}{(job_id or session_id)[:8]}"


def is_bg(name: str) -> bool:
    """是不是挂上的会话（state.json 里 kind=attached）。"""
    state = sideagent._read_state(name)  # noqa: SLF001
    return bool(state) and roster.kind_of(state) == roster.ATTACHED


CARD_CLIP = 300


def _clip(text: str, limit: int = CARD_CLIP) -> str:
    text = " ".join(str(text or "").split())
    return text if len(text) <= limit else text[:limit] + "…"


def card(session_id: str, *, account: str = "", title: str = "", state: str = "") -> str:
    """挂上时交给主会话的“卡片”：这个会话在干什么，几行字，不把整段对话塞进来。

    依次是：Claude Code 自己写的回顾（recap，只有人离开一阵再回来才有）、最近几轮问答的原话、
    对话记录的路径（要细节自己去翻）。轮数、每段字数、总字数在 config 里。
    """
    lines = [f"Attached {account}/{session_id[:8]} \"{title or 'untitled'}\"" + (f" ({state})" if state else "")]
    summary = accounts.recap(session_id)
    if summary:
        lines.append("Recap: " + _clip(summary))
    pairs = accounts.recent_rounds(session_id)
    if pairs:
        lines.append(f"Recent {len(pairs)} round(s):")
        for ask, said in pairs:
            lines.append("  Q: " + _clip(ask, ATTACH_CARD_TURN_CHARS))
            if said:
                lines.append("  A: " + _clip(said, ATTACH_CARD_TURN_CHARS))
    text = "\n".join(lines)
    if len(text) > ATTACH_CARD_TOTAL_CHARS:
        text = text[:ATTACH_CARD_TOTAL_CHARS] + "…"
    path = accounts.transcript(session_id) if session_id else None
    if path is not None:
        text += f"\nTranscript: {path}"
    return text


def _owner_title(session: str) -> str:
    """别的主会话叫什么：会话标题，没有就是短编号。"""
    return accounts.session_name(accounts.transcript(session)) or session[:8]


def _taken(owner_session: str) -> tuple[set, dict]:
    """(被我挂上的会话编号, {会话编号: [别的主人的标题或短编号]})。"""
    mine = roster.mine(owner_session) if owner_session else {}
    mine_sessions: set = set()
    mine_chain = set(roster.chain_sessions(owner_session)) if owner_session else set()
    others: dict = {}
    for name in sideagent.agent_names(include_finished=False):
        state = sideagent._read_state(name)  # noqa: SLF001
        if roster.kind_of(state) != roster.ATTACHED:
            continue
        session_id = str(state.get("session_id") or "")
        if name in mine:
            mine_sessions.add(session_id)
        for holder in roster.holders(name):
            if holder["session"] in mine_chain:
                continue
            others.setdefault(session_id, []).append(holder["session"])
    # 别的主人写成标题；标题撞了（例如“任务”和复制出来的“任务 (2)”之外真重名的）再带上它最后那句话的开头
    titles = {sid: _owner_title(sid) for sids in others.values() for sid in sids}
    seen: dict = {}
    for title in titles.values():
        seen[title] = seen.get(title, 0) + 1
    named = {sid: title if seen[title] == 1 else f"{title}（{accounts.last_ask(sid)[:TAKEN_BY_ASK_CHARS]}…）"
             for sid, title in titles.items()}
    return mine_sessions, {key: [named[sid] for sid in sids] for key, sids in others.items()}


def picker_rows(*, include_running: bool = False, owner_session: str = "") -> list:
    """挑选框用的列表：默认只列没在跑的；一个会话一行，带上标题、人最后交给它的话、被谁挂上。"""
    taken_over, taken_by = _taken(owner_session)
    # 派出的 sideagent 自己的会话不能挂上（只有一个主人），也不列；它的登记表条目会被抄到主会话那个号里，看着像普通会话
    spawned = _spawned_sessions()
    rows = []
    for row in accounts.one_per_session([one for one in accounts.candidates()
                                 if one["state"] not in ("stopped", "failed") and one["session_id"] not in spawned]):
        # 停掉的、失败的会话不列（人主动停的、早就收掉的、起不来的）
        if row["session_id"] == owner_session:
            continue                     # 自己不能挂上自己
        if not include_running and row["state"] in accounts.RUNNING_STATES:
            continue
        path = accounts.transcript(row["session_id"]) if row["session_id"] else None
        active_at = 0.0
        with suppress(OSError):
            if path is not None:
                active_at = path.stat().st_mtime   # 最后一次写对话记录：挑选框里显示“多久前”
        rows.append({**row, "title": row["name"] or accounts.session_name(path), "last": accounts.last_line(row["session_id"]),
                     "ask": accounts.last_ask(row["session_id"]),
                     "taken_over": row["session_id"] in taken_over,
                     # M 对 N：被别的会话挂上了照样能选，挑选框写“已被 X 挂上”
                     "taken_by": taken_by.get(row["session_id"], []), "active_at": active_at})
    # 最近还在用的排在上面
    rows.sort(key=lambda one: one["active_at"], reverse=True)
    return rows


def _spawned_sessions() -> set:
    """所有派出的 sideagent 自己的会话编号。"""
    out = set()
    for name in sideagent.agent_names():
        state = sideagent._read_state(name)  # noqa: SLF001
        if roster.kind_of(state) == roster.SPAWNED and state.get("session_id"):
            out.add(str(state["session_id"]))
    return out


def _spawned_owner(session_id: str) -> str:
    """这个会话是不是某个主会话派出的 sideagent（它自己的 claude 会话）；是就返回主人的标题或短编号。"""
    for name in sideagent.agent_names():
        state = sideagent._read_state(name)  # noqa: SLF001
        if roster.kind_of(state) != roster.SPAWNED or str(state.get("session_id") or "") != session_id:
            continue
        found = roster.holders(name, alive_only=False)
        owner = found[0]["session"] if found else str(state.get("owner_session") or "")
        return _owner_title(owner) if owner else name
    return ""


def attach(key: str, owner: dict, *, account: str = "") -> dict:
    """挂上一个会话；返回 {name, ...} 或 {error}。owner 是主会话的归属（owner_of，外加 account）。

    M 对 N：这个会话已经被别人挂上过（有 sideagents/<名字>/）就不重建、不覆盖，只在我的名单里加一条；
    同步只有一份，大家共用。别人派出的 sideagent 不能挂上（它只有一个主人）。
    """
    rows = accounts.candidates([account] if account else None)
    hits = accounts.find(key, rows)
    if not hits:
        row = accounts.from_transcript(key, account or owner.get("account") or sideagent._owner_account())  # noqa: SLF001
        hits = [row] if row else []
    if not hits:
        return {"error": f"Cannot find session {key}; call sideagent_attach without arguments to list attachable sessions"}
    hits, ambiguous = accounts.narrow_by_name(hits)
    if ambiguous:
        return {"error": f"{key} {ambiguous}"}
    # 同一会话在几个号上都有登记（handoff 留下的 stopped 旧登记等）：接它现在挂的那个号
    row = min(hits, key=accounts.registration_rank)
    spawner = _spawned_owner(row["session_id"])
    if spawner:
        return {"error": f"This is a sideagent started by {spawner}; it cannot be attached"}
    entry = accounts.registry_entry(row["account"], row["session_id"])
    woke = False
    if not entry:
        error = accounts.wake(row)
        if error:
            return {"error": f"{row['account']}/{row['id']} failed to resume: {error}"}
        woke = True
        entry = accounts.registry_entry(row["account"], row["session_id"])
    name = (_attached_name_for(row["session_id"])
            or record_name(row["account"], row["session_id"], str(entry.get("jobId") or row["id"])))
    path = accounts.transcript(row["session_id"])
    label = str(entry.get("name") or row["name"] or accounts.session_name(path))
    with STATE_LOCK:
        existing = sideagent._read_state(name)  # noqa: SLF001
        if existing and roster.kind_of(existing) == roster.ATTACHED:
            # 别人挂上过：不重建、不覆盖；大家都放手后停过的，接着同步（读到哪还记着）
            if existing.get("finished_at"):
                existing.pop("finished_at", None)
                sideagent._write_state(name, existing)  # noqa: SLF001
        else:
            offset = 0
            if path is not None:
                with suppress(OSError):
                    offset = max(0, path.stat().st_size - FIRST_READ_BYTES)
            sideagent._write_state(name, {  # noqa: SLF001
                # 谁用着它记在各主会话的名单里，这里不记主人
                "kind": roster.ATTACHED, "account": row["account"], "session_id": row["session_id"],
                "job_id": str(entry.get("jobId") or ""), "cwd": row["cwd"],
                "transcript": str(path or ""), "offset": offset, "label": label,
                "started": time.time(), "taken_over_at": time.time(), "notify": True,
                "code_version": sideagent.CODE_VERSION, "busy": False,
            })
    roster.add(roster.owner_fields(owner, str(owner.get("account") or "")), name, roster.ATTACHED, label=label)
    sync_one(name)
    return {"name": name, "account": row["account"], "session_id": row["session_id"],
            "label": label, "woke": woke,
            "card": card(row["session_id"], account=row["account"], title=label, state=str(row.get("state") or ""))}


def _attached_name_for(session_id: str) -> str:
    """这个会话已经有挂上记录（可能记在旧号下，例如换号重启前挂上的）：复用它，面板上不出两条。"""
    for other in sideagent.agent_names(include_finished=True):
        state = sideagent._read_state(other)  # noqa: SLF001
        if roster.kind_of(state) == roster.ATTACHED and state.get("session_id") == session_id:
            return other
    return ""


def detach(name: str, session: str) -> int:
    """放手（规则 5）：只从我的名单里删这一条；会话本身不动。返回还有几个活着的主人挂着它（-1 表示不是挂上的）。

    没有活着的主人了：删 run/、state.json 写 finished_at，其余文件留着（过了保留天数再清）。
    """
    if not is_bg(name):
        return -1
    roster.remove(session, name)
    left = len(roster.holders(name))
    if not left:
        sideagent.mark_finished(name)
    return left


# ---------------------------------------------------------------- 发话


def tell(name: str, text: str, sender: dict) -> str:
    """给挂上的会话发一句（原生跨会话消息）。返回错误，空串是成功。sender 是主会话登记条目。"""
    state = sideagent._read_state(name)  # noqa: SLF001
    entry = accounts.registry_entry(str(state.get("account") or ""), str(state.get("session_id") or ""))
    if not entry.get("messagingSocketPath"):
        return f"{name} is not running; use sideagent_send {{session: ...}} to wake and deliver"
    return accounts.deliver(entry, text, sender)


def message(key: str, text: str, sender: dict, *, account: str = "") -> dict:
    """给一条会话发一句话，**不挂上**：号那边找它在哪个号、没在跑就唤醒、投进去。

    别人派出的 sideagent 自己的会话不能这样追问（它只有一个主人）。返回 {account, session_id, label, woke}
    或 {error}。sender 是主会话的登记条目外加 account（发话人自己的号）。
    """
    found = accounts.find_session(key, account=account, fallback=str(sender.get("account") or ""))
    if found["error"]:
        return {"error": found["error"]}
    spawner = _spawned_owner(found["hits"][0]["session_id"])
    if spawner:
        return {"error": f"This is a sideagent started by {spawner}; only its owner can follow up"}
    return accounts.wake_and_deliver(found["hits"], text, sender, account=account)


# ---------------------------------------------------------------- 对话记录 → 面板事件


def events_of(item: dict, *, parent: str = "") -> tuple[list, list]:
    """对话记录的一行 → (面板事件, 进度行)。

    主对话记录里的子代理行（isSidechain）跳过：子代理有自己的记录文件，由 _sync_subagents
    带着 parent（派它的 Agent 工具调用编号）单独读，面板据此画成底部那几行、能点进去。
    """
    if not isinstance(item, dict) or (item.get("isSidechain") and not parent):
        return [], []
    if parent:
        found, _notes = events_of({**item, "isSidechain": False})
        # 子代理收到的交办就是 Agent 工具的输入，详情页已经有了；进度行只留主对话的
        return [{**event, "parent": parent} for event in found if event["kind"] != "task"], []
    kind = item.get("type")
    message = item.get("message") or {}
    if kind == "user":
        return _user_events(item, message)
    if kind == "assistant":
        return _assistant_events(message)
    return [], []


def _user_events(item: dict, message: dict) -> tuple[list, list]:
    origin = item.get("origin") or {}
    if isinstance(origin, dict) and origin.get("kind") == "peer":
        text = str(origin.get("body") or "")
        who = str(origin.get("name") or "")
        return [{"kind": "task", "text": text[:4000], "from": who}], [f"TASK {text[:200]}"]
    content = message.get("content")
    if isinstance(content, str):
        if item.get("isMeta") or content.startswith("<"):
            return [], []
        return [{"kind": "task", "text": content[:4000]}], [f"TASK {content[:200]}"]
    events = []
    for block in content or []:
        if not isinstance(block, dict):
            continue
        if block.get("type") == "tool_result":
            events.append({"kind": "tool_result", "text": sideagent._tool_output(block)[:4000],  # noqa: SLF001
                           "id": block.get("tool_use_id") or "", "error": bool(block.get("is_error"))})
        elif block.get("type") == "text" and not item.get("isMeta"):
            text = str(block.get("text") or "")
            if text and not text.startswith("<"):
                events.append({"kind": "task", "text": text[:4000]})
    return events, []


def _assistant_events(message: dict) -> tuple[list, list]:
    events, notes = [], []
    for block in message.get("content") or []:
        if not isinstance(block, dict):
            continue
        kind = block.get("type")
        if kind == "thinking":
            thought = str(block.get("thinking") or "").strip()
            if thought:
                events.append({"kind": "think", "text": thought[:4000]})
        elif kind == "tool_use":
            name = str(block.get("name") or "?")
            summary = sideagent._tool_summary(block.get("input"))  # noqa: SLF001
            events.append({"kind": "tool", "name": name, "id": block.get("id") or "",
                           "input": sideagent._clip_input(block.get("input")), "summary": summary})  # noqa: SLF001
            notes.append(f"TOOL {name}" + (f" · {summary}" if summary else ""))
        elif kind == "text":
            text = str(block.get("text") or "").strip()
            if text:
                events.append({"kind": "say", "text": text[:4000]})
                notes.append("SAY " + " ".join(text.split())[:160])
    return events, notes


def usage_of(message: dict) -> tuple[int, int]:
    """(这次调用的输入含缓存, 输出)；和子代理那一行同一个口径。"""
    usage = message.get("usage") or {}
    return sideagent.usage_in(usage), int(usage.get("output_tokens") or 0)


# ---------------------------------------------------------------- 同步


def _read_new(path: Path, offset: int) -> tuple[list, int]:
    """从 offset 读到最后一个完整的行；返回 (行, 新 offset)。文件变短了就从头读。"""
    try:
        size = path.stat().st_size
    except OSError:
        return [], offset
    if size < offset:
        offset = 0
    if size == offset:
        return [], offset
    with path.open("rb") as handle:
        handle.seek(offset)
        chunk = handle.read(min(size - offset, SYNC_READ_BYTES))
    end = chunk.rfind(b"\n")
    if end < 0:
        return [], offset
    body = chunk[: end + 1]
    lines = body.decode("utf-8", errors="replace").splitlines()
    if offset > 0 and not _at_line_start(path, offset):
        lines = lines[1:]
    return lines, offset + len(body)


def _at_line_start(path: Path, offset: int) -> bool:
    with suppress(OSError), path.open("rb") as handle:
        handle.seek(offset - 1)
        return handle.read(1) == b"\n"
    return True


def _scan(lines: list, state: dict) -> tuple[list, list, dict]:
    """新读到的几行 → (事件, 进度行, 词元和模型)。"""
    events, notes = [], []
    acc = {"tokens_in": int(state.get("tokens_in") or 0), "tokens_out": int(state.get("tokens_out") or 0),
           "latest_in": int(state.get("latest_in") or 0), "acted": bool(state.get("acted")),
           "model": str(state.get("model") or "")}
    if acc["model"].startswith("<"):
        acc["model"] = ""  # 老记录里存过 <synthetic>，丢掉
    for line in lines:
        try:
            item = json.loads(line)
        except ValueError:
            continue
        found, noted = events_of(item)
        events += found
        notes += noted
        if item.get("type") == "assistant" and not item.get("isSidechain"):
            message = item.get("message") or {}
            used_in, used_out = usage_of(message)
            acc["latest_in"] = used_in or acc["latest_in"]
            acc["tokens_out"] += used_out
            acc["tokens_in"] = max(acc["tokens_in"], used_in)
            # 打断、出错时 Claude Code 写的是合成消息（model 为 <synthetic>），不是真用的模型
            model = str(message.get("model") or "")
            if model and not model.startswith("<"):
                acc["model"] = model
            acc["acted"] = acc["acted"] or any(f["kind"] in ("say", "tool") for f in found)
        if any(f["kind"] == "task" for f in found):
            acc["acted"] = False
    return events, notes, acc


def _post_turn_end(name: str, state: dict, event: dict, offset: int) -> None:
    """挂上的会话一轮结束：给每个挂着它的主会话的收件箱存一条通知（面板来取）。

    键用读到的位置：同一轮结束不管同步几次，都只有一条。
    """
    title = str(state.get("label") or state.get("title") or name)
    usage = {"tokens": int(event.get("token_count") or 0), "tool_uses": 0,
             "duration_ms": int(float(event.get("seconds") or 0) * 1000)}
    text = inbox.notification_text(name, title, status="completed", text=str(event.get("text") or ""),
                                   usage=usage)
    for holder in roster.holders(name):
        session = str(holder.get("session") or "")
        if session:
            # 面板看到收件箱里有文件就来取
            inbox.post(session, {"key": inbox.key_of(name, f"turn-{offset}"), "name": name,
                                 "job": f"turn-{offset}", "status": "completed", "text": text, "instance_name": name})


def _turn_end(state: dict, events: list, now: float) -> tuple[dict, str]:
    """忙 → 闲：补一条结果（最后一句话），面板据此显示“完成”并叫醒主会话。"""
    last = next((e for e in reversed(events) if e["kind"] == "say" and not e.get("parent")), None) \
        or state.get("last_say") or {}
    text = str(last.get("text") or "") if isinstance(last, dict) else ""
    event = {"kind": "result", "text": text[:4000],
             "token_count": int(state.get("latest_in") or 0) + int(state.get("tokens_out") or 0),
             "seconds": round(now - float(state.get("turn_started") or now), 1), "at": round(now, 1)}
    return event, "RESULT " + " ".join(text.split())[:200]


def subagent_dir(transcript: Path) -> Path:
    """原生会话的子代理记录：<会话编号>.jsonl 旁边的 <会话编号>/subagents/agent-<编号>.jsonl。"""
    return transcript.with_suffix("") / "subagents"


def _sync_subagents(transcript: Path | None, state: dict) -> list:
    """增量读每个子代理的记录，翻成带 parent 的事件；读到哪记在 state["sub_offsets"]。"""
    if transcript is None:
        return []
    folder = subagent_dir(transcript)
    if not folder.is_dir():
        return []
    offsets = dict(state.get("sub_offsets") or {})
    events = []
    for path in sorted(folder.glob("agent-*.jsonl")):
        agent = path.stem.removeprefix("agent-")
        try:
            meta = json.loads(path.with_suffix(".meta.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            meta = {}
        parent = str(meta.get("toolUseId") or "")
        if not parent:
            continue
        # 头一次看到的子代理从头读（子代理记录都不大）
        lines, offset = _read_new(path, int(offsets.get(agent) or 0))
        offsets[agent] = offset
        for line in lines:
            with suppress(ValueError):
                events += events_of(json.loads(line), parent=parent)[0]
    state["sub_offsets"] = offsets
    return events


def _append(path: Path, lines: list) -> None:
    if lines:
        with suppress(OSError), path.open("a", encoding="utf-8") as handle:
            handle.write("\n".join(lines) + "\n")


# 同步线程和写进度短语的线程都会改状态文件：同一进程里串起来，免得互相盖掉
STATE_LOCK = threading.RLock()


def _first_pending(name: str) -> dict | None:
    from cca.dispatch import permission  # noqa: PLC0415

    rows = permission.pending(name)
    if not rows:
        return None
    row = rows[0]
    return {key: row.get(key) for key in ("id", "tool", "summary", "input", "created")} | {"count": len(rows)}


def sync_one(name: str) -> dict:
    """把一个挂上的会话同步一次：新事件写进 events.jsonl/progress，状态写进 state.json。

    好几个主会话挂上同一个时，各自的 MCP 后台线程都会来同步：同一时刻只让一个做（跨进程文件锁），
    别的直接拿现在的状态走，事件不会写两遍。
    """
    with STATE_LOCK:
        lock = sideagent._lock_path(name)  # noqa: SLF001
        if not lock.parent.is_dir():
            return {}
        with lock.open("a") as handle:
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                return sideagent._read_state(name)  # noqa: SLF001
            return _sync_one(name)


def _sync_one(name: str) -> dict:
    state = sideagent._read_state(name)  # noqa: SLF001
    if not state or roster.kind_of(state) != roster.ATTACHED or state.get("finished_at"):
        return state if state.get("finished_at") else {}
    entry = accounts.registry_entry(str(state.get("account") or ""), str(state.get("session_id") or ""))
    status = str(entry.get("status") or "")
    path = Path(state["transcript"]) if state.get("transcript") else accounts.transcript(str(state.get("session_id")))
    lines, offset = _read_new(path, int(state.get("offset") or 0)) if path else ([], 0)
    now = time.time()
    events, notes, acc = _scan(lines, state)
    events += _sync_subagents(path, state)
    busy = status in ("busy", "waiting")
    was_busy = bool(state.get("busy"))
    if busy and not was_busy:
        state["turn_started"] = now
    state.update(acc)
    if was_busy and not busy:
        event, note = _turn_end(state, events, now)
        events.append(event)
        notes.append(note)
        _post_turn_end(name, state, event, offset)
    started = float(state.get("turn_started") or state.get("started") or now)
    sideagent.append_events(name, [{**e, "t": round(now - started, 1)} for e in events])
    _append(sideagent._progress_path(name), notes)  # noqa: SLF001
    says = [e for e in events if e["kind"] == "say" and not e.get("parent")]
    if says:
        state["last_say"] = says[-1]
    if entry.get("account") and entry["account"] != state.get("account"):
        # 会话换了号重新拉起来：面板跟到新号上（名字、进程号也在下面跟着换）
        state["account"] = entry["account"]
    state.update({
        "offset": offset, "busy": busy, "status": status or "ended",
        "waiting_for": str(entry.get("waitingFor") or "") if status == "waiting" else "",
        "pid": int(entry.get("pid") or 0), "label": str(entry.get("name") or state.get("label") or ""),
        "token_count": acc["latest_in"] + acc["tokens_out"],
        "code_version": sideagent.CODE_VERSION, "last_activity": now, "kind": roster.ATTACHED,
        # 钩子转来的“请确认”：面板据此画“允许/拒绝”。没有就是 None（等原生确认框的仍看 status=waiting）
        "permission": _first_pending(name),
    })
    sideagent._write_state(name, state)  # noqa: SLF001
    return state


# ---------------------------------------------------------------- 进度短语


_summarizing: set = set()


def summary_due(state: dict, now: float) -> bool:
    """在忙、离上一句超过 SUMMARY_INTERVAL（默认 30 秒）就该写一句了。"""
    return bool(state.get("busy")) and now - float(state.get("summary_at") or 0) >= sideagent.SUMMARY_INTERVAL


def summarize_later(name: str, runner=None) -> bool:
    """另起一条线程写一句进度短语（要调小模型，几秒）；同一个会话同时只跑一条。"""
    if name in _summarizing:
        return False
    _summarizing.add(name)

    def run() -> None:
        try:
            summarize_once(name, runner)
        finally:
            _summarizing.discard(name)
    threading.Thread(target=run, daemon=True, name=f"summary-{name}").start()
    return True


def summarize_once(name: str, runner=None) -> str:
    """照常驻 sideagent 的做法写一句进度短语（小模型用原会话那个号配置的）；返回结果，测试用。"""
    state = sideagent._read_state(name)  # noqa: SLF001
    if not state.get("busy"):
        return "skip idle"
    account = str(state.get("account") or "")
    folder = accounts.config_dir(account)
    model = summary.configured_model(folder) if folder is not None else ""
    if not model:
        return "skip off"
    cwd = str(state.get("cwd") or "")
    events = [event for event in sideagent._tail_events(name, limit=200, tail_bytes=400_000)  # noqa: SLF001
              if not event.get("parent")]
    notes = summary.build_notes(events, cwd)
    if not notes:
        return "skip empty"
    turn = state.get("turn_started")
    env, _reason = accounts.summary_env(account)
    if not env:
        return "skip unavailable"
    env["CLAUDE_CONFIG_DIR"] = str(folder)
    reply = (runner or summary.run_model)(model, summary.user_prompt(notes, str(state.get("summary") or "")),
                                         env, cwd if cwd and Path(cwd).is_dir() else str(Path.home()))
    with STATE_LOCK:
        state = sideagent._read_state(name)  # noqa: SLF001
        if state.get("turn_started") != turn or not state.get("busy"):
            return "drop stale"
        label = summary.accept(str(reply.get("text") or "")) if reply.get("ok") else None
        if label is None:
            state.update(summary_at=time.time(), summary_error=str(reply.get("error") or "unusable")[:200])
            sideagent._write_state(name, state)  # noqa: SLF001
            return "fail"
        state.update(summary=label, summary_at=time.time(), summary_model=model, summary_error="")
        sideagent._write_state(name, state)  # noqa: SLF001
    _append(sideagent._progress_path(name), [f"SUMMARY {label}"])  # noqa: SLF001
    return "ok"

