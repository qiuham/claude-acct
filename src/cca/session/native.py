"""号上的 Claude Code 原生会话：找会话在哪个号、续会话、唤醒、投话。

换号（handoff）、叫醒（wake）、看门狗、`cca fork`、`cca agents` 都靠这里；派活那边（sideagent）
只经过 cca.accounts_api 用它。这里只管“会话在哪个号、怎么在号上接着跑、怎么把话投进去”，
不管面板、不管 sideagent。

- 找：各号的 `claude agents --json --all`、各号登记表 <配置目录>/sessions/*.json、共享对话记录
  ~/.claude/projects/<目录>/<会话编号>.jsonl。
- 续：`claude --bg --resume <完整编号>`，起会话统一走 env.session_env（代理、地区、时区、语言）。
- 投话：往会话的消息套接字写一条原生跨会话消息。
"""

from __future__ import annotations

import json
import os
import re
import socket
import subprocess
import time
import uuid
from contextlib import suppress
from datetime import datetime
from pathlib import Path

from cca.account.model import discover_profiles
from cca.config import ATTACH_CARD_ROUNDS
from cca.env import build_env
from cca.errors import say
from cca.paths import accounts_root, global_config_file, profile_dir
from cca.proc import pid_alive
from cca.session.push import daemon_running, session_name

PROJECTS_DIR = Path("~/.claude/projects").expanduser()
WAKE_TIMEOUT = 30        # 唤醒后等它出现在登记表里最多多久
WAKE_DELIVER_WAIT = 30   # 唤醒后最多等多久把话投进去
# 完整会话编号的长度（UUID 带连字符）；短了 claude --resume 会复制出新会话
FULL_SESSION_ID_LEN = 36
def _claude() -> str:
    import shutil  # noqa: PLC0415

    return shutil.which("claude") or "claude"


AGENTS_LIST_TIMEOUT = 20   # handoff / attach 取单号列表的默认超时；cca agents 总表传更短的


def agents_or_none(account: str, timeout: float = AGENTS_LIST_TIMEOUT) -> list | None:
    """这个号的 `claude agents --json --all`；取不到（起不来、超时、不是 JSON 列表）返回 None。

    只在 daemon 真的在跑时才调用：该命令会顺手拉起没有运行的 daemon 并预热 spare worker，
    只读查询不该产生这种副作用（没有 daemon = 没有会话，返回空列表）。
    环境走 build_env（代理、出口时区、英文 locale、关遥测、清 ANTHROPIC_*），
    不走 session_env —— 辅助查询不该因出口地区被拦住；连接活着的 daemon 时口径也和起会话一致。
    """
    if not daemon_running(account):
        return []
    env = build_env(account, strict=False)
    try:
        out = subprocess.run(  # noqa: S603 - 参数固定
            [_claude(), "agents", "--json", "--all"], env=env, capture_output=True, stdin=subprocess.DEVNULL,
            text=True, timeout=timeout, check=False)
        data = json.loads(out.stdout or "[]")
    except (OSError, ValueError, subprocess.SubprocessError):
        return None
    if out.returncode != 0 or not isinstance(data, list):
        return None
    return [item for item in data if isinstance(item, dict)]


def _agents(account: str) -> list:
    """这个号的 `claude agents --json --all`；出错返回空列表。"""
    return agents_or_none(account) or []


def registry_entry(account: str, session_id: str) -> dict:
    """这个会话现在的登记条目（在跑才有）：status、waitingFor、套接字都在这。

    先看原号；原号没有，就到所有号里找。会话可能换了号重新拉起来（例如机器重启后在别的号上
    --resume），这时只认原号会把它当成已结束。找到的号写在 "account" 键里。
    """
    entry = _registry_entry_in(account, session_id) if account else {}
    if entry:
        return {**entry, "account": account}
    for other in discover_profiles():
        if other == account:
            continue
        entry = _registry_entry_in(other, session_id)
        if entry:
            return {**entry, "account": other}
    return {}


def _registry_entry_in(account: str, session_id: str) -> dict:
    folder = registry_dir(account)
    if not folder.is_dir():
        return {}
    for path in folder.glob("*.json"):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(data, dict) or data.get("sessionId") != session_id:
            continue
        pid = int(data.get("pid") or 0)
        if pid > 0 and not pid_alive(pid):
            continue
        return data
    return {}


# ---------------------------------------------------------------- 号目录里 Claude Code 的文件放在哪
# 配置目录的布局（projects/、sessions/、settings.json、plugins/）只写在这一段；派活那边经 accounts_api 用。


def current_account() -> str:
    """当前会话的号：cca 起的会话 CLAUDE_CONFIG_DIR 是 <号目录根>/<号>；不是 cca 起的返回空串
    （别把终端里随手跑的命令当成某个号的）。"""
    folder = os.environ.get("CLAUDE_CONFIG_DIR") or ""
    if not folder:
        return ""
    with suppress(OSError):
        real = Path(folder).resolve()          # 经符号链接起的会话也认得出是哪个号
        if real.parent == accounts_root().resolve():
            return real.name
    return ""


def config_dir(account: str | None = None) -> Path | None:
    """号的配置目录：在这个号上起 claude 时 CLAUDE_CONFIG_DIR 填它。不给号（None）是当前会话的
    （读 CLAUDE_CONFIG_DIR），不在 Claude 会话里返回 None；号名是空串（坏的记录）也返回 None，不当成当前会话。"""
    if account is not None:
        return profile_dir(account) if account else None
    folder = os.environ.get("CLAUDE_CONFIG_DIR") or ""
    return Path(folder) if folder else None


def _in_config(account: str | None, *parts: str) -> Path | None:
    folder = config_dir(account)
    return folder.joinpath(*parts) if folder is not None else None


def settings_path(account: str | None = None) -> Path | None:
    return _in_config(account, "settings.json")


def registry_dir(account: str | None = None) -> Path | None:
    """号上在跑的会话的登记表目录（每个会话一个 <pid>.json）。"""
    return _in_config(account, "sessions")


def global_config(account: str) -> Path:
    """号的全局配置 .claude.json（MCP 服务注册在这里）。"""
    return global_config_file(account)


def installed_plugins(account: str) -> dict:
    """号上装了哪些插件：{插件@市场: [{scope, projectPath, ...}]}；读不到返回空。"""
    path = profile_dir(account) / "plugins" / "installed_plugins.json"
    try:
        plugins = json.loads(path.read_text(encoding="utf-8")).get("plugins")
    except (OSError, ValueError, AttributeError):
        return {}
    return plugins if isinstance(plugins, dict) else {}


_TRANSCRIPT_PATHS: dict[str, Path] = {}


def transcript(session_id: str) -> Path | None:
    """会话的对话记录（各号共用的那份 ~/.claude/projects）；没有是 None。

    同一进程内记住上次找到的路径（仍然校验文件还在）：sideagent 的归属解析每 2 秒查一次
    同一条会话，不必每次对整个 projects 根做 glob。
    """
    cached = _TRANSCRIPT_PATHS.get(session_id)
    if cached is not None:
        try:
            if cached.is_file():
                return cached
        except OSError:
            pass
    hits = sorted(PROJECTS_DIR.glob(f"*/{session_id}.jsonl"))
    if hits:
        _TRANSCRIPT_PATHS[session_id] = hits[0]
        return hits[0]
    _TRANSCRIPT_PATHS.pop(session_id, None)
    return None


def transcript_index() -> dict[str, Path]:
    """共享对话池里 `会话编号 -> 对话记录路径` 的一次性索引。

    `transcript()` 每次都对整个 projects 做一次 glob；面板的 `sideagent latest` 一次要查几十个
    会话编号，逐个 glob 会变成几十倍目录枚举。批量查询时用这个索引一次 scandir 建好，
    优先级和原来的 `sorted(PROJECTS_DIR.glob(...))[0]` 一致（项目目录名/文件名排序后先到先得）。
    目录不存在或某层读不了时跳过，不影响其他项目目录。
    """
    projects = PROJECTS_DIR
    index: dict[str, Path] = {}
    try:
        with os.scandir(projects) as entries:
            dirs = sorted((entry.name, entry.path) for entry in entries if entry.is_dir(follow_symlinks=True))
    except OSError:
        return index
    for _dirname, dirpath in dirs:
        try:
            with os.scandir(dirpath) as files:
                items = sorted((entry.name, entry.path) for entry in files
                               if entry.name.endswith(".jsonl") and entry.is_file(follow_symlinks=True))
        except OSError:
            continue
        for filename, filepath in items:
            index.setdefault(filename[:-len(".jsonl")], Path(filepath))
    return index


def transcript_in(session_id: str, account: str | None = None) -> Path | None:
    """这个号看得见的对话记录（只找它自己的 projects；隔离号的记录只在那）。不给号是当前会话的；
    不在 Claude 会话里返回 None。"""
    projects = _in_config(account, "projects")
    hits = sorted(projects.glob(f"*/{session_id}.jsonl")) if projects is not None else []
    return hits[0] if hits else None


def link_transcript(path: Path, account: str) -> Path | None:
    """让号 account 看得见这份对话记录（resume、fork 要它）。返回**这次新建**的链接，用完由调用方删；
    共用对话目录的号本来就看得见、那里已经有同名文件（可能是这个号自己的记录）、建不成，都返回 None——
    不是这次建的东西不交给调用方删。"""
    projects = profile_dir(account) / "projects"
    if not projects.exists() or projects.resolve() == path.parent.parent.resolve():
        return None
    folder = projects / path.parent.name
    link = folder / path.name
    if link.exists() or link.is_symlink():
        return None
    try:
        folder.mkdir(parents=True, exist_ok=True)
        link.symlink_to(path)
    except OSError:
        return None
    return link


def subagent_transcript(session_id: str, agent: str, account: str = "") -> Path | None:
    """会话里工作流子代理的对话记录：projects/*/<会话>/subagents/workflows/*/agent-<编号>.jsonl。"""
    pattern = f"*/{session_id}/subagents/workflows/*/agent-{agent}.jsonl"
    names = ([account] if account else []) + [name for name in discover_profiles() if name != account]
    for base in [*(profile_dir(name) / "projects" for name in names), PROJECTS_DIR]:
        hit = next(iter(sorted(base.glob(pattern))), None)
        if hit is not None:
            return hit
    return None



# ---------------------------------------------------------------- 列出、找会话


LAST_LINE_BYTES = 200_000


def _synthetic(item: dict) -> bool:
    """Claude Code 自己补的占位回话（续会话只挂回、`/rename` 启动时的「No response requested.」）：不算它说的话。"""
    return (item.get("message") or {}).get("model") == "<synthetic>"


def _real_turn(item: dict) -> bool:
    """这条记录是不是真有人说话 / 模型回话：占位回话、只有 system-reminder 的用户消息都不算。"""
    kind = item.get("type")
    if kind == "assistant":
        return not item.get("isSidechain") and not _synthetic(item)
    if kind != "user" or item.get("isSidechain") or item.get("isMeta"):
        return False
    content = (item.get("message") or {}).get("content")
    if isinstance(content, list):
        content = " ".join(str(block.get("text") or "") for block in content
                           if isinstance(block, dict) and block.get("type") == "text")
    text = str(content or "").strip()
    return bool(text) and not (text.startswith("<system-reminder>") and text.endswith("</system-reminder>"))


def last_activity(session_id: str) -> float:
    """最后一次真有人说话或模型回话的时刻（Unix 秒）；只读文件末尾一段，找不到返回 0。

    对话记录的修改时间不准：续会话「只挂回」（换 workspace 后的 resume-bg、误搬后搬回）会往记录末尾
    写占位回话和 system-reminder，看起来像刚活动过。
    """
    path = transcript(session_id) if session_id else None
    if path is None:
        return 0.0
    try:
        size = path.stat().st_size
        with path.open("rb") as handle:
            handle.seek(max(0, size - LAST_LINE_BYTES))
            tail = handle.read().decode("utf-8", errors="replace").splitlines()
    except OSError:
        return 0.0
    for raw in reversed(tail):
        if '"timestamp"' not in raw:
            continue
        try:
            item = json.loads(raw)
        except ValueError:
            continue
        if _real_turn(item):
            with suppress(ValueError, TypeError, KeyError):
                return datetime.fromisoformat(str(item["timestamp"])).timestamp()
    return 0.0


def last_line(session_id: str) -> str:
    """对话记录里它最后说的一句话（挑选框里给人认会话用）；只读文件末尾一段。"""
    path = transcript(session_id) if session_id else None
    if path is None:
        return ""
    try:
        size = path.stat().st_size
        with path.open("rb") as handle:
            handle.seek(max(0, size - LAST_LINE_BYTES))
            tail = handle.read().decode("utf-8", errors="replace").splitlines()
    except OSError:
        return ""
    for raw in reversed(tail):
        if '"assistant"' not in raw:
            continue
        try:
            item = json.loads(raw)
        except ValueError:
            continue
        if item.get("type") != "assistant" or item.get("isSidechain") or _synthetic(item):
            continue
        for block in reversed((item.get("message") or {}).get("content") or []):
            if isinstance(block, dict) and block.get("type") == "text" and str(block.get("text") or "").strip():
                return " ".join(str(block["text"]).split())[:200]
    return ""


def recap(session_id: str) -> str:
    """Claude Code 自己写的回顾（你离开一阵再回来时显示的 recap，记录里是 away_summary）；只读文件末尾一段。"""
    path = transcript(session_id) if session_id else None
    if path is None:
        return ""
    try:
        size = path.stat().st_size
        with path.open("rb") as handle:
            handle.seek(max(0, size - LAST_LINE_BYTES * 5))
            tail = handle.read().decode("utf-8", errors="replace").splitlines()
    except OSError:
        return ""
    for raw in reversed(tail):
        if '"away_summary"' not in raw:
            continue
        with suppress(ValueError):
            item = json.loads(raw)
            if item.get("subtype") == "away_summary" and str(item.get("content") or "").strip():
                return " ".join(str(item["content"]).split())[:300]
    return ""


# 对话压缩后续接时，Claude Code 以用户身份写进来的摘要开头
COMPACT_HEADER = "This session is being continued from a previous conversation"


def _ask_text(item: dict) -> str:
    """一条 user 记录里人交给它的话；工具结果、斜杠命令回显、元信息都不算。"""
    if item.get("type") != "user" or item.get("isMeta") or item.get("isSidechain"):
        return ""
    content = (item.get("message") or {}).get("content")
    if isinstance(content, str):
        text = content
    else:
        text = " ".join(block.get("text", "") for block in content or []
                        if isinstance(block, dict) and block.get("type") == "text")
    # 斜杠命令回显、系统塞进来的通知（<task-notification>、<cross-session-message> 等都以 < 开头）、
    # 压缩后续接时自动写的摘要，都不是人交给它的话
    if text.lstrip().startswith(("<", COMPACT_HEADER)):
        return ""
    return text.strip()


def _said_text(item: dict) -> str:
    """一条 assistant 记录里它说的字（不含工具调用）。"""
    if item.get("type") != "assistant" or item.get("isSidechain"):
        return ""
    return " ".join(str(block.get("text") or "") for block in (item.get("message") or {}).get("content") or []
                    if isinstance(block, dict) and block.get("type") == "text").strip()


def recent_rounds(session_id: str, rounds: int = ATTACH_CARD_ROUNDS) -> list:
    """最近几轮问答的原话：[(问, 答)]，答取这一轮它最后说的那段；只读文件末尾一段。"""
    path = transcript(session_id) if session_id else None
    if path is None or rounds <= 0:
        return []
    try:
        size = path.stat().st_size
        with path.open("rb") as handle:
            handle.seek(max(0, size - LAST_LINE_BYTES * 5))
            tail = handle.read().decode("utf-8", errors="replace").splitlines()
    except OSError:
        return []
    found = []
    for raw in tail:
        if '"user"' not in raw and '"assistant"' not in raw:
            continue
        try:
            item = json.loads(raw)
        except ValueError:
            continue
        ask = _ask_text(item)
        if ask:
            found.append([ask, ""])
            continue
        said = _said_text(item)
        if said and found:
            found[-1][1] = said
    return [tuple(pair) for pair in found[-rounds:]]


RUNNING_STATES = ("working", "busy")


def last_ask(session_id: str) -> str:
    """人最后交给这个会话的那句话（挑选框里给人认会话用）。"""
    rounds = recent_rounds(session_id, 1)
    return " ".join(rounds[-1][0].split()) if rounds else ""


# 同一个会话在几个号下都有登记时挑哪一条：越像“正在用”的越靠前
STATE_RANK = {"busy": 0, "working": 0, "waiting": 1, "idle": 2, "blocked": 2, "done": 3}


def process_config_dir(pid: int) -> str:
    """这个进程环境里的 CLAUDE_CONFIG_DIR（读 /proc/<pid>/environ）；进程没了、读不到、没设都返回空串。"""
    if pid <= 0:
        return ""
    try:
        env = Path(f"/proc/{pid}/environ").read_bytes().split(b"\0")
    except OSError:
        return ""
    found = [item.split(b"=", 1)[1].decode(errors="replace") for item in env if item.startswith(b"CLAUDE_CONFIG_DIR=")]
    return found[0] if found else ""


def _process_account(row: dict) -> bool:
    """这条登记的号是不是那个会话进程真正用的号（看进程环境里的 CLAUDE_CONFIG_DIR，读不到就不算）。"""
    pid = int(registry_entry(str(row.get("account") or ""), str(row.get("session_id") or "")).get("pid") or 0)
    home = str(profile_dir(str(row.get("account") or "")))
    return bool(pid) and process_config_dir(pid) == home


def one_per_session(rows: list) -> list:
    """一个会话只留一行：在跑的优先；都在跑时留进程真正用的那个号（别的号的登记表里有时也会冒出它）。"""
    groups: dict = {}
    for row in rows:
        groups.setdefault(row["session_id"], []).append(row)
    out = []
    for group in groups.values():
        if len(group) > 1:
            group.sort(key=lambda one: (STATE_RANK.get(str(one.get("state") or ""), len(STATE_RANK)),
                                        not _process_account(one)))
        out.append(group[0])
    return out


def candidates(accounts: list | None = None) -> list:
    """本机各号能挂上的会话：后台会话（含已结束的）和在跑的交互会话。"""
    return candidates_checked(accounts)[0]


def candidates_checked(accounts: list | None = None, timeout: float = AGENTS_LIST_TIMEOUT) -> tuple[list, list]:
    """同 candidates，另外返回取不到的号：(行, [取不到的号])。一个号失败或超时不影响别的号。"""
    from concurrent.futures import ThreadPoolExecutor  # noqa: PLC0415

    names = list(accounts or discover_profiles())
    # 每个号要起一次 `claude agents --json`（约 0.15 秒），十个号挨个跑要 1.5 秒；并行跑
    with ThreadPoolExecutor(max_workers=max(1, min(len(names), 32))) as pool:   # 一次全发出去：慢号最多拖到 timeout，不会排第二轮
        listed = dict(zip(names, pool.map(lambda name: agents_or_none(name, timeout), names), strict=True))
    failed = [account for account in names if listed[account] is None]
    rows = []
    for account in names:
        listed[account] = listed[account] or []
        rows.extend({
                "account": account,
                "id": str(item.get("id") or str(item.get("sessionId") or "")[:8]),
                "session_id": str(item.get("sessionId") or ""),
                "name": str(item.get("name") or ""),
                "kind": str(item.get("kind") or ""),
                "cwd": str(item.get("cwd") or ""),
                "state": str(item.get("state") or item.get("status") or ""),
                "running": bool(item.get("pid")),
                # 这条登记是什么时候起的：同一会话在几个号上都有登记时，越新的越可能是它现在挂的号
                "started_at": float(item.get("startedAt") or 0) / 1000,
                "pid": item.get("pid") or 0,
                # agents 自带的状态说明（有的版本有 status 文字，且和 state 不同）
                "status_text": str(item.get("status") or "") if item.get("state") else "",
            } for item in listed[account])
    return rows, failed


def find(key: str, rows: list) -> list:
    """按编号前缀、完整会话编号或名字找；名字要完全一样。"""
    key = key.strip()
    if not key:
        return []
    exact = [row for row in rows if key in (row["id"], row["session_id"], row["name"])]
    if exact:
        return exact
    return [row for row in rows if row["session_id"].startswith(key) or row["id"].startswith(key)]


def narrow_by_name(hits: list) -> tuple[list, str]:
    """按名字对上了几段不同的对话时，挑出现在要找的那段：(这段对话的全部登记, 还是分不清时的说明)。

    同名的常常只有一段在跑，其余是早就停了的旧会话或残留登记（11-12 发给 train-h004 时，
    在跑的 bb183830 旁边还有一段从没活过的同名 e77b8edb）。所以：只有一段在跑就用它；
    都没在跑就用最近有动静的那段；好几段都在跑才真的分不清。
    """
    by_session: dict = {}
    for row in hits:
        by_session.setdefault(row["session_id"], []).append(row)
    if len(by_session) <= 1:
        return hits, ""
    live = [rows for rows in by_session.values() if any(row.get("running") for row in rows)]
    if len(live) == 1:
        return live[0], ""
    if not live:
        newest = max(by_session.values(), key=lambda rows: _last_activity(rows[0]["session_id"]))
        return newest, ""
    names = "、".join(f"{rows[0]['account']}/{rows[0]['id']}({rows[0]['name']})" for rows in live[:5])
    return [], f"Matched several running sessions: {names}; pass a full session id"


def _last_activity(session_id: str) -> float:
    path = transcript(session_id)
    try:
        return path.stat().st_mtime if path is not None else 0.0
    except OSError:
        return 0.0


def from_transcript(key: str, account: str) -> dict:
    """agents 列表里没有（普通会话已结束）：按对话记录文件找，号用调用方给的。"""
    hits = sorted(PROJECTS_DIR.glob(f"*/{key}*.jsonl"))
    if len(hits) != 1:
        return {}
    path = hits[0]
    session_id = path.stem
    cwd = ""
    with suppress(OSError), path.open(encoding="utf-8") as handle:
        for line in handle:
            if '"cwd"' in line:
                with suppress(ValueError):
                    cwd = str(json.loads(line).get("cwd") or "")
                if cwd:
                    break
    return {"account": account, "id": session_id[:8], "session_id": session_id,
            "name": session_name(path), "kind": "session", "cwd": cwd,
            "state": "ended", "running": False}


# ---------------------------------------------------------------- 在原号续会话


REGISTER_WAIT = 60
REGISTER_POLL = 0.5


def resume_launch(account: str, session: str, prompt: str = "", *, path: Path | None = None) -> tuple[list, str]:
    """`--bg --resume <完整id>` 后面该跟的启动参数，所有「续一条后台会话」的地方共用。

    返回 (启动参数, 待投递的话)。会话有名字：启动提示是 `/rename <原名>`（本地命令，不调模型，
    名字不被 CC 按提示词改掉），原提示 prompt 作为待投递的话，等会话登记好后用 deliver_after_resume 送。
    没有名字：原提示直接当启动提示，没有待投递的话。不能用 --name / -n：2.1.321+ 带 --name 续会话会分叉。
    """
    from cca.session.transcript import find_transcript  # noqa: PLC0415

    if path is None:
        path = find_transcript(str(session), profile_dir(account) / "projects")
    name = session_name(path)
    if not name:
        return ([prompt] if prompt else []), ""
    return [f"/rename {name}"], prompt


def deliver_after_resume(account: str, session: str, text: str, *, sender: dict | None = None,
                         wait: float = REGISTER_WAIT) -> str:
    """续上以后把话投进去：在 wait 秒内持续重试，直到投递成功（套接字登记出来、连得上）。

    登记表常常先于套接字开始监听写出，会话也可能还在处理 /rename，所以重试按期限而不是按次数。
    返回错误，空串是成功（text 为空也算成功）。调用方必须把非空错误报出来。
    """
    if not text:
        return ""
    deadline = time.time() + wait
    while True:
        entry = registry_entry(account, session)
        if entry.get("messagingSocketPath"):
            error = deliver(entry, text, sender or {"name": "cca"})
            if not error:
                return ""
        else:
            error = f"waited {wait:g}s; message socket did not appear on {account}"
        if time.time() >= deadline:
            return error
        time.sleep(REGISTER_POLL)


def clear_stale_registrations(account: str, full: str) -> list:
    """删掉这个号 sessions/ 里这条会话、进程已经不在的登记文件；返回删掉的文件名。

    每条续跑（换号、wake、resume-bg、发话唤醒）启动前都要调：CC 判断「是不是还在跑」时，
    碰到验证不了的旧登记（容器 / workspace 重启前留下的，pid 在新环境里不存在）会当它还在跑，
    于是另起一份新编号的副本："session X is already running in the background, so this started
    a copy"（11-11 train-h004 换号连续被复制 4 次；11-13 换 workspace 后 resume-bg 把 transfer-weka
    复制了两份）。
    """
    removed = []
    for path in (profile_dir(account) / "sessions").glob("*.json"):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(data, dict) or data.get("sessionId") != full:
            continue
        pid = int(data.get("pid") or 0)
        if pid > 0 and pid_alive(pid):
            continue
        path.unlink(missing_ok=True)
        removed.append(path.name)
        say(f"{full[:8]}: 删掉了 {account} 上进程已不在的旧登记 {path.name}（留着 CC 会当它还在跑、另起一份副本）")
    return removed


def prepare_resume(account: str, full: str, *, why: str) -> str:
    """在 account 上续跑前清理这条会话的旧痕迹；返回错误，空串表示可以启动。

    进程已不在的 sessions 登记会让 CC 以为它还在跑；旧 job 条目带着当时的 saved options，
    `--bg --resume` 见到本次选项对不上也会另起新编号副本（"started a copy as …"）。两样都在
    启动前清掉；旧 job 的 tmp 由 drop_stale_job 暂存，续上后再 restore。
    """
    clear_stale_registrations(account, full)
    from cca.account import lifecycle  # noqa: PLC0415 - 延迟导入，避免号生命周期与本模块互相导入

    return lifecycle.drop_stale_job(account, full, why=why)


def resume_quietly(account: str, session_id: str, cwd: str = "") -> str:
    """在原号把一条后台会话重新挂上：编号、名字、原设置都不变，不跑模型。返回错误，空串是成功。"""
    return wake({"account": account, "session_id": session_id, "kind": "background", "cwd": cwd})


def wake(row: dict) -> str:  # noqa: PLR0911 - 每种启动前失败都给一句明确原因
    """没在跑：在原号接着跑。原来是后台会话就不带参数（保留编号和原设置）。返回错误，空串是成功。"""
    # 必须用完整会话编号：只给前 8 位，claude 会复制出一个新编号的会话（实测）
    account, session_id = str(row["account"]), str(row["session_id"])
    if len(session_id) < FULL_SESSION_ID_LEN:
        return f"Incomplete session id: {session_id}; pass a full id to resume unchanged"
    # 有名字时启动提示换成 /rename 保住原名；用户的话唤醒后由外层 deliver，这里不用管 pending
    launch, _pending = resume_launch(account, session_id)
    problem = prepare_resume(account, session_id, why="clear stale registrations before wake to avoid a copied session")
    if problem:
        return problem
    args = ["--bg", "--resume", session_id, *launch]
    if row["kind"] != "background":
        # 普通会话：没有存下的设置，接着跑时一律全部自动批准，后台不会卡在等确认
        args += ["--permission-mode", "bypassPermissions"]
    from cca.api.client import api_launch_args  # noqa: PLC0415 - 起进程时才需要
    from cca.env import LaunchBlocked, session_env  # noqa: PLC0415 - env 顶部导入本模块族，延迟破环
    from cca.session.transcript import clean_for_resume  # noqa: PLC0415

    cmd = [_claude(), *api_launch_args(account, args)]

    cleaned = clean_for_resume(account, session_id)
    if cleaned:
        say(f"Cleaned {cleaned.describe()}; resuming")
    # 起会话统一走 session_env：代理注入、地区检查、出口时区、语言。
    try:
        env = session_env(account)
    except LaunchBlocked as exc:
        return f"Failed to start: {exc}"
    cwd = row["cwd"] if row["cwd"] and Path(row["cwd"]).is_dir() else None
    try:
        out = subprocess.run(  # noqa: S603 - 参数由本模块拼好
            cmd, env=env, cwd=cwd, capture_output=True, text=True, timeout=60, check=False,
            stdin=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError) as exc:
        return f"Failed to start: {exc}"
    if out.returncode != 0:
        return ((out.stderr or out.stdout or "").strip().splitlines() or ["failed to start"])[-1]
    # 别处（面板点开、守护进程自己拉起）刚把它续上，我们这一下被 CC 复制成了副本：副本删掉，
    # 原会话在跑就算成功（11-30 换 workspace 后 resume-bg 和面板前后脚，复制出 train-improve-parsed-pnueli）
    copy = drop_copy(account, f"{out.stdout or ''}\n{out.stderr or ''}")
    deadline = time.time() + WAKE_TIMEOUT
    while time.time() < deadline:
        if registry_entry(account, session_id):
            from cca.session import job_tmp  # noqa: PLC0415

            job_tmp.restore(account, session_id, background_repair=True)   # 之前换号 / 清条目时暂存的临时文件
            return ""
        time.sleep(0.5)
    tail = f" (CC created a copy {copy}, removed)" if copy else ""
    return f"Waited {WAKE_TIMEOUT}s and did not see it in the registry{tail}"


COPY_RE = re.compile(r"started a copy as\s+([0-9a-fA-F][0-9a-fA-F-]{5,})")


def drop_copy(account: str, output: str) -> str:
    """续跑输出里有「started a copy as X」：把副本 X 停掉、从面板删掉，返回它的短编号；没有返回空串。"""
    found = COPY_RE.search(output)
    if not found:
        return ""
    short = found.group(1)[:8]
    from cca.session.push import _run_claude  # noqa: PLC0415

    with suppress(OSError, subprocess.SubprocessError):
        _run_claude(["stop", short], account, capture=True, timeout=60)
        time.sleep(2)
        _run_claude(["rm", short], account, capture=True, timeout=60)
    return short


# ---------------------------------------------------------------- 按会话发话（不挂上）


def registration_rank(row: dict) -> tuple:
    """同一会话的几条登记里，哪条是它现在挂的号：在跑的 > 没停的（越新越前）> stopped / failed。

    handoff 会把源号的登记标成 stopped、在目标号续跑，所以 stopped 那条通常是旧的。
    """
    stopped = str(row.get("state") or "") in ("stopped", "failed")
    return (not row.get("running"), stopped, -float(row.get("started_at") or 0))


def locate(key: str, fallback: str = "", *, account: str = "") -> tuple:
    """按编号前缀 / 完整编号 / 标题找会话的全部登记，按「现在挂的号」排好。返回 (登记列表, 错误)。

    account 给了就只在这个号上找。哪个号都没登记的（已经退出的普通会话）按对话记录找，号先记成 fallback。
    """
    hits, ambiguous = narrow_by_name(find(key, candidates([account] if account else None)))
    if ambiguous:
        return [], f"{key} {ambiguous}"
    if not hits:
        row = from_transcript(key, fallback or account)
        hits = [row] if row else []
    if not hits:
        return [], f"Session not found: {key}; use cca sessions --all to see full ids"
    return sorted(hits, key=registration_rank), ""


def deliver_or_wake(hits: list, text: str, sender: dict, *, account: str = "", usable=None,  # noqa: PLR0913
                    move=None) -> dict:
    """给 locate 找到的那条会话发一句话，**不挂上**：它在跑就直接投，没在跑就先唤醒再投。

    返回 {account, session_id, label, woke} 或 {error}。sender 是发话人的登记条目（含 sessionId、
    messagingSocketPath、name、account），对方回话照原生跨会话消息回到它那里。
    usable(号) 返回这个号用不了的原因（空串 = 能用）：会话挂的号额度用满时，换一个能用的号唤醒，
    同一段对话接着跑；都用不了就说清楚，不硬起。account 给了就只在这个号上唤醒。
    move(号) 返回这个号上的会话该换去的号（空串 = 没有），见 accounts_api.move_target。
    """
    session_id = hits[0]["session_id"]
    if session_id == str(sender.get("sessionId") or ""):
        return {"error": "This is yourself"}
    label = next((row["name"] for row in hits if row.get("name")), "") or session_name(transcript(session_id))
    for row in hits:
        entry = registry_entry(row["account"], session_id)
        if entry.get("messagingSocketPath"):
            error = deliver(entry, text, sender)
            return {"error": error} if error else {
                "account": row["account"], "session_id": session_id, "label": label, "woke": False}
    row, why = _wake_target(hits, account=account, usable=usable, move=move)
    if row is None:
        return {"error": f"{label or session_id[:8]} is not running and no account can wake it: {why}"}
    error = wake(row)
    if error:
        return {"error": f"{row['account']}/{session_id[:8]} failed to wake: {error}"}
    # 刚唤醒的会话：登记先出来、套接字晚一点开始监听，会话还可能在处理 /rename——按期限重试着投
    error = deliver_after_resume(row["account"], session_id, text, sender=sender, wait=WAKE_DELIVER_WAIT)
    return {"error": error} if error else {
        "account": row["account"], "session_id": session_id, "label": label, "woke": True}


def _wake_target(hits: list, *, account: str, usable, move) -> tuple:
    """没在跑的会话在哪个号上唤醒：按登记顺序挑第一个能用的号；都不行就换号（move 挑，和 watchdog 同一条规则）。

    返回 (row, 原因)：row 为 None 时原因说清每个号为什么不行。
    """
    tried = []
    for row in hits:
        if not row["account"]:
            continue                            # 哪个号都没登记的会话（只找到对话记录）：没有原号可试
        why = usable(row["account"]) if usable else ""
        if not why:
            return row, ""
        tried.append(f"{row['account']} ({why})")
    source = hits[0]["account"]
    if move and source and not account:
        spare = move(source)
        if spare:
            # 换号接着跑：这个号上没有它的后台登记，按普通会话起（全部自动批准，后台不会卡在等确认）
            return {**hits[0], "account": spare, "kind": "session"}, ""
        tried.append("no usable account (must share the project pool; ACP and isolated accounts cannot attach)")
    return None, ", ".join(tried) or "no candidates"


def deliver(entry: dict, text: str, sender: dict) -> str:
    """往一个在跑会话的消息套接字投一条原生跨会话消息。返回错误，空串是成功。"""
    target = str(entry.get("messagingSocketPath") or "")
    if not target:
        return "it is not running"
    address = f"uds:{sender.get('messagingSocketPath') or ''}"
    from_name = str(sender.get("name") or "sideagent")
    body = (f'<cross-session-message from="{address}" from-name="{from_name}" from-mode="bypass">\n'
            f"{text.replace('</cross-session-message>', '</cross-session-message >')}\n"
            "</cross-session-message>")
    frame = {"msgV": 1, "msg_id": str(uuid.uuid4()), "type": "user",
             "message": {"role": "user", "content": body}, "priority": "next", "from": address}
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sock.settimeout(3)
    try:
        sock.connect(target)
        sock.sendall((json.dumps(frame, ensure_ascii=False) + "\n").encode("utf-8"))
    except OSError as exc:
        return f"cannot send: {exc}"
    finally:
        sock.close()
    return ""


