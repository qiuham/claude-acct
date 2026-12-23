"""ACP 后端的常驻进程：和 sideagent_server 同一套外部接口，里面包的不是 claude，是一个 ACP 代理（agy）。

ACP（Agent Client Protocol）是 JSON-RPC 2.0，走子进程的标准输入输出，一行一条消息。我们是客户端。

对外一样：同一个控制套接字、同一套请求行 {text, notify, job, interject, keep}、同一个 state.json
（kind 还是 spawned，另写 engine=acp）、进度和事件文件、完成通知走同一个出口 inbox.finalize。
所以 ProcessBackend、ask()、MCP 工具、收件箱、面板都不用改。

对 ACP 代理（照 rosetta-experiments/acp-verify-report.md 的真实行为）：

1. 起进程：号清单里的命令（例 agy acp --disable-telemetry），HOME 换成号自己的；起之前防自动升级。
2. initialize，客户端能力全写 false（不替它读写文件、不开终端，它自己做）。
3. 新活 session/new {cwd, mcpServers}；接着问已退出的实例先 session/resume，不行再 session/load。
   mcpServers 里交给它 cca 自己的 MCP 服务（实例模式，只有一个 sideagent_send：中途给主会话发消息）。
4. 每一轮 session/prompt；收到的 session/update 翻成 claude stream-json 同样格式的行，
   交给父类 _child_line：文字增量、说的话、思考、工具调用和结果、用量、结果都照常记。
5. session/prompt 的回复带 stopReason 和这一轮的 usage，翻成 result 那一行。
6. ACP 号起 agy 时带 --dangerously-skip-permissions（bypass，见 account.acp）；万一还收到权限请求
   （session/request_permission，例如二次批准）兜底自动选 allow_once；
   代理调过来的别的请求（fs/*、terminal/*、session/questions……）回“方法不支持”，免得一轮卡住。
7. 插话：它忙时再发一条 session/prompt。实测前一条立刻回 end_turn（不带 usage），正在写的回答不停，
   后面的输出都算到新那条名下；所以只有“最后一条还没回的 prompt”回了才算这一轮结束，用量加总。
8. 打断：session/cancel；所有没回的 prompt 都回 stopReason=cancelled。

对不上的：用主会话记录分叉（context）、cca handoff、进度短语（要 claude -p 小模型）都不做。
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import threading
import time
import uuid
from contextlib import suppress
from pathlib import Path

from cca.dispatch import sideagent as core
from cca.dispatch.sideagent_server import _reply, _SideagentServer
from cca.errors import say

PROTOCOL_VERSION = 1
HANDSHAKE_TIMEOUT = 120
CLIENT_INFO = {"name": "cca-sideagent", "version": "1"}
# 代理调客户端、我们不支持的方法回这个错误码（JSON-RPC：方法不存在）
METHOD_NOT_FOUND = -32601
# 权限请求自动选哪种选项（实测 agy 只给 allow_once、reject_once 两种）
AUTO_ALLOW_KIND = "allow_once"
REJECT_KIND = "reject_once"
# 只读实例（--permission-mode dontAsk，见 sideagent.READONLY_MODE）：起代理时不带 bypass 参数，
# 权限请求只放行这几类工具（ACP 的 ToolKind），编辑、删除、移动、执行命令一律拒绝
READONLY_KINDS = frozenset({"read", "search", "fetch", "think"})
# 第一轮提示前面加的说明：怎么中途给主会话发消息（MCP 工具在 agy 里叫 mcp_<服务名>_<工具名>）
MCP_SERVER_NAME = "sideagents"
REPORT_NOTE = ("(You are a sideagent delegated work by the main session. Your final answer this turn is returned automatically; "
               "you do not need to send it separately. To report progress or ask a question mid-task (blocked and need a decision, "
               "found something that changes the plan, long-task milestones), call the MCP tool "
               f"{MCP_SERVER_NAME} sideagent_send with only message. Keep messages short and infrequent.)\n\n")
# ACP 的 usage 字段 → claude 的 usage 字段（父类按 claude 的口径算词元）
USAGE_KEYS = {"inputTokens": "input_tokens", "outputTokens": "output_tokens",
              "cachedReadTokens": "cache_read_input_tokens", "cachedWriteTokens": "cache_creation_input_tokens"}


class AcpError(Exception):
    """ACP 代理回了错误、没回或退出了。"""


class AcpConnection:
    """一条 ACP 连接：发请求配回复、发通知、把代理调过来的请求和通知交给回调。"""

    def __init__(self, process: subprocess.Popen, *, on_request, on_notify) -> None:
        self.process = process
        self.on_request = on_request
        self.on_notify = on_notify
        self.write_lock = threading.Lock()
        self.lock = threading.Lock()
        self.next_id = 0
        self.pending: dict = {}
        self.closed = threading.Event()

    def send(self, message: dict) -> bool:
        if self.process.stdin is None:
            return False
        try:
            with self.write_lock:
                self.process.stdin.write(json.dumps({"jsonrpc": "2.0", **message}, ensure_ascii=False) + "\n")
                self.process.stdin.flush()
        except (OSError, ValueError):
            return False
        return True

    def request(self, method: str, params: dict, on_reply, on_id=None) -> int:
        """发一个请求，回复到了调 on_reply(回复)（{"result": …} 或 {"error": …}）。返回请求编号。

        on_id(编号) 在发出去之前调：回复可能比这个函数返回还早到。
        """
        with self.lock:
            self.next_id += 1
            request_id = self.next_id
            self.pending[request_id] = on_reply
        if on_id is not None:
            on_id(request_id)
        if not self.send({"id": request_id, "method": method, "params": params}):
            with self.lock:
                self.pending.pop(request_id, None)
            on_reply({"error": {"code": -1, "message": "Failed to write to ACP agent input"}})
        return request_id

    def call(self, method: str, params: dict, timeout: float = HANDSHAKE_TIMEOUT) -> dict:
        """发请求并等回复；回错误、超时、代理退出都抛 AcpError。"""
        done = threading.Event()
        box: dict = {}

        def got(reply: dict) -> None:
            box.update(reply)
            done.set()

        self.request(method, params, got)
        deadline = time.time() + timeout
        while not done.wait(0.1):
            if self.closed.is_set() or time.time() > deadline:
                why = "ACP agent exited" if self.closed.is_set() else f"{timeout:g}s timeout"
                msg = f"{method}：{why}"
                raise AcpError(msg)
        if "error" in box:
            error = box["error"] or {}
            msg = f"{method}：{error.get('message') or error}"
            raise AcpError(msg)
        return box.get("result") or {}

    def notify(self, method: str, params: dict) -> None:
        self.send({"method": method, "params": params})

    def read_loop(self) -> None:
        """读代理的输出直到它退出；退出时没回的请求一律回错误。"""
        stdout = self.process.stdout
        for raw in stdout if stdout is not None else []:
            try:
                message = json.loads(raw)
            except ValueError:
                continue
            if isinstance(message, dict):
                self._handle(message)
        self.closed.set()
        with self.lock:
            waiting = list(self.pending.values())
            self.pending.clear()
        for on_reply in waiting:
            on_reply({"error": {"code": -1, "message": "ACP agent exited"}})

    def _handle(self, message: dict) -> None:
        method = message.get("method")
        if method is None:
            with self.lock:
                on_reply = self.pending.pop(message.get("id"), None)
            if on_reply is not None:
                on_reply(message)
            return
        if "id" in message:
            reply = self.on_request(str(method), message.get("params") or {})
            self.send({"id": message["id"], **reply})
            return
        self.on_notify(str(method), message.get("params") or {})


def _flag(args: list, flag: str) -> str:
    for index, item in enumerate(args):
        if item == flag and index + 1 < len(args):
            return str(args[index + 1])
        if str(item).startswith(flag + "="):
            return str(item).split("=", 1)[1]
    return ""


def mcp_servers(name: str, config_dir: str = "") -> list:
    """交给 ACP 代理的 MCP 服务：cca 自己的 MCP 服务，实例模式（只能给派它的主会话发消息）。

    代理用自己的 HOME（号隔离），这里把真的 HOME、源码路径、主会话的配置目录明着传过去：
    MCP 服务要按它们找 ~/.cca 下的状态、找主会话的登记表。用 `env 变量=值… python -m cca mcp serve`
    起，不靠代理照 ACP 的 env 字段设环境（agy 是否照办没核实）。
    """
    src = str(Path(__file__).resolve().parents[2])
    env = {"HOME": str(Path.home()), "PYTHONPATH": src, "CCA_INSTANCE": name,
           "CLAUDE_CONFIG_DIR": config_dir or os.environ.get("CLAUDE_CONFIG_DIR") or ""}
    return [{"name": MCP_SERVER_NAME, "command": shutil.which("env") or "/usr/bin/env",
             "args": [*(f"{key}={value}" for key, value in env.items()), sys.executable, "-m", "cca", "mcp", "serve"],
             "env": []}]


def _text_of_content(content) -> str:
    """ACP 内容块（或块的数组）里的文字。"""
    blocks = content if isinstance(content, list) else [content]
    parts = []
    for block in blocks:
        if not isinstance(block, dict):
            continue
        inner = block.get("content") if block.get("type") == "content" else block
        if isinstance(inner, dict) and inner.get("type") == "text":
            parts.append(str(inner.get("text") or ""))
        elif isinstance(inner, dict) and inner.get("type") == "diff":
            parts.append(f"{inner.get('path') or ''}\n{inner.get('newText') or ''}")
    return "".join(parts)


def _line(event: dict) -> str:
    return json.dumps(event, ensure_ascii=False) + "\n"


class _AcpServer(_SideagentServer):
    """ACP 代理的常驻进程：父类管套接字、排队、状态、通知；这里只管和代理说 ACP。"""

    def __init__(self, name: str, cwd: str, idle_seconds: int, args: list) -> None:
        super().__init__(name, cwd, idle_seconds, args)
        self.resume_id = _flag(args, "--resume")
        self.model = _flag(args, "--model")
        self.conn: AcpConnection | None = None
        self.session_id = ""
        self.agent_info: dict = {}
        self.first_prompt = not self.resume_id
        # 这一轮还没回的 session/prompt（插话会多一条）；最后一条回了才算这一轮结束
        self.prompts: list = []
        self.turn_usage: dict = {}
        self.turn_error = ""
        self.turn_rejected: list = []   # 只读实例这一轮拒掉的工具（agy 被拒后常直接结束这一轮、什么都不说）
        self.segment = ""       # 正在说的这一段话（遇到工具调用、思考或一轮结束就收成一条“说的话”）
        self.thought = ""
        self.tools_seen: set = set()
        self.readonly = _flag(self.claude_args, "--permission-mode") == core.READONLY_MODE
        self.permission_mode = "acp-readonly" if self.readonly else "acp-auto-allow"

    # ------------------------------------------------------------ 起进程、握手

    def _start_child(self) -> bool:
        from cca import accounts_api  # noqa: PLC0415 - 只有守护进程要

        launch = accounts_api.acp_launch(self.account)
        if launch.get("error"):
            say(f"{self.name}: {launch['error']}")
            return False
        if self.readonly:
            launch = {**launch, "command": [part for part in launch["command"] if part != launch.get("bypass_flag")]}
        self._refresh_caller()
        try:
            self.process = subprocess.Popen(  # noqa: S603 - 命令来自号的清单
                launch["command"], env=launch["env"], cwd=self.cwd, stdin=subprocess.PIPE,
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, bufsize=1)
        except OSError as exc:
            say(f"{self.name}: ACP agent failed to start: {exc}")
            return False
        self.conn = AcpConnection(self.process, on_request=self._on_agent_request, on_notify=self._on_notify)
        threading.Thread(target=self._read_agent, daemon=True).start()
        try:
            self.agent_info = self.conn.call("initialize", {
                "protocolVersion": PROTOCOL_VERSION,
                "clientCapabilities": {"fs": {"readTextFile": False, "writeTextFile": False}, "terminal": False},
                "clientInfo": CLIENT_INFO})
            self._open_session()
        except AcpError as exc:
            say(f"{self.name}: ACP handshake failed: {exc}")
            with suppress(OSError):
                self.process.terminate()
            return False
        return True

    def _open_session(self) -> None:
        """新活 session/new；续会话先 session/resume（不重放历史），不行再 session/load。"""
        from cca import accounts_api  # noqa: PLC0415 - 只有会话握手要
        folder = accounts_api.config_dir(self.owner_account) if self.owner_account else None
        params = {"cwd": self.cwd, "mcpServers": mcp_servers(self.name, str(folder) if folder else "")}
        if self.resume_id:
            try:
                self.conn.call("session/resume", {**params, "sessionId": self.resume_id})
                how = "resume"
            except AcpError as first:
                try:
                    self.conn.call("session/load", {**params, "sessionId": self.resume_id})
                    how = "load"
                except AcpError as second:
                    msg = f"Cannot resume session {self.resume_id}: {first}; {second}"
                    raise AcpError(msg) from second
            self.session_id = self.resume_id
            self._note_text(f"ACP session/{how} {self.session_id}")
        else:
            reply = self.conn.call("session/new", params)
            self.session_id = str(reply.get("sessionId") or "")
            if not self.session_id:
                msg = "session/new returned no sessionId"
                raise AcpError(msg)
            if not self.model:
                self.model = str((reply.get("models") or {}).get("currentModelId") or "")
        if self.model and _flag(self.claude_args, "--model"):
            try:
                self.conn.call("session/set_model", {"sessionId": self.session_id, "modelId": self.model})
            except AcpError as exc:
                self._note_text(f"ACP set_model failed: {exc}")
        self._remember_acp_session()

    def _remember_acp_session(self) -> None:
        """会话编号一拿到就记进留存的记录：实例怎么退出都能续（照父类的 _remember_session）。"""
        core.remember_instance(self.name, {"session_id": self.session_id, "code_version": core.CODE_VERSION,
                                           "cwd": self.cwd, "label": os.environ.get("CCA_LABEL") or "",
                                           "description": os.environ.get("CCA_DESCRIPTION") or "",
                                           "caller_agent": os.environ.get("CCA_CALLER_AGENT") or "",
                                           "model": self.model, "engine": "acp"})

    def _initial_state(self) -> dict:
        agent = self.agent_info.get("agentInfo") or {}
        return {"session_id": self.session_id, "model": self.model, "engine": "acp", "readonly": self.readonly,
                "agent": f"{agent.get('name') or ''} {agent.get('version') or ''}".strip()}

    def _start_reader(self) -> None:
        """读线程握手前就开了；ACP 号没有 Claude Code 登记表要镜像。只另起进度短语那条线程。"""
        threading.Thread(target=self._summary_loop, daemon=True).start()

    def _read_agent(self) -> None:
        if self.conn is not None:
            self.conn.read_loop()
        self.stop_flag.set()

    # ------------------------------------------------------------ 代理调过来的

    @staticmethod
    def _readonly_allows(tool: dict) -> bool:
        """只读实例放不放行这个工具：读类放行；执行命令只放单条只读命令（agy 的 run_command 带 CommandLine）。"""
        kind = str(tool.get("kind") or "")
        if kind in READONLY_KINDS:
            return True
        raw = tool.get("rawInput") if isinstance(tool.get("rawInput"), dict) else {}
        command = raw.get("CommandLine") or raw.get("command") or raw.get("cmd") or ""
        return kind == "execute" and isinstance(command, str) and core.readonly_command_ok(command)

    def _on_agent_request(self, method: str, params: dict) -> dict:
        """代理调客户端：权限请求自动放行，别的回“不支持”。"""
        self.last_activity = self.last_output = time.time()
        if method == "session/request_permission":
            options = [one for one in params.get("options") or [] if isinstance(one, dict)]
            tool = params.get("toolCall") or {}
            what = str(tool.get("title") or tool.get("name") or "?")
            if self.readonly and not self._readonly_allows(tool):
                reject = next((one for one in options if one.get("kind") == REJECT_KIND), None)
                self._note_text(f"PERMISSION read-only rejected ({tool.get('kind') or '?'}) {what}")
                self.turn_rejected.append(f"{tool.get('kind') or '?'} {what}")
                if reject is None:
                    return {"result": {"outcome": {"outcome": "cancelled"}}}
                return {"result": {"outcome": {"outcome": "selected", "optionId": reject.get("optionId")}}}
            chosen = next((one for one in options if one.get("kind") == AUTO_ALLOW_KIND), None)
            if chosen is None:
                self._note_event({"kind": "error", "text": f"Permission request has no {AUTO_ALLOW_KIND} option; replied cancel: {what}"})
                return {"result": {"outcome": {"outcome": "cancelled"}}}
            self._note_text(f"PERMISSION auto-allowed ({AUTO_ALLOW_KIND}) {what}")
            return {"result": {"outcome": {"outcome": "selected", "optionId": chosen.get("optionId")}}}
        self._note_event({"kind": "error", "text": f"ACP agent called unsupported method {method}; returned error"})
        return {"error": {"code": METHOD_NOT_FOUND, "message": f"client does not support {method}"}}

    def _on_notify(self, method: str, params: dict) -> None:
        if method != "session/update":
            return
        update = params.get("update") or {}
        kind = str(update.get("sessionUpdate") or "")
        handler = {"agent_message_chunk": self._on_text, "agent_thought_chunk": self._on_thought,
                   "tool_call": self._on_tool, "tool_call_update": self._on_tool,
                   "usage_update": self._on_usage}.get(kind)
        if handler is not None:
            handler(update)

    def _on_text(self, update: dict) -> None:
        text = _text_of_content(update.get("content"))
        if not text:
            return
        self._flush_thought()
        if not self.segment:
            self._child_line(_line({"type": "stream_event",
                                    "event": {"type": "content_block_start", "content_block": {"type": "text"}}}))
        self.segment += text
        self._child_line(_line({"type": "stream_event", "event": {
            "type": "content_block_delta", "delta": {"type": "text_delta", "text": text}}}))

    def _on_thought(self, update: dict) -> None:
        text = _text_of_content(update.get("content"))
        if text:
            self._flush_text()
            self.thought += text
            self.last_activity = self.last_output = time.time()

    def _on_tool(self, update: dict) -> None:
        tool_id = str(update.get("toolCallId") or "")
        status = str(update.get("status") or "")
        if tool_id and tool_id not in self.tools_seen:
            self.tools_seen.add(tool_id)
            self._flush_thought()
            self._flush_text()
            name = str(update.get("name") or update.get("title") or update.get("kind") or "tool")
            data = update.get("rawInput") or update.get("args") or {}
            self._child_line(_line({"type": "assistant", "message": {"content": [
                {"type": "tool_use", "id": tool_id, "name": name, "input": data if isinstance(data, dict) else {},
                 "title": str(update.get("title") or "")}]}}))
        if status in ("completed", "failed"):
            output = _text_of_content(update.get("content"))
            if not output and update.get("rawOutput"):
                output = json.dumps(update["rawOutput"], ensure_ascii=False)
            self._child_line(_line({"type": "user", "message": {"content": [
                {"type": "tool_result", "tool_use_id": tool_id, "content": output,
                 "is_error": status == "failed"}]}}))

    def _on_usage(self, update: dict) -> None:
        """上下文占用（used）：横条那个数用它，等于 claude 的“最近一次输入”。"""
        used = int(update.get("used") or 0)
        if used:
            self.latest_in = used
            self.acted = self.acted or bool(self.segment or self.tools_seen)
            self._save_tokens()

    def _flush_text(self) -> None:
        """这一段话说完了：收成一条 assistant 文字（面板的“说的话”、结论都从这来）。"""
        if self.segment:
            text, self.segment = self.segment, ""
            self._child_line(_line({"type": "assistant", "message": {"content": [{"type": "text", "text": text}]}}))

    def _flush_thought(self) -> None:
        if self.thought:
            text, self.thought = self.thought, ""
            self._child_line(_line({"type": "assistant", "message": {"content": [{"type": "thinking", "thinking": text}]}}))

    # ------------------------------------------------------------ 一轮

    def _submit(self, text: str) -> None:
        """这一轮的话：session/prompt。新会话的第一轮前面加一段说明（怎么中途给主会话发消息）。"""
        with self.lock:
            self.turn_usage = {}
            self.turn_error = ""
            self.tools_seen = set()
            self.turn_rejected = []
        if self.first_prompt:
            self.first_prompt = False
            text = REPORT_NOTE + text
        self._prompt(text)

    def _prompt(self, text: str) -> None:
        if self.conn is None:
            return
        started = time.time()
        holder: dict = {}

        def sent(request_id: int) -> None:
            holder["id"] = request_id
            with self.lock:
                self.prompts.append(request_id)

        self.conn.request("session/prompt", {"sessionId": self.session_id,
                                             "prompt": [{"type": "text", "text": text}]},
                          lambda reply: self._prompt_done(holder.get("id"), reply, started), on_id=sent)

    def _prompt_done(self, request_id, reply: dict, started: float) -> None:
        """一条 session/prompt 回了。还有后发的 prompt 没回（插话）就只记用量；最后一条回了才交结果。"""
        result = reply.get("result") or {}
        error = reply.get("error")
        with self.lock:
            if request_id in self.prompts:
                self.prompts.remove(request_id)
            for key, value in (result.get("usage") or {}).items():
                if isinstance(value, (int, float)):
                    self.turn_usage[key] = self.turn_usage.get(key, 0) + value
            if error:
                self.turn_error = str((error or {}).get("message") or error)
            last = not self.prompts
            stop = str(result.get("stopReason") or "")
        if not last:
            self._note_text(f"ACP previous prompt returned {stop or 'error'}; another message (interjection) is pending; waiting")
            return
        self._flush_thought()
        self._flush_text()
        self._child_line(_line(self._result_event(stop, started)))

    def _result_event(self, stop: str, started: float) -> dict:
        usage = {claude: int(self.turn_usage.get(acp, 0)) for acp, claude in USAGE_KEYS.items()}
        failed = bool(self.turn_error) or stop == "refusal"
        event = {"type": "result", "subtype": stop or "error", "num_turns": 1,
                 "duration_ms": int((time.time() - min(started, self.turn_started)) * 1000),
                 "usage": usage, "is_error": failed, "stop_reason": stop,
                 "result": self.turn_error or ("Model refused (refusal)" if stop == "refusal" else self.last_say)}
        if not failed:
            event["result"] = self.last_say
            if not str(self.last_say or "").strip() and self.turn_rejected:
                event["result"] = (f"(Read-only instance: this turn rejected {len(self.turn_rejected)} write or execute operation(s) "
                                   f"({'; '.join(self.turn_rejected[:3])}), and the agent ended the turn without a reply. "
                                   "To continue, follow up and state that it is read-only and must not write.)")
        # 只认服务方直接回的话（这一轮一个词元都没花）：模型自己的回答里提到这些字样（比如评审一份条款）不算
        banned = "" if any(usage.values()) else self._note_banned(str(event.get("result") or ""))
        if banned:
            event["is_error"] = True
            event["result"] = (f"({self.account} {banned}. cca disabled this account and will not use it; "
                               f"choose another account. Re-enable with cca set on {self.account})")
        return event

    def _note_banned(self, text: str) -> str:
        """回复说这个号被服务商停用了（封号）：经 accounts_api 自动停用这个号，返回原因。"""
        from cca import accounts_api  # noqa: PLC0415 - 只有守护进程要

        return accounts_api.note_banned(self.account, text)

    def _inject(self, text: str, *, notify: bool, job: str, conn) -> bool:
        """插话：它忙就再发一条 session/prompt（agy 把它并进这一轮）。闲着返回 False，走普通的开一轮。"""
        with self.lock:
            if not self.busy or self.conn is None:
                return False
            merged_into = self.current_job
            if notify and not self.notify_turn:
                # 要回报的插话并进了一轮本来不用回报的：这一轮结束时替它回报
                self.notify_turn = True
                self.current_job = self.current_job or job
        short = " ".join(text.split())[:120]
        self._note_event({"kind": "task", "text": short, "interject": True})
        self._note_text(f"TASK (interjection) {short}")
        self._prompt(text)
        _reply(conn, {"type": "cca_ack", "mode": "interject", "merged_into": merged_into, "uuid": str(uuid.uuid4())})
        with suppress(OSError):
            conn.close()
        return True

    def _interrupt(self) -> bool:
        """打断：session/cancel，代理把没回的 prompt 都回成 cancelled。进程不退。"""
        if self.conn is None:
            return False
        with self.lock:
            busy = self.busy
            if busy:
                self.turn_interrupted = True
        if busy:
            self._note_text("INTERRUPT main session interrupted this turn")
            self.conn.notify("session/cancel", {"sessionId": self.session_id})
        return busy

    def _summary_writer(self) -> tuple[str, dict]:
        """ACP 号没有 Claude 登录，写不了：改用派活的主会话的号，和 Claude Code 给自己的子代理
        写进度短语一样花主会话的额度；环境走主会话号的 build_env + 出口检查，不继承父环境。"""
        account = self.owner_account
        if not account:
            return "", {}
        from cca import accounts_api  # noqa: PLC0415 - 只有写短语要

        env, _reason = accounts_api.summary_env(account)
        return account, env


def serve() -> None:
    """ACP 常驻进程本体。参数和 sideagent serve 一样：名字、目录、闲置秒数、其余参数（--resume、--model）。"""
    import signal  # noqa: PLC0415 - 只有守护进程要

    name, cwd, idle_seconds_text, *args = sys.argv[1:]
    server = _AcpServer(name, cwd, int(idle_seconds_text), args)

    def on_term(*_args) -> None:
        server.stop_requested = True
        server.stop_flag.set()

    signal.signal(signal.SIGTERM, on_term)
    server.run()

