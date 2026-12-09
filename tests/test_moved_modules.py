"""挪走的模块按旧名字导入，拿到的就是新模块本身（12-03 之前起的 MCP 服务还按旧名字导入）。"""

from __future__ import annotations

import subprocess
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import importlib

import isolate  # noqa: F401 - 先于 cca 导入：HOME 指到临时目录

from cca import _moved

SRC = str(Path(__file__).resolve().parents[1] / "src")


class MovedModulesTest(unittest.TestCase):
    def test_every_old_name_is_the_new_module(self):
        for old, new in _moved.MOVED.items():
            with self.subTest(old=old):
                self.assertIs(importlib.import_module(old), importlib.import_module(new))

    def test_from_package_import_old_name(self):
        from cca.session import roster  # noqa: PLC0415 - 旧代码就是这么写的

        self.assertIs(roster, importlib.import_module("cca.dispatch.roster"))

    def test_old_daemon_entry_imports_in_a_fresh_process(self):
        """旧 MCP 服务起守护进程的那句：只导入、不执行 serve()。"""
        out = subprocess.run([sys.executable, "-c", "from cca.session.sideagent import serve; import cca.dispatch.sideagent as m; print(serve is m.serve)"],
                             env={"PYTHONPATH": SRC, "PATH": "/usr/bin:/bin"}, capture_output=True, text=True,
                             check=False, timeout=60)
        self.assertEqual(out.stdout.strip(), "True", out.stderr)

    def test_unknown_names_still_fail(self):
        with self.assertRaises(ModuleNotFoundError):
            importlib.import_module("cca.session.no_such_module")


if __name__ == "__main__":
    unittest.main()
