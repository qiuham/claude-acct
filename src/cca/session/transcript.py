"""会话记录的小修小补：跨号续跑前，把目标号不认的历史内容去掉。

两类来源：
- Gemini 那条网关会把 thinking 的 `signature` 写进 `tool_use`；Gemini 自己收，
  搬到 Claude 号上整段历史重放时会被拒：
      API Error: 400 messages.810.content.1.tool_use.signature: Extra inputs are not permitted
  反过来，Gemini 的函数调用要靠这个签名接续，删了它 Gemini 下一轮会
  400（Function call is missing a thought_signature）。所以**只搬到非 Gemini 号**时才清。
  只删 `tool_use` 块里的 `signature`，`thinking` 块的签名原样保留（Claude 需要它）。
- GLM/Z.ai 的内建工具（如 webReader）会在 assistant 消息里留下 `mcp_tool_use` /
  `mcp_tool_result` 内容块；GLM 端点自己收，kimi / qwen 等端点的 schema 不认，重放历史时
  400（`messages.25.content.2.type: Input should be 'tool_use'` 或 `400 Invalid request Error`）。
  所以**只搬到 GLM/Z.ai 号**时保留，搬到其它号删掉；整条消息只剩这些块时换成一个说明性
  text 块，保持 transcript 的 parentUuid 链不断。
"""

from __future__ import annotations

import json
import os
import shutil
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path

from cca.errors import note

# 短编号（前 8 位）才拿来当前缀匹配，再短容易撞车
SHORT_ID_LEN = 8
# GLM/Z.ai 内建工具留在 assistant 消息里的块；其它端点的 schema 通常不认
BUILTIN_BLOCK_TYPES = frozenset({"mcp_tool_use", "mcp_tool_result"})


@dataclass(frozen=True)
class Cleaned:
    """一次清理动了几处：Gemini 签名和厂商内建工具块分别计数。"""

    signatures: int = 0
    blocks: int = 0

    @property
    def total(self) -> int:
        return self.signatures + self.blocks

    def __bool__(self) -> bool:
        return self.total > 0

    def __add__(self, other: Cleaned) -> Cleaned:
        return Cleaned(self.signatures + other.signatures, self.blocks + other.blocks)

    def describe(self) -> str:
        parts = []
        if self.signatures:
            parts.append(f"{self.signatures} tool_use.signature entries (Gemini history)")
        if self.blocks:
            parts.append(f"{self.blocks} mcp_tool_use/mcp_tool_result blocks (GLM built-in tools)")
        return "、".join(parts)


def resume_id(claude_args: list) -> str:
    """从 claude 参数里取续会话的编号：`--resume <id>` / `--resume=<id>` / `-r <id>` / `-r=<id>`。"""
    for index, arg in enumerate(claude_args):
        text = str(arg)
        for flag in ("--resume", "-r"):
            if text == flag and index + 1 < len(claude_args):
                return str(claude_args[index + 1])
            if text.startswith(flag + "="):
                return text.split("=", 1)[1]
    return ""


def find_transcript(session_id: str, projects_dir: Path | None = None) -> Path | None:
    """按会话编号找对话记录（完整编号优先，短编号要求唯一）；多副本取最新改写的那份。

    传了 `projects_dir` 就在这个号自己的池子里找（隔离号的项目目录是实体目录），
    否则退回共享池。软链要 resolve：改写时不能把软链换成普通文件。
    """
    if not session_id:
        return None
    root = projects_dir or Path("~/.claude/projects").expanduser()
    hits = sorted(root.glob(f"*/{session_id}.jsonl"), key=lambda p: p.stat().st_mtime, reverse=True)
    if not hits and len(session_id) >= SHORT_ID_LEN:
        prefix = sorted(root.glob(f"*/{session_id}*.jsonl"),
                        key=lambda p: p.stat().st_mtime, reverse=True)
        hits = prefix if len(prefix) == 1 else []   # 撞了多条就不动，宁可不清
    return hits[0].resolve() if hits else None


def _sidecars(path: Path) -> list:
    """主记录旁边的子代理记录：`<会话id>/subagents/agent-*.jsonl`。"""
    folder = path.with_suffix("")
    return sorted(folder.rglob("*.jsonl")) if folder.is_dir() else []


def _block_label(block: dict) -> str:
    """删掉块时写进占位文本里的名字。"""
    if block.get("type") == "mcp_tool_use":
        return str(block.get("name") or "mcp_tool_use")
    return str(block.get("tool_use_id") or "mcp_tool_result")


def _clean_record(record: object, *, drop_signature: bool, drop_blocks: bool) -> tuple[object, int, int]:
    """就地清理一条 transcript 记录；返回 (记录, 删掉的签名数, 删掉的块数)。"""
    message = record.get("message") if isinstance(record, dict) else None
    content = message.get("content") if isinstance(message, dict) else None
    if not isinstance(content, list):
        return record, 0, 0
    signatures = blocks = 0
    if drop_signature:
        for block in content:
            if isinstance(block, dict) and block.get("type") == "tool_use" and "signature" in block:
                block.pop("signature")
                signatures += 1
    if drop_blocks:
        kept, removed = [], []
        for block in content:
            if isinstance(block, dict) and block.get("type") in BUILTIN_BLOCK_TYPES:
                removed.append(block)
            else:
                kept.append(block)
        if removed:
            blocks = len(removed)
            if not kept:
                labels = "、".join(_block_label(block) for block in removed)
                kept = [{"type": "text", "text": f"(Built-in tool calls omitted from history: {labels})"}]
            content = kept
    if not (signatures or blocks):
        return record, 0, 0
    message["content"] = content
    return record, signatures, blocks


def _write_replacement(path: Path, out: list, cleaned: Cleaned, tag: str, mode: int) -> Cleaned:
    """先备份再用同目录临时文件换名写回；失败时原文不动。"""
    backup = path.with_name(f"{path.name}.bak-{tag}-{time.strftime('%Y%m%d-%H%M%S')}")
    temporary = None
    try:
        shutil.copy2(path, backup)      # 备份保留原权限
        handle, name = tempfile.mkstemp(dir=str(path.parent), prefix=path.name + ".", suffix=".new")
        temporary = Path(name)
        with os.fdopen(handle, "w", encoding="utf-8", errors="surrogateescape") as fh:
            fh.write("".join(out))
            fh.flush()
            os.fsync(fh.fileno())
        temporary.chmod(mode & 0o7777)
        temporary.replace(path)
    except (OSError, UnicodeError) as exc:
        note(f"{path.name} 没清成历史里不认的内容（原文没动，下次再试）：{exc}")
        if temporary is not None:
            temporary.unlink(missing_ok=True)
        return Cleaned()
    return cleaned


def _line_needs_clean(line: bytes, *, drop_signature: bool, drop_blocks: bool) -> bool:
    return ((drop_signature and b'"tool_use"' in line and b'"signature"' in line)
            or (drop_blocks and (b'"mcp_tool_use"' in line or b'"mcp_tool_result"' in line)))


def _needs_clean(path: Path, *, drop_signature: bool, drop_blocks: bool) -> bool | None:
    """流式扫一遍判断有没有要清理的行；没有就不必把整个大文件读进内存。

    返回 False = 确定没有；True = 有；None = 读不了（交给原来的 read_text 路径报 note）。
    """
    try:
        with path.open("rb") as handle:
            pending = b""
            while True:
                chunk = handle.read(1024 * 1024)
                if not chunk:
                    break
                pending += chunk
                lines = pending.split(b"\n")
                pending = lines.pop()
                for line in lines:
                    if _line_needs_clean(line, drop_signature=drop_signature, drop_blocks=drop_blocks):
                        return True
            return bool(pending) and _line_needs_clean(
                pending, drop_signature=drop_signature, drop_blocks=drop_blocks)
    except OSError:
        return None


def _clean_file(path: Path | None, *, drop_signature: bool, drop_blocks: bool) -> Cleaned:
    """清理一个 transcript 文件（主记录或子代理记录）。"""
    if path is None or not path.is_file() or not (drop_signature or drop_blocks):
        return Cleaned()
    needed = _needs_clean(path, drop_signature=drop_signature, drop_blocks=drop_blocks)
    if needed is False:
        return Cleaned()
    try:
        raw = path.read_text(encoding="utf-8", errors="surrogateescape")
        mode = path.stat().st_mode
    except OSError as exc:
        note(f"读不了 {path.name}，没清历史里不认的内容：{exc}")
        return Cleaned()
    if needed is None and not (drop_signature and '"signature"' in raw) and not (
            drop_blocks and ('"mcp_tool_use"' in raw or '"mcp_tool_result"' in raw)):
        return Cleaned()
    pieces = raw.split("\n")
    out, cleaned = [], Cleaned()
    for index, piece in enumerate(pieces):
        line = piece + ("\n" if index < len(pieces) - 1 else "")
        want_sig = drop_signature and '"tool_use"' in line and '"signature"' in line
        want_blocks = drop_blocks and ('"mcp_tool_use"' in line or '"mcp_tool_result"' in line)
        if not (want_sig or want_blocks):
            out.append(line)
            continue
        try:
            record = json.loads(line)
        except ValueError:
            out.append(line)
            continue
        record, sig, blocks = _clean_record(record, drop_signature=drop_signature, drop_blocks=drop_blocks)
        if sig or blocks:
            cleaned += Cleaned(sig, blocks)
            line = json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n"
        out.append(line)
    if not cleaned:
        return Cleaned()
    if cleaned.signatures and cleaned.blocks:
        tag = "sanitize"
    elif cleaned.blocks:
        tag = "blocks"
    else:
        tag = "signature"
    return _write_replacement(path, out, cleaned, tag, mode)


def strip_session(session_id: str, projects_dir: Path | None = None, *, account: str = "") -> Cleaned:
    """主记录和子代理记录一起清，返回清掉的签名/块计数。

    传了 `account` 就按目标号决定清什么：非 Gemini 号清 `tool_use.signature`；非 GLM/Z.ai 号清
    `mcp_tool_use`/`mcp_tool_result`。不传 account 时只清签名（兼容旧调用）。
    子代理各有自己的 transcript，主文件和子代理文件都要清，否则子代理续跑时照样 400。
    """
    path = find_transcript(session_id, projects_dir)
    if path is None:
        return Cleaned()
    drop_signature = target_needs_strip(account) if account else True
    drop_blocks = bool(account) and not target_keeps_builtin_blocks(account)
    if not drop_signature and not drop_blocks:
        return Cleaned()
    cleaned = Cleaned()
    for target in [path, *_sidecars(path)]:
        cleaned += _clean_file(target, drop_signature=drop_signature, drop_blocks=drop_blocks)
    return cleaned


def _alive(pid: object) -> bool:
    from cca.proc import pid_alive  # noqa: PLC0415 - 线程号不算活进程（见 cca.proc）

    return pid_alive(pid)


def session_live(session_id: str) -> bool:
    """这条会话还有活着的 claude 进程吗（各号登记表里登记的 pid）。

    活着的进程手里是改写前的历史，它会继续往旧 inode 追加——这时候覆盖文件，
    这些新回合会跟着旧文件一起消失。宁可这次不清，也别丢。
    """
    from cca.paths import accounts_root  # noqa: PLC0415 - 只在需要时读登记表

    root = accounts_root()
    if not session_id or not root.is_dir():
        return False
    for path in root.glob("*/sessions/*.json"):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        registered = str(data.get("sessionId") or "")
        if not registered or not session_id:
            continue
        matched = (registered == session_id
                   or (len(session_id) >= SHORT_ID_LEN and registered.startswith(session_id)))
        if matched and _alive(data.get("pid")):
            return True
    return False


def target_needs_strip(account: str) -> bool:
    """搬到这个号要不要清签名：目标还是 Gemini 就不用（它要靠签名接续）。"""
    from cca.account.store import profile_kind, read_marker  # noqa: PLC0415

    if profile_kind(account) != "api":
        return True                     # 订阅号都是 Anthropic
    marker, _error = read_marker(account)
    env = (marker or {}).get("env") or {}
    text = " ".join(str(env.get(key) or "") for key in
                    ("ANTHROPIC_MODEL", "ANTHROPIC_DEFAULT_OPUS_MODEL", "ANTHROPIC_BASE_URL"))
    text += " " + str((marker or {}).get("provider") or "")
    return "gemini" not in text.lower()


def target_keeps_builtin_blocks(account: str) -> bool:
    """目标号是不是 GLM/Z.ai：只有它的端点认内建工具写的 mcp_tool_use/mcp_tool_result 块。"""
    from cca.account.store import profile_kind, read_marker  # noqa: PLC0415
    from cca.api.plan_usage import provider_of  # noqa: PLC0415

    if profile_kind(account) != "api":
        return False
    marker, _error = read_marker(account)
    if not marker:
        return False
    provider = str(marker.get("provider") or "").strip().lower()
    return provider in ("glm", "zhipu", "zai") or provider_of(marker) == "glm"


def clean_for_resume(account: str, session_id: str, *, projects_dir: Path | None = None) -> Cleaned:
    """在 account 上续 session 前按目标号清历史；会话还活着不动（返回空）。"""
    if not session_id or session_live(session_id):
        return Cleaned()
    if projects_dir is None:
        from cca.paths import profile_dir  # noqa: PLC0415

        projects_dir = profile_dir(account) / "projects"
    return strip_session(session_id, projects_dir, account=account)


def strip_tool_use_signature(path: Path | None) -> int:
    """只删 `tool_use` 块里的 `signature`，返回删掉的处数（兼容旧调用）。"""
    return _clean_file(path, drop_signature=True, drop_blocks=False).signatures
