"""sideagent 列表查询：按号缩小范围、不解析整份历史 state.json、存在性只查路径。"""

from __future__ import annotations

import os
import sys
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import isolate  # noqa: F401
from sidehelp import use_temp_root, write_state

from cca.dispatch import sideagent


class AgentNamesTest(unittest.TestCase):
    def setUp(self):
        self.root = use_temp_root(self)
        write_state("ds#active", kind="spawned", pid=os.getpid())
        write_state("ds#zero", kind="spawned", finished_at=0)
        write_state("ds#null", kind="spawned", finished_at=None)
        write_state("ds#done", kind="spawned", finished_at=time.time())
        write_state("b001#active", kind="spawned")
        write_state("b001#done", kind="spawned", finished_at=time.time())

    def test_include_finished_flags(self):
        self.assertEqual(sideagent.agent_names(), ["b001#active", "b001#done", "ds#active", "ds#done", "ds#null", "ds#zero"])
        self.assertEqual(sideagent.agent_names(include_finished=False),
                         ["b001#active", "ds#active", "ds#null", "ds#zero"])

    def test_account_scoping_only_looks_at_that_account(self):
        self.assertEqual(sideagent.agent_names(include_finished=False, account="ds"),
                         ["ds#active", "ds#null", "ds#zero"])
        self.assertEqual(sideagent.agent_names(account="b001"), ["b001#active", "b001#done"])
        self.assertEqual(sideagent.agent_names(account="missing"), [])

    def test_agent_exists_checks_one_path_not_whole_directory(self):
        self.assertTrue(sideagent.agent_exists("ds#active"))
        self.assertFalse(sideagent.agent_exists("ds#nope"))
        self.assertFalse(sideagent.agent_exists("../ds#active"))
        self.assertFalse(sideagent.agent_exists(""))

    def test_names_cache_sees_local_state_changes_immediately(self):
        self.assertIn("ds#active", sideagent.agent_names(include_finished=False))
        sideagent.mark_finished("ds#active")
        self.assertNotIn("ds#active", sideagent.agent_names(include_finished=False))


if __name__ == "__main__":
    unittest.main()
