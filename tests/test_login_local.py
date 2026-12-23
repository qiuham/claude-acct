"""登录与否读凭据文件；claude auth status 少跑、同一个号同时只跑一个。"""

from __future__ import annotations

import json
import sys
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import isolate  # noqa: F401 - 先于 cca 导入：HOME 指到临时目录

from cca.account import model
from cca.api import usage
from cca.paths import credentials_file, profile_dir


def creds(name: str, **oauth) -> None:
    profile_dir(name).mkdir(parents=True, exist_ok=True)
    credentials_file(name).write_text(json.dumps({"claudeAiOauth": oauth}), encoding="utf-8")


class LocalLoginTest(unittest.TestCase):
    def test_wiped_tokens_mean_logged_out(self):
        later = (time.time() + 86400) * 1000
        creds("w1", accessToken="", refreshToken="", expiresAt=0, refreshTokenExpiresAt=later)
        self.assertFalse(model.has_subscription_login("w1"))

    def test_expired_refresh_token_means_logged_out(self):
        creds("w2", accessToken="a", refreshToken="r", refreshTokenExpiresAt=(time.time() - 60) * 1000)
        self.assertFalse(model.has_subscription_login("w2"))

    def test_valid_refresh_token_is_logged_in_even_if_access_expired(self):
        creds("w3", accessToken="a", refreshToken="r", expiresAt=1, refreshTokenExpiresAt=(time.time() + 86400) * 1000)
        self.assertTrue(model.has_subscription_login("w3"))

    def test_preloaded_credentials_and_oauth_are_reused(self):
        creds("w6", accessToken="a", refreshToken="r", subscriptionType="max",
              expiresAt=1, refreshTokenExpiresAt=(time.time() + 86400) * 1000)
        data = model.read_credentials("w6")
        oauth = model.credential_oauth(data)
        self.assertTrue(model.has_subscription_login("w6", credentials=data))
        self.assertEqual(usage.local_subscription("w6", oauth=oauth),
                         {"type": "max", "status": "", "source": "local"})

    def test_preloaded_config_builds_identity_and_usage_snapshot(self):
        data = {
            "oauthAccount": {"emailAddress": "a@example.com", "organizationType": "team",
                             "seatTier": "team", "userRateLimitTier": "max_20x"},
            "cachedUsageUtilization": {"fetchedAtMs": 1000, "utilization": {}},
        }
        ident = model.read_identity("any", config=data)
        snap = usage.usage_snapshot("any", config=data)
        self.assertEqual((ident["email"], ident["seat_tier"], snap["email"]), ("a@example.com", "team", "a@example.com"))
        self.assertEqual(snap["fetched_at"], 1.0)


class SubscriptionPollingTest(unittest.TestCase):
    def test_logged_out_accounts_are_not_queried(self):
        creds("w4", accessToken="", refreshToken="", refreshTokenExpiresAt=0)
        with mock.patch.object(usage, "fetch_subscription_live") as fetch:
            self.assertEqual(usage.live_subscriptions(["w4"], force=True), {})
        fetch.assert_not_called()

    def test_only_one_process_queries_an_account_at_a_time(self):
        creds("w5", accessToken="a", refreshToken="r", refreshTokenExpiresAt=(time.time() + 86400) * 1000)
        held = usage._subscription_slot("w5")  # noqa: SLF001 - 模拟另一个进程正在查
        try:
            with mock.patch.object(usage, "fetch_subscription_live") as fetch:
                usage.live_subscriptions(["w5"], force=True)
            fetch.assert_not_called()
        finally:
            held.close()


if __name__ == "__main__":
    unittest.main()
