"""账号发现：根目录里的临时文件/非账号条目不能被当成号，也不能让发现路径去 stat 每个垃圾文件。"""

from __future__ import annotations

import sys
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

sys.path.insert(0, str(Path(__file__).resolve().parent))
import isolate  # noqa: F401 - 先于 cca 导入：HOME 指到临时目录，测试不碰真实 ~/.claude-accounts

from cca import paths
from cca.account import acp, model
from cca.account.model import discover_profiles, looks_temporary, valid_name


class DiscoverProfilesTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        for target in (model, acp, paths):
            if hasattr(target, "accounts_root"):
                self.stack.enter_context(mock.patch.object(target, "accounts_root", return_value=self.root))

    def test_temp_files_skipped_even_if_name_matches_profile_re(self):
        (self.root / "b001").mkdir()
        # 这些名字都符合 PROFILE_RE；Claude Code 的遗留临时文件就长这样
        (self.root / "policy-limits.json.stamp.json.tmp.e5828322").write_text("tmp", encoding="utf-8")
        (self.root / "other.tmp").mkdir()
        (self.root / ".oauth_refresh.lock.owner.tmp.abc").write_text("tmp", encoding="utf-8")
        self.assertTrue(valid_name("policy-limits.json.stamp.json.tmp.e5828322"))
        self.assertTrue(looks_temporary("policy-limits.json.stamp.json.tmp.e5828322"))
        self.assertTrue(looks_temporary("other.tmp"))
        self.assertEqual(discover_profiles(), ["b001"])

    def test_acp_discover_skips_temp_and_keeps_acp_account(self):
        acp_dir = self.root / "o001"
        acp_dir.mkdir()
        (acp_dir / ".cca-acp.json").write_text('{"command": ["agy", "acp"]}', encoding="utf-8")
        (self.root / "b001").mkdir()
        (self.root / "policy-limits.json.stamp.json.tmp.e5828322").write_text("tmp", encoding="utf-8")
        self.assertEqual(acp.discover(), ["o001"])
        self.assertEqual(discover_profiles(), ["b001"])

    def test_symlink_directory_still_discovered(self):
        # discover_profiles 保持原来的 follow_symlinks 语义（软链到真实配置目录也算号）
        real = self.root / ".real-profile"
        real.mkdir()
        (self.root / "linked").symlink_to(real, target_is_directory=True)
        self.assertEqual(discover_profiles(), ["linked"])


if __name__ == "__main__":
    unittest.main()
