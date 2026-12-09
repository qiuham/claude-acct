"""假的 ACP 代理（代替 `agy acp`，测试用，不连网）：照 acp-verify-report.md 里 agy 1.5.16 的真实行为回假数据。

提示词里的关键字决定这一轮怎么演：
- `SAY:<文字>`：思考一段，文字分两块流出来，回 end_turn 带 usage。
- `TOOL`：调 write_file（带 title "File a.txt"），先发 session/request_permission（选项只有
  allow_once / reject_once），选了 allow 才“写”；停 0.5 秒再回 DONE。
- `MCP:<文字>`：按 session/new 给的 mcpServers 起那个 MCP 服务（stdio），握手、tools/list，
  在一轮中间调 sideagent_send（agy 里叫 mcp_<服务>_<工具>），再回 OK。
- `ASK`：调客户端一个不认识的方法 session/questions，记下回的错误，再回 ASKED。
- `SLOW:<词>`：慢慢流 30 行；中途来了新的 session/prompt（插话）：前一条立刻回 end_turn（不带 usage），
  接着把 30 行写完，再补一行 INTERJECT-OK，回新那条（带合计 usage）。中途 session/cancel：没回的全回 cancelled。
- `RECALL`：回上一轮的提示词（测续会话记不记得）。

会话存在 $HOME/fake-sessions.json；收到的每条消息记在 $HOME/fake-acp-log.jsonl。
环境变量 FAKE_NO_RESUME=1：session/resume 回错误（测退到 session/load）。
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path

HOME = Path(os.environ["HOME"])
LOG = HOME / "fake-acp-log.jsonl"
SESSIONS = HOME / "fake-sessions.json"
STAMP = HOME / ".gemini" / "antigravity-cli" / "last_check.timestamp"
USAGE = {"inputTokens": 100, "outputTokens": 20, "cachedReadTokens": 50, "cachedWriteTokens": 0,
         "thoughtTokens": 5, "totalTokens": 170}

write_lock = threading.Lock()
state_lock = threading.Lock()
replies: dict = {}
reply_events: dict = {}
next_id = [0]
outstanding: list = []          # 没回的 session/prompt 编号
cancelled = threading.Event()
interjected = threading.Event()


def log(entry: dict) -> None:
    with LOG.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(entry, ensure_ascii=False) + "\n")


def send(message: dict) -> None:
    with write_lock:
        sys.stdout.write(json.dumps({"jsonrpc": "2.0", **message}, ensure_ascii=False) + "\n")
        sys.stdout.flush()


def update(sid: str, body: dict) -> None:
    send({"method": "session/update", "params": {"sessionId": sid, "update": body}})


def say(sid: str, text: str) -> None:
    update(sid, {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": text}})


def call_client(method: str, params: dict) -> dict:
    with state_lock:
        next_id[0] += 1
        rid = f"c{next_id[0]}"
        reply_events[rid] = threading.Event()
    send({"id": rid, "method": method, "params": params})
    reply_events[rid].wait(30)
    return replies.pop(rid, {})


def sessions() -> dict:
    try:
        return json.loads(SESSIONS.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def save(data: dict) -> None:
    SESSIONS.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")


def answer(rid, stop: str, *, usage: bool = True) -> None:
    with state_lock:
        if rid not in outstanding:
            return
        outstanding.remove(rid)
    result = {"stopReason": stop}
    if usage:
        result["usage"] = USAGE
    send({"id": rid, "result": result})


def run_mcp(server: dict, text: str) -> str:
    env = {**os.environ, **{item["name"]: item["value"] for item in server.get("env") or []}}
    proc = subprocess.Popen([server["command"], *server.get("args", [])], env=env, stdin=subprocess.PIPE,
                            stdout=subprocess.PIPE, text=True)

    def rpc(rid, method, params):
        proc.stdin.write(json.dumps({"jsonrpc": "2.0", "id": rid, "method": method, "params": params}) + "\n")
        proc.stdin.flush()
        return json.loads(proc.stdout.readline())

    rpc(1, "initialize", {"protocolVersion": "2025-11-25", "clientInfo": {"name": "antigravity-client"}})
    tools = rpc(2, "tools/list", {})["result"]["tools"]
    log({"mcp_tools": [tool["name"] for tool in tools]})
    out = rpc(3, "tools/call", {"name": "sideagent_send", "arguments": {"message": text}})
    proc.stdin.close()
    proc.wait(10)
    return out["result"]["content"][0]["text"]


def turn(rid, sid: str, text: str, mcp: list) -> None:  # noqa: PLR0915 - 演几种情形
    data = sessions()
    previous = (data.get(sid) or {}).get("last", "")
    data.setdefault(sid, {})["last"] = text
    save(data)
    update(sid, {"sessionUpdate": "usage_update", "used": 0, "size": 1048576})
    if "SAY:" in text:
        words = text.split("SAY:", 1)[1].strip()
        update(sid, {"sessionUpdate": "agent_thought_chunk", "content": {"type": "text", "text": "想一想。"}})
        say(sid, words[: len(words) // 2])
        say(sid, words[len(words) // 2:])
        update(sid, {"sessionUpdate": "usage_update", "used": 9607, "size": 1048576})
        answer(rid, "end_turn")
    elif "TOOL" in text:
        call = {"toolCallId": "call_1", "name": "write_file", "kind": "edit", "title": "File a.txt",
                "rawInput": {"Path": "a.txt", "Content": "1"}}
        update(sid, {"sessionUpdate": "tool_call", **call, "status": "pending"})
        reply = call_client("session/request_permission", {"sessionId": sid, "toolCall": call, "options": [
            {"optionId": "allow", "name": "Allow", "kind": "allow_once"},
            {"optionId": "deny", "name": "Deny", "kind": "reject_once"}]})
        log({"permission_reply": reply})
        ok = (reply.get("result") or {}).get("outcome", {}).get("optionId") == "allow"
        update(sid, {"sessionUpdate": "tool_call_update", "toolCallId": "call_1", "status": "in_progress"})
        update(sid, {"sessionUpdate": "tool_call_update", "toolCallId": "call_1",
                     "status": "completed" if ok else "failed",
                     "content": [{"type": "content", "content": {"type": "text", "text": "wrote 1 byte"}}]})
        time.sleep(0.5)  # 像真代理看完工具结果再回话：这一轮里有一段“做过工具、还在忙”的时间
        say(sid, "DONE" if ok else "DENIED")
        answer(rid, "end_turn")
    elif "MCP:" in text:
        got = run_mcp(mcp[0], text.split("MCP:", 1)[1].strip())
        log({"mcp_reply": got, "at": time.time()})
        time.sleep(0.3)
        say(sid, "OK")
        answer(rid, "end_turn")
    elif "ASK" in text:
        reply = call_client("session/questions", {"sessionId": sid, "questions": ["?"]})
        log({"questions_reply": reply})
        say(sid, "ASKED")
        answer(rid, "end_turn")
    elif "SLOW:" in text:
        word = text.split("SLOW:", 1)[1].strip()
        for index in range(30):
            if cancelled.is_set():
                break
            say(sid, f"{index + 1}. {word}\n")
            time.sleep(0.05)
        if cancelled.is_set():
            with state_lock:
                waiting = list(outstanding)
            for one in waiting:
                answer(one, "cancelled")
            cancelled.clear()
            return
        with state_lock:
            last = outstanding[-1] if outstanding else rid
        if interjected.is_set():
            say(sid, "\n\nINTERJECT-OK")
            interjected.clear()
        answer(last, "end_turn")
    elif "RECALL" in text:
        say(sid, f"你上一句说的是：{previous}")
        answer(rid, "end_turn")
    else:
        say(sid, "嗯")
        answer(rid, "end_turn")


def main() -> None:  # noqa: C901, PLR0912 - 一个个方法
    log({"start": True, "stamp_age": time.time() - STAMP.stat().st_mtime if STAMP.exists() else None,
         "argv": sys.argv[1:]})
    mcp: list = []
    for raw in sys.stdin:
        message = json.loads(raw)
        log({"got": message})
        method = message.get("method")
        if method is None:
            rid = message.get("id")
            replies[rid] = message
            if rid in reply_events:
                reply_events[rid].set()
            continue
        rid = message.get("id")
        params = message.get("params") or {}
        if method == "initialize":
            send({"id": rid, "result": {"protocolVersion": 1, "agentInfo": {"name": "Fake ACP", "version": "0.1"},
                                        "agentCapabilities": {"loadSession": True,
                                                              "sessionCapabilities": {"resume": {}, "load": {}}},
                                        "authMethods": []}})
        elif method == "session/new":
            mcp = params.get("mcpServers") or []
            sid = str(uuid.uuid4())
            data = sessions()
            data[sid] = {"last": ""}
            save(data)
            send({"id": rid, "result": {"sessionId": sid, "models": {"currentModelId": "gemini-fake"}}})
        elif method in ("session/resume", "session/load"):
            mcp = params.get("mcpServers") or []
            known = params.get("sessionId") in sessions()
            if not known or (method == "session/resume" and os.environ.get("FAKE_NO_RESUME")):
                send({"id": rid, "error": {"code": -32002, "message": "Resource not found"}})
            else:
                send({"id": rid, "result": {}})
        elif method == "session/set_model":
            send({"id": rid, "result": {}})
        elif method == "session/prompt":
            text = "".join(block.get("text", "") for block in params.get("prompt") or [])
            with state_lock:
                busy = bool(outstanding)
                outstanding.append(rid)
            if busy:
                # 插话：前一条立刻回 end_turn（不带 usage），输出接着算到这一条名下
                interjected.set()
                answer(outstanding[0], "end_turn", usage=False)
                continue
            threading.Thread(target=turn, args=(rid, params["sessionId"], text, mcp), daemon=True).start()
        elif method == "session/cancel":
            cancelled.set()
        elif rid is not None:
            send({"id": rid, "error": {"code": -32601, "message": f"no {method}"}})


if __name__ == "__main__":
    main()
