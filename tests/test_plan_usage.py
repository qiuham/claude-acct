"""Coding Plan API 号的套餐额度：各家回复解析、缓存、cca ls / sideagent_accounts 里显示。"""

from __future__ import annotations

import json
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import isolate  # noqa: F401 - 先于 cca 导入：HOME 指到临时目录

from cca import accounts_api, report
from cca.account import tier
from cca.api import plan_usage


class TierTest(unittest.TestCase):
    def test_plan_tier_covers_coding_plan_and_internal_gateway_not_deepseek_key(self):
        def row(profile, base_url):
            return {"profile": profile, "kind": "api", "provider": "generic", "base_url": base_url}

        self.assertTrue(tier.is_api_plan_row(row("glm", "https://open.bigmodel.cn/api/anthropic")))
        self.assertTrue(tier.is_api_plan_row(row("qwen", "https://token-plan.cn-beijing.maas.aliyuncs.com/apps/anthropic")))
        self.assertTrue(tier.is_api_plan_row(row("gpt", "https://gateway.example.com:8080")))  # 内网网关算套餐
        self.assertFalse(tier.is_api_plan_row(row("ds", "https://api.deepseek.com/anthropic")))
        self.assertTrue(tier.is_key_row(row("ds", "https://api.deepseek.com/anthropic")))
        self.assertFalse(tier.is_key_row(row("gpt", "https://gateway.example.com:8080")))
        self.assertTrue(tier.is_plan_row({"kind": "oauth"}))


class ParseTest(unittest.TestCase):
    def test_kimi_new_shape(self):
        data = {"usages": {"limit_5h": {"used_ratio": 0.33, "reset_time": "2099-01-01T00:00:00Z"},
                           "limit_7d": {"used_ratio": 0.5, "reset_time": "2099-01-08T00:00:00Z"}}}
        windows, error = plan_usage.parse("kimi", data)
        self.assertEqual(error, "")
        self.assertEqual((windows["five_hour"]["percent"], windows["seven_day"]["percent"]), (33, 50))
        self.assertEqual(windows["five_hour"]["label"], "5 小时")
        self.assertGreater(windows["seven_day"]["resets_at"], time.time())

    def test_kimi_legacy_shape(self):
        data = {"usage": {"limit": "100", "remaining": "60", "resetTime": "2099-01-08T00:00:00Z"},
                "limits": [{"window": {"duration": 300, "timeUnit": "TIME_UNIT_MINUTE"},
                            "detail": {"limit": "100", "remaining": "80", "resetTime": "2099-01-01T00:00:00Z"}}]}
        windows, _error = plan_usage.parse("kimi", data)
        self.assertEqual((windows["five_hour"]["percent"], windows["seven_day"]["percent"]), (20, 40))

    def test_minimax_shape(self):
        data = {"model_remains": [{"model_name": "general", "current_interval_used_percent": "4%",
                                   "current_interval_status": 1, "end_time": 4102444800000,
                                   "current_weekly_used_percent": "42%", "current_weekly_status": 1,
                                   "weekly_end_time": 4102524800000}], "base_resp": {"status_code": 0}}
        windows, error = plan_usage.parse("minimax", data)
        self.assertEqual(error, "")
        self.assertEqual((windows["five_hour"]["percent"], windows["seven_day"]["percent"]), (4, 42))
        self.assertAlmostEqual(windows["five_hour"]["resets_at"], 4102444800.0)

    def test_minimax_exhausted_and_unlimited(self):
        data = {"model_remains": [{"model_name": "general", "current_interval_used_percent": "100%",
                                   "current_interval_status": 2, "current_weekly_used_percent": "0%",
                                   "current_weekly_status": 3}]}
        windows, _error = plan_usage.parse("minimax", data)
        self.assertEqual(windows["five_hour"]["percent"], 100)
        self.assertNotIn("seven_day", windows)          # status 3 = 不限量，不显示

    def test_glm_shape(self):
        data = {"code": 200, "data": {"limits": [
            {"type": "CREDIT_LIMIT", "unit": 3, "number": 5, "usage": 2000, "currentValue": 25,
             "percentage": 1, "nextResetTime": 4102444800000},
            {"type": "CREDIT_LIMIT", "unit": 6, "number": 1, "usage": 10000, "currentValue": 2500,
             "percentage": 25, "nextResetTime": 4102524800000}]}}
        windows, _error = plan_usage.parse("glm", data)
        self.assertEqual((windows["five_hour"]["percent"], windows["seven_day"]["percent"]), (1, 25))

    def test_provider_detection(self):
        self.assertEqual(plan_usage.provider_of({"base_url": "https://api.kimi.com/coding"}), "kimi")
        self.assertEqual(plan_usage.provider_of({"base_url": "https://api.minimaxi.com/anthropic"}), "minimax")
        self.assertEqual(plan_usage.provider_of({"base_url": "https://open.bigmodel.cn/api/anthropic"}), "glm")
        self.assertEqual(plan_usage.provider_of({"base_url": "https://gateway.example.com:8080"}), "")
        # qwen 的阿里云 Token Plan 没有额度接口，但仍是套餐号；codex/deepseek 是按量 key 号
        self.assertTrue(plan_usage.is_plan_marker(
            {"base_url": "https://token-plan.cn-beijing.maas.aliyuncs.com/apps/anthropic"}))
        self.assertTrue(plan_usage.is_plan_marker({"base_url": "https://api.kimi.com/coding"}))
        self.assertFalse(plan_usage.is_plan_marker({"base_url": "https://gateway.example.com:8080"}))
        self.assertFalse(plan_usage.is_plan_marker({"base_url": "https://api.deepseek.com/anthropic"}))


class UsageCacheTest(unittest.TestCase):
    def test_live_then_cache_then_cached_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            cache_file = Path(tmp) / "cache.json"
            reads = lambda: json.loads(cache_file.read_text()) if cache_file.exists() else {}  # noqa: E731
            calls = []

            def runner(url, key, marker, name):
                calls.append(url)
                return {"usages": {"limit_5h": {"used_ratio": 0.1, "reset_time": "2099-01-01T00:00:00Z"}}}, ""

            with mock.patch.object(plan_usage, "_is_api", return_value=True), \
                 mock.patch.object(plan_usage, "read_marker",
                                   return_value=({"base_url": "https://api.kimi.com/coding"}, "")), \
                 mock.patch.object(plan_usage, "read_api_key", return_value="k"), \
                 mock.patch.object(plan_usage, "usage_cache_file", return_value=cache_file), \
                 mock.patch.object(plan_usage, "read_usage_cache", side_effect=reads):
                live = plan_usage.usage("kimi", force=True, runner=runner)
                cached = plan_usage.usage("kimi", runner=lambda *a: self.fail("不该再请求"))
                only = plan_usage.usage("kimi", cached_only=True, runner=lambda *a: self.fail("不该再请求"))
            self.assertEqual((live["source"], live["windows"]["five_hour"]["percent"]), ("live", 10))
            self.assertEqual((cached["source"], cached["windows"]["five_hour"]["percent"]), ("cache", 10))
            self.assertEqual((only["source"], only["windows"]["five_hour"]["percent"]), ("cache", 10))
            self.assertEqual(len(calls), 1)

    def test_failure_keeps_old_value_with_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            cache_file = Path(tmp) / "cache.json"
            cache_file.write_text(json.dumps({"kimi": {"fetched_at": 1, "windows": {
                "five_hour": {"label": "5 小时", "percent": 40, "resets_at": None, "reset_passed": False}}}}))
            with mock.patch.object(plan_usage, "_is_api", return_value=True), \
                 mock.patch.object(plan_usage, "read_marker",
                                   return_value=({"base_url": "https://api.kimi.com/coding"}, "")), \
                 mock.patch.object(plan_usage, "read_api_key", return_value="k"), \
                 mock.patch.object(plan_usage, "usage_cache_file", return_value=cache_file), \
                 mock.patch.object(plan_usage, "read_usage_cache", side_effect=lambda: json.loads(cache_file.read_text())):
                got = plan_usage.usage("kimi", force=True, runner=lambda *a: (None, "HTTP 401"))
            self.assertEqual((got["windows"]["five_hour"]["percent"], got["error"], got["source"]),
                             (40, "HTTP 401", "cache"))


class TargetTest(unittest.TestCase):
    def _row(self, name, windows):
        return {"profile": name, "kind": "api", "family": "Kimi", "usage": {"windows": windows, "fetched_at": 1}}

    def test_full_plan_api_account_is_not_a_move_target(self):
        from cca.session import quota_hint  # noqa: PLC0415

        full = {"five_hour": {"percent": 100, "resets_at": None, "reset_passed": False},
                "seven_day": {"percent": 10, "resets_at": None, "reset_passed": False}}
        ok = {"five_hour": {"percent": 10, "resets_at": None, "reset_passed": False},
              "seven_day": {"percent": 10, "resets_at": None, "reset_passed": False}}
        rows = [self._row("kimi1", full), self._row("kimi2", full), self._row("kimi3", ok)]
        with mock.patch.object(quota_hint, "has_api_key", return_value=True), \
             mock.patch.object(quota_hint, "busy_loads", return_value={}):
            picked = quota_hint.pick_target(rows, "kimi1", limits=quota_hint.thresholds(),
                                            shares=lambda _n: True, now=time.time())
        self.assertEqual(picked["profile"], "kimi3")

    def test_bad_payloads_do_not_raise(self):
        self.assertEqual(plan_usage.parse("kimi", {"limits": {"x": 1}, "usage": "oops"}), ({}, "回复里没有用量"))
        self.assertEqual(plan_usage.parse("glm", {"data": "oops"}), ({}, "回复里没有用量"))
        windows, error = plan_usage.parse("minimax", {"model_remains": [], "base_resp": {"status_code": "0"}})
        self.assertEqual((windows, error), ({}, "回复里没有 model_remains"))
        windows, _error = plan_usage.parse("minimax", {"model_remains": [
            {"model_name": "general", "current_interval_used_percent": "5%", "end_time": 4102444800000}],
            "base_resp": {"status_code": "0"}})
        self.assertEqual(windows["five_hour"]["percent"], 5)

    def test_status_usage_line_without_reset_time(self):
        snap = {"windows": {"five_hour": {"label": "5 小时", "percent": 7, "resets_at": None, "reset_passed": False}},
                "fetched_at": 1}
        self.assertEqual(report.usage_line(snap, with_snapshot=False), "5 小时 7%")


class DisplayTest(unittest.TestCase):
    def test_apply_plan_usage_and_sideagent_entry(self):
        windows = {"five_hour": {"label": "5 小时", "percent": 100, "resets_at": 0, "reset_passed": False},
                   "seven_day": {"label": "7 天", "percent": 20, "resets_at": 0, "reset_passed": False}}
        row = {"profile": "minimax", "kind": "api", "family": "MiniMax", "model": "MiniMax-M4",
               "api_label": "api:api.minimaxi.com", "usage": {"windows": {}, "fetched_at": None, "source": "none"},
               "background": {"running": 0}}
        report._apply_plan_usage(row, {"windows": windows, "fetched_at": 123, "source": "live", "error": ""})  # noqa: SLF001
        self.assertEqual((row["usage"]["windows"]["five_hour"]["percent"], row["usage"]["source"]), (100, "live"))
        with mock.patch.object(accounts_api, "stopped_reason", return_value=""), \
             mock.patch("cca.account.store.read_api_key", return_value="k"):
            entry = accounts_api._account_entry(row)  # noqa: SLF001
        self.assertEqual((entry["five_hour_used"], entry["seven_day_used"]), ("100%", "20%"))
        self.assertFalse(entry["usable"])
        self.assertIn("plan quota full", entry["why"])

    def test_coding_plan_api_entry_kind(self):
        base = {"profile": "glm", "kind": "api", "family": "GLM", "model": "glm-5.4",
                "usage": {"windows": {}, "fetched_at": None, "source": "none"}, "background": {"running": 0}}
        with mock.patch.object(accounts_api, "stopped_reason", return_value=""), \
             mock.patch("cca.account.store.read_api_key", return_value="k"):
            plan = accounts_api._account_entry({**base, "base_url": "https://open.bigmodel.cn/api/anthropic"})  # noqa: SLF001
            key = accounts_api._account_entry({**base, "profile": "ds", "family": "DeepSeek",  # noqa: SLF001
                                               "base_url": "https://api.deepseek.com/anthropic"})
            gateway = accounts_api._account_entry({**base, "profile": "gpt", "family": "GPT",  # noqa: SLF001
                                                   "base_url": "https://gateway.example.com:8080"})
        self.assertEqual((plan["kind"], key["kind"], gateway["kind"]),
                         ("api plan", "api pay-as-you-go", "api plan"))
        self.assertTrue(plan["usable"])
        self.assertTrue(key["usable"])

    def test_fetch_list_rows_shows_plan_windows(self):
        windows = {"five_hour": {"label": "5 小时", "percent": 12, "resets_at": None, "reset_passed": False}}
        row = {"profile": "glm", "kind": "api", "family": "GLM", "usage": {"windows": {}, "fetched_at": None,
                                                                            "source": "snapshot"}}
        quota = {"windows": windows, "fetched_at": 99, "source": "live", "error": ""}
        with mock.patch.object(report, "_profile_row", return_value=row), \
             mock.patch.object(report, "live_usage", return_value=({}, {})), \
             mock.patch.object(report, "live_subscriptions", return_value={}), \
             mock.patch.object(report, "reset_cards_payload", return_value={}), \
             mock.patch.object(plan_usage, "capable", side_effect=lambda n: "glm" if n == "glm" else ""), \
             mock.patch.object(plan_usage, "usage", return_value=quota):
            out = report._fetch_list_rows(["glm"], [], refresh=False)  # noqa: SLF001
        self.assertEqual((out[0]["usage"]["windows"]["five_hour"]["percent"], out[0]["usage"]["source"]), (12, "live"))


if __name__ == "__main__":
    unittest.main()
