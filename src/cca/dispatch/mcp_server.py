"""MCP 服务：让主对话像喊子代理一样指挥另一个号。

主对话加载这个服务后，直接调工具即可，不用记命令：

    sideagent_send      号名 = 派新活（新实例，干完退出）；实例全名 = 追问那一个；返回任务编号
    sideagent_result    取结果：最相关的一条，或按任务编号取那一条
    sideagent_interrupt 只打断手上这一轮，进程留着，接着能发
    sideagent_status    看sideagent在不在跑、在干什么、用了多少词元、是不是旧版本
    sideagent_stop      停掉sideagent

底层就是 `cca sideagent` 的常驻进程（claude 官方 stream-json 模式），MCP 只是
一个转接层：同一份会话、同一个上下文。

注册（写进当前号的配置，重启会话后生效；`cca new`/`cca add` 建号时会自动注册）：

    cca mcp install            # 当前号
    cca mcp install --all      # 所有号
    cca mcp install --profile 003

手动启动（claude 会替你拉起，一般不用手跑）：

    cca mcp serve
"""

from __future__ import annotations

import faulthandler
import io
import json
import os
import shutil
import signal
import sys
import threading
import uuid
from contextlib import redirect_stderr
from typing import TYPE_CHECKING

from cca import accounts_api as accounts
from cca.dispatch import attach, backends, inbox, jobs, plugin, sideagent
from cca.errors import die, say
from cca.paths import mcp_stack_file

if TYPE_CHECKING:
    from pathlib import Path

PROTOCOL_VERSION = "2024-11-05"
SERVER_NAME = "sideagents"
SERVER_VERSION = "0.1.0"
SERVER_KEY = "sideagents"

TOOLS = [
    {
        "name": "sideagent_send",
        "description": (
            "Delegate work, follow up, or message another session:\n"
            "1. account with only an account name (e.g. ds) = start a new instance with fresh context. "
            "It will not be queued into another running instance on that account; it exits automatically when done (like Agent).\n"
            "2. account with a full instance name (e.g. ds#ff2832, returned when started) = follow up with that instance "
            "(like SendMessage): if running, deliver according to mode; if exited, resume its session record with context intact "
            "and a new job id. Missing records return an error. Use sideagent_result with the returned job id.\n"
            "3. session with another session's id prefix or title = send it a message (no account needed): cca finds which account "
            "currently holds it, wakes it if not running, and delivers via native cross-session messaging; its reply returns here. "
            "It is not attached and does not enter the panel. Use this when native SendMessage cannot reach it "
            "(not reachable / not in ListAgents); do not say it is offline or wait for it to come online."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "account": {"type": "string",
                            "description": "Account name (e.g. ds, 002) = start new work; full instance name (e.g. ds#ff2832) = follow up; "
                                           "with session = only look on that account and wake it there"},
                "session": {"type": "string",
                            "description": "Message another session: its id prefix, full id, or title"},
                "name": {"type": "string",
                         "description": "Optional display name in the band (like a subagent name); defaults to the account name"},
                "description": {"type": "string",
                                "description": "Optional 3-5 words describing the task (like Agent description); shown in the band before a progress label appears and used for report summaries"},
                "model": {"type": "string",
                          "description": "Optional model for this instance (e.g. sonnet, opus, haiku; resolved by the account config); only used when starting new work, follow-ups keep the original"},
                "readonly": {"type": "boolean",
                             "description": ("Optional read-only instance (for reviews/verification/research). It may read files, search, and run read-only shell commands "
                                             "(git show/log/diff, grep, rg, ls, cat, etc.); writes and other commands are rejected immediately without waiting for approval. "
                                             "Only used when starting new work, follow-ups keep the original")},
                "message": {"type": "string", "description": "The message/task to send"},
                "timeout_seconds": {"type": "number", "description": "Max wait seconds when background=false, default 600; background jobs are unbounded"},
                "background": {"type": "boolean",
                               "description": "Default true: return immediately and report automatically when done; pass false explicitly to wait in place"},
                "include_context": {"type": "boolean",
                                    "description": "Include a short excerpt of the main session's recent conversation; recommended on the first delegation"},
                "context": {"type": "string",
                            "description": "Session to continue from: session id or auto (current session), i.e. the original conversation subagents cannot see"},
                "keep": {"type": "boolean",
                         "description": "Explicit option: stay alive after finishing (idle up to 30 minutes); default exits after finishing like a subagent"},
                "notify": {"type": "boolean",
                           "description": "Whether to report automatically when a background job finishes: default true; false only writes the result file for polling"},
                "mode": {"type": "string", "enum": ["interject", "queue"],
                         "description": ("How to deliver to a busy instance, like SendMessage: "
                                         "interject (default) delivers after its next tool call; if it finishes first, resumes with this message and reports again. "
                                         "queue waits until this turn finishes and starts another turn. Both behave the same when idle")},
            },
            "required": ["message"],
        },
    },
    {
        "name": "sideagent_result",
        "description": (
            "Fetch the result of a background job on an account: running means still running; finished includes the reply text; "
            "interrupted means interrupted; stopped means stopped; merged means an interjection, with the reply in merged_into. "
            "Given job_id returns that exact job; otherwise picks the most relevant one (running > finished with content > others). "
            "account may be an account name or a full instance name (e.g. ds#ab12cd)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {"account": {"type": "string"},
                           "job_id": {"type": "string",
                                      "description": "Job id returned by sideagent_send"}},
            "required": ["account"],
        },
    },
    {
        "name": "sideagent_interrupt",
        "description": ("Interrupt the current turn of a sideagent (like Esc). The process stays alive with context; "
                        "queued messages continue next. Use sideagent_stop to stop it entirely."),
        "inputSchema": {
            "type": "object",
            "properties": {"account": {"type": "string",
                                       "description": "Account name or full instance name (e.g. ds#ab12cd)"}},
            "required": ["account"],
        },
    },
    {
        "name": "sideagent_status",
        "description": (
            "Show whether a sideagent on an account is running, its session id, and idle time. "
            "Only lists jobs owned by this session: an account name lists this session's jobs on that account (including ds#id); "
            "no account lists all jobs started by this session. "
            "Other accounts and finished sessions are not shown here; not seeing one does not mean it is gone. "
            "To message it use sideagent_send {session: <id or title>}, which finds the account and wakes it."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {"account": {"type": "string"}},
        },
    },
    {
        "name": "sideagent_attach",
        "description": (
            "Attach a native Claude Code session (background or another session) to this session's sideagent panel, "
            "on this account or another. Without session = list attachable sessions on this machine (id, account, cwd, title, state). "
            "With session (prefix, full id, or name) = attach: if not running, resume it on its original account with "
            "claude --bg --resume (background sessions keep their id and settings; ordinary sessions use full auto-approval), "
            "return the attached name; its progress and completion notices will be sent to this session and shown in the panel. "
            "To just send one message without attaching use sideagent_send {session: ...} (finds account, wakes, delivers). "
            "It is not stopped when this session exits; use sideagent_detach to remove it from the panel."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "session": {"type": "string", "description": "Session id prefix, full id, or name; omit to list attachable sessions"},
                "account": {"type": "string", "description": "Optional: only search on this account (default all accounts)"},
            },
        },
    },
    {
        "name": "sideagent_detach",
        "description": "Remove a session attached via sideagent_attach from this session's panel; the session itself keeps running.",
        "inputSchema": {
            "type": "object",
            "properties": {"name": {"type": "string", "description": "Name returned by sideagent_attach"}},
            "required": ["name"],
        },
    },
    {
        "name": "sideagent_accounts",
        "description": (
            "List accounts on this machine that can take work (without spawning processes): account name, kind "
            "(claude subscription / api plan / api pay-as-you-go / acp subscription such as agy), model family "
            "(Claude, DeepSeek, GPT, Gemini, etc.) and model name, plan account 5-hour and 7-day usage percentages, "
            "whether quota is full, and how many jobs are running. Account names vary; check before delegating and do not "
            "copy example names. Use this list's name as sideagent_send account. "
            "Order is the recommended order: usable plan accounts (claude subscription + api plan) first, sorted by "
            "reset-card/weekly reset time earliest, priority 1 first (quota about to reset should be used); then acp subscriptions "
            "(agy can only be a sideagent); api pay-as-you-go spends real money and is last; unusable accounts last."
        ),
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "sideagent_stop",
        "description": "Stop the sideagent process on an account.",
        "inputSchema": {
            "type": "object",
            "properties": {"account": {"type": "string"}},
            "required": ["account"],
        },
    },
]


# ---------------------------------------------------------------- 实例模式
# When the ACP backend hands this service to an ACP agent (agy), it sets CCA_INSTANCE=<instance>:
# then only one tool is exposed, for the sideagent to message its parent session mid-task
# (Claude instances use native SendMessage for the same purpose).

INSTANCE_ENV = "CCA_INSTANCE"
INSTANCE_TOOLS = [{
    "name": "sideagent_send",
    "description": (
        "Send a message to the main session that delegated this task: progress updates or questions "
        "(blocked and need a decision, found something that changes the plan, long-task milestones). "
        "The final answer of this turn is returned automatically; do not use this for it. "
        "Make the first line clear about what this is; keep messages short."
    ),
    "inputSchema": {"type": "object",
                    "properties": {"message": {"type": "string", "description": "Message to send to the main session"}},
                    "required": ["message"]},
}]

def _instance() -> str:
    return os.environ.get(INSTANCE_ENV) or ""


def _tool_report(arguments: dict) -> str:
    """实例模式的 sideagent_send：存进主会话的收件箱，再推到它的消息套接字；推不到面板会来取。"""
    name = _instance()
    text = str(arguments.get("message") or "").strip()
    if not text:
        return "message is required"
    state = sideagent._read_state(name)  # noqa: SLF001
    owner = {"pid": state.get("owner_pid"), "proc_start": state.get("owner_proc_start"),
             "session": state.get("owner_session")}
    entry = sideagent.resolve_owner(sideagent._caller_sessions(), owner) if owner["session"] else {}  # noqa: SLF001
    session = str(entry.get("sessionId") or owner["session"] or "")
    if not session:
        return "Cannot determine which main session sent you; unable to send."
    job = f"msg-{uuid.uuid4().hex[:8]}"
    body = (f'<sideagent-message from="{name}">\n{text}\n</sideagent-message>\n'
            f'(Sent mid-task by sideagent {name}; reply with sideagent_send {{account: "{name}", message: ...}})')
    path = inbox.post(session, {"key": inbox.key_of(name, job), "name": name, "job": job, "status": "message",
                                "text": body, "sender": "", "instance_name": name,
                                "caller_agent": str(state.get("caller_agent") or "")})
    if path is None:
        return "Not stored (the same message is already in the inbox)."
    if inbox.push(path, str(entry.get("messagingSocketPath") or "")):
        return "Delivered to the main session."
    return "Main session is unreachable right now; stored in its inbox for the panel to pick up."


INSTANCE_HANDLERS = {"sideagent_send": _tool_report}


def cmd_mcp(args: list) -> int:
    action = args[0] if args else "serve"
    if action in ("-h", "--help"):
        say(__doc__ or "cca mcp serve | install [--profile 号 | --all]")
        return 0
    if action == "serve":
        return serve()
    if action == "install":
        return _install(args[1:])
    return die(f"不认识的用法: {action}（可用 serve / install）")


def serve() -> int:
    """按 MCP 的 stdio 协议收请求、回响应。一行一条 JSON。

    **stdout 只留给协议**：cca 自己的提示（`say`）会 print 到 stdout，直接混进来会
    把 JSON-RPC 流弄坏，所以处理期间把 sys.stdout 指到 stderr。

    **工具调用各开一条线程**：派活常常要等sideagent跑几十秒，串行会让后面的调用
    干等着；同时发几个就同时跑几个，回包用一个锁排队写。
    """

    protocol_out = sys.stdout
    sys.stdout = sys.stderr
    _register_stack_dump()
    write_lock = threading.Lock()

    def reply(response) -> None:
        if response is None:
            return
        with write_lock:
            protocol_out.write(json.dumps(response, ensure_ascii=False) + "\n")
            protocol_out.flush()

    # 本会话挂上的原生会话：后台线程定时同步进面板读的文件，面板就不用每次刷新起进程
    stop_sync = threading.Event()
    if not _instance():
        threading.Thread(target=backends.sync_loop, args=(stop_sync, jobs.my_session),
                         daemon=True, name="sideagent-sync").start()
    workers: set = set()
    workers_lock = threading.Lock()

    def run_tool(req) -> None:
        try:
            reply(handle(req))
        finally:
            with workers_lock:
                workers.discard(threading.current_thread())

    for line in sys.stdin:
        if not line.strip():
            continue
        try:
            request = json.loads(line)
        except ValueError:
            continue
        if request.get("method") == "tools/call":
            worker = threading.Thread(target=run_tool, args=(request,), daemon=True)
            with workers_lock:
                workers.add(worker)
            worker.start()
        else:
            reply(handle(request))
    while True:
        with workers_lock:
            pending = list(workers)
        if not pending:
            break
        for worker in pending:
            worker.join()
    stop_sync.set()
    return 0


def _register_stack_dump() -> None:
    """`kill -USR1 <服务进程号>` 时把所有线程当前停在哪一行追加到 ~/.cca/mcp-stacks/<进程号>.txt。

    派活偶尔卡住、又附加不到进程读线程栈时用。文件一直开着，faulthandler 在信号里直接写它的 fd。
    """
    path = mcp_stack_file(os.getpid())
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        handle = path.open("a", encoding="utf-8")  # 进程活多久就开多久
        faulthandler.register(signal.SIGUSR1, file=handle, all_threads=True)
    except (OSError, AttributeError, ValueError):
        return
    _STACK_FILES.append(handle)


_STACK_FILES: list = []   # 留住文件对象，免得被回收后 fd 关掉


def handle(request: dict) -> dict | None:
    method = str(request.get("method") or "")
    request_id = request.get("id")
    if request_id is None:
        return None                      # 通知，不回复
    if method == "initialize":
        result = {"protocolVersion": PROTOCOL_VERSION,
                  "capabilities": {"tools": {}},
                  "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION}}
        return _ok(request_id, result)
    if method == "ping":
        return _ok(request_id, {})
    if method == "tools/list":
        return _ok(request_id, {"tools": INSTANCE_TOOLS if _instance() else TOOLS})
    if method == "tools/call":
        return _call(request_id, request.get("params") or {})
    return _error(request_id, -32601, f"Unsupported method: {method}")


def _call(request_id, params: dict) -> dict:
    name = str(params.get("name") or "")
    arguments = params.get("arguments") or {}
    # cca 的 die() 把原因写到 stderr；收起来回给模型，别只说“详情见 stderr”
    complaints = io.StringIO()
    try:
        with redirect_stderr(complaints):
            text = (INSTANCE_HANDLERS if _instance() else TOOL_HANDLERS)[name](_named_by_label(name, arguments))
    except KeyError:
        return _error(request_id, -32602, f"Unknown tool: {name}")
    except SystemExit:
        reason = complaints.getvalue().strip() or "cca refused to run"
        return _content(request_id, reason, is_error=True)
    except sideagent.SideagentError as exc:
        return _content(request_id, str(exc), is_error=True)
    except Exception as exc:  # noqa: BLE001 - MCP 层兜住，别把会话带崩
        return _content(request_id, f"{type(exc).__name__}: {exc}", is_error=True)
    return _content(request_id, text)


# 这几个工具的 name / account 可以写面板上看到的名字（例如 ham-fa），不只是记录名（005#bg-13ca09b7）
_NAME_ARGS = {"sideagent_detach": "name", "sideagent_stop": "account", "sideagent_status": "account",
              "sideagent_result": "account", "sideagent_interrupt": "account", "sideagent_send": "account"}


def _named_by_label(tool: str, arguments: dict) -> dict:
    """面板名字换成记录名：只在本会话名单里找，且只有一条对上才换；别的原样返回。"""
    key = _NAME_ARGS.get(tool)
    value = str(arguments.get(key) or "").strip() if key else ""
    if not value or "#" in value or sideagent.agent_exists(value):
        return arguments
    mine = jobs.my_roster()
    hits = [name for name, entry in mine.items()
            if value in (str(entry.get("label") or ""), str(sideagent._read_state(name).get("label") or ""))]  # noqa: SLF001
    return {**arguments, key: hits[0]} if len(hits) == 1 else arguments


def _owned(name: str, mine: dict | None = None) -> bool:
    """这个 sideagent 是不是本会话用着的（派出的或挂上的）；规则见 jobs.owns。"""
    return jobs.owns(name, mine)


def _instances(account: str) -> list:
    """本会话在这个号下还没停的 sideagent 名字：长驻的 <号>，加临时的 <号>#哈希。

    归属看本会话的名单（见 _owned）；号名只用来缩小范围。
    """
    if "#" in account:
        return [account] if _owned(account) else []
    mine = jobs.my_roster()
    return [name for name in sideagent.agent_names(include_finished=False, account=account)
            if _owned(name, mine)]


def _queue_note(info: dict) -> str:
    """它正忙时说明这条是排队等，不是打断当前这轮。"""
    if not info.get("busy"):
        return ""
    ahead = int(info.get("queued") or 0) + 1
    return f" (busy; {ahead} message(s) ahead, processed in order)"


def _send_reply(name: str, job: str, info: dict, *, interject: bool, new: bool,  # noqa: PLR0913
                resumed: bool) -> str:
    """回话照子代理：派新活照 Agent 的后台回话；追问照 SendMessage 的回话。"""
    look = f'Check now with sideagent_result {{account: "{name}", job_id: "{job}"}}.'
    if new:
        return (f"{name}: started in the background, job id {job}. It reports automatically (task-notification) when done; do not poll; {look}\n"
                f'To follow up, use sideagent_send {{account: "{name}", message: ...}}.')
    if resumed:
        return f"{name}: resuming its session record (context intact), job id {job}; it will report when done. {look}"
    if info.get("busy") and interject:
        return (f"{name}: message queued and will be delivered after its next tool call (job id {job}). "
                "If it finishes first it will resume with this message and report again; wait for that report, do not resend.")
    if info.get("busy"):
        return (f"{name}: it is busy; this message is queued and will start a separate turn after the current one finishes{_queue_note(info)}, "
                f"job id {job}; it will report when done. {look}")
    return f"{name}: it is idle and will start shortly, job id {job}; it will report when done. {look}"


def _interject_note(info: dict) -> str:
    """插话时说清楚：忙就并进这一轮，闲就当新的一轮。"""
    if info.get("busy"):
        return "(Interjection: delivered into its current turn; visible after its next tool call.)"
    return "(It is idle; interjection starts a new turn.)"


def _running_instances(account: str) -> list:
    return [name for name in _instances(account) if sideagent.running(name)]


def _route(account: str, context: str = "", label: str = "", *, description: str = "",  # noqa: PLR0913
           model: str = "", caller_agent: str = "", readonly: bool = False) -> tuple:
    """这句话交给哪个 sideagent：返回（实例名，是不是新起的，要告诉派活人的一句说明，例如换了号）。

    号名（ds）= 派新活：一律新开实例，上下文从零开始（像 Agent）。
    实例全名（ds#ff2832）= 追问：在跑就交给它；已经退出就用它的会话记录接着开（像 SendMessage）。
    """
    if "#" not in account:
        stopped = accounts.stopped_reason(account)
        if stopped:
            message = f"{account} is disabled ({stopped}): choose another account; use sideagent_accounts to see usable accounts"
            raise sideagent.SideagentError(message)
        name, started = sideagent.prepare(account, context=context, label=label, description=description,
                                          model=model, caller_agent=caller_agent, readonly=readonly)
        return name, started, ""
    if not _owned(account):
        message = f"{account} was not started by this session; cannot see or message it"
        raise sideagent.SideagentError(message)
    if sideagent.running(account):
        return account, False, ""
    return _revive(account)


def _revive(name: str) -> tuple:
    """已经退出的实例：用它的 claude 会话记录接着开，上下文还在。返回（接着开的实例名，是不是新起的，说明）。

    原号能用就在原号、用原名字；原号看着用不了就按通用排序换一个能用的号（套餐号优先，按量 key 号最后；
    新名字），对话记录照样接上。跨号时原实例的模型 slug 可能在新号的端点上不存在：只保留 opus/sonnet/haiku/fable
    这类按号配置解析的别名，其它自定义模型名丢掉，让新号用自己的默认模型。
    没有能换的号时仍在原号上试（“用不了”可能是旧额度数据，试一下起不来会照常报错），说明里写清；
    原号被 `cca set off` 停用了就不试。
    """
    from cca.config import MODEL_ALIAS_FLAGS  # noqa: PLC0415

    record = _read_job_exact(name)
    session = str(record.get("session_id") or "")
    if not session:
        msg = (f"{name}: cannot find its session record to resume (started by an older version or context fork without a stored session). "
               "To start new work, pass only the account name")
        raise sideagent.SideagentError(msg)
    if not sideagent.transcript_exists(name, session):
        msg = f"{name}: session record {session} was not found on account {sideagent.account_of(name)}; cannot resume"
        raise sideagent.SideagentError(msg)
    account = sideagent.account_of(name)
    # 原号起不了会话（额度用满、没登录）就换号接着开，规则和 watchdog 换号同一条。11-20 algo-design 的
    # b007#9f7501 撞了 5 小时额度，追问两次都在 b007 上接着开、都失败，只好另派一个，上下文全丢
    stopped = accounts.stopped_reason(account)
    if stopped:
        msg = f"{name}: {account} is disabled ({stopped}); cannot resume; choose another account for new work"
        raise sideagent.SideagentError(msg)
    why = accounts.unusable_reason(account)
    spare = accounts.move_target(account) if why else ""
    target = sideagent._oneshot_name(spare) if spare else name  # noqa: SLF001
    model = str(record.get("model") or "")
    aliases = {flag.lstrip("-") for flag in MODEL_ALIAS_FLAGS}
    if spare and model.lower() not in aliases:
        model = ""
    started = sideagent.ensure(target, cwd=str(record.get("cwd") or ""), resume=session,
                               label=str(record.get("label") or ""),
                               description=str(record.get("description") or ""),
                               model=model,
                               caller_agent=str(record.get("caller_agent") or ""),
                               readonly=bool(record.get("readonly")))
    if spare:
        note = (f"{account} is currently unusable ({why}); switched to {spare} to resume the same session record (context intact). "
                f"Use the new name {target} for follow-ups.")
    elif why:
        note = f"{account} looks unusable ({why}) and no replacement account is available (other plan accounts are full/unusable); trying on {account} first."
    else:
        note = ""
    return target, started, note


def _status_of(name: str) -> dict:
    """一个 sideagent 的状态：按实例种类交给对应后端，两个工具口径一致。"""
    return backends.backend_for(name).status(name)


def _tool_send(arguments: dict) -> str:
    session = str(arguments.get("session") or "").strip()
    if session:
        return _send_to_session(session, str(arguments.get("message") or ""),
                                str(arguments.get("account") or ""))
    return _send_job(arguments)


def _send_job(arguments: dict) -> str:
    """派新活或追问本会话派的实例。"""
    account = str(arguments.get("account") or "")
    message = str(arguments.get("message") or "")
    if not account or not message:
        return "account and message are required (use session to message another session)"
    backend = backends.backend_for(account)
    if not backend.takes_jobs:
        return _send_direct(account, message, backend)
    timeout = float(arguments.get("timeout_seconds") or sideagent.SEND_TIMEOUT)
    if arguments.get("include_context"):
        context = _caller_context()
        if context:
            message = f"{context}\n\nTask now: {message}"
    if arguments.get("readonly") and "#" not in account:
        message = sideagent.READONLY_NOTE + message
    # 照 SendMessage：给实例发消息默认在它下一个工具调用结束时送到；queue 只作显式选项
    mode = str(arguments.get("mode") or "interject")
    if mode not in ("queue", "interject"):
        return "mode must be queue or interject"
    was_running = "#" in account and sideagent.running(account)
    name, started, note = _route(account, context=str(arguments.get("context") or ""),
                            label=str(arguments.get("name") or ""),
                            description=str(arguments.get("description") or ""),
                            model=str(arguments.get("model") or ""),
                            # 面板插件按 tool.call 的 agentId 塞进来：派活的是哪个子代理（主对话派的没有）
                            caller_agent=str(arguments.get("caller_agent") or ""),
                            readonly=bool(arguments.get("readonly")))
    keep = bool(arguments.get("keep"))
    interject = mode == "interject"
    info = sideagent.status(name)
    if arguments.get("background", True):
        job = _start_job(name, message, {
            "keep": keep,
            "notify": bool(arguments.get("notify", True)),
            "interject": interject,
        })
        reply = _send_reply(name, job, info, interject=interject,
                            new="#" not in account, resumed=started and not was_running)
        return f"{note}\n{reply}" if note else reply
    try:
        result = sideagent.ask(name, message, timeout, notify=bool(arguments.get("notify")),
                          interject=interject, keep=keep)
    finally:
        _remember_session(name)
    if result.get("merged"):
        into = result.get("merged_into") or "?"
        return f"{name}: interjection delivered into its current turn (job {into}); the reply will be in that job result."
    # 照子代理前台派活的回话：结果正文，接着说怎么追问，最后是用量
    usage = (f"<usage>total_tokens: {result.get('token_count') or 0}\n"
             f"tool_uses: {result.get('tool_uses') or 0}\n"
             f"duration_ms: {result.get('duration_ms') or 0}</usage>")
    return (f"{result.get('text') or ''}\n"
            f"Instance {name} (to follow up, send to this name with sideagent_send)\n{usage}")


def _tool_status(arguments: dict) -> str:
    account = str(arguments.get("account") or "")
    if not account:
        return _all_status()
    names = _instances(account)
    if not names:
        return json.dumps({"account": account, "running": False, "state": "none"},
                          ensure_ascii=False)
    if len(names) == 1:
        return json.dumps(_status_of(names[0]), ensure_ascii=False)
    return json.dumps([_status_of(name) for name in names], ensure_ascii=False)


def _send_to_session(key: str, message: str, account: str) -> str:
    """给任意一条会话发一句话（不挂上）：它挂在哪个号就发到哪，没在跑先唤醒。"""
    if not message:
        return "message is required"
    entry = sideagent.caller_now()
    if not entry.get("messagingSocketPath"):
        return "Cannot find this session registration; no place to deliver the reply; restart the session and try again"
    sender = {**entry, "account": sideagent._owner_account()}  # noqa: SLF001
    result = attach.message(key, message, sender, account=account)
    if result.get("error"):
        return str(result["error"])
    where = f"{result['account']}/{result['session_id'][:8]} ({result['label'] or 'untitled'})"
    how = "was not running; woke and delivered" if result["woke"] else "was running; delivered"
    return (f"{where}: {how}. Its reply will return here as a cross-session message; it is not attached and its progress will not enter this session. "
            "Send another message with the same session if needed.")


def _send_direct(name: str, message: str, backend: backends.Backend) -> str:
    """不走后台任务的实例（挂上的原生会话）：直接发一句，结果看面板或 sideagent_result。"""
    if not _owned(name):
        return f"{name} is not attached to this session"
    error = backend.tell(name, message, interject=True)
    return error or (f"Sent to {name} (attached native background session); if busy it will see it after its next tool call. "
                     "The panel will notify when it is idle; use sideagent_result to see its last message.")


def _tool_attach(arguments: dict) -> str:
    key = str(arguments.get("session") or "").strip()
    account = str(arguments.get("account") or "").strip()
    if not key:
        rows = accounts.candidates([account] if account else None)
        if not rows:
            return "No attachable sessions on this machine"
        return json.dumps([{k: row[k] for k in ("account", "id", "name", "kind", "cwd", "state")}
                           for row in rows], ensure_ascii=False)
    entry = sideagent.caller_now()
    owner = ({**sideagent.owner_of(entry), "account": sideagent._owner_account(),  # noqa: SLF001
              "instance_socket": str(entry.get("messagingSocketPath") or "")} if entry else {})
    if not owner.get("session"):
        return "Cannot find this session registration; cannot attach (the panel identifies ownership by session)"
    result = attach.attach(key, owner, account=account)
    if result.get("error"):
        return str(result["error"])
    how = "resumed on its original account" if result.get("woke") else "was already running"
    return (f"Attached {result['account']}/{result['session_id'][:8]} ({result['label'] or 'untitled'}); {how}. "
            f"Name: {result['name']}: send to this name with sideagent_send; the panel notifies when it is idle."
            + (f"\n\n{result['card']}" if result.get("card") else ""))


def _tool_detach(arguments: dict) -> str:
    name = str(arguments.get("name") or "")
    if not backends.backend_for(name).outlives_owner or name not in jobs.my_roster():
        return f"{name} is not a session attached to this session"
    left = attach.detach(name, _my_session())
    others = f"; {left} other session(s) also attached" if left else ""
    return f"{name} removed from this session panel; the session itself keeps running{others}"


def _tool_stop(arguments: dict) -> str:
    account = str(arguments.get("account") or "")
    if not account:
        return "account is required"
    names = _instances(account) or [account]
    return "\n".join(backends.backend_for(name).stop(name) for name in names)


def _tool_interrupt(arguments: dict) -> str:
    account = str(arguments.get("account") or "")
    if not account:
        return "account is required"
    backend = backends.backend_for(account)
    if not backend.takes_jobs:
        return backend.interrupt(account)
    alive = _running_instances(account)
    if not alive:
        return f"{account}: no running sideagent owned by this session"
    if len(alive) > 1:
        names = ", ".join(alive)
        msg = f"{account} has {len(alive)} running: {names}. Pass a full instance name (e.g. {alive[0]}) to interrupt."
        raise sideagent.SideagentError(msg)
    return backends.backend_for(alive[0]).interrupt(alive[0])


def _all_status() -> str:
    mine = jobs.my_roster()
    rows = []
    for name in sideagent.agent_names(include_finished=False):
        state = sideagent._read_state(name)  # noqa: SLF001
        # 不记在谁名下、也没记主人的（命令行直接起的）不算本会话的
        if name not in mine and not (state.get("owner_pid") or state.get("owner_session")):
            continue
        if not _owned(name, mine):
            continue
        rows.append(json.dumps(_status_of(name), ensure_ascii=False))
    return "\n".join(rows) if rows else "No sideagent running for this session"


def _tool_accounts(arguments: dict) -> str:  # noqa: ARG001 - 没有参数
    rows = accounts.accounts()
    if not rows:
        return "No accounts on this machine: add one with cca add / cca login first"
    return json.dumps(rows, ensure_ascii=False)


def _tool_result(arguments: dict) -> str:
    account = str(arguments.get("account") or "")
    if not account:
        return "account is required"
    job_id = str(arguments.get("job_id") or "")
    return json.dumps(backends.backend_for(account).result(account, job_id), ensure_ascii=False)


def _tail_transcript_lines(path: Path, *, max_lines: int = 200, initial_bytes: int = 512 * 1024,
                           cap_bytes: int = 8 * 1024 * 1024) -> list:
    """只读对话记录尾部，返回最后 max_lines 行；大文件不整份读入内存。"""
    try:
        size = path.stat().st_size
    except OSError:
        return []
    window = min(size, initial_bytes)
    while True:
        start = max(0, size - window)
        try:
            with path.open("rb") as handle:
                handle.seek(start)
                data = handle.read()
        except OSError:
            return []
        lines = data.splitlines()
        if start > 0 and lines:
            lines = lines[1:]                     # 丢掉从半行开始的第一行
        if len(lines) >= max_lines or start == 0 or window >= min(size, cap_bytes):
            return [line.decode("utf-8", errors="replace") for line in lines[-max_lines:]]
        window = min(size, window * 2)


def _caller_context(max_chars: int = 4000) -> str:
    """主会话最近的对话摘要：给sideagent补上它看不到的背景。"""
    session_id = _my_session() or os.environ.get("CLAUDE_CODE_SESSION_ID") or ""
    path = accounts.transcript_in(session_id) if session_id else None
    if path is None:
        return ""
    lines = _tail_transcript_lines(path)
    picked = []
    for raw in lines:
        try:
            entry = json.loads(raw)
        except ValueError:
            continue
        message = entry.get("message")
        if not isinstance(message, dict):
            continue
        role = message.get("role")
        content = message.get("content")
        if role not in ("user", "assistant") or not isinstance(content, list):
            continue
        text = "".join(str(c.get("text") or "") for c in content
                       if isinstance(c, dict) and c.get("type") == "text").strip()
        if text and not text.startswith("<"):
            picked.append(f"{role}: {text[:500]}")
    body = "\n".join(picked[-8:])
    if not body:
        return ""
    return "Context (recent main-session conversation excerpt):\n" + body[-max_chars:]


# 任务记录和归属挪到了 jobs 模块；这里留旧名字，MCP 内部和测试照旧能用
_fill_record = jobs.fill_record
_mark_stopped = jobs.mark_stopped
_mark_running = jobs.mark_running
_me = jobs.me
_my_session = jobs.my_session
_owner_record = jobs.owner_record
_is_mine = jobs.is_mine
_progress_tail = jobs.progress_tail
_job_path = jobs.job_path
_job_files = jobs.job_files
_read_job_exact = jobs.read_job_exact
_jobs_of = jobs.jobs_of
_rank = jobs.rank
_best = jobs.best
_pick_job = jobs.pick_job
_read_job = jobs.read_job
_read_job_by_id = jobs.read_job_by_id
_write_job = jobs.write_job
_remember_session = jobs.remember_session
_owner_fields = jobs.owner_fields


TOOL_HANDLERS = {
    "sideagent_send": _tool_send,
    "sideagent_status": _tool_status,
    "sideagent_accounts": _tool_accounts,
    "sideagent_attach": _tool_attach,
    "sideagent_detach": _tool_detach,
    "sideagent_stop": _tool_stop,
    "sideagent_result": _tool_result,
    "sideagent_interrupt": _tool_interrupt,
}


def _start_job(name: str, message: str, opts: dict) -> str:
    """后台跑一次 ask；完成（或失败）后把结果写进 <名字>/result.json。返回任务编号。"""

    keep = bool(opts.get("keep"))
    notify = bool(opts.get("notify", True))
    interject = bool(opts.get("interject"))

    base = {"id": uuid.uuid4().hex[:8], "account": name, "started": _now(),
            **_owner_fields()}
    _write_job(name, {**base, "state": "running", "message": message})
    _remember_session(name)
    def run() -> None:
        try:
            # 后台任务：做完默认要叫醒主会话，不然只能自己去查
            # 后台派活不限时：sideagent 结束时一定交结果或报错（卡住、进程退出时连接会断）
            result = sideagent.ask(name, message, None, notify=notify, job=base["id"],
                              interject=interject, keep=keep)
            if result.get("merged"):
                _write_job(name, {**base, "state": "merged",
                                  "merged_into": result.get("merged_into") or ""})
                return
            _write_job(name, {**base,
                              "state": "interrupted" if result.get("interrupted") else "finished",
                              "text": result.get("text") or "",
                              "turns": result.get("turns"),
                              "duration_ms": result.get("duration_ms"),
                              "tool_uses": result.get("tool_uses"),
                              "token_count": result.get("token_count")})
        except Exception as exc:  # noqa: BLE001 - 后台任务，错误也要落盘
            error = f"{type(exc).__name__}: {exc}"
            _write_job(name, {**base, "state": "failed", "error": error})
            if notify:
                # sideagent 没交结果就断了（进程被强杀等）：它自己没机会通知，这里经同一个出口补一条
                _notify_lost(name, base["id"], message, error)
        finally:
            _remember_session(name)
            # 干完就退由 sideagent 自己管（keep=False 时它这一轮结束后自己退），这里不再另起计时去停
    threading.Thread(target=run, daemon=True).start()
    return base["id"]


def _notify_lost(name: str, job: str, message: str, error: str) -> None:
    """sideagent 没机会自己通知的失败（连接断了还没交结果）：存一条通知、推给本会话。同一件活只会有一条。"""
    me = jobs.me()
    session = str(me.get("sessionId") or "")
    title = " ".join(message.split())[:60]
    state = sideagent._read_state(name)  # noqa: SLF001
    notice = {"text": inbox.notification_text(name, title, status="failed", error=error),
              "sender": f"uds:{state.get('instance_socket') or ''}", "instance_name": name,
              "caller_agent": str(state.get("caller_agent") or "")}
    posted = inbox.finalize(name, job, session=session, status="failed", notice=notice, settle=True)
    if posted is not None:
        # 推不到就留在收件箱，面板看到收件箱里有文件会来取
        inbox.push(posted, str(me.get("messagingSocketPath") or ""))


def _now() -> float:
    import time  # noqa: PLC0415
    return time.time()


def _ok(request_id, result) -> dict:
    return {"jsonrpc": "2.0", "id": request_id, "result": result}


def _error(request_id, code: int, message: str) -> dict:
    return {"jsonrpc": "2.0", "id": request_id,
            "error": {"code": code, "message": message}}


def _content(request_id, text: str, *, is_error: bool = False) -> dict:
    return _ok(request_id, {"content": [{"type": "text", "text": text}], "isError": is_error})


# ---------------------------------------------------------------- 注册


def register(profile: str):
    """把 sideagents 写进这个号的全局配置（幂等、不打印）；返回写到的文件，找不到 cca 返回 None。"""
    command = shutil.which("cca")
    if not command:
        return None
    path = accounts.global_config(profile)
    data = _read_json(path)
    servers = data.setdefault("mcpServers", {})
    # 旧名字留下的注册清掉，别让一个号挂两个服务
    for legacy in ("cca-sideagents", "cca-peers"):
        servers.pop(legacy, None)
    servers[SERVER_KEY] = {"command": command, "args": ["mcp", "serve"]}
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return path


def _install(args: list) -> int:
    profiles = plugin.profiles(args)
    for profile in profiles:
        path = register(profile)
        if path is None:
            die("找不到 cca 可执行文件，没法写进 MCP 配置")
        extra = accounts.apply_default_mcp(profile)
        also = f"；按 ~/.cca/defaults/mcp.json 更新了 {', '.join(extra)}" if extra else ""
        say(f"{profile}: 已注册 {SERVER_KEY}{also}（{path}）—— 该号新起的会话才有；已在跑的要重启（/mcp 只重连已有的服务，不读新加的）")
    return 0


def _read_json(path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}
