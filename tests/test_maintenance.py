"""`cca clean` 白名单清理：只删超龄的已知临时文件，不碰最近/符号链接/目录/无关文件。"""

from __future__ import annotations

import os
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

sys.path.insert(0, str(Path(__file__).resolve().parent))
import isolate  # noqa: F401 - 先于 cca 导入：HOME 指到临时目录，测试不碰真实 ~/.claude-accounts

from cca import maintenance


def _write(path: Path, *, age: float, now: float, text: str = "x") -> Path:
    path.write_text(text, encoding="utf-8")
    stamp = now - age
    os.utime(path, (stamp, stamp))
    return path


class SweepTest(unittest.TestCase):
    def setUp(self):
        self.now = time.time()
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.accounts = self.root / "accounts"
        self.accounts.mkdir()
        self.profile = self.root / "b001"
        self.profile.mkdir()

    def run_sweep(self, **kwargs):
        return maintenance.sweep(root=self.accounts, account_dirs=[self.profile], now=self.now, **kwargs)

    def test_old_profile_temps_deleted_recent_and_unrelated_kept(self):
        old = _write(self.profile / "policy-limits.json.stamp.json.tmp.e5828322",
                     age=2 * 86400, now=self.now, text="1234")
        old_oauth = _write(self.profile / ".oauth_refresh.lock.owner.tmp.abcdef12", age=2 * 86400, now=self.now)
        recent = _write(self.profile / "policy-limits.json.stamp.json.tmp.abcdef12",
                        age=600, now=self.now)
        unrelated = _write(self.profile / "some-random.tmp.abc", age=3 * 86400, now=self.now)
        lock = _write(self.profile / ".oauth_refresh.lock", age=3 * 86400, now=self.now)
        result = self.run_sweep()
        self.assertEqual(result["eligible"], 2)
        self.assertEqual(result["deleted"], 2)
        self.assertEqual(result["bytes"], 5)
        self.assertFalse(old.exists())
        self.assertFalse(old_oauth.exists())
        self.assertTrue(recent.exists())
        self.assertTrue(unrelated.exists())
        self.assertTrue(lock.exists())

    def test_cca_cache_temp_deleted_and_recent_kept(self):
        old = _write(self.accounts / "_usage-cache.json.12345.tmp", age=7200, now=self.now)
        recent = _write(self.accounts / "_reset-cache.json.12345.tmp", age=60, now=self.now)
        unrelated = _write(self.accounts / "_usage-cache.json.tmp", age=7200, now=self.now)
        result = self.run_sweep()
        self.assertEqual(result["deleted"], 1)
        self.assertFalse(old.exists())
        self.assertTrue(recent.exists())
        self.assertTrue(unrelated.exists())

    def test_symlink_and_directory_are_not_touched(self):
        target = _write(self.root / "keep.txt", age=3 * 86400, now=self.now, text="keep")
        link = self.profile / "policy-limits.json.tmp.abcdef12"
        link.symlink_to(target)
        old = self.now - 3 * 86400
        os.utime(link, (old, old), follow_symlinks=False)
        folder = self.profile / ".claude.json.tmp.dir"
        folder.mkdir()
        os.utime(folder, (old, old))
        result = self.run_sweep()
        self.assertEqual(result["deleted"], 0)
        self.assertTrue(link.is_symlink())
        self.assertTrue(folder.is_dir())
        self.assertEqual(target.read_text(encoding="utf-8"), "keep")

    def test_dry_run_and_limit(self):
        paths = [_write(self.profile / f"policy-limits.json.tmp.abcdef{i:02d}", age=3 * 86400, now=self.now)
                 for i in range(3)]
        dry = self.run_sweep(dry_run=True, limit=2)
        self.assertEqual((dry["deleted"], len(dry["paths"]), dry["remaining"]), (0, 2, 1))
        self.assertTrue(all(p.exists() for p in paths))
        result = self.run_sweep(limit=2)
        self.assertEqual((result["deleted"], result["remaining"]), (2, 1))
        self.assertEqual(sum(p.exists() for p in paths), 1)
        rest = self.run_sweep(limit=2)
        self.assertEqual((rest["deleted"], rest["remaining"]), (1, 0))


if __name__ == "__main__":
    unittest.main()
