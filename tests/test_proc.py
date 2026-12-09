"""pid_alive：线程号不算活进程（旧登记的 pid 被别的程序的线程号复用）。"""

from __future__ import annotations

import os
import sys
import threading
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import isolate  # noqa: F401 - 先于 cca 导入：HOME 指到临时目录

from cca.proc import pid_alive


class PidAliveTest(unittest.TestCase):
    def test_own_process_is_alive(self):
        self.assertTrue(pid_alive(os.getpid()))

    def test_bad_values(self):
        for value in (0, -1, None, "123", True):
            self.assertFalse(pid_alive(value))

    @unittest.skipUnless(Path("/proc/self/status").exists(), "需要 /proc")
    def test_thread_id_is_not_a_process(self):
        ready, done = threading.Event(), threading.Event()
        box = {}

        def work():
            box["tid"] = threading.get_native_id()
            ready.set()
            done.wait(5)

        worker = threading.Thread(target=work)
        worker.start()
        ready.wait(5)
        try:
            self.assertNotEqual(box["tid"], os.getpid())
            self.assertFalse(pid_alive(box["tid"]))
        finally:
            done.set()
            worker.join()


if __name__ == "__main__":
    unittest.main()
