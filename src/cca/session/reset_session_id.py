"""重置一条或全部会话的 session id：保留对话正文，只改会话标识和状态。

Claude Code 每次请求都带 `X-Claude-Code-Session-Id` 和 `metadata.user_id.session_id`。
`--resume <旧> --fork-session` 会另写一份 transcript，能换 id 但可能让 prompt cache 不命中；
这个命令原地改：

- 共享池 / 隔离号的 `<会话id>.jsonl` 和 `<会话id>/`（subagents、tool-results）：
  只改 JSON 里的 `sessionId` / `session_id` 字段和文件名/目录名，**不动对话正文里的旧字符串**
  （正文改了会改 prompt 前缀，缓存就不命中了）
- 各号目录里的 `session-env/<会话id>`、`file-history/<会话id>`（只改名）、
  `history.jsonl` / `.claude.json` 的会话字段，以及进程已不在的 `sessions/*.json` 旧登记（删掉）
- cca 自己的 `sessions/<会话id>.json`、`inbox/<会话id>/`、`sideagents/.sync-<会话id>.beat`、
  sideagent 状态和 transcript 缓存里的旧 id（这些是状态/日志，全量替换）

`--all` 一次性给共享池和各号目录里找到的全部会话各生成一个新 UUID，并同步所有引用；
会话必须已停（有活着的会话或 sideagent 时拒绝）。默认把改写前的文件备份到
`<accounts>/_session-backups/reset-session-id-<旧前8位>-<新前8位>/`（`--all` 用
`reset-session-id-all-<时间>/`）；`--no-backup` 跳过。插件 store（如 translator 的
`session:<sha256(sessionId)>` 键）会同步重算 key 并更新 sessionId。
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import shutil
import tempfile
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path

from cca.cli import parse_flags
from cca.config import RESET_SESSION_ID_USAGE
from cca.errors import die, say
from cca.paths import accounts_root, shared_dir, shared_pool_root, state_dir
from cca.proc import pid_alive

UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
TERM_RE = re.compile(r"^[0-9a-fA-F-]{8,36}$")
SESSION_KEYS = rb'sessionId|session_id|lastSessionId|parentSessionId'
SESSION_FIELD_KEYS = ("sessionId", "session_id", "lastSessionId", "parentSessionId")
STORE_SESSION_KEY_RE = re.compile(r"^session:[0-9a-f]{64}$")
SHORT_ID_LEN = 8
CHUNK_BYTES = 4 * 1024 * 1024


@dataclass
class BatchPlan:
    mapping: dict[str, str]
    key_files: list[Path] = field(default_factory=list)
    raw_files: list[Path] = field(default_factory=list)
    renames: list[tuple[Path, Path]] = field(default_factory=list)
    remove_files: list[Path] = field(default_factory=list)

    @property
    def content_files(self) -> list[Path]:
        return sorted(set(self.key_files) | set(self.raw_files))


@dataclass
class Plan:
    old: str
    new: str
    key_files: list[Path] = field(default_factory=list)   # 只换 JSON 会话字段，保留正文
    raw_files: list[Path] = field(default_factory=list)   # 状态/日志，全量替换
    renames: list[tuple[Path, Path]] = field(default_factory=list)
    remove_files: list[Path] = field(default_factory=list)

    @property
    def content_files(self) -> list[Path]:
        return sorted(set(self.key_files) | set(self.raw_files))


def _dedupe(paths) -> list[Path]:
    out, seen = [], set()
    for path in paths:
        if path in seen:
            continue
        seen.add(path)
        out.append(path)
    return out


def _project_roots() -> list[Path]:
    """共享对话池 + 各隔离号自己的 projects 目录（去重、避开软链重复）。"""
    roots: list[Path] = []
    seen: set[Path] = set()
    candidates = [shared_pool_root()]
    root = accounts_root()
    if root.is_dir():
        for profile in sorted(root.iterdir()):
            if profile.is_dir() and not profile.name.startswith((".", "_")):
                candidates.append(profile / "projects")
    for candidate in candidates:
        if not candidate.is_dir():
            continue
        try:
            real = candidate.resolve()
        except OSError:
            continue
        if real in seen:
            continue
        seen.add(real)
        roots.append(real)
    return roots


def _profile_dirs() -> list[Path]:
    """各号配置目录（跳过 . / _ 开头的内部目录）。"""
    root = accounts_root()
    if not root.is_dir():
        return []
    return [p for p in sorted(root.iterdir())
            if p.is_dir() and not p.name.startswith((".", "_"))]


def _add_session_id(out: set[str], value: object) -> None:
    if not isinstance(value, str):
        return
    text = value.strip().lower()
    if UUID_RE.fullmatch(text):
        out.add(text)


def _walk_session_fields(value: object, out: set[str]) -> None:
    if isinstance(value, dict):
        for key, item in value.items():
            if key in ("sessionId", "session_id", "lastSessionId", "parentSessionId"):
                _add_session_id(out, item)
            else:
                _walk_session_fields(item, out)
    elif isinstance(value, list):
        for item in value:
            _walk_session_fields(item, out)


def _scan_project_sessions() -> tuple[dict[Path, str], dict[Path, str], set[Path]]:
    """扫共享池和隔离号的 projects：返回 UUID transcript/sidecar 映射和全部根 transcript。"""
    transcripts: dict[Path, str] = {}
    sidecars: dict[Path, str] = {}
    all_jsonl: set[Path] = set()
    for root in _project_roots():
        try:
            projects = sorted(p for p in root.iterdir() if p.is_dir())
        except OSError:
            continue
        for project in projects:
            try:
                entries = list(project.iterdir())
            except OSError:
                continue
            for entry in entries:
                try:
                    real = entry.resolve()
                except OSError:
                    continue
                if entry.is_file() and entry.suffix == ".jsonl":
                    all_jsonl.add(real)
                    if UUID_RE.fullmatch(entry.stem.lower()):
                        transcripts[real] = entry.stem.lower()
                elif entry.is_dir() and UUID_RE.fullmatch(entry.name.lower()):
                    sidecars[real] = entry.name.lower()
    return transcripts, sidecars, all_jsonl


def _collect_all_session_ids(transcripts: dict[Path, str], sidecars: dict[Path, str]) -> set[str]:
    """找出所有需要换的 session id：transcript/sidecar 以及各号与 cca 状态里登记过的。"""
    ids: set[str] = set(transcripts.values()) | set(sidecars.values())
    for profile in _profile_dirs():
        for sub in ("session-env", "file-history"):
            folder = profile / sub
            if folder.is_dir():
                for entry in folder.iterdir():
                    if entry.is_dir() and UUID_RE.fullmatch(entry.name.lower()):
                        ids.add(entry.name.lower())
        registry = profile / "sessions"
        if registry.is_dir():
            for entry in sorted(registry.glob("*.json")):
                try:
                    data = json.loads(entry.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    continue
                if isinstance(data, dict):
                    _add_session_id(ids, data.get("sessionId"))
        history = profile / "history.jsonl"
        if history.is_file():
            try:
                with history.open(encoding="utf-8", errors="replace") as fh:
                    for line in fh:
                        try:
                            data = json.loads(line)
                        except ValueError:
                            continue
                        if isinstance(data, dict):
                            _add_session_id(ids, data.get("sessionId"))
            except OSError:
                pass
        config = profile / ".claude.json"
        if config.is_file():
            try:
                _walk_session_fields(json.loads(config.read_text(encoding="utf-8")), ids)
            except (OSError, ValueError):
                pass
    cca = state_dir()
    sessions_dir = cca / "sessions"
    if sessions_dir.is_dir():
        for entry in sessions_dir.iterdir():
            if entry.is_file() and entry.suffix == ".json":
                _add_session_id(ids, entry.stem)
                try:
                    data = json.loads(entry.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    data = None
                if isinstance(data, dict):
                    _add_session_id(ids, data.get("session"))
                    for key in ("sessionId", "session_id", "parentSessionId"):
                        _add_session_id(ids, data.get(key))
    inbox = cca / "inbox"
    if inbox.is_dir():
        for entry in inbox.iterdir():
            if entry.is_dir():
                _add_session_id(ids, entry.name)
    sideagents = cca / "sideagents"
    if sideagents.is_dir():
        for entry in sideagents.iterdir():
            name = entry.name
            if entry.is_file() and name.startswith(".sync-") and name.endswith(".beat"):
                _add_session_id(ids, name[len(".sync-"):-len(".beat")])
            elif entry.is_dir():
                try:
                    state = json.loads((entry / "state.json").read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    continue
                if isinstance(state, dict):
                    for key in ("owner_session", "session_id", "session", "parentSessionId"):
                        _add_session_id(ids, state.get(key))
    moves = cca / "moves.jsonl"
    if moves.is_file():
        try:
            with moves.open(encoding="utf-8", errors="replace") as fh:
                for line in fh:
                    try:
                        data = json.loads(line)
                    except ValueError:
                        continue
                    if isinstance(data, dict):
                        _add_session_id(ids, data.get("session"))
        except OSError:
            pass
    return ids


def _resolve_session(term: str) -> tuple[str, Path]:
    """按完整编号或唯一前缀找 transcript；返回 (完整旧编号, transcript 路径)。"""
    text = term.strip().lower()
    if not TERM_RE.fullmatch(text):
        die(f"{term!r} 不像会话编号（要完整 UUID 或至少 8 位前缀）。用法: {REFRESH_ID_USAGE}")
    exact: list[Path] = []
    prefix: list[Path] = []
    for root in _project_roots():
        exact.extend(p.resolve() for p in root.glob(f"*/{text}.jsonl") if p.is_file())
        if len(text) >= SHORT_ID_LEN:
            prefix.extend(p.resolve() for p in root.glob(f"*/{text}*.jsonl") if p.is_file())
    hits = _dedupe(exact or prefix)
    if not hits:
        die(f"找不到会话 {term!r} 的 transcript；cca sessions 看共享池清单")
    if len(hits) > 1:
        for path in hits[:20]:
            say(f"  {path.stem}")
        die(f"{term!r} 匹配到 {len(hits)} 条会话，请给更长的前缀或完整 id")
    return hits[0].stem, hits[0]


def _session_paths(old: str) -> tuple[list[Path], list[Path]]:
    transcripts, sidecars = [], []
    for root in _project_roots():
        transcripts.extend(p.resolve() for p in root.glob(f"*/{old}.jsonl") if p.is_file())
        sidecars.extend(p.resolve() for p in root.glob(f"*/{old}") if p.is_dir())
    return _dedupe(transcripts), _dedupe(sidecars)


def _walk_files(folder: Path) -> list[Path]:
    if not folder.is_dir():
        return []
    return sorted(p for p in folder.rglob("*") if p.is_file() and not p.is_symlink())


def _alive_pid(value: object) -> bool:
    try:
        return pid_alive(int(value))
    except (TypeError, ValueError):
        return False


def _live_reason(old: str) -> str | None:
    """会话或它名下的 sideagent 还在跑时返回原因。"""
    from cca.session.transcript import session_live  # noqa: PLC0415 - 避免顶部循环

    if os.environ.get("CLAUDE_CODE_SESSION_ID") == old or session_live(old):
        return (f"{old[:8]} 还有活着的 claude 进程在用这个 id；进程会在旧文件上继续写。"
                f"先停掉它（cca <号> stop {old[:8]}，交互会话先退出），再跑这个命令")
    sideagents = state_dir() / "sideagents"
    if not sideagents.is_dir():
        return None
    for folder in sorted(sideagents.iterdir()):
        state_file = folder / "state.json"
        if not folder.is_dir() or not state_file.is_file():
            continue
        try:
            state = json.loads(state_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(state, dict):
            continue
        if old not in (state.get("session_id"), state.get("owner_session")):
            continue
        if any(_alive_pid(state.get(key)) for key in ("pid", "child_pid")):
            return f"sideagent {folder.name} 还在跑（pid {state.get('pid')}），先停掉再换 id"
    return None


def _check_live(old: str) -> None:
    reason = _live_reason(old)
    if reason:
        die(reason)


def _sid_hash(sid: str) -> str:
    return hashlib.sha256(sid.strip().encode()).hexdigest()


def _plugin_store_files() -> list[Path]:
    roots = [shared_dir() / "plugins" / "store"]
    for profile in _profile_dirs():
        roots.append(profile / "plugins" / "store")
    out: list[Path] = []
    seen: set[Path] = set()
    for root in roots:
        if not root.is_dir():
            continue
        try:
            real_root = root.resolve()
        except OSError:
            continue
        for path in sorted(real_root.glob("*.json")):
            try:
                real = path.resolve()
            except OSError:
                continue
            if real in seen or not real.is_file() or path.is_symlink():
                continue
            seen.add(real)
            out.append(real)
    return out


def _replace_store_session_fields(value, mapping: dict[str, str]) -> bool:
    changed = False
    if isinstance(value, dict):
        for key, item in value.items():
            if key in SESSION_FIELD_KEYS and isinstance(item, str):
                low = item.strip().lower()
                if low in mapping and item != mapping[low]:
                    value[key] = mapping[low]
                    changed = True
            elif isinstance(item, (dict, list)):
                changed = _replace_store_session_fields(item, mapping) or changed
    elif isinstance(value, list):
        for item in value:
            if isinstance(item, (dict, list)):
                changed = _replace_store_session_fields(item, mapping) or changed
    return changed


def _migrate_plugin_store(path: Path, mapping: dict[str, str], backup_root: Path | None,
                          *, dry_run: bool = False) -> tuple[int, int]:
    """返回 (changed_files, changes)；迁移插件 store 中 session:<sha256> key 及 sessionId 字段。"""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return 0, 0
    if not isinstance(data, dict):
        return 0, 0
    new_data: dict = {}
    changes = 0
    for key, value in data.items():
        old_sid = None
        if isinstance(key, str) and STORE_SESSION_KEY_RE.fullmatch(key) and isinstance(value, dict):
            sid = value.get("sessionId")
            if isinstance(sid, str) and sid.strip().lower() in mapping:
                old_sid = sid.strip().lower()
        val_changed = _replace_store_session_fields(value, mapping)
        new_key = key
        if old_sid is not None:
            new_key = "session:" + _sid_hash(mapping[old_sid])
        key_changed = new_key != key
        if val_changed or key_changed:
            changes += 1
        if new_key in new_data:
            die(f"插件 store 迁移目标 key 冲突: {path}")
        new_data[new_key] = value
    if not changes:
        return 0, 0
    if dry_run:
        return 1, changes
    if backup_root is not None:
        backup = _backup_path(backup_root, path)
        backup.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(path, backup)
    mode = path.stat().st_mode & 0o7777
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".reset-session-id", dir=str(path.parent))
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(new_data, fh, ensure_ascii=False, separators=(",", ":"))
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    return 1, changes


def _migrate_plugin_stores(mapping: dict[str, str], backup_root: Path | None,
                           *, dry_run: bool = False) -> tuple[int, int]:
    files = changes = 0
    for path in _plugin_store_files():
        with contextlib.suppress(OSError):
            changed, count = _migrate_plugin_store(path, mapping, backup_root, dry_run=dry_run)
            files += changed
            changes += count
    return files, changes


def _plan_renames(plan: Plan, old: str, new: str) -> None:
    accounts = accounts_root()
    if accounts.is_dir():
        for profile in sorted(accounts.iterdir()):
            if not profile.is_dir() or profile.name.startswith((".", "_")):
                continue
            for sub in ("session-env", "file-history"):
                src = profile / sub / old
                if src.exists():
                    plan.renames.append((src, profile / sub / new))
            registry_dir = profile / "sessions"
            if registry_dir.is_dir():
                for entry in sorted(registry_dir.glob("*.json")):
                    try:
                        data = json.loads(entry.read_text(encoding="utf-8"))
                    except (OSError, ValueError):
                        continue
                    if not isinstance(data, dict) or data.get("sessionId") != old:
                        continue
                    if _alive_pid(data.get("pid")):
                        die(
                            f"{profile.name} 上还有登记里的会话进程 pid {data.get('pid')} 在用 {old[:8]}；"
                            "先停掉再换"
                        )
                    plan.remove_files.append(entry)
            for name in ("history.jsonl", ".claude.json"):
                path = profile / name
                if path.is_file():
                    plan.key_files.append(path)

    cca = state_dir()
    if cca.is_dir():
        plan.raw_files.extend(_walk_files(cca))
        for src in (
            cca / "sessions" / f"{old}.json",
            cca / "inbox" / old,
            cca / "sideagents" / f".sync-{old}.beat",
        ):
            if src.exists():
                plan.renames.append((src, src.with_name(src.name.replace(old, new))))
    cache = accounts / ".cache" / "transcripts.json"
    if cache.is_file():
        plan.raw_files.append(cache)
    if accounts.is_dir():
        for entry in sorted(accounts.iterdir()):
            if entry.is_file() and not entry.name.endswith(".lock"):
                plan.raw_files.append(entry)


def build_plan(old: str, new: str) -> Plan:
    plan = Plan(old=old, new=new)
    if old == new:
        die("新旧 session id 相同")
    transcripts, sidecars = _session_paths(old)
    if not transcripts:
        die(f"找不到 {old} 的 transcript 文件")
    for path in transcripts:
        plan.key_files.append(path)
        plan.renames.append((path, path.with_name(f"{new}.jsonl")))
    for sidecar in sidecars:
        plan.renames.append((sidecar, sidecar.with_name(new)))
        for path in _walk_files(sidecar):
            if path.suffix in (".jsonl", ".json"):
                plan.key_files.append(path)
    _plan_renames(plan, old, new)
    plan.key_files = _dedupe(sorted(set(plan.key_files)))
    plan.raw_files = _dedupe(sorted(set(plan.raw_files)))
    for _, dst in plan.renames:
        if dst.exists():
            die(f"目标路径已存在，拒绝覆盖: {dst}")
    for root in _project_roots():
        if list(root.glob(f"*/{new}.jsonl")) or list(root.glob(f"*/{new}")):
            die(f"新 session id {new} 已经有会话文件，换一个")
    return plan


def build_all_plan(skip_ids: set[str] | None = None) -> BatchPlan:
    """给全部会话各生成一个新 UUID，并列出所有要改的文件/改名/删除。"""
    transcripts, sidecars, all_jsonl = _scan_project_sessions()
    all_ids = _collect_all_session_ids(transcripts, sidecars)
    ids = all_ids - (skip_ids or set())
    if not ids:
        die("找不到可换的会话（共享池和各号目录里都没有已停的 session id）")
    mapping: dict[str, str] = {}
    used = set(ids)
    for old in sorted(ids):
        new = str(uuid.uuid4())
        while new in used:
            new = str(uuid.uuid4())
        mapping[old] = new
        used.add(new)
    plan = BatchPlan(mapping=mapping)
    plan.key_files.extend(sorted(all_jsonl))
    for path, old in sorted(transcripts.items()):
        if old in mapping:
            plan.renames.append((path, path.with_name(f"{mapping[old]}.jsonl")))
    for path, old in sorted(sidecars.items()):
        if old not in mapping:
            continue
        new = mapping[old]
        plan.renames.append((path, path.with_name(new)))
        for child in _walk_files(path):
            if child.suffix in (".jsonl", ".json"):
                plan.key_files.append(child.resolve())
    for profile in _profile_dirs():
        for sub in ("session-env", "file-history"):
            folder = profile / sub
            if not folder.is_dir():
                continue
            for entry in sorted(folder.iterdir()):
                if entry.is_dir() and entry.name.lower() in mapping:
                    plan.renames.append((entry, folder / mapping[entry.name.lower()]))
        registry = profile / "sessions"
        if registry.is_dir():
            for entry in sorted(registry.glob("*.json")):
                try:
                    data = json.loads(entry.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    continue
                if not isinstance(data, dict):
                    continue
                sid = str(data.get("sessionId") or "").strip().lower()
                if sid not in mapping:
                    continue
                if _alive_pid(data.get("pid")):
                    die(f"{profile.name} 上还有登记里的会话进程 pid {data.get('pid')} "
                        f"在用 {sid[:8]}；先停掉再换")
                plan.remove_files.append(entry)
        for name in ("history.jsonl", ".claude.json"):
            path = profile / name
            if path.is_file():
                plan.key_files.append(path)
    cca = state_dir()
    if cca.is_dir():
        plan.raw_files.extend(_walk_files(cca))
        sessions_dir = cca / "sessions"
        if sessions_dir.is_dir():
            for entry in sorted(sessions_dir.iterdir()):
                if entry.is_file() and entry.name.lower().endswith(".json") and entry.stem.lower() in mapping:
                    new = mapping[entry.stem.lower()]
                    plan.renames.append((entry, entry.with_name(f"{new}.json")))
        inbox = cca / "inbox"
        if inbox.is_dir():
            for entry in sorted(inbox.iterdir()):
                if entry.is_dir() and entry.name.lower() in mapping:
                    plan.renames.append((entry, entry.with_name(mapping[entry.name.lower()])))
        sideagents = cca / "sideagents"
        if sideagents.is_dir():
            for entry in sorted(sideagents.iterdir()):
                name = entry.name
                if entry.is_file() and name.startswith(".sync-") and name.endswith(".beat"):
                    old = name[len(".sync-"):-len(".beat")].lower()
                    if old in mapping:
                        plan.renames.append((entry, entry.with_name(f".sync-{mapping[old]}.beat")))
    accounts = accounts_root()
    cache = accounts / ".cache" / "transcripts.json"
    if cache.is_file():
        plan.raw_files.append(cache)
    if accounts.is_dir():
        for entry in sorted(accounts.iterdir()):
            if entry.is_file() and not entry.name.endswith(".lock"):
                plan.raw_files.append(entry)
    plan.key_files = _dedupe(sorted(set(plan.key_files)))
    plan.raw_files = _dedupe(sorted(set(plan.raw_files)))
    plan.renames = _dedupe(plan.renames)
    plan.remove_files = _dedupe(sorted(set(plan.remove_files)))
    for src, dst in plan.renames:
        if src == dst:
            continue
        if dst.exists():
            die(f"目标路径已存在，拒绝覆盖: {dst}")
    return plan


def _copy_replaced(src, dst, old: bytes, new: bytes) -> int:
    """按块替换，保留原始字节不变；返回替换处数。"""
    overlap = len(old) - 1
    carry = b""
    count = 0
    while True:
        chunk = src.read(CHUNK_BYTES)
        if not chunk:
            if carry:
                count += carry.count(old)
                dst.write(carry.replace(old, new))
            return count
        buf = carry + chunk
        while True:
            index = buf.find(old)
            if index < 0:
                if len(buf) > overlap:
                    dst.write(buf[:-overlap])
                    buf = buf[-overlap:]
                break
            if index + len(old) > len(buf):
                if index:
                    dst.write(buf[:index])
                    buf = buf[index:]
                break
            if index:
                dst.write(buf[:index])
            dst.write(new)
            count += 1
            buf = buf[index + len(old):]
        carry = buf


def _backup_path(backup_root: Path, path: Path) -> Path:
    home = Path.home()
    try:
        rel = path.relative_to(home)
    except ValueError:
        rel = Path("_external") / str(path).lstrip("/")
    return backup_root / rel


def _replace_with(path: Path, raw: bool, old_b: bytes, new_b: bytes, backup_root: Path | None) -> int:
    if not path.is_file() or path.is_symlink():
        return 0
    mode = path.stat().st_mode & 0o7777
    try:
        fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".reset-session-id", dir=str(path.parent))
    except OSError:
        return 0
    tmp = Path(tmp_name)
    try:
        count = 0
        with os.fdopen(fd, "wb") as dst, path.open("rb") as src:
            if raw:
                count = _copy_replaced(src, dst, old_b, new_b)
            else:
                pattern = re.compile(rb'("(?:' + SESSION_KEYS + rb')"\s*:\s*")' + re.escape(old_b) + rb'(")')
                for line in src:
                    new_line, hits = pattern.subn(lambda m: m.group(1) + new_b + m.group(2), line)
                    count += hits
                    dst.write(new_line)
        if not count:
            tmp.unlink(missing_ok=True)
            return 0
        if backup_root is not None:
            backup = _backup_path(backup_root, path)
            backup.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(path, backup)
        os.chmod(tmp, mode)
        os.replace(tmp, path)
        return count
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def replace_file(path: Path, old_b: bytes, new_b: bytes, backup_root: Path | None) -> int:
    """全量替换一个状态文件里的旧 id（测试/脚本用）。"""
    return _replace_with(path, True, old_b, new_b, backup_root)


def replace_session_keys(path: Path, old_b: bytes, new_b: bytes, backup_root: Path | None) -> int:
    """只替换 JSON 里的会话字段，保留对话正文。"""
    return _replace_with(path, False, old_b, new_b, backup_root)


def apply_plan(plan: Plan, *, backup_root: Path | None) -> dict:
    old_b, new_b = plan.old.encode(), plan.new.encode()
    changed = replacements = 0
    store_files, store_changes = _migrate_plugin_stores({plan.old: plan.new}, backup_root)
    for path in plan.key_files:
        with contextlib.suppress(OSError):
            count = replace_session_keys(path, old_b, new_b, backup_root)
            if count:
                changed += 1
                replacements += count
    for path in plan.raw_files:
        with contextlib.suppress(OSError):
            count = replace_file(path, old_b, new_b, backup_root)
            if count:
                changed += 1
                replacements += count
    moved = 0
    for src, dst in plan.renames:
        if src.exists():
            dst.parent.mkdir(parents=True, exist_ok=True)
            src.rename(dst)
            moved += 1
    removed = 0
    for path in plan.remove_files:
        with contextlib.suppress(OSError):
            if backup_root is not None and path.is_file():
                backup = _backup_path(backup_root, path)
                backup.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(path, backup)
            path.unlink()
            removed += 1
    return {"changed": changed, "replacements": replacements, "moved": moved, "removed": removed,
            "store_files": store_files, "store_changes": store_changes}


KEY_MAP_RE = re.compile(rb'("(?:' + SESSION_KEYS + rb')"\s*:\s*")([^"]*)(")')


def _copy_replaced_many(src, dst, mapping_b: dict[bytes, bytes], pattern: re.Pattern) -> int:
    """按块替换多个旧 id，处理块边界；返回替换处数。"""
    max_len = max(len(key) for key in mapping_b)
    carry = b""
    count = 0
    while True:
        chunk = src.read(CHUNK_BYTES)
        if not chunk:
            if carry:
                for match in pattern.finditer(carry):
                    new = mapping_b.get(match.group(0))
                    if new is not None:
                        count += 1
                dst.write(pattern.sub(lambda m: mapping_b.get(m.group(0), m.group(0)), carry))
            return count
        buf = carry + chunk
        cut_base = len(buf) - (max_len - 1)
        last = 0
        for match in pattern.finditer(buf):
            if match.start() >= cut_base:
                break
            if match.start() > last:
                dst.write(buf[last:match.start()])
            new = mapping_b.get(match.group(0))
            if new is None:
                dst.write(match.group(0))
            else:
                dst.write(new)
                count += 1
            last = match.end()
        cut = max(last, cut_base)
        cut = min(cut, len(buf))
        if last < cut:
            dst.write(buf[last:cut])
        carry = buf[cut:]


def _replace_keys_map(path: Path, mapping_b: dict[bytes, bytes], backup_root: Path | None) -> int:
    if not path.is_file() or path.is_symlink():
        return 0
    mapping_lower = {key.lower(): value for key, value in mapping_b.items()}
    mode = path.stat().st_mode & 0o7777
    try:
        fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".reset-session-id", dir=str(path.parent))
    except OSError:
        return 0
    tmp = Path(tmp_name)

    def repl(match: re.Match) -> bytes:
        new = mapping_lower.get(match.group(2).lower())
        if new is None:
            return match.group(0)
        return match.group(1) + new + match.group(3)

    try:
        count = 0
        with os.fdopen(fd, "wb") as dst, path.open("rb") as src:
            for line in src:
                new_line, hits = KEY_MAP_RE.subn(repl, line)
                count += hits
                dst.write(new_line)
        if not count:
            tmp.unlink(missing_ok=True)
            return 0
        if backup_root is not None:
            backup = _backup_path(backup_root, path)
            backup.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(path, backup)
        os.chmod(tmp, mode)
        os.replace(tmp, path)
        return count
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def _replace_file_map(path: Path, mapping_b: dict[bytes, bytes], pattern: re.Pattern,
                      backup_root: Path | None) -> int:
    if not path.is_file() or path.is_symlink():
        return 0
    mode = path.stat().st_mode & 0o7777
    try:
        fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".reset-session-id", dir=str(path.parent))
    except OSError:
        return 0
    tmp = Path(tmp_name)
    try:
        count = 0
        with os.fdopen(fd, "wb") as dst, path.open("rb") as src:
            count = _copy_replaced_many(src, dst, mapping_b, pattern)
        if not count:
            tmp.unlink(missing_ok=True)
            return 0
        if backup_root is not None:
            backup = _backup_path(backup_root, path)
            backup.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(path, backup)
        os.chmod(tmp, mode)
        os.replace(tmp, path)
        return count
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def apply_all_plan(plan: BatchPlan, *, backup_root: Path | None) -> dict:
    mapping_b = {old.encode(): new.encode() for old, new in plan.mapping.items()}
    pattern = re.compile(b"|".join(re.escape(key) for key in sorted(mapping_b, key=len, reverse=True)))
    changed = replacements = 0
    store_files, store_changes = _migrate_plugin_stores(plan.mapping, backup_root)
    for path in plan.key_files:
        with contextlib.suppress(OSError):
            count = _replace_keys_map(path, mapping_b, backup_root)
            if count:
                changed += 1
                replacements += count
    for path in plan.raw_files:
        with contextlib.suppress(OSError):
            count = _replace_file_map(path, mapping_b, pattern, backup_root)
            if count:
                changed += 1
                replacements += count
    moved = 0
    for src, dst in plan.renames:
        if src == dst:
            continue
        if src.exists():
            dst.parent.mkdir(parents=True, exist_ok=True)
            src.rename(dst)
            moved += 1
    removed = 0
    for path in plan.remove_files:
        with contextlib.suppress(OSError):
            if backup_root is not None and path.is_file():
                backup = _backup_path(backup_root, path)
                backup.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(path, backup)
            path.unlink()
            removed += 1
    return {"changed": changed, "replacements": replacements, "moved": moved, "removed": removed,
            "store_files": store_files, "store_changes": store_changes}


def _backup_dir(prefix: str) -> Path:
    base = accounts_root() / "_session-backups"
    stamp = time.strftime("%Y%m%d-%H%M%S")
    candidate = base / f"{prefix}-{stamp}"
    index = 1
    while candidate.exists():
        candidate = base / f"{prefix}-{stamp}-{index}"
        index += 1
    candidate.mkdir(mode=0o700, parents=True, exist_ok=True)
    return candidate


def cmd_reset_session_id(args: list) -> int:
    rest, flags = parse_flags(
        args, bool_flags=("--dry-run", "--no-backup", "--all", "--skip-live"),
        value_flags=("--to",), usage=RESET_SESSION_ID_USAGE
    )
    if flags.get("--skip-live") and not flags.get("--all"):
        die("--skip-live 只能和 --all 一起用")
    if flags.get("--all"):
        if rest:
            die(f"--all 不用再写会话 id。用法: {RESET_SESSION_ID_USAGE}")
        if flags.get("--to"):
            die("--all 是全量换新 UUID，不能和 --to 一起用")
        transcripts, sidecars, _all_jsonl = _scan_project_sessions()
        all_ids = _collect_all_session_ids(transcripts, sidecars)
        skip_ids: set[str] = set()
        if flags.get("--skip-live"):
            skipped: list[tuple[str, str]] = []
            for old in sorted(all_ids):
                reason = _live_reason(old)
                if reason:
                    skip_ids.add(old)
                    skipped.append((old, reason))
            if skipped:
                say(f"跳过 {len(skipped)} 条仍有活进程的会话:")
                for old, reason in skipped[:20]:
                    say(f"  {old[:8]}（{reason}）")
                if len(skipped) > 20:
                    say(f"  … 其余 {len(skipped) - 20} 条")
            if not all_ids - skip_ids:
                say("没有可换的已停会话（全部仍有活进程）")
                return 0
        else:
            for old in sorted(all_ids):
                _check_live(old)
        plan = build_all_plan(skip_ids=skip_ids)
        say(f"全部 {len(plan.mapping)} 条会话换新 session id")
        if flags.get("--dry-run"):
            store_files, store_changes = _migrate_plugin_stores(plan.mapping, None, dry_run=True)
            say(
                f"  会改写 {len(plan.content_files)} 个文件、改名 {len(plan.renames)} 处、"
                f"删 {len(plan.remove_files)} 个旧登记、插件 store {store_files} 个文件（{store_changes} 处）"
                f"（--dry-run，没有动文件）"
            )
            return 0
        backup_root = None
        if not flags.get("--no-backup"):
            backup_root = _backup_dir("reset-session-id-all")
        result = apply_all_plan(plan, backup_root=backup_root)
        say(
            f"  改写 {result['changed']} 个文件（{result['replacements']:,} 处），"
            f"改名 {result['moved']} 处，删旧登记 {result['removed']} 条，"
            f"插件 store {result.get('store_files', 0)} 个文件（{result.get('store_changes', 0)} 处）"
        )
        if backup_root is not None:
            say(f"  备份: {backup_root}")
        return 0
    if len(rest) != 1:
        die(f"要写清换哪条会话。用法: {RESET_SESSION_ID_USAGE}")
    old, _path = _resolve_session(rest[0])
    if flags.get("--to"):
        new = str(flags["--to"]).strip().lower()
        if not UUID_RE.fullmatch(new):
            die(f"--to 要是完整 UUID（收到 {flags['--to']!r}）")
    else:
        new = str(uuid.uuid4())
    _check_live(old)
    plan = build_plan(old, new)
    say(f"{old}\n  → {new}")
    if flags.get("--dry-run"):
        store_files, store_changes = _migrate_plugin_stores({old: new}, None, dry_run=True)
        say(
            f"  会改写 {len(plan.content_files)} 个文件、改名 {len(plan.renames)} 处、"
            f"删 {len(plan.remove_files)} 个旧登记、插件 store {store_files} 个文件（{store_changes} 处）"
            f"（--dry-run，没有动文件）"
        )
        return 0
    backup_root = None
    if not flags.get("--no-backup"):
        backup_root = accounts_root() / "_session-backups" / f"reset-session-id-{old[:8]}-{new[:8]}"
        backup_root.mkdir(mode=0o700, parents=True, exist_ok=True)
    result = apply_plan(plan, backup_root=backup_root)
    say(
        f"  改写 {result['changed']} 个文件（{result['replacements']:,} 处），"
        f"改名 {result['moved']} 处，删旧登记 {result['removed']} 条，"
        f"插件 store {result.get('store_files', 0)} 个文件（{result.get('store_changes', 0)} 处）"
    )
    if backup_root is not None:
        say(f"  备份: {backup_root}")
    say(f"  新编号: {new}")
    return 0

