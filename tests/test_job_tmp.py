"""换号时带上会话的 $CLAUDE_JOB_DIR/tmp。"""

from __future__ import annotations

import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import isolate  # noqa: F401 - 先于 cca 导入：HOME 指到临时目录

from cca.session import job_tmp

FULL = "1fb3591f-6c60-4787-872f-2d2e47218d0e"


class JobTmpTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        for one in (mock.patch.object(job_tmp, "profile_dir", side_effect=lambda n: self.root / n),
                    mock.patch.object(job_tmp, "state_dir", return_value=self.root / "state")):
            one.start()
            self.addCleanup(one.stop)

    def tmp(self, account: str) -> Path:
        path = self.root / account / "jobs" / FULL[:8] / "tmp"
        path.mkdir(parents=True, exist_ok=True)
        return path

    def test_files_follow_the_session_to_the_new_account(self):
        (self.tmp("b008") / "hwcheck.sh").write_text("echo ok", encoding="utf-8")
        (self.tmp("b008") / "out").mkdir()
        self.assertEqual(job_tmp.stash("b008", FULL), (2, []))
        self.assertEqual(list((self.root / "b008/jobs" / FULL[:8] / "tmp").iterdir()), [])
        self.assertEqual(job_tmp.restore("b007", FULL), 2)
        self.assertEqual((self.tmp("b007") / "hwcheck.sh").read_text(encoding="utf-8"), "echo ok")
        self.assertFalse(job_tmp.holding(FULL).exists())

    def test_name_clash_keeps_both_source_wins(self):
        (self.tmp("b008") / "a.txt").write_text("new", encoding="utf-8")
        job_tmp.stash("b008", FULL, primary=True)            # 会话刚离开的号
        (self.tmp("b007") / "a.txt").write_text("stale", encoding="utf-8")
        job_tmp.stash("b007", FULL)                          # 目标号上的旧条目（drop_entry）
        self.assertEqual(job_tmp.restore("b007", FULL), 2)
        self.assertEqual((self.tmp("b007") / "a.txt").read_text(encoding="utf-8"), "new")
        self.assertEqual((self.tmp("b007") / "a.txt.from-b007").read_text(encoding="utf-8"), "stale")
        self.assertFalse(job_tmp.holding(FULL).exists())

    def test_existing_file_in_target_is_not_overwritten(self):
        (self.tmp("b008") / "a.txt").write_text("new", encoding="utf-8")
        job_tmp.stash("b008", FULL, primary=True)
        (self.tmp("b007") / "a.txt").write_text("other", encoding="utf-8")
        job_tmp.restore("b007", FULL)
        self.assertEqual((self.tmp("b007") / "a.txt").read_text(encoding="utf-8"), "other")
        self.assertEqual((self.tmp("b007") / "a.txt.from-b008").read_text(encoding="utf-8"), "new")

    def test_nothing_to_carry_is_a_no_op(self):
        self.assertEqual(job_tmp.stash("b008", FULL), (0, []))
        self.assertEqual(job_tmp.restore("b007", FULL), 0)
        self.assertFalse((self.root / "b007").exists())

    def test_moved_git_worktree_is_repaired(self):
        repo = self.root / "repo"
        subprocess.run(["git", "init", "-q", str(repo)], check=True)
        subprocess.run(["git", "-C", str(repo), "-c", "user.email=a@b", "-c", "user.name=a",
                        "commit", "-q", "--allow-empty", "-m", "x"], check=True)
        tree = self.tmp("b008") / "wts" / "wt"
        subprocess.run(["git", "-C", str(repo), "worktree", "add", "-q", str(tree)], check=True)
        job_tmp.stash("b008", FULL)
        job_tmp.restore("b007", FULL)
        listed = subprocess.run(["git", "-C", str(repo), "worktree", "list", "--porcelain"],
                                capture_output=True, text=True, check=True).stdout
        self.assertIn(str(self.tmp("b007") / "wts" / "wt"), listed)   # 嵌在下一层的也修


if __name__ == "__main__":
    unittest.main()


class HandoffOnlyWinsTest(unittest.TestCase):
    """--only 点了名就只搬点名的，--all 一起写也不扩大成全部。"""

    def test_only_with_all_selects_only_named(self):
        from cca.account import lifecycle  # noqa: PLC0415

        items = [{"id": "aaaa1111", "full": "aaaa1111-x", "name": "a"},
                 {"id": "bbbb2222", "full": "bbbb2222-x", "name": "b"}]
        with mock.patch.object(lifecycle, "handoff_plan"):
            got = lifecycle._handoff_selection(None, items, "gpt", (["bbbb"], True, False, "ds"))  # noqa: SLF001
        self.assertEqual(got, {2})
