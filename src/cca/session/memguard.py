"""内存守护：workspace 容器的内存快满时先提醒，再杀掉占得最多的那组进程，保住其他会话。

为什么要有：Kubernetes 在 cgroup v2 上给容器开了 memory.oom.group=1，容器里任何一次 OOM 都会把
**整个容器**杀掉（所有会话、终端一起重启），而不是只杀吃内存的那个进程。11-30 workspace 两次重启
（17:18Z、17:54Z，lastState reason=OOMKilled，上限 960Gi），都是两条会话同时在本机跑 closed_loop
回放撑爆的（每个 _worker 约 54 GiB）。只死一组进程，总比所有会话一起重启好。

- 用量只算回收不掉的部分：memory.current 减去页缓存（file），shmem 加回来（它算在 file 里，但回收不掉）。
- 到 WARN_RATIO：给占得最多的那组进程的主人会话发一句，面板弹通知；同一组 WARN_REPEAT_SECONDS 内只提醒一次。
- 到 KILL_RATIO：那组的 RSS 至少占上限的 KILL_MIN_SHARE 才杀（内存在 tmpfs、或分散在很多小作业里时，
  杀谁都没用，只提醒）；杀完等 KILL_SETTLE_SECONDS 再看要不要杀下一组（内存回落要时间）。
- 「一组」= 一个作业的进程树：从进程往上走，走到常驻进程下面那一层，那一层的进程就是这组的根。
  常驻进程按可执行文件认，不按进程名（claude 的后台进程名是版本号「2.1.332」，vscode 的 node 叫
  「MainThread」）：claude、node、vscode-server、coder、cca 自己的进程（mcp serve 等）、有终端的交互
  shell、守护自己。它们自己永远不杀。
- 「主人」= 往上走能碰到某个号 sessions/<pid>.json 登记过、还活着的 claude 进程，那条会话就是主人。
  nohup / setsid 脱离了的作业（11-30 两个闯祸的都是）往上走不到，就看这组进程环境里的
  CLAUDE_CODE_SESSION_ID（Bash 工具起的进程都带着，脱离了也还在；只取这一个键）。都找不到就只弹通知、写日志。
- 通知里的命令行只留前几段，遇到带 `=` 的参数就截断，免得把凭据写进日志和面板。

在看门狗常驻进程里单独开一个线程跑（看门狗一轮可能要几分钟，内存几十秒就能涨满）。
"""

from __future__ import annotations

import json
import os
import signal
import threading
import time
from dataclasses import dataclass
from pathlib import Path

from cca.account.model import discover_profiles
from cca.paths import profile_dir
from cca.proc import pid_alive

WARN_RATIO = 0.80
KILL_RATIO = 0.92
KILL_MIN_SHARE = 0.05
POLL_SECONDS = 2.0
WARN_REPEAT_SECONDS = 600
KILL_SETTLE_SECONDS = 15
ERROR_LOG_SECONDS = 600
GIB = 2**30

CGROUP = Path("/sys/fs/cgroup")
PROC = Path("/proc")
KEEPER_EXES = frozenset({"claude", "node", "coder", "code-server", "sshd", "tmux", "tini", "dumb-init"})
KEEPER_PATHS = ("/claude/versions/", "/.vscode-server/", "/code-server/")
SHELLS = frozenset({"bash", "sh", "zsh", "fish", "dash"})
SHOWN_ARGS = 4
PAGE = os.sysconf("SC_PAGE_SIZE")
STAT_PPID, STAT_TTY, STAT_RSS = 1, 4, 21      # /proc/<pid>/stat 括号后面的字段下标


@dataclass(frozen=True)
class Proc:
    pid: int
    ppid: int
    comm: str
    rss: int        # 字节
    tty: bool       # 有控制终端
    exe: str
    args: str


def pressure(root: Path = CGROUP) -> tuple[int, int]:
    """(回收不掉的用量, 上限)，单位字节；不是 cgroup v2、读不到或没设上限时返回 (0, 0)。"""
    try:
        limit = (root / "memory.max").read_text(encoding="utf-8").strip()
        current = int((root / "memory.current").read_text(encoding="utf-8"))
        stat = {}
        for line in (root / "memory.stat").read_text(encoding="utf-8").splitlines():
            key, _, value = line.partition(" ")
            stat[key] = int(value)
    except (OSError, ValueError):
        return 0, 0
    if not limit.isdigit():
        return 0, 0
    used = current - stat.get("file", 0) + stat.get("shmem", 0)
    return max(used, 0), int(limit)


def under_pressure() -> bool:
    used, limit = pressure()
    return bool(limit) and used >= WARN_RATIO * limit


def _read_proc(folder: Path) -> Proc | None:
    try:
        stat = (folder / "stat").read_text(encoding="utf-8", errors="replace")
        args = (folder / "cmdline").read_bytes().replace(b"\0", b" ").decode("utf-8", "replace").strip()
    except OSError:
        return None
    try:
        exe = str((folder / "exe").readlink())
    except OSError:
        exe = ""
    comm = stat[stat.find("(") + 1:stat.rfind(")")]
    rest = stat[stat.rfind(")") + 2:].split()
    try:
        return Proc(int(folder.name), int(rest[STAT_PPID]), comm, int(rest[STAT_RSS]) * PAGE,
                    int(rest[STAT_TTY]) != 0, exe.removesuffix(" (deleted)"), args[:300])
    except (IndexError, ValueError):
        return None


def snapshot(proc: Path = PROC) -> dict[int, Proc]:
    """本用户名下的进程（别人的也杀不了）。"""
    uid = os.getuid()
    procs = {}
    for folder in proc.iterdir():
        if not folder.name.isdigit():
            continue
        try:
            if folder.stat().st_uid != uid:
                continue
        except OSError:
            continue
        item = _read_proc(folder)
        if item:
            procs[item.pid] = item
    return procs


def keeper(item: Proc, me: int) -> bool:
    """常驻进程：自己永远不杀，往上找组的根时走到它就停。"""
    if item.pid in (1, me):
        return True
    name = Path(item.exe).name
    if name in KEEPER_EXES or any(part in item.exe for part in KEEPER_PATHS):
        return True
    if "/bin/cca " in f"{item.args} " or "cca.session.watchdog" in item.args:
        return True
    return name in SHELLS and item.tty


def groups(procs: dict[int, Proc], me: int | None = None) -> dict[int, list[int]]:
    """根进程 → 这组的进程。常驻进程不进任何一组；守护自己的子进程也不算。"""
    me = os.getpid() if me is None else me
    out: dict[int, list[int]] = {}
    for pid, item in procs.items():
        if keeper(item, me):
            continue
        cur, seen = item, {pid}
        while True:
            parent = procs.get(cur.ppid)
            if parent is None or parent.pid in seen or keeper(parent, me):
                break
            seen.add(parent.pid)
            cur = parent
        if cur.ppid != me:
            out.setdefault(cur.pid, []).append(pid)
    return out


def heaviest(procs: dict[int, Proc], me: int | None = None) -> tuple[int, list[int], int] | None:
    """占得最多的一组：(根, 进程, RSS 合计)。"""
    best = None
    for root, pids in groups(procs, me).items():
        rss = sum(procs[pid].rss for pid in pids)
        if best is None or rss > best[2]:
            best = (root, pids, rss)
    return best


def registered_claudes() -> dict:
    """还活着的 claude 进程的 pid 和会话编号 → 会话登记条目（带 account），所有号的 sessions/*.json。"""
    out: dict = {}
    for account in discover_profiles():
        for path in (profile_dir(account) / "sessions").glob("*.json"):
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
                pid = int(data.get("pid") or 0)
            except (OSError, ValueError, TypeError, AttributeError):
                continue
            if not pid_alive(pid):
                continue
            entry = {**data, "account": account}
            out[pid] = entry
            if data.get("sessionId"):
                out[str(data["sessionId"])] = entry
    return out


def session_of(pid: int, proc: Path = PROC) -> str:
    """进程环境里的 CLAUDE_CODE_SESSION_ID；只取这一个键，别的（含凭据）不留。"""
    try:
        raw = (proc / str(pid) / "environ").read_bytes()
    except OSError:
        return ""
    for item in raw.split(b"\0"):
        if item.startswith(b"CLAUDE_CODE_SESSION_ID="):
            return item.split(b"=", 1)[1].decode("ascii", "replace")
    return ""


def owner(root: int, pids: list[int], procs: dict[int, Proc], registry: dict, environ=session_of) -> dict:
    """这组的主人会话的登记条目：根往上第一个登记过的 claude 进程；走不到就看组里进程环境的会话编号。"""
    seen = set()
    cur = procs.get(root)
    while cur is not None and cur.pid not in seen:
        seen.add(cur.pid)
        if cur.pid in registry:
            return registry[cur.pid]
        cur = procs.get(cur.ppid)
    for pid in [root, *pids]:
        entry = registry.get(environ(pid))
        if entry:
            return entry
    return {}


def kill(pids: list[int]) -> int:
    """SIGKILL 这组进程（组里不会有常驻进程）。返回发出信号的个数。"""
    sent = 0
    for pid in pids:
        try:
            os.kill(pid, signal.SIGKILL)
        except OSError:
            continue
        sent += 1
    return sent


def shown(args: str) -> str:
    """命令行只留前几段，碰到带 = 的参数就停：别把 --token=… 之类写进日志和面板。"""
    kept = []
    for part in args.split()[:SHOWN_ARGS]:
        if "=" in part:
            kept.append("…")
            break
        kept.append(part[:80])
    return " ".join(kept)


@dataclass(frozen=True)
class Finding:
    used: int
    limit: int
    top: Proc       # 组里 RSS 最大的那个进程（根常常只是个 bash -c，看不出是什么活）
    count: int
    rss: int


def message(found: Finding, action: str, who: str) -> str:
    used, limit = found.used, found.limit
    head = f"workspace 内存 {used / GIB:.0f}/{limit / GIB:.0f} GiB（{used * 100 // limit}%）"
    group = f"{who}这组进程：{shown(found.top.args)}（{found.count} 个进程，约 {found.rss / GIB:.0f} GiB）"
    body = {
        "kill": f"{head}，已杀掉{group}。",
        "warn": f"{head}，快满了。占得最多的是{group}。",
        "stuck": f"{head}，快撑爆了，但占得最多的{group}也不到上限的 {KILL_MIN_SHARE:.0%}，没杀；"
                 "可能在 /dev/shm、/tmp 等 tmpfs 里，或分散在很多小作业里，请人看一下。",
    }[action]
    return (f"【cca 内存守护】{body}容器任何一次 OOM 都会把所有会话一起重启。大内存仿真请走 PodJob / 集群；"
            "本机并发按 worker 数 × 单个 RSS 算总账。这条是自动发的，不用回复。")


class Guard:
    """每 POLL_SECONDS 看一次。report(text, entry) 写日志、弹通知、发给主人会话；note(text) 只写日志。"""

    def __init__(self, report, note=None) -> None:
        self.report = report
        self.note = note or (lambda _text: None)
        self.warned: dict[int, float] = {}
        self.settle_until = 0.0
        self.error_logged = 0.0

    def tick(self, now: float | None = None) -> str:
        """返回这次做了什么：""（没事）、"warn"、"kill"、"stuck"。"""
        now = time.time() if now is None else now
        used, limit = pressure()
        if not limit or used < WARN_RATIO * limit:
            return ""
        procs = snapshot()
        top = heaviest(procs)
        if top is None:
            return ""
        root, pids, rss = top
        action = ""
        if used >= KILL_RATIO * limit and now >= self.settle_until:
            if rss < KILL_MIN_SHARE * limit:
                action = "stuck" if self._first_warn(-1, now) else ""
            elif kill(pids):                     # 先杀，再慢慢找主人
                self.settle_until = now + KILL_SETTLE_SECONDS
                action = "kill"
        elif self._first_warn(root, now):
            action = "warn"
        if action:
            entry = self._owner(root, pids, procs)
            who = (f"会话 {entry.get('name') or str(entry.get('sessionId') or '')[:8]}（{entry.get('account')}）的"
                   if entry else "")
            top = max((procs[pid] for pid in pids), key=lambda item: item.rss)
            self.report(message(Finding(used, limit, top, len(pids), rss), action, who), entry)
        return action

    def _first_warn(self, key: int, now: float) -> bool:
        self.warned = {k: t for k, t in self.warned.items() if now - t < WARN_REPEAT_SECONDS}
        if key in self.warned:
            return False
        self.warned[key] = now
        return True

    def _owner(self, root: int, pids: list[int], procs: dict[int, Proc]) -> dict:
        try:
            return owner(root, pids, procs, registered_claudes())
        except Exception as exc:  # noqa: BLE001 - 找不到主人也要把通知发出去
            self.note(f"内存守护找主人会话出错：{type(exc).__name__}: {exc}")
            return {}

    def run(self, stopping) -> None:
        while not stopping():
            try:
                self.tick()
            except Exception as exc:  # noqa: BLE001 - 守护线程不能因为一次出错就死掉
                if time.time() - self.error_logged >= ERROR_LOG_SECONDS:
                    self.error_logged = time.time()
                    self.note(f"内存守护这一下出错了：{type(exc).__name__}: {exc}")
            time.sleep(POLL_SECONDS)


def start(report, note, stopping) -> threading.Thread | None:
    """在后台线程里跑守护；读不到 cgroup v2 的内存上限（例如本机开发）就不起，写一行日志。"""
    if not pressure()[1]:
        note("内存守护没起：读不到 cgroup v2 的 memory.max（或没设上限）")
        return None
    thread = threading.Thread(target=Guard(report, note).run, args=(stopping,), name="cca-memguard", daemon=True)
    thread.start()
    return thread
