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
        self.assertIn("is disabled", str(caught.exception))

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
        self.assertEqual((entry["usable"], entry["why"]), (False, "Disabled: 网关不可用"))


class MoveTargetTest(unittest.TestCase):
    """accounts_api.move_target：sideagent 接着开、唤醒会话换号都走它，和 watchdog 同一条规则。"""

    def move(self, account: str, kinds: dict, *, shared=lambda _n: True) -> tuple:
        read = []

        flags = []

        def rows(names, **kwargs):
            read.extend(names)
            flags.append(kwargs)
            return [row(name, kinds[name]) for name in names]

        with mock.patch.object(accounts_api, "discover_profiles", return_value=list(kinds)), \
                mock.patch.object(accounts_api.acp, "discover", return_value=[]), \
                mock.patch.object(accounts_api, "profile_kind", side_effect=kinds.get), \
                mock.patch.object(accounts_api, "_rows", side_effect=rows), \
                mock.patch("cca.session.push.shares_sessions", side_effect=shared):
            got = accounts_api.move_target(account)
            return got, read, flags

    def test_reads_all_claude_compatible_accounts(self):
        got, read, flags = self.move("b001", {"b001": "oauth", "ds": "api", "b005": "oauth"})
        self.assertEqual((got, read), ("b005", ["b001", "ds", "b005"]))   # 套餐号优先于按量 key 号
        self.assertEqual(flags, [{"with_background": False, "cached_only": True}])

    def test_isolated_source_reads_nothing(self):
        got, read, _flags = self.move("b001", {"b001": "oauth", "b005": "oauth"}, shared=lambda n: n != "b001")
        self.assertEqual((got, read), ("", []))



class BannedTest(unittest.TestCase):
    """服务商封号：回复里认出来就自动停用、写明原因；模型正常回答里提到条款不算（见 acp_server 的词元判断）。"""

    BAN = ("⚠ This service has been disabled in this account for violation of Terms of Service. "
           "Please submit an appeal to continue using this product.")

    def test_banned_text_turns_the_account_off_once(self):
        from cca import accounts_api  # noqa: PLC0415
        from cca.account import off  # noqa: PLC0415

        name = "banned1"
        self.addCleanup(off.turn_on, name)
        reason = accounts_api.note_banned(name, self.BAN)
        self.assertIn("Provider disabled", reason)
        self.assertIn("violation of Terms of Service", off.why(name))
        self.assertEqual(accounts_api.note_banned(name, "普通回答"), "")
        org = ("Your organization has disabled Claude subscription access for Claude Code · "
               "Use an Anthropic API key instead, or ask your admin to enable access")
        self.assertIn("Provider disabled", accounts_api.note_banned("banned2", org))
        off.turn_on("banned2")

    def test_off_switch_accepts_acp_accounts(self):
        from cca.account import acp, lifecycle, off  # noqa: PLC0415

        acp.write("acpoff1")
        self.addCleanup(off.turn_on, "acpoff1")
        with mock.patch.object(lifecycle, "say"):
            self.assertEqual(lifecycle._set_off(["acpoff1", "封号"]), 0)  # noqa: SLF001
        self.assertEqual(off.why("acpoff1"), "封号")


if __name__ == "__main__":
    unittest.main()
