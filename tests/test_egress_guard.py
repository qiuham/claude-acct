"""订阅号联网前的出口检查：登录、查额度、用重置卡和起会话一样，没配代理或出口在不支持的地区就不让用。"""

from __future__ import annotations

import io
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

sys.path.insert(0, str(Path(__file__).resolve().parent))
import isolate  # noqa: F401 - 先于 cca 导入：HOME 指到临时目录，测试不碰真实 ~/.claude-accounts

from cca import env
from cca.env import LaunchBlocked, check_subscription_egress

CN = {"country": "CN", "ip": "1.2.3.4", "timezone": "Asia/Shanghai"}
US = {"country": "US", "ip": "5.6.7.8", "timezone": "America/Los_Angeles"}


class CheckSubscriptionEgressTest(unittest.TestCase):
    def call(self, *, kind: str = "oauth", proxy: tuple = ("http://p", False), info=None):
        with mock.patch.object(env, "profile_kind", return_value=kind), \
                mock.patch.object(env, "proxy_settings", return_value=proxy), \
                mock.patch.object(env.egress, "probe_cached", return_value=info):
            return check_subscription_egress("001", action="登录")

    def test_supported_country_passes(self):
        self.assertEqual(self.call(info=US), US)

    def test_probe_failure_blocks_by_default(self):
        """探测失败不能说明出口在支持地区：默认阻止；显式放行才允许。"""
        with mock.patch.dict(os.environ):
            os.environ.pop("CCA_EGRESS_UNKNOWN", None)
            with self.assertRaises(LaunchBlocked) as cm:
                self.call(info=None)
            self.assertIn("出口探测失败", str(cm.exception))
        with mock.patch.dict(os.environ, {"CCA_EGRESS_UNKNOWN": "allow"}):
            self.assertIsNone(self.call(info=None))

    def test_unsupported_country_blocked(self):
        with self.assertRaises(LaunchBlocked) as cm:
            self.call(info=CN)
        self.assertIn("CN", str(cm.exception))
        self.assertIn("已阻止登录", str(cm.exception))

    def test_missing_proxy_blocked(self):
        with self.assertRaises(LaunchBlocked) as cm:
            self.call(proxy=(None, True), info=None)
        self.assertIn("没有配置代理", str(cm.exception))

    def test_explicit_direct_but_china_exit_blocked(self):
        """明说直连（none）时不做代理解析，但出口是大陆照样按地区拦。"""
        with self.assertRaises(LaunchBlocked) as cm:
            self.call(proxy=(None, False), info=CN)
        self.assertIn("Claude 不支持这个地区", str(cm.exception))

    def test_api_profile_not_guarded(self):
        """API 号走自己的端点，不归这套规则管：不探测、不拦。"""
        with mock.patch.object(env, "profile_kind", return_value="api"), \
                mock.patch.object(env.egress, "probe_cached", side_effect=AssertionError("不该探测")):
            self.assertIsNone(check_subscription_egress("002", action="登录"))


class SessionEnvStillChecksTest(unittest.TestCase):
    def test_session_env_blocked_on_china_exit(self):
        with mock.patch.object(env, "profile_kind", return_value="oauth"), \
                mock.patch.object(env, "proxy_settings", return_value=("http://p", False)), \
                mock.patch.object(env.egress, "probe_cached", return_value=CN):
            with self.assertRaises(LaunchBlocked) as cm:
                env.session_env("001")
        self.assertIn("已阻止启动", str(cm.exception))


class CallersBlockedTest(unittest.TestCase):
    """login / add、查额度、重置卡、doctor --online 在出口不支持时都不起 claude、不发请求。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def _cn_env(self):
        return (
            mock.patch.object(env, "proxy_settings", return_value=("http://p", False)),
            mock.patch.object(env.egress, "probe_cached", return_value=CN),
        )

    def test_login_blocked_before_launching_claude(self):
        from cca.account import lifecycle  # noqa: PLC0415

        acct = self.home / ".claude-accounts" / "lg1"
        acct.mkdir(parents=True)
        p_proxy, p_probe = self._cn_env()
        with mock.patch.object(lifecycle, "profile_dir", return_value=acct), \
                mock.patch.object(lifecycle, "profile_kind", return_value="oauth"), \
                mock.patch.object(lifecycle, "_run_claude", side_effect=AssertionError("不该起 claude")), \
                p_proxy, p_probe, \
                mock.patch("sys.stderr", new_callable=io.StringIO) as err:
            with self.assertRaises(SystemExit):
                lifecycle.cmd_login(["lg1"])
        self.assertIn("已阻止登录", err.getvalue())

    def test_logout_blocked_before_launching_claude(self):
        from cca.account import lifecycle  # noqa: PLC0415

        acct = self.home / ".claude-accounts" / "lg3"
        acct.mkdir(parents=True)
        p_proxy, p_probe = self._cn_env()
        with mock.patch.object(lifecycle, "profile_dir", return_value=acct), \
                mock.patch.object(lifecycle, "profile_kind", return_value="oauth"), \
                mock.patch.object(lifecycle, "_run_claude", side_effect=AssertionError("不该起 claude")), \
                p_proxy, p_probe, \
                mock.patch("sys.stderr", new_callable=io.StringIO) as err:
            with self.assertRaises(SystemExit):
                lifecycle.cmd_logout(["lg3"])
        self.assertIn("已阻止退出登录", err.getvalue())

    def test_add_blocked_before_creating_profile(self):
        from cca.account import lifecycle  # noqa: PLC0415

        p_proxy, p_probe = self._cn_env()
        with mock.patch.object(lifecycle, "profile_dir", return_value=self.home / "nope"), \
                p_proxy, p_probe, \
                mock.patch("sys.stderr"):
            with self.assertRaises(SystemExit):
                lifecycle._add_oauth("lg2", [])
        self.assertFalse((self.home / "nope").exists())

    def test_usage_runner_blocked(self):
        from cca.api import usage  # noqa: PLC0415

        p_proxy, p_probe = self._cn_env()
        with p_proxy, p_probe, mock.patch.object(usage.subprocess, "run", side_effect=AssertionError("不该起 claude")):
            result, reason = usage._run_claude("001", ["auth", "status", "--json"])
        self.assertIsNone(result)
        self.assertIn("Claude 不支持这个地区", reason)

    def test_oauth_usage_blocked_without_request(self):
        from cca.api import oauth_usage  # noqa: PLC0415

        p_proxy, p_probe = self._cn_env()
        with mock.patch.dict(os.environ, {}, clear=False), \
                mock.patch.object(oauth_usage, "oauth_block", return_value={"accessToken": "tok"}), \
                mock.patch.object(oauth_usage, "token_expired", return_value=False), \
                mock.patch.object(oauth_usage, "proxy_settings", return_value=("http://p", False)), \
                p_proxy, p_probe, \
                mock.patch.object(oauth_usage, "_open", side_effect=AssertionError("不该发请求")):
            os.environ.pop("CCA_OAUTH_USAGE_FILE", None)
            got = oauth_usage.fetch_oauth_usage("001", with_resets=False)
        self.assertIsNone(got["body"])
        self.assertIn("Claude 不支持这个地区", got["reason"])

    def test_reset_claim_blocked_without_request(self):
        from cca.api import reset_claim  # noqa: PLC0415

        p_proxy, p_probe = self._cn_env()
        with mock.patch.object(reset_claim, "oauth_block", return_value={"accessToken": "tok"}), \
                mock.patch.object(reset_claim, "token_expired", return_value=False), \
                mock.patch.object(reset_claim, "organization_uuid", return_value="12345678-1234-1234-1234-123456789abc"), \
                mock.patch.object(reset_claim, "proxy_settings", return_value=("http://p", False)), \
                p_proxy, p_probe, \
                mock.patch.object(reset_claim, "_post", side_effect=AssertionError("不该发请求")):
            got = reset_claim.claim_reset("001", "abc123", "cca-request1")
        self.assertFalse(got["sent"])
        self.assertIn("Claude 不支持这个地区", got["error"])


class LocaleEnvTest(unittest.TestCase):
    """起 claude 的环境不把中文 locale 带进去：LANGUAGE 删掉，已有的 LC_* 统一成英文，TZ 跟出口。"""

    def test_build_env_clears_chinese_locale(self):
        from cca.api import egress  # noqa: PLC0415

        base = {
            "PATH": os.environ.get("PATH", ""),
            "HOME": os.environ.get("HOME", "/tmp"),
            "LANG": "zh_CN.UTF-8",
            "LANGUAGE": "zh_CN.UTF-8",
            "LC_CTYPE": "zh_CN.UTF-8",
            "LC_MESSAGES": "zh_CN.UTF-8",
            "LC_TIME": "C.UTF-8",
            "LC_ALL": "zh_CN.UTF-8",
        }
        with mock.patch.dict(os.environ, base, clear=True), \
                mock.patch.object(env, "profile_kind", return_value="oauth"), \
                mock.patch.object(env, "proxy_settings", return_value=("http://p", False)), \
                mock.patch.object(env.egress, "probe_cached", return_value=US), \
                mock.patch.object(env, "tui_mode", return_value="default"), \
                mock.patch.object(env, "profile_dir", return_value=Path("/tmp/cca-test-none")):
            got = env.build_env("001")
        loc = egress.default_locale()
        self.assertEqual(got["LANG"], loc)
        self.assertNotIn("LANGUAGE", got)
        self.assertNotIn("LC_ALL", got)
        for key in ("LC_CTYPE", "LC_MESSAGES", "LC_TIME"):
            self.assertEqual(got[key], loc)
        self.assertEqual(got["TZ"], "America/Los_Angeles")


class SummaryEnvTest(unittest.TestCase):
    def test_summary_env_blocked_returns_empty(self):
        from cca import accounts_api  # noqa: PLC0415

        with mock.patch("cca.env.check_subscription_egress", side_effect=LaunchBlocked("出口在 CN")):
            env_dict, reason = accounts_api.summary_env("001")
        self.assertEqual(env_dict, {})
        self.assertIn("出口在 CN", reason)

    def test_summary_env_allowed_builds(self):
        from cca import accounts_api  # noqa: PLC0415

        with mock.patch("cca.env.check_subscription_egress", return_value=US), \
                mock.patch("cca.env.build_env", return_value={"TZ": "America/Los_Angeles"}) as build:
            env_dict, reason = accounts_api.summary_env("001")
        self.assertEqual(env_dict["TZ"], "America/Los_Angeles")
        self.assertEqual(reason, "")
        build.assert_called_once_with("001", strict=False)


if __name__ == "__main__":
    unittest.main()
