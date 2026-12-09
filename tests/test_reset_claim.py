"""`cca reset <号>`：用一张重置卡。

全部用桩：查卡替换 `oauth_usage._open`，用卡替换 `reset_claim._post`；不联网，不扣真卡。
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import sys
import tempfile
import time
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import isolate  # noqa: F401 - 先于 cca 导入：HOME 指到临时目录，测试不碰真实 ~/.claude-accounts

from cca.account import reset
from cca.api import oauth_usage, reset_claim

TOKEN = "sk-ant-oat01-SECRET-TOKEN-VALUE"  # noqa: S105 - 假令牌，只为断言它不出现在输出里
ORG = "0f1e2d3c-4b5a-6978-8a9b-0c1d2e3f4a5b"
HOUR = 3600


def iso(ts: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts))


def grant(gid="grant_next", **over):
    base = {"id": gid, "label": "", "resets_total": 3, "resets_left": 2, "starts_at": iso(time.time() - HOUR),
            "ends_at": iso(time.time() + 48 * HOUR), "clears": ["five_hour"], "paused": False,
            "usable_now": True, "use_requires_limit": True, "type": "session", "unavailable_reason": None}
    base.update(over)
    return base


def usage_body(grants=None, *, eligible=True, reason=None, cooldown=None):
    return {"five_hour": {"utilization": 100, "resets_at": iso(time.time() + 2 * HOUR)},
            "seven_day": {"utilization": 40.0, "resets_at": iso(time.time() + 72 * HOUR)},
            "cedar_ember": {"eligible": eligible, "ineligible_reason": reason, "at_limit": True,
                            "next_grant_id": "grant_next", "cooldown_until": cooldown,
                            "weekly_resets_at": iso(time.time() + 72 * HOUR),
                            "grants": [grant()] if grants is None else grants}}


CLAIMED = {"result": "reset", "reason": None, "resets_left": 1, "cleared": ["five_hour"],
           "weekly_resets_at": None, "cooldown_until": None}


class ResetCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.home = Path(self._tmp.name)
        env = mock.patch.dict(os.environ, {"HOME": str(self.home), "CCA_PROXY": "http://localhost:7897"})
        env.start()
        self.addCleanup(env.stop)
        for var in ("CCA_OAUTH_USAGE_FILE", "CCA_USAGE_LIVE_FILE", "CCA_RESET_CLAIM_FILE"):
            os.environ.pop(var, None)
        oauth_usage.read_claude_version.cache_clear()
        self.addCleanup(oauth_usage.read_claude_version.cache_clear)
        ver = mock.patch.object(oauth_usage, "cli_version", return_value="2.1.329")
        ver.start()
        self.addCleanup(ver.stop)
        self.seed()

    def seed(self, name="b001", *, expires_in=HOUR, org=ORG):
        d = self.home / ".claude-accounts" / name
        d.mkdir(parents=True, exist_ok=True)
        oauth = {"accessToken": TOKEN, "refreshToken": "sk-ant-ort01-REFRESH", "subscriptionType": "max",
                 "expiresAt": int((time.time() + expires_in) * 1000),
                 "scopes": ["user:inference", "user:profile"]}
        (d / ".credentials.json").write_text(json.dumps({"claudeAiOauth": oauth}), encoding="utf-8")
        (d / ".claude.json").write_text(json.dumps({"oauthAccount": {"organizationUuid": org}}), encoding="utf-8")

    def run_reset(self, args, *, usage=None, claim=None, claim_error=None, tty=False, answer="yes"):  # noqa: PLR0913 - 测试桩的几个开关
        """跑一次 cmd_reset：`(退出码, 输出, 用卡请求列表)`。die 的退出码照实带回。"""
        posts = []

        def _post(request, proxy):
            posts.append(request)
            if isinstance(claim_error, int):
                raise urllib.error.HTTPError(request.full_url, claim_error, "x", {}, None)
            if claim_error is not None:
                raise claim_error
            return json.dumps(CLAIMED if claim is None else claim).encode()

        out = io.StringIO()
        stdin = mock.Mock()
        stdin.isatty.return_value = tty
        patches = [
            mock.patch.object(oauth_usage, "_open", return_value=json.dumps(usage or usage_body()).encode()),
            mock.patch.object(reset_claim, "_post", side_effect=_post),
            mock.patch.object(reset.sys, "stdin", stdin),
            mock.patch("builtins.input", return_value=answer),
            contextlib.redirect_stdout(out), contextlib.redirect_stderr(out),
        ]
        with contextlib.ExitStack() as stack:
            for p in patches:
                stack.enter_context(p)
            try:
                code = reset.cmd_reset(args)
            except SystemExit as exc:
                code = exc.code
        text = out.getvalue()
        self.assertNotIn(TOKEN, text)
        return code, text, posts


class ClaimTest(ResetCase):
    def test_uses_next_grant_and_sends_claude_code_request(self):
        code, text, posts = self.run_reset(["b001", "--yes"])
        self.assertEqual(code, 0)
        self.assertEqual(len(posts), 1)
        req = posts[0]
        self.assertEqual(req.get_method(), "POST")
        self.assertEqual(req.full_url, f"https://api.anthropic.com/api/organizations/{ORG}/reset_rate_limits")
        sent = json.loads(req.data)
        self.assertEqual(sent["program"], "cedar_ember")
        self.assertEqual(sent["grant_id"], "grant_next")
        self.assertRegex(sent["request_id"], r"^[A-Za-z0-9_-]{1,64}$")
        headers = {k.lower(): v for k, v in req.header_items()}
        self.assertEqual(headers["authorization"], f"Bearer {TOKEN}")
        self.assertEqual(headers["anthropic-beta"], "oauth-2025-04-20")
        self.assertIn("已清掉", text)
        self.assertIn("清掉了：5 小时", text)
        self.assertIn("还剩 1 次", text)

    def test_request_id_can_be_given(self):
        _code, _text, posts = self.run_reset(["b001", "--yes", "--request-id", "same-id-123"])
        self.assertEqual(json.loads(posts[0].data)["request_id"], "same-id-123")

    def test_grant_can_be_picked(self):
        body = usage_body([grant("grant_next"), grant("grant_other")])
        _code, text, posts = self.run_reset(["b001", "--yes", "--grant", "grant_other"], usage=body)
        self.assertEqual(json.loads(posts[0].data)["grant_id"], "grant_other")
        self.assertIn("→ grant_other", text)

    def test_unknown_grant_stops(self):
        code, text, posts = self.run_reset(["b001", "--yes", "--grant", "grant_nope"])
        self.assertEqual((code, posts), (1, []))
        self.assertIn("没有编号为 grant_nope 的卡", text)

    def test_already_used_counts_as_done(self):
        code, text, _posts = self.run_reset(["b001", "--yes"], claim={"result": "already_used"})
        self.assertEqual(code, 0)
        self.assertIn("已经用过卡", text)

    def test_not_limited_is_reported(self):
        code, text, _posts = self.run_reset(["b001", "--yes"],
                                            claim={"result": "not_limited", "reason": "not_limited"})
        self.assertEqual(code, 1)
        self.assertIn("没撞到额度", text)


class CacheAfterClaimTest(ResetCase):
    def test_caches_reflect_the_claim_even_if_the_refresh_fails(self):
        """刚用完卡再查额度常撞 429：cca ls 不能还显示用卡前的数（12-07 b001 用卡后 ls 还是 7 天 99%、卡还是 2 张）。"""
        from cca.api.usage import read_cache, read_usage_cache  # noqa: PLC0415
        from cca.paths import reset_cache_file  # noqa: PLC0415

        with mock.patch.object(reset, "live_usage", return_value=({}, {"b001": "HTTP 429 限流"})):
            code, _text, _posts = self.run_reset(["b001", "--yes"])
        self.assertEqual(code, 0)
        windows = read_usage_cache()["b001"]["windows"]
        self.assertEqual((windows["five_hour"]["percent"], windows["five_hour"]["resets_at"]), (0, None))
        cards = read_cache(reset_cache_file())["b001"]["cards"]
        self.assertEqual([c["resets_left"] for c in cards], [1])     # 用掉一次：2 → 1（照回复里的 resets_left）


class LiveFailureKeepsCacheTest(unittest.TestCase):
    def test_ls_shows_the_cached_value_when_the_refresh_fails(self):
        """cca ls --refresh 撞 429：显示上次取到的值（比本地快照新时），不再整格「-」；失败原因照样带出。"""
        from cca import report  # noqa: PLC0415

        old = time.time() - 600
        cached = {"b001": {"windows": {"seven_day": {"percent": 40}}, "fetched_at": old}}
        row = {"profile": "b001", "kind": "oauth", "usage": {"windows": {}, "fetched_at": 0}}
        with mock.patch.object(report, "_profile_row", return_value=row), \
             mock.patch.object(report, "live_usage", return_value=({}, {"b001": "HTTP 429 限流"})), \
             mock.patch.object(report, "live_subscriptions", return_value={}), \
             mock.patch.object(report, "read_usage_cache", return_value=cached), \
             mock.patch.object(report, "reset_cards_payload", return_value={}):
            (out,) = report._fetch_list_rows(["b001"], ["b001"], refresh=True)  # noqa: SLF001
        self.assertEqual(out["usage"]["windows"], {"seven_day": {"percent": 40}})
        self.assertEqual((out["usage"]["source"], out["usage"]["fetched_at"]), ("cache", old))
        self.assertEqual(out["usage"]["live_error"], "HTTP 429 限流")

    def test_watchdog_still_sees_a_failed_fetch_as_unknown(self):
        """watchdog 按「取不到 = 不知道」做决定：live_usage 失败时不返回旧缓存（旧的 100% 会让它拒绝去一个已恢复的号）。"""
        from cca.api import usage  # noqa: PLC0415

        cached = {"b001": {"windows": {"seven_day": {"percent": 100}}, "fetched_at": time.time() - 1800}}
        with mock.patch.object(usage, "read_usage_cache", return_value=cached), \
             mock.patch.object(usage, "usage_snapshot", return_value={}), \
             mock.patch.object(usage, "fetch_usage_live", return_value=({}, "HTTP 429 限流")), \
             mock.patch.object(usage, "merge_cache"):
            result, failures = usage.live_usage(["b001"], force=True)
        self.assertEqual((result, failures), ({}, {"b001": "HTTP 429 限流"}))


class GuardTest(ResetCase):
    def test_card_not_usable_now_sends_nothing(self):
        body = usage_body([grant(usable_now=False, unavailable_reason="needs_limit")])
        code, text, posts = self.run_reset(["b001", "--yes"], usage=body)
        self.assertEqual((code, posts), (1, []))
        self.assertIn("还没撞到额度", text)

    def test_cooldown_shows_until(self):
        body = usage_body([grant(usable_now=False, unavailable_reason="cooldown")],
                          cooldown=iso(time.time() + HOUR))
        code, text, posts = self.run_reset(["b001", "--yes"], usage=body)
        self.assertEqual((code, posts), (1, []))
        self.assertIn("冷却到", text)

    def test_ineligible_sends_nothing(self):
        code, text, posts = self.run_reset(["b001", "--yes"], usage=usage_body(eligible=False, reason="tier"))
        self.assertEqual((code, posts), (1, []))
        self.assertIn("不能用重置卡（tier）", text)

    def test_expired_token_sends_nothing(self):
        self.seed(expires_in=-HOUR)
        code, text, posts = self.run_reset(["b001", "--yes"])
        self.assertEqual((code, posts), (1, []))
        self.assertIn("令牌过期", text)

    def test_missing_org_sends_nothing(self):
        self.seed(org="")
        code, text, posts = self.run_reset(["b001", "--yes"])
        self.assertEqual((code, posts), (1, []))
        self.assertIn("组织编号", text)


class ConfirmTest(ResetCase):
    def test_no_tty_without_yes_refuses(self):
        code, text, posts = self.run_reset(["b001"], tty=False)
        self.assertEqual((code, posts), (1, []))
        self.assertIn("--yes", text)

    def test_typed_yes_claims(self):
        code, _text, posts = self.run_reset(["b001"], tty=True, answer="yes")
        self.assertEqual((code, len(posts)), (0, 1))

    def test_other_answer_keeps_card(self):
        code, text, posts = self.run_reset(["b001"], tty=True, answer="y")
        self.assertEqual((code, posts), (1, []))
        self.assertIn("没用卡", text)


class OutcomeTest(ResetCase):
    def test_unknown_result_tells_same_request_id(self):
        code, text, posts = self.run_reset(["b001", "--yes", "--request-id", "keep-me-1"], claim_error=500)
        self.assertEqual((code, len(posts)), (1, 1))     # 只发一次，不自动重试
        self.assertIn("不知道结果", text)
        self.assertIn("--request-id=keep-me-1", text)

    def test_network_error_is_unknown(self):
        code, text, posts = self.run_reset(["b001", "--yes"], claim_error=TimeoutError())
        self.assertEqual((code, len(posts)), (1, 1))
        self.assertIn("不知道结果", text)

    def test_auth_rejection_is_known(self):
        code, text, posts = self.run_reset(["b001", "--yes"], claim_error=401)
        self.assertEqual((code, len(posts)), (1, 1))
        self.assertIn("服务端拒了，卡没动", text)


if __name__ == "__main__":
    unittest.main()
