"""内存守护：用量口径、按可执行文件认常驻进程、分组、找主人、提醒 / 杀 / 杀不了的状态机。"""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import isolate  # noqa: F401 - 先于 cca 导入：HOME 指到临时目录

from cca.session import memguard
from cca.session.memguard import GIB, Proc

CLAUDE = "/home/u/.local/share/claude/versions/2.1.332"
ME = 40
LIMIT = 100 * GIB
NOHUP_WORKER = 21


def _cgroup(folder: Path, *, limit: str = "1000") -> Path:
    (folder / "memory.max").write_text(f"{limit}\n")
    (folder / "memory.current").write_text("900\n")
    (folder / "memory.stat").write_text("anon 1\nfile 300\nshmem 100\n")
    return folder


def _p(pid, ppid, exe, rss=0, **kw):
    return pid, Proc(pid, ppid, Path(exe).name, rss, kw.get("tty", False), exe, kw.get("args") or exe)


# 实际的进程树（11-30 workspace 上看到的样子，简化）：
# 1 coder → 326 coder → 734 bash（无终端）→ 755 vscode-server → 1032 node → 6439 bash（终端）
#   → 12829 claude agents → 16662 claude daemon → 16700 bg-pty-host（版本号进程）→ 16713 会话进程
#       → 74093 cca mcp serve；207607 bash -c（工具 shell）→ 207610 timeout → 207614 python 50+50 GiB
#   6439 → 31 python（终端里跑的）1 GiB
# 1 → 20 sh -c xargs（nohup 脱离）→ 21 python 5 GiB
# 1 → 40 看门狗自己 → 41 它起的 claude
TREE = dict([
    _p(1, 0, "/opt/coder/coder"),
    _p(326, 1, "/opt/coder/coder"),
    _p(734, 326, "/usr/bin/bash"),
    _p(755, 734, "/home/u/.vscode-server/code-110a"),
    _p(1032, 755, "/usr/lib/code-server/lib/node"),
    _p(6439, 1032, "/usr/bin/bash", tty=True),
    _p(12829, 6439, "/home/u/.local/share/claude/versions/2.1.332", args="claude agents"),
    _p(16662, 12829, CLAUDE),
    _p(16700, 16662, CLAUDE),
    _p(16713, 16700, CLAUDE, GIB),
    _p(74093, 16713, "/usr/bin/python3.12", args="python3 /home/u/.local/bin/cca mcp serve"),
    _p(207607, 16713, "/usr/bin/bash", args="/bin/bash -c source snapshot"),
    _p(207610, 207607, "/usr/bin/timeout"),
    _p(207614, 207610, "/usr/bin/python3.12", 50 * GIB, args="python3 closed_loop.py run --token=abc"),
    _p(207615, 207614, "/usr/bin/python3.12", 50 * GIB),
    _p(31, 6439, "/usr/bin/python3.12", GIB),
    _p(20, 1, "/usr/bin/sh", args="sh -c cat days | xargs"),
    _p(21, 20, "/usr/bin/python3.12", 5 * GIB),
    _p(ME, 1, "/usr/bin/python3.12", GIB, args="python3 -c from cca.session.watchdog import daemon"),
    _p(41, ME, CLAUDE),
])


class PressureTest(unittest.TestCase):
    def test_counts_unreclaimable_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(memguard.pressure(_cgroup(Path(tmp))), (700, 1000))

    def test_no_limit_or_unreadable(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(memguard.pressure(_cgroup(Path(tmp), limit="max")), (0, 0))
            self.assertEqual(memguard.pressure(Path(tmp) / "missing"), (0, 0))


class GroupsTest(unittest.TestCase):
    def test_job_roots_stop_below_keepers(self):
        got = memguard.groups(TREE, me=ME)
        self.assertEqual(sorted(got), [20, 31, 734, 207607])
        self.assertEqual(sorted(got[207607]), [207607, 207610, 207614, 207615])
        self.assertEqual(sorted(got[20]), [20, 21])
        grouped = {p for pids in got.values() for p in pids}
        # claude（版本号进程）、cca mcp、vscode、终端 shell、看门狗及其子进程都不进任何一组
        for pid in (12829, 16662, 16700, 16713, 74093, 755, 1032, 6439, ME, 41):
            self.assertNotIn(pid, grouped)

    def test_cycle_does_not_hang(self):
        loop = dict([_p(7, 8, "/usr/bin/python3"), _p(8, 7, "/usr/bin/python3")])
        self.assertEqual(sum(len(v) for v in memguard.groups(loop, me=ME).values()), len(loop))

    def test_heaviest_and_owner(self):
        root, pids, rss = memguard.heaviest(TREE, me=ME)
        self.assertEqual(root, 207607)
        self.assertEqual(rss, 100 * GIB)
        entry = {"pid": 16713, "name": "costmin-calib"}
        self.assertEqual(memguard.owner(root, pids, TREE, {16713: entry}, lambda _pid: ""), entry)
        self.assertEqual(memguard.owner(20, [20, 21], TREE, {16713: entry}, lambda _pid: ""), {})
        # nohup 脱离的作业：往上走不到 claude，按进程环境里的会话编号认
        self.assertEqual(memguard.owner(20, [20, 21], TREE, {"sid": entry},
                                        lambda pid: "sid" if pid == NOHUP_WORKER else ""), entry)

    def test_shown_args_stop_at_assignments(self):
        self.assertEqual(memguard.shown("python3 closed_loop.py run --token=abc --x"),
                         "python3 closed_loop.py run …")


class GuardTest(unittest.TestCase):
    def _tick(self, guard, used, now, *, rss=100 * GIB, sent=3):
        with mock.patch.object(memguard, "pressure", return_value=(used, LIMIT)), \
             mock.patch.object(memguard, "snapshot", return_value=TREE), \
             mock.patch.object(memguard, "heaviest", return_value=(207607, [207607, 207610, 207614], rss)), \
             mock.patch.object(memguard, "registered_claudes",
                               return_value={16713: {"name": "x", "account": "b004"}}), \
             mock.patch.object(memguard, "kill", return_value=sent) as kill:
            return guard.tick(now), kill

    def test_quiet_warn_kill(self):
        reports = []
        guard = memguard.Guard(lambda text, entry: reports.append((text, entry)))
        self.assertEqual(self._tick(guard, 50 * GIB, 0)[0], "")
        self.assertEqual(self._tick(guard, 85 * GIB, 0)[0], "warn")
        self.assertEqual(self._tick(guard, 85 * GIB, 10)[0], "")           # 同一组 10 分钟内不重复提醒
        action, kill = self._tick(guard, 95 * GIB, 20)
        self.assertEqual(action, "kill")
        kill.assert_called_once()
        self.assertEqual(self._tick(guard, 95 * GIB, 25)[0], "")           # 刚杀完等内存回落
        self.assertIn("已杀掉会话 x（b004）的这组进程：python3 closed_loop.py run …", reports[-1][0])
        self.assertNotIn("abc", reports[-1][0])
        self.assertEqual(reports[-1][1]["name"], "x")

    def test_small_group_is_not_killed(self):
        reports = []
        guard = memguard.Guard(lambda text, entry: reports.append(text))
        action, kill = self._tick(guard, 95 * GIB, 0, rss=GIB)
        self.assertEqual(action, "stuck")
        kill.assert_not_called()
        self.assertEqual(self._tick(guard, 95 * GIB, 5, rss=GIB)[0], "")   # 不刷屏

    def test_nothing_killed_is_not_reported_as_kill(self):
        reports = []
        guard = memguard.Guard(lambda text, entry: reports.append(text))
        self.assertEqual(self._tick(guard, 95 * GIB, 0, sent=0)[0], "")
        self.assertEqual(reports, [])


if __name__ == "__main__":
    unittest.main()
