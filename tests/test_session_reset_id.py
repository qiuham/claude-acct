"""全量替换 session id：改 transcript、各号状态和 cca 状态，别的会话内容不动。"""

from __future__ import annotations

import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

sys.path.insert(0, str(Path(__file__).resolve().parent))
import isolate  # noqa: F401 - 先于 cca 导入：HOME 指到临时目录，测试不碰真实 ~/.claude-accounts

from cca.session import reset_session_id

OLD = "11111111-2222-4333-8444-555555555555"
OLD2 = "22222222-3333-4444-8555-666666666666"
NEW = "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee"


class ResetSessionIdTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.accounts = root / ".claude-accounts"
        self.shared = root / ".claude"
        self.projects = self.shared / "projects"
        self.cca = root / ".cca"
        for patch in (
            mock.patch.object(reset_session_id, "accounts_root", return_value=self.accounts),
            mock.patch.object(reset_session_id, "shared_dir", return_value=self.shared),
            mock.patch.object(reset_session_id, "shared_pool_root", return_value=self.projects),
            mock.patch.object(reset_session_id, "state_dir", return_value=self.cca),
            mock.patch("cca.session.transcript.session_live", return_value=False),
        ):
            patch.start()
            self.addCleanup(patch.stop)
        self.project = self.projects / "-proj"
        self.project.mkdir(parents=True)
        self.transcript = self.project / f"{OLD}.jsonl"
        self.transcript.write_text(
            json.dumps({"type": "custom-title", "customTitle": "t", "sessionId": OLD}) + "\n"
            + json.dumps({"type": "user", "sessionId": OLD,
                          "message": {"content": f"path /tmp/x/{OLD}/scratchpad"}}) + "\n",
            encoding="utf-8",
        )
        side = self.project / OLD
        (side / "subagents").mkdir(parents=True)
        (side / "tool-results").mkdir()
        (side / "subagents" / "agent-a.jsonl").write_text(
            json.dumps({"type": "assistant", "sessionId": OLD}) + "\n", encoding="utf-8")
        (side / "tool-results" / "t.txt").write_text(f"out {OLD}\n", encoding="utf-8")
        self.other = self.project / "other-session.jsonl"
        self.other.write_text(json.dumps({"type": "user", "text": f"ref {OLD}"}) + "\n", encoding="utf-8")

        self.profile = self.accounts / "acc"
        for folder, content in ((self.profile / "session-env" / OLD / "starter", None),
                                (self.profile / "file-history" / OLD / "snap", f"snap {OLD}\n"),
                                (self.profile / "sessions" / "999.json",
                                 json.dumps({"pid": 999999, "sessionId": OLD}))):
            folder.parent.mkdir(parents=True, exist_ok=True)
            folder.write_text(content or "", encoding="utf-8")
        (self.profile / "history.jsonl").write_text(
            json.dumps({"sessionId": OLD, "display": "hi"}) + "\n", encoding="utf-8")
        (self.profile / ".claude.json").write_text(
            json.dumps({"projects": {"/x": {"lastSessionId": OLD}}}, indent=2), encoding="utf-8")
        (self.accounts / ".cache").mkdir()
        (self.accounts / ".cache" / "transcripts.json").write_text(
            json.dumps({str(self.transcript): {"info2": {"title": "t"}}}), encoding="utf-8")

        (self.cca / "sessions").mkdir(parents=True)
        (self.cca / "sessions" / f"{OLD}.json").write_text(
            json.dumps({"session": OLD, "agents": {}}), encoding="utf-8")
        (self.cca / "inbox" / OLD).mkdir(parents=True)
        (self.cca / "inbox" / OLD / "note").write_text(f"inbox {OLD}", encoding="utf-8")
        (self.cca / "sideagents" / "acc#123").mkdir(parents=True)
        (self.cca / "sideagents" / f".sync-{OLD}.beat").write_text("1.0", encoding="utf-8")
        (self.cca / "sideagents" / "acc#123" / "state.json").write_text(
            json.dumps({"owner_session": OLD, "session_id": "other", "pid": 999999}), encoding="utf-8")
        (self.cca / "sideagents" / "acc#123" / "events.jsonl").write_text(f"ev {OLD}\n", encoding="utf-8")
        (self.cca / "moves.jsonl").write_text(
            json.dumps({"session": OLD, "from": "acc", "to": "b"}) + "\n", encoding="utf-8")
        self.store_dir = self.shared / "plugins" / "store"
        self.store_dir.mkdir(parents=True)
        self.store_file = self.store_dir / "cca-translator_mods-test.json"
        self.store_file.write_text(json.dumps({
            "session:" + reset_session_id._sid_hash(OLD): {
                "version": 1, "hashAlgo": "sha256-norm-v1", "lang": "zh-Hans",
                "sessionId": OLD, "updatedAt": 1,
                "inputs": {"u1": {"original": "中文", "translatedKeyHash": "h"}},
                "rows": {}, "fallbackOutputs": {},
            }
        }), encoding="utf-8")

    def run_cmd(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                code = reset_session_id.cmd_reset_session_id(list(args))
            except SystemExit as exc:
                code = exc.code
        return code, out.getvalue(), err.getvalue()

    def test_full_replace(self):
        code, out, _ = self.run_cmd(OLD, f"--to={NEW}", "--no-backup")
        self.assertEqual(code, 0)
        self.assertIn(NEW, out)
        self.assertFalse(self.transcript.exists())
        new_transcript = self.project / f"{NEW}.jsonl"
        self.assertTrue(new_transcript.is_file())
        text = new_transcript.read_text(encoding="utf-8")
        rows = [json.loads(line) for line in text.splitlines()]
        self.assertEqual(rows[0]["sessionId"], NEW)
        self.assertEqual(rows[1]["sessionId"], NEW)
        self.assertIn(f"/tmp/x/{OLD}/scratchpad", rows[1]["message"]["content"])   # 正文不改
        self.assertFalse((self.project / OLD).exists())
        side = self.project / NEW
        self.assertTrue((side / "subagents" / "agent-a.jsonl").is_file())
        self.assertIn(NEW, (side / "subagents" / "agent-a.jsonl").read_text(encoding="utf-8"))
        self.assertIn(OLD, (side / "tool-results" / "t.txt").read_text(encoding="utf-8"))   # 附件内容不改
        self.assertIn(OLD, self.other.read_text(encoding="utf-8"))   # 别的会话不动
        store = json.loads(self.store_file.read_text(encoding="utf-8"))
        new_key = "session:" + reset_session_id._sid_hash(NEW)
        self.assertIn(new_key, store)
        self.assertNotIn("session:" + reset_session_id._sid_hash(OLD), store)
        self.assertEqual(store[new_key]["sessionId"], NEW)
        self.assertIn("中文", json.dumps(store[new_key], ensure_ascii=False))

        self.assertFalse((self.profile / "session-env" / OLD).exists())
        self.assertTrue((self.profile / "session-env" / NEW / "starter").is_file())
        self.assertFalse((self.profile / "file-history" / OLD).exists())
        self.assertIn(OLD, (self.profile / "file-history" / NEW / "snap").read_text(encoding="utf-8"))
        self.assertNotIn(OLD, (self.profile / "history.jsonl").read_text(encoding="utf-8"))
        self.assertIn(NEW, (self.profile / ".claude.json").read_text(encoding="utf-8"))
        self.assertFalse((self.profile / "sessions" / "999.json").exists())
        cache = json.loads((self.accounts / ".cache" / "transcripts.json").read_text(encoding="utf-8"))
        self.assertIn(str(new_transcript), cache)

        self.assertFalse((self.cca / "sessions" / f"{OLD}.json").exists())
        self.assertIn(NEW, (self.cca / "sessions" / f"{NEW}.json").read_text(encoding="utf-8"))
        self.assertTrue((self.cca / "inbox" / NEW / "note").is_file())
        self.assertTrue((self.cca / "sideagents" / f".sync-{NEW}.beat").is_file())
        self.assertIn(NEW, (self.cca / "sideagents" / "acc#123" / "state.json").read_text(encoding="utf-8"))
        self.assertIn(NEW, (self.cca / "sideagents" / "acc#123" / "events.jsonl").read_text(encoding="utf-8"))
        self.assertIn(NEW, (self.cca / "moves.jsonl").read_text(encoding="utf-8"))

    def test_dry_run_does_nothing(self):
        before = self.transcript.read_text(encoding="utf-8")
        before_store = self.store_file.read_text(encoding="utf-8")
        code, out, _ = self.run_cmd(OLD, f"--to={NEW}", "--dry-run")
        self.assertEqual(code, 0)
        self.assertIn("--dry-run", out)
        self.assertTrue(self.transcript.is_file())
        self.assertFalse((self.project / f"{NEW}.jsonl").exists())
        self.assertEqual(self.transcript.read_text(encoding="utf-8"), before)
        self.assertEqual(self.store_file.read_text(encoding="utf-8"), before_store)

    def test_random_id_prefix_and_backup(self):
        code, out, _ = self.run_cmd(OLD[:8])
        self.assertEqual(code, 0)
        self.assertFalse(self.transcript.exists())
        new_files = list(self.project.glob("*.jsonl"))
        self.assertEqual(len(new_files), 2)   # target + other
        new_id = next(p.stem for p in new_files if p.name != "other-session.jsonl")
        self.assertNotEqual(new_id, OLD)
        backups = list((self.accounts / "_session-backups").rglob(self.transcript.name))
        self.assertTrue(backups)
        self.assertIn(OLD, backups[0].read_text(encoding="utf-8"))

    def test_live_session_refused(self):
        with mock.patch("cca.session.transcript.session_live", return_value=True):
            code, _, err = self.run_cmd(OLD, f"--to={NEW}", "--no-backup")
        self.assertNotEqual(code, 0)
        self.assertIn("还有活着的", err)
        self.assertTrue(self.transcript.is_file())
        self.assertFalse((self.project / f"{NEW}.jsonl").exists())

    def test_live_sideagent_refused(self):
        state = self.cca / "sideagents" / "acc#123" / "state.json"
        state.write_text(json.dumps({"owner_session": OLD, "pid": os.getpid()}), encoding="utf-8")
        code, _, err = self.run_cmd(OLD, f"--to={NEW}", "--no-backup")
        self.assertNotEqual(code, 0)
        self.assertIn("sideagent", err)
        self.assertTrue(self.transcript.is_file())

    def test_invalid_or_colliding_new_id_refused(self):
        code, _, err = self.run_cmd(OLD, "--to=not-a-uuid")
        self.assertNotEqual(code, 0)
        self.assertIn("--to", err)
        existing = self.project / f"{NEW}.jsonl"
        existing.write_text("{}\n", encoding="utf-8")
        code, _, err = self.run_cmd(OLD, f"--to={NEW}", "--no-backup")
        self.assertNotEqual(code, 0)
        self.assertIn("已存在", err)
        self.assertTrue(self.transcript.is_file())
        code, _, err = self.run_cmd(OLD, f"--to={OLD}", "--no-backup")
        self.assertNotEqual(code, 0)

    def test_session_keys_only(self):
        before = self.transcript.read_text(encoding="utf-8")
        count = reset_session_id.replace_session_keys(self.transcript, OLD.encode(), NEW.encode(), None)
        self.assertEqual(count, 2)   # 两行 sessionId；正文路径里的旧 id 不算
        after = self.transcript.read_text(encoding="utf-8")
        self.assertIn(NEW, after)
        self.assertEqual(before.count(f"/tmp/x/{OLD}/scratchpad"), after.count(f"/tmp/x/{OLD}/scratchpad"))

    def test_all_replaces_every_session(self):
        second = self.project / f"{OLD2}.jsonl"
        second.write_text(
            json.dumps({"type": "user", "sessionId": OLD2, "message": {"content": "second-content"}}) + "\n"
            + json.dumps({"type": "user", "sessionId": OLD2, "parentSessionId": OLD, "text": "child"}) + "\n",
            encoding="utf-8",
        )
        side2 = self.project / OLD2
        (side2 / "subagents").mkdir(parents=True)
        (side2 / "subagents" / "agent-b.jsonl").write_text(
            json.dumps({"type": "assistant", "sessionId": OLD2}) + "\n", encoding="utf-8")
        (self.profile / "file-history" / OLD2).mkdir(parents=True)
        with (self.profile / "history.jsonl").open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({"sessionId": OLD2, "display": "second"}) + "\n")
        with (self.cca / "moves.jsonl").open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({"session": OLD2, "from": "acc", "to": "b"}) + "\n")
        code, out, err = self.run_cmd("--all", "--no-backup")
        self.assertEqual(code, 0, err)
        self.assertIn("全部 2 条会话", out)
        self.assertFalse(self.transcript.exists())
        self.assertFalse(second.exists())
        new_files = [p for p in self.project.glob("*.jsonl") if p.name != "other-session.jsonl"]
        self.assertEqual(len(new_files), 2)
        new_ids = {p.stem for p in new_files}
        self.assertEqual(len(new_ids), 2)
        self.assertNotIn(OLD, new_ids)
        self.assertNotIn(OLD2, new_ids)
        for new_file in new_files:
            rows = [json.loads(line) for line in new_file.read_text(encoding="utf-8").splitlines()]
            self.assertTrue(all(row.get("sessionId") in new_ids for row in rows))
        first_new = next(p.stem for p in new_files if "second-content" not in p.read_text(encoding="utf-8"))
        second_new = next(p.stem for p in new_files if "second-content" in p.read_text(encoding="utf-8"))
        second_text = (self.project / f"{second_new}.jsonl").read_text(encoding="utf-8")
        rows2 = [json.loads(line) for line in second_text.splitlines()]
        self.assertEqual(rows2[1]["parentSessionId"], first_new)
        self.assertTrue((self.project / first_new / "subagents" / "agent-a.jsonl").is_file())
        self.assertTrue((self.project / second_new / "subagents" / "agent-b.jsonl").is_file())
        self.assertFalse((self.profile / "session-env" / OLD).exists())
        self.assertFalse((self.profile / "file-history" / OLD2).exists())
        history = (self.profile / "history.jsonl").read_text(encoding="utf-8")
        self.assertNotIn(OLD, history)
        self.assertNotIn(OLD2, history)
        moves = (self.cca / "moves.jsonl").read_text(encoding="utf-8")
        self.assertNotIn(OLD, moves)
        self.assertNotIn(OLD2, moves)
        self.assertIn(OLD, self.other.read_text(encoding="utf-8"))   # 正文/其他文件不动

    def test_all_default_backup(self):
        code, out, err = self.run_cmd("--all")
        self.assertEqual(code, 0, err)
        backups = list((self.accounts / "_session-backups").glob("reset-session-id-all-*"))
        self.assertEqual(len(backups), 1)
        self.assertTrue(any(p.name == self.transcript.name for p in backups[0].rglob("*")))
        self.assertIn("备份:", out)

    def test_all_dry_run_and_flags(self):
        code, out, _ = self.run_cmd("--all", "--dry-run")
        self.assertEqual(code, 0)
        self.assertIn("--dry-run", out)
        self.assertTrue(self.transcript.is_file())
        code, _, err = self.run_cmd(OLD, "--all", "--no-backup")
        self.assertNotEqual(code, 0)
        self.assertIn("--all", err)
        code, _, err = self.run_cmd("--all", f"--to={NEW}")
        self.assertNotEqual(code, 0)
        self.assertIn("--to", err)

    def test_all_refuses_live_session(self):
        with mock.patch("cca.session.transcript.session_live", return_value=True):
            code, _, err = self.run_cmd("--all", "--no-backup")
        self.assertNotEqual(code, 0)
        self.assertIn("还有活着的", err)
        self.assertTrue(self.transcript.is_file())

    def test_all_skip_live_only_changes_stopped_sessions(self):
        second = self.project / f"{OLD2}.jsonl"
        second.write_text(json.dumps({"type": "user", "sessionId": OLD2}) + "\n", encoding="utf-8")
        self.store_file.write_text(json.dumps({
            "session:" + reset_session_id._sid_hash(OLD): {"sessionId": OLD, "inputs": {}, "rows": {}},
            "session:" + reset_session_id._sid_hash(OLD2): {"sessionId": OLD2, "inputs": {}, "rows": {}},
        }), encoding="utf-8")
        with mock.patch("cca.session.transcript.session_live", side_effect=lambda sid: sid == OLD):
            code, out, err = self.run_cmd("--all", "--skip-live", "--no-backup")
        self.assertEqual(code, 0, err)
        self.assertIn("跳过 1 条", out)
        self.assertTrue(self.transcript.is_file())
        self.assertFalse(second.exists())
        new_second = [p for p in self.project.glob("*.jsonl")
                      if p.name not in ("other-session.jsonl", self.transcript.name)]
        self.assertEqual(len(new_second), 1)
        new_id = new_second[0].stem
        store = json.loads(self.store_file.read_text(encoding="utf-8"))
        self.assertIn("session:" + reset_session_id._sid_hash(OLD), store)
        self.assertEqual(store["session:" + reset_session_id._sid_hash(OLD)]["sessionId"], OLD)
        self.assertEqual(store["session:" + reset_session_id._sid_hash(new_id)]["sessionId"], new_id)

    def test_chunked_many_handles_boundaries(self):
        mapping = {OLD.encode(): NEW.encode(), OLD2.encode(): b"bbbbbbbb-cccc-4ddd-8eee-ffffffffffff"}
        pattern = reset_session_id.re.compile(b"|".join(reset_session_id.re.escape(k) for k in mapping))
        src = io.BytesIO(b"aa" + OLD.encode() + b"bb" + OLD2.encode() + b"cc")
        dst = io.BytesIO()
        with mock.patch.object(reset_session_id, "CHUNK_BYTES", 7):
            count = reset_session_id._copy_replaced_many(src, dst, mapping, pattern)
        self.assertEqual(count, 2)
        self.assertEqual(dst.getvalue(), b"aa" + NEW.encode() + b"bb" + mapping[OLD2.encode()] + b"cc")

    def test_chunked_replace_handles_boundaries(self):
        f = self.project / "chunk.txt"
        f.write_bytes(b"aa" + OLD.encode() + b"bb" + OLD.encode() + b"cc")
        with mock.patch.object(reset_session_id, "CHUNK_BYTES", 7):
            count = reset_session_id.replace_file(f, OLD.encode(), NEW.encode(), None)
        self.assertEqual(count, 2)
        self.assertEqual(f.read_bytes(), b"aa" + NEW.encode() + b"bb" + NEW.encode() + b"cc")


if __name__ == "__main__":
    unittest.main()
