"""传给 claude 的 UV_THREADPOOL_SIZE：默认限住 Bun 线程池，镜像或 shell 已设的值不覆盖。"""

from __future__ import annotations

import os
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

sys.path.insert(0, str(Path(__file__).resolve().parent))
import isolate  # noqa: F401 - 先于 cca 导入：HOME 指到临时目录，测试不碰真实 ~/.claude-accounts

from cca import env
from cca.dispatch import plugin
from cca.session import native, push


def _environ(**extra: str) -> dict:
    base = {k: v for k, v in os.environ.items() if k not in ("UV_THREADPOOL_SIZE", "CCA_TZ")}
    return {**base, **extra}


class RuntimeDefaultsTest(unittest.TestCase):
    def test_missing_empty_and_blank_get_default(self):
        for value in (None, "", "  "):
            given = {} if value is None else {"UV_THREADPOOL_SIZE": value}
            self.assertEqual(env.with_runtime_defaults(given)["UV_THREADPOOL_SIZE"], env.CLAUDE_THREADPOOL_SIZE)

    def test_set_value_is_kept(self):
        self.assertEqual(env.with_runtime_defaults({"UV_THREADPOOL_SIZE": "16"})["UV_THREADPOOL_SIZE"], "16")


class BuildEnvThreadpoolTest(unittest.TestCase):
    def build(self, environ: dict) -> dict:
        with mock.patch.dict(os.environ, environ, clear=True), \
                mock.patch.object(env, "profile_kind", return_value="oauth"), \
                mock.patch.object(env, "proxy_settings", return_value=("http://p", False)), \
                mock.patch.object(env.egress, "probe_cached", return_value={"timezone": "Asia/Tokyo"}):
            return env.build_env("001")

    def test_default_caps_threadpool(self):
        self.assertEqual(self.build(_environ())["UV_THREADPOOL_SIZE"], env.CLAUDE_THREADPOOL_SIZE)

    def test_inherited_value_wins(self):
        self.assertEqual(self.build(_environ(UV_THREADPOOL_SIZE="16"))["UV_THREADPOOL_SIZE"], "16")

    def test_telemetry_and_first_party_in_build_env(self):
        got = self.build(_environ())
        self.assertEqual((got["DISABLE_TELEMETRY"], got["DISABLE_ERROR_REPORTING"]), ("1", "1"))
        self.assertEqual(got["_CLAUDE_CODE_ASSUME_FIRST_PARTY_BASE_URL"], "1")

    def test_strict_false_tolerates_broken_api_marker(self):
        with mock.patch.dict(os.environ, _environ(), clear=True), \
                mock.patch.object(env, "profile_kind", return_value="api"), \
                mock.patch.object(env, "read_marker", return_value=(None, "坏清单")), \
                mock.patch.object(env, "proxy_settings", return_value=(None, True)), \
                mock.patch.object(env.egress, "probe_cached", return_value=None):
            got = env.build_env("001", strict=False)
        self.assertTrue(got["CLAUDE_CONFIG_DIR"].endswith("001"))
        self.assertEqual(got["DISABLE_TELEMETRY"], "1")
        with mock.patch.dict(os.environ, _environ(), clear=True), \
                mock.patch.object(env, "profile_kind", return_value="api"), \
                mock.patch.object(env, "read_marker", return_value=(None, "坏清单")), \
                mock.patch("sys.stderr"), self.assertRaises(SystemExit):
            env.build_env("001")


class AgentsListThreadpoolTest(unittest.TestCase):
    """`claude agents --json --all` 会拉起 daemon，后台会话继承 daemon 的环境，所以这里也要带上。"""

    def run_agents(self, environ: dict) -> dict:
        done = subprocess.CompletedProcess(args=[], returncode=0, stdout="[]", stderr="")
        with mock.patch.dict(os.environ, environ, clear=True), \
                mock.patch.object(native, "daemon_running", return_value=True), \
                mock.patch.object(env, "profile_kind", return_value="oauth"), \
                mock.patch.object(env, "proxy_settings", return_value=("http://p:8080", False)), \
                mock.patch.object(env.egress, "probe_cached", return_value={"timezone": "America/Los_Angeles"}), \
                mock.patch.object(native.subprocess, "run", return_value=done) as run:
            self.assertEqual(native.agents_or_none("001"), [])
        return run.call_args.kwargs["env"]

    def test_default_caps_threadpool(self):
        launched = self.run_agents(_environ())
        self.assertEqual(launched["UV_THREADPOOL_SIZE"], env.CLAUDE_THREADPOOL_SIZE)
        self.assertTrue(launched["CLAUDE_CONFIG_DIR"].endswith("001"))
        self.assertEqual(launched["TZ"], "America/Los_Angeles")
        self.assertTrue(launched["LANG"].startswith("en_US"))
        self.assertEqual((launched["DISABLE_TELEMETRY"], launched["DISABLE_ERROR_REPORTING"]), ("1", "1"))
        self.assertEqual(launched["HTTPS_PROXY"], "http://p:8080")
        self.assertEqual(launched["_CLAUDE_CODE_ASSUME_FIRST_PARTY_BASE_URL"], "1")

    def test_inherited_value_wins(self):
        self.assertEqual(self.run_agents(_environ(UV_THREADPOOL_SIZE="2"))["UV_THREADPOOL_SIZE"], "2")


class OtherLaunchPathsThreadpoolTest(unittest.TestCase):
    """不走 build_env 的其他 claude 子命令也带上默认值。"""

    def test_plugin_command(self):
        done = subprocess.CompletedProcess(args=[], returncode=0, stdout="ok", stderr="")
        with mock.patch.dict(os.environ, _environ(), clear=True), \
                mock.patch.object(env, "profile_kind", return_value="oauth"), \
                mock.patch.object(env, "proxy_settings", return_value=("http://p:8080", False)), \
                mock.patch.object(env.egress, "probe_cached", return_value={"timezone": "America/Los_Angeles"}), \
                mock.patch.object(plugin, "_claude", return_value="claude"), \
                mock.patch.object(plugin.subprocess, "run", return_value=done) as run:
            plugin._run("001", ["plugin", "list"])  # noqa: SLF001
        launched = run.call_args.kwargs["env"]
        self.assertEqual(launched["UV_THREADPOOL_SIZE"], env.CLAUDE_THREADPOOL_SIZE)
        self.assertEqual(launched["TZ"], "America/Los_Angeles")
        self.assertEqual(launched["DISABLE_TELEMETRY"], "1")
        self.assertEqual(launched["_CLAUDE_CODE_ASSUME_FIRST_PARTY_BASE_URL"], "1")

    def test_stale_resume_job_stop(self):
        job = push.profile_dir("001") / "jobs" / "abcdef12-0000"
        job.mkdir(parents=True, exist_ok=True)
        done = subprocess.CompletedProcess(args=[], returncode=0, stdout="", stderr="")
        with mock.patch.dict(os.environ, _environ(), clear=True), \
                mock.patch.object(env, "profile_kind", return_value="oauth"), \
                mock.patch.object(env, "proxy_settings", return_value=("http://p:8080", False)), \
                mock.patch.object(env.egress, "probe_cached", return_value={"timezone": "America/Los_Angeles"}), \
                mock.patch.object(push.shutil, "which", return_value="claude"), \
                mock.patch.object(push, "daemon_running", return_value=True), \
                mock.patch.object(push.subprocess, "run", return_value=done) as run, \
                mock.patch.object(push, "note"):
            push.clear_stale_resume_job("001", ["--resume", "abcdef12-full-id"])
        self.assertEqual(run.call_args.kwargs["env"]["UV_THREADPOOL_SIZE"], env.CLAUDE_THREADPOOL_SIZE)
        self.assertFalse(job.exists())

    def test_stale_resume_job_stop_skips_without_daemon(self):
        job = push.profile_dir("002") / "jobs" / "abcdef12-0000"
        job.mkdir(parents=True, exist_ok=True)
        done = subprocess.CompletedProcess(args=[], returncode=0, stdout="", stderr="")
        with mock.patch.dict(os.environ, _environ(), clear=True), \
                mock.patch.object(push.shutil, "which", return_value="claude"), \
                mock.patch.object(push, "daemon_running", return_value=False), \
                mock.patch.object(push.subprocess, "run", return_value=done) as run, \
                mock.patch.object(push, "note"):
            push.clear_stale_resume_job("002", ["--resume", "abcdef12-full-id"])
        run.assert_not_called()
        self.assertFalse(job.exists())


if __name__ == "__main__":
    unittest.main()
