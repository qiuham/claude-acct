"""cca set off / on：停用的号不派 sideagent、不当换号和 fork 的目标。"""

from __future__ import annotations

import sys
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import isolate  # noqa: F401 - 先于 cca 导入：HOME 指到临时目录

from cca import accounts_api
from cca.account import off
from cca.dispatch import mcp_server, sideagent
from cca.session import quota_hint


def row(name: str, kind: str = "oauth") -> dict:
    later = time.time() + 3600
    return {"profile": name, "kind": kind, "family": "DeepSeek" if kind == "api" else "Claude", "logged_in": True,
            "usage": {"windows": {"five_hour": {"percent": 0, "resets_at": later},
                                  "seven_day": {"percent": 0, "resets_at": later + 86400}}}}


class AccountOffTest(unittest.TestCase):
    def tearDown(self):
        for name in list(off.read()):
            off.turn_on(name)

    def test_off_and_on_round_trip(self):
        off.turn_off("gemini", "网关不可用")
        self.assertEqual(off.why("gemini"), "网关不可用")
        self.assertTrue(off.turn_on("gemini"))
        self.assertEqual(off.why("gemini"), "")
        self.assertFalse(off.turn_on("gemini"))

    def test_new_dispatch_to_an_off_account_is_refused(self):
        off.turn_off("gemini", "网关不可用")
        with self.assertRaises(sideagent.SideagentError) as caught:
            mcp_server._route("gemini")  # noqa: SLF001
        self.assertIn("已停用", str(caught.exception))

    def test_off_account_is_never_a_move_target(self):
        off.turn_off("b003", "")
        got = quota_hint.ranked_targets([row("b003"), row("b005")], "b001", limits=quota_hint.thresholds(),
                                        shares=lambda _n: True, now=time.time(), loads={})
        self.assertEqual([one["profile"] for one in got], ["b005"])

    def test_accounts_listing_marks_it_unusable(self):
        off.turn_off("gemini", "网关不可用")
        with mock.patch("cca.account.store.read_api_key", return_value="k"):
            entry = accounts_api._account_entry(  # noqa: SLF001
                {"profile": "gemini", "kind": "api", "provider": "generic", "family": "其他"})
        self.assertEqual((entry["usable"], entry["why"]), (False, "已停用：网关不可用"))


class MoveTargetTest(unittest.TestCase):
    """accounts_api.move_target：sideagent 接着开、唤醒会话换号都走它，和 watchdog 同一条规则。"""

    def move(self, account: str, kinds: dict, *, shared=lambda _n: True) -> tuple:
        read = []

        def rows(names):
            read.extend(names)
            return [row(name, kinds[name]) for name in names]

        with mock.patch.object(accounts_api, "discover_profiles", return_value=list(kinds)), \
                mock.patch.object(accounts_api.acp, "discover", return_value=[]), \
                mock.patch.object(accounts_api, "profile_kind", side_effect=kinds.get), \
                mock.patch.object(accounts_api, "_rows", side_effect=rows), \
                mock.patch("cca.session.push.shares_sessions", side_effect=shared):
            return accounts_api.move_target(account), read

    def test_reads_only_accounts_of_the_same_kind(self):
        got, read = self.move("b001", {"b001": "oauth", "ds": "api", "b005": "oauth"})
        self.assertEqual((got, read), ("b005", ["b001", "b005"]))   # api 号的额度不读

    def test_isolated_source_reads_nothing(self):
        got, read = self.move("b001", {"b001": "oauth", "b005": "oauth"}, shared=lambda n: n != "b001")
        self.assertEqual((got, read), ("", []))


if __name__ == "__main__":
    unittest.main()
