"""`--resume` 前的陈旧 job 清理：活会话/worktree/挪不走的 tmp 都不能被误删。"""

from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

sys.path.insert(0, str(Path(__file__).resolve().parent))
import isolate  # noqa: F401 - 先于 cca 导入：HOME 指到临时目录，测试不碰真实 ~/.claude-accounts

from cca.paths import profile_dir, state_dir
from cca.session import push

NAME = "ds"
FULL = "abcdef12-1111-2222-3333-444444444444"


class ResumeJobCleanupTest(unittest.TestCase):
    def setUp(self):
        self.profile = profile_dir(NAME)
        self.job = self.profile / "jobs" / FULL[:8]
        self.job.mkdir(parents=True, exist_ok=True)
        self.addCleanup(self._cleanup)

    def _cleanup(self):
        shutil.rmtree(self.job, ignore_errors=True)
        shutil.rmtree(profile_dir(NAME) / "daemon", ignore_errors=True)
        shutil.rmtree(state_dir() / "job-tmp" / FULL, ignore_errors=True)

    def call(self):
        notes = []
        done = mock.Mock(returncode=0, stdout="", stderr="")
        with mock.patch.object(push.shutil, "which", return_value="claude"), \
                mock.patch.object(push, "daemon_running", return_value=True), \
                mock.patch.object(push.subprocess, "run", return_value=done) as run, \
                mock.patch.object(push, "note", notes.append):
            push.clear_stale_resume_job(NAME, ["--resume", FULL])
        return run, notes

    def test_live_background_session_is_not_stopped_or_deleted(self):
        (self.job / "state.json").write_text(json.dumps({"sessionId": FULL}), encoding="utf-8")
        daemon = self.profile / "daemon"
        daemon.mkdir(parents=True, exist_ok=True)
        (daemon / "roster.json").write_text(
            json.dumps({"workers": {"w": {"pid": os.getpid(), "sessionId": FULL}}}), encoding="utf-8")
        run, notes = self.call()
        run.assert_not_called()
        self.assertTrue(self.job.is_dir())
        self.assertTrue(any("还在后台跑" in n for n in notes))

    def test_worktree_job_is_kept(self):
        (self.job / "state.json").write_text(
            json.dumps({"sessionId": FULL, "worktree": str(self.job / "wt")}), encoding="utf-8")
        run, notes = self.call()
        run.assert_not_called()
        self.assertTrue(self.job.is_dir())
        self.assertTrue(any("worktree" in n for n in notes))

    def test_no_daemon_skips_claude_stop(self):
        (self.job / "state.json").write_text(json.dumps({"sessionId": FULL}), encoding="utf-8")
        done = mock.Mock(returncode=0, stdout="", stderr="")
        with mock.patch.object(push.shutil, "which", return_value="claude"), \
                mock.patch.object(push, "daemon_running", return_value=False), \
                mock.patch.object(push.subprocess, "run", return_value=done) as run, \
                mock.patch.object(push, "note"):
            push.clear_stale_resume_job(NAME, ["--resume", FULL])
        run.assert_not_called()
        self.assertFalse(self.job.exists())

    def test_tmp_is_stashed_before_job_is_removed(self):
        (self.job / "state.json").write_text(json.dumps({"sessionId": FULL}), encoding="utf-8")
        tmp = self.job / "tmp"
        tmp.mkdir()
        (tmp / "work.py").write_text("print(1)\n", encoding="utf-8")
        run, _notes = self.call()
        claude_calls = [c for c in run.call_args_list if "stop" in c.args[0]]
        self.assertEqual(len(claude_calls), 1)
        self.assertFalse(self.job.exists())
        stashed = list((state_dir() / "job-tmp" / FULL).rglob("work.py"))
        self.assertEqual(len(stashed), 1)
        self.assertEqual(stashed[0].read_text(encoding="utf-8"), "print(1)\n")


class DaemonRunningTest(unittest.TestCase):
    def test_stale_roster_pid_is_not_a_live_daemon(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            daemon = root / "daemon"
            daemon.mkdir()
            (daemon / "roster.json").write_text(json.dumps({"supervisorPid": os.getpid()}), encoding="utf-8")
            with mock.patch.object(push, "profile_dir", return_value=root):
                self.assertFalse(push.daemon_running("001"))
            (daemon / "roster.json").write_text(json.dumps({"supervisorPid": 999999}), encoding="utf-8")
            with mock.patch.object(push, "profile_dir", return_value=root):
                self.assertFalse(push.daemon_running("001"))


if __name__ == "__main__":
    unittest.main()
