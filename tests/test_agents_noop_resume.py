"""cca agents：续会话「只挂回」写进记录的占位不算活动、不算它说的话；stopped 的旧登记不盖住挂着的那份。"""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import isolate  # noqa: F401 - 先于 cca 导入：HOME 指到临时目录

from cca.session import agents_view, native

RECORDS = [
    {"type": "user", "timestamp": "2026-11-18T10:00:00Z", "message": {"content": "做事"}},
    {"type": "assistant", "timestamp": "2026-11-18T10:05:00Z",
     "message": {"model": "claude-opus-5-5", "content": [{"type": "text", "text": "做完了"}]}},
    {"type": "assistant", "timestamp": "2026-11-19T19:30:00Z",
     "message": {"model": "<synthetic>", "content": [{"type": "text", "text": "No response requested."}]}},
    {"type": "user", "timestamp": "2026-11-19T19:30:01Z",
     "message": {"content": '<system-reminder> The user named this session "x". </system-reminder>'}},
]


class NoopResumeTest(unittest.TestCase):
    def setUp(self):
        self.path = Path(tempfile.mkdtemp()) / "s.jsonl"
        self.path.write_text("\n".join(json.dumps(r) for r in RECORDS) + "\n", encoding="utf-8")
        patcher = mock.patch.object(native, "transcript", return_value=self.path)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_last_line_skips_synthetic(self):
        self.assertEqual(native.last_line("s"), "做完了")

    def test_last_activity_is_the_last_real_turn(self):
        from datetime import UTC, datetime  # noqa: PLC0415
        self.assertEqual(native.last_activity("s"), datetime(2026, 11, 18, 10, 5, tzinfo=UTC).timestamp())

    def test_stopped_registration_does_not_hide_the_parked_one(self):
        rows = [{"session_id": "s", "account": "ds", "id": "s", "state": "stopped", "started_at": 200, "pid": 0},
                {"session_id": "s", "account": "006", "id": "s", "state": "blocked", "started_at": 100, "pid": 0}]
        merged = agents_view.merge(rows)
        self.assertEqual((merged[0]["account"], merged[0]["also_on"]), ("006", ["ds"]))


if __name__ == "__main__":
    unittest.main()
