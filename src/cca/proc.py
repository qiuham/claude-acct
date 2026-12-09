"""进程还在不在：登记表里的 pid 还活着，而且确实是一个进程。

只用 `os.kill(pid, 0)` 不够：Linux 上线程号和进程号同一个号段，线程号也能 kill 0 成功。
登记表里留下的旧 pid 被别的程序的线程号复用后，看起来就像「会话还活着」。11-26
train-improve 在 b008 上留了一条 pid 17609 的旧登记，这个号正好被 006 终端里 `claude agents`
的一个线程（Bun Pool）占着；watchdog 每轮都以为它同时在 006、b008 上跑，反复「停掉 006」又停不掉，
右上角一直弹通知。所以还要看 /proc/<pid>/status 的 Tgid：线程的 Tgid 是它所属进程的号，不等于自己。
"""

from __future__ import annotations

import os
from pathlib import Path


def pid_alive(pid: object) -> bool:
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        pass                              # 别人名下的进程：存在，只是没权限发信号
    except OSError:
        return False
    return not _is_thread(pid)


def _is_thread(pid: int) -> bool:
    """/proc 读得到时：Tgid 不等于自己就是某个进程里的线程。读不到（不是 Linux 等）按进程算。"""
    try:
        for line in Path(f"/proc/{pid}/status").read_text(encoding="utf-8", errors="replace").splitlines():
            if line.startswith("Tgid:"):
                return int(line.split()[1]) != pid
    except (OSError, ValueError, IndexError):
        return False
    return False
