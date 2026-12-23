"""号目录里 Claude Code 的文件放在哪（session.native 那一段）：派活经 accounts_api 只用这些函数。"""

from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import isolate  # noqa: F401 - 先于 cca 导入：HOME 指到临时目录

from cca.session import native


class LayoutTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.shared = self.root / "shared-projects"
        (self.shared / "-w").mkdir(parents=True)
        self.record = self.shared / "-w" / "s-1.jsonl"
        self.record.write_text("{}\n", encoding="utf-8")
        accounts = self.root / ".claude-accounts"
        for name in ("b001", "ds2"):
            (accounts / name).mkdir(parents=True)
        (accounts / "b001" / "projects").symlink_to(self.shared)       # 共用对话目录的号
        (accounts / "ds2" / "projects").mkdir()                        # 隔离号
        for patch in (mock.patch.object(native, "profile_dir", side_effect=lambda n: accounts / n),
                      mock.patch.object(native, "accounts_root", return_value=accounts),
                      mock.patch.object(native, "PROJECTS_DIR", self.shared)):
            patch.start()
            self.addCleanup(patch.stop)

    def test_shared_account_needs_no_link(self):
        self.assertIsNone(native.link_transcript(self.record, "b001"))
        self.assertEqual(native.transcript_in("s-1", "b001").resolve(), self.record.resolve())

    def test_isolated_account_gets_a_link(self):
        self.assertIsNone(native.transcript_in("s-1", "ds2"))
        link = native.link_transcript(self.record, "ds2")
        self.assertEqual(link.resolve(), self.record.resolve())
        self.assertEqual(native.transcript_in("s-1", "ds2"), link)
        # 再来一次：链接已经在了，不是这次建的，不交给调用方删（别的 sideagent 可能还在用）
        self.assertIsNone(native.link_transcript(self.record, "ds2"))

    def test_existing_record_of_the_isolated_account_is_never_handed_out(self):
        """隔离号自己已经有同名的记录：不返回它，调用方用完删链接时就不会删掉这份真记录。"""
        own = self.root / ".claude-accounts" / "ds2" / "projects" / "-w" / "s-1.jsonl"
        own.parent.mkdir(parents=True)
        own.write_text("自己的\n", encoding="utf-8")
        self.assertIsNone(native.link_transcript(self.record, "ds2"))
        self.assertEqual(own.read_text(encoding="utf-8"), "自己的\n")

    def test_link_that_cannot_be_made_is_none(self):
        with mock.patch.object(Path, "symlink_to", side_effect=OSError("只读")):
            self.assertIsNone(native.link_transcript(self.record, "ds2"))

    def test_current_account_only_for_cca_sessions(self):
        with mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(self.root / ".claude-accounts" / "b001")}):
            self.assertEqual(native.current_account(), "b001")
            self.assertEqual(native.registry_dir(), self.root / ".claude-accounts" / "b001" / "sessions")
        alias = self.root / "alias-b001"
        alias.symlink_to(self.root / ".claude-accounts" / "b001")
        with mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(alias)}):
            self.assertEqual(native.current_account(), "b001")          # 经符号链接起的会话也认得出
        with mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(self.root / ".claude")}):
            self.assertEqual(native.current_account(), "")
        self.assertIsNone(native.config_dir(""))                           # 坏记录里的空号名不当成当前会话
        with mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": ""}):
            self.assertIsNone(native.settings_path())
            self.assertIsNone(native.transcript_in("s-1"))



class WakeTargetTest(unittest.TestCase):
    def test_transcript_only_session_is_not_checked_under_an_empty_account(self):
        """哪个号都没登记的会话（只找到对话记录，号是空串）：不拿空串去查能不能用，也不拿它找替补。"""
        asked = []
        row, why = native._wake_target([{"account": "", "session_id": "s"}], account="",  # noqa: SLF001
                                       usable=lambda n: asked.append(n) or "", move=lambda n: asked.append(n) or "")
        self.assertEqual((row, asked), (None, []))
        self.assertEqual(why, "no candidates")


if __name__ == "__main__":
    unittest.main()
