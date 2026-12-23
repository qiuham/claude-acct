"""换号时把会话的 `$CLAUDE_JOB_DIR/tmp` 一起带过去。

`CLAUDE_JOB_DIR` 是 `<号>/jobs/<短编号>/`，按号分。会话换号后，旧号的条目会被 `claude rm` 清掉
（免得人在旧号面板里点出副本），连同 `tmp/` 里的脚本、中间结果、git worktree 一起没了——会话
接着做时发现「工作目录又被清空了」。

做法：删 job 之前（`drop_entry`）、或者换号停掉源号之后，把 `tmp/` 里的东西先挪到
`~/.cca/job-tmp/<完整编号>/<批次>/` 暂存（每次一个子目录，互不撞名）；会话在新号上续上以后，挪进新号的
`jobs/<短编号>/tmp/`。会话刚离开的那个号的东西优先占原名，重名的另一份改成 `<名字>.from-<号>`，都不丢。
同一块盘上挪是改名，不复制。挪过去的 git worktree（往下几层都找）跑一次 `git worktree repair`。
挪不动的项不删：drop_entry 发现有挪不动的就不 rm。
"""

from __future__ import annotations

import concurrent.futures
import contextlib
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

from cca.paths import profile_dir, state_dir


def holding(full: str) -> Path:
    return state_dir() / "job-tmp" / full


def job_tmp(account: str, full: str) -> Path:
    return profile_dir(account) / "jobs" / full[:8] / "tmp"


def _free_name(dst: Path, name: str, account: str) -> Path:
    """dst 里放 name 的位置；重名时改成 name.from-<号>[-n]，两份都留。"""
    target = dst / name
    if not (target.exists() or target.is_symlink()):
        return target
    base = f"{name}.from-{account}"
    target, n = dst / base, 1
    while target.exists() or target.is_symlink():
        n += 1
        target = dst / f"{base}-{n}"
    return target


def _move_all(src: Path, dst: Path, account: str) -> tuple[list, list]:
    """把 src 下的每一项挪进 dst（重名改名，不覆盖）。返回 (挪过去的路径, 挪不动的名字)。"""
    moved, failed = [], []
    if not src.is_dir():
        return moved, failed
    entries = list(src.iterdir())
    if entries:
        dst.mkdir(parents=True, exist_ok=True)
    for entry in entries:
        target = _free_name(dst, entry.name, account)
        try:
            entry.rename(target)
        except OSError:
            try:
                shutil.move(str(entry), str(target))
            except OSError:
                failed.append(entry.name)
                continue
        moved.append(target)
    return moved, failed


def stash(account: str, full: str, *, primary: bool = False) -> tuple[int, list]:
    """把这个号上这条会话 job 的 tmp/ 挪进暂存；返回 (挪了几项, 挪不动的名字)。

    每次暂存一个独立子目录（不会和别的号、别的批次撞名）；primary 标出「会话刚离开的那个号」，
    放回时它的东西优先占原名。
    """
    box = holding(full) / f"{0 if primary else 1}-{time.time_ns()}-{account}"
    try:
        moved, failed = _move_all(job_tmp(account, full), box, account)
    except OSError as exc:
        return 0, [str(exc)]
    with contextlib.suppress(OSError):
        box.rmdir()                       # 空的（本来就没东西）不留
    return len(moved), failed


def _worktrees_under(paths: list, depth: int = 4) -> list:
    """挪过的目录里（往下几层）.git 是文件的目录：git worktree。"""
    found = []
    for top in paths:
        stack = [(top, 0)]
        while stack:
            path, level = stack.pop()
            git = path / ".git"
            if git.is_file():
                found.append(path)
                continue
            if git.exists() or level >= depth or not path.is_dir() or path.is_symlink():
                continue
            with contextlib.suppress(OSError):
                stack.extend((child, level + 1) for child in path.iterdir() if child.is_dir())
    return found


def _main_repo_for_worktree(path: Path) -> str:
    """worktree 的 `.git` 文件指向 `<主仓库>/.git/worktrees/<名字>`；取主仓库路径做分组键。"""
    try:
        text = (path / ".git").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return str(path)
    match = re.search(r"^gitdir:\s*(.+?)/\.git/worktrees/", text, re.MULTILINE)
    return match.group(1) if match else str(path)


def _repair_worktrees(paths: list) -> None:
    """挪过的 git worktree：让主仓库记着的路径跟上。

    按主仓库分组：一个 `git -C <主仓库> worktree repair <新路径…>` 一次修完同仓库的多个 worktree，
    不同主仓库并行跑。以前每个 worktree 起一次 git，54 个在共享盘上要 4 分多钟。
    """
    groups: dict[str, list] = {}
    for path in _worktrees_under(paths):
        groups.setdefault(_main_repo_for_worktree(path), []).append(path)
    if not groups:
        return

    def repair_git(cwd: str, worktrees: list) -> None:
        command = ["git", "-C", cwd, "worktree", "repair", *(str(p) for p in worktrees)]
        with contextlib.suppress(OSError, subprocess.SubprocessError):
            subprocess.run(command,  # noqa: S603 - 参数是本模块拼的路径
                           capture_output=True, timeout=30 + 10 * len(worktrees),
                           check=False, stdin=subprocess.DEVNULL)

    def repair_group(item: tuple) -> None:
        main, worktrees = item
        if Path(main).is_dir():
            repair_git(str(main), worktrees)
            return
        # 主仓库本身也被挪走/找不到：只能逐个别修，修不动的等下次
        for path in worktrees:
            repair_git(str(path), [])

    with concurrent.futures.ThreadPoolExecutor(max_workers=min(8, len(groups))) as pool:
        list(pool.map(repair_group, groups.items()))


def _repair_worktrees_async(paths: list) -> None:
    """在独立进程里修 worktree，不占着 handoff 等它（会话先收到「接着跑」，git 记录随后修好）。"""
    if not paths:
        return
    src = Path(__file__).resolve().parents[2]
    from cca.accounts_api import child_env  # noqa: PLC0415 - 内部 helper 也不需要父会话代理/标记
    env = child_env()
    env["PYTHONPATH"] = str(src) + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
    code = ("import sys\nfrom pathlib import Path\n"
            "from cca.session.job_tmp import _repair_worktrees\n"
            "_repair_worktrees([Path(p) for p in sys.argv[1:]])")
    with contextlib.suppress(OSError, subprocess.SubprocessError):
        subprocess.Popen(  # noqa: S603 - 参数是本模块拼的
            [sys.executable, "-c", code, *(str(p) for p in paths)],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            start_new_session=True, env=env, cwd=str(src))


def _box_order(box: Path) -> tuple:
    """放回顺序：会话刚离开的号（primary）先，同类里新的先——先放的占原名。"""
    parts = box.name.split("-", 2)
    stamp = int(parts[1]) if len(parts) == 3 and parts[1].isdigit() else 0  # noqa: PLR2004
    return (parts[0], -stamp)


def _restore_files(account: str, full: str) -> list:
    """把暂存挪回新号的 tmp/；返回挪过去的顶层路径（同一块盘上是改名，很快）。"""
    root = holding(full)
    if not root.is_dir():
        return []
    moved = []
    try:
        for box in sorted(root.iterdir(), key=_box_order):
            origin = box.name.split("-", 2)[2] if box.name.count("-") >= 2 else "old"  # noqa: PLR2004
            got, _failed = _move_all(box, job_tmp(account, full), origin)
            moved += got
            with contextlib.suppress(OSError):
                box.rmdir()
        with contextlib.suppress(OSError):
            root.rmdir()
    except OSError:
        pass
    return moved


def restore(account: str, full: str, *, background_repair: bool = False) -> int:
    """会话在这个号上续上了：把暂存挪进它的 tmp/；返回挪了几项。出错不抛，挪不动的留在暂存里下次再放。

    `background_repair=True`：worktree 的 `git worktree repair` 交给独立进程，不在 handoff 里等
    （很多 worktree 时每个 git 命令在共享盘上要几秒，等完才发「接着跑」会让会话停几分钟）。
    """
    moved = _restore_files(account, full)
    if background_repair:
        _repair_worktrees_async(moved)
    else:
        _repair_worktrees(moved)
    return len(moved)
