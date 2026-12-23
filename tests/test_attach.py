"""挂上原生后台会话：对话记录翻译、增量同步、发话、总控退出不停。夹具是实测抓下来的对话记录。"""

from __future__ import annotations

import json
import os
import socket
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "src"))

sys.path.insert(0, str(Path(__file__).resolve().parent))
import isolate  # noqa: E402,F401 - 先于 cca 导入：HOME 指到临时目录，测试不碰真实 ~/.claude-accounts

from cca.dispatch import attach, inbox, roster, sideagent  # noqa: E402
from cca.dispatch import mcp_server as mcp_sideagent  # noqa: E402
from cca.session import native  # noqa: E402

sys.path.insert(0, str(REPO / "tests"))
from sidehelp import write_roster  # noqa: E402

FIXTURES = REPO / "tests" / "fixtures"


def _items(name: str) -> list:
    return [json.loads(line) for line in (FIXTURES / name).read_text(encoding="utf-8").splitlines() if line]


class EventsTest(unittest.TestCase):
    def test_transcript_to_panel_events(self):
        kinds = []
        notes = []
        for item in _items("bg-transcript.jsonl"):
            found, noted = attach.events_of(item)
            kinds += [event["kind"] for event in found]
            notes += noted
        # 实测：派活 → Bash → 结果 → 说 OK；签名占位的空思考不算
        self.assertEqual(kinds[:4], ["task", "tool", "tool_result", "say"])
        self.assertIn("TOOL Bash · ls /tmp/cca-peer-test", notes)
        self.assertIn("SAY OK", notes)

    def test_peer_message_becomes_task_with_sender(self):
        tasks = [event for item in _items("bg-transcript-peer.jsonl")
                 for event in attach.events_of(item)[0] if event["kind"] == "task"]
        peer = [task for task in tasks if task.get("from")]
        self.assertEqual(peer[0]["from"], "ham-76")
        self.assertIn("BG-GOT-IT", peer[0]["text"])

    def test_sidechain_is_skipped(self):
        item = {"type": "assistant", "isSidechain": True,
                "message": {"content": [{"type": "text", "text": "子代理说的"}]}}
        self.assertEqual(attach.events_of(item), ([], []))


class SyncTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.side = root / "sideagents"
        self.side.mkdir()
        self.account_dir = root / "acct"
        (self.account_dir / "sessions").mkdir(parents=True)
        self.transcript = root / "t.jsonl"
        self.lines = (FIXTURES / "bg-transcript.jsonl").read_text(encoding="utf-8").splitlines()
        self.patches = [mock.patch.object(sideagent, "SIDEAGENT_DIR", self.side),
                        mock.patch.object(native, "profile_dir", return_value=self.account_dir)]
        for patch in self.patches:
            patch.start()
        self.name = "003#bg-36709e4a"
        # 格式改了：kind=attached，谁挂上的记在主会话名单 sessions/owner.json 里
        sideagent._write_state(self.name, {  # noqa: SLF001
            "kind": "attached", "account": "003", "session_id": "s-1", "transcript": str(self.transcript),
            "offset": 0, "busy": False, "started": 0})
        write_roster("owner", {self.name: "attached"})

    def tearDown(self):
        for patch in self.patches:
            patch.stop()
        self.tmp.cleanup()

    def _registry(self, status: str, waiting: str = ""):
        entry = {"pid": os.getpid(), "sessionId": "s-1", "status": status, "name": "exp-a",
                 "messagingSocketPath": "/nonexistent.sock"}
        if waiting:
            entry["waitingFor"] = waiting
        (self.account_dir / "sessions" / f"{os.getpid()}.json").write_text(json.dumps(entry), encoding="utf-8")

    def test_busy_then_idle_writes_result_once(self):
        half = len(self.lines) // 2
        # 半行没写完：只读到最后一个完整行
        self.transcript.write_text("\n".join(self.lines[:half]) + "\n" + self.lines[half][:20], encoding="utf-8")
        self._registry("busy")
        state = attach.sync_one(self.name)
        self.assertTrue(state["busy"])
        first_offset = state["offset"]
        self.assertLess(first_offset, self.transcript.stat().st_size)
        self.transcript.write_text("\n".join(self.lines) + "\n", encoding="utf-8")
        self._registry("idle")
        state = attach.sync_one(self.name)
        self.assertFalse(state["busy"])
        self.assertEqual(state["model"], "claude-haiku-5-5")
        self.assertGreater(state["token_count"], 0)
        events = [json.loads(line) for line in sideagent._events_path(self.name).read_text().splitlines()]  # noqa: SLF001
        kinds = [event["kind"] for event in events]
        self.assertEqual(kinds.count("result"), 1)
        self.assertEqual(events[-1]["text"], "OK")
        self.assertIn("RESULT OK", sideagent._progress_path(self.name).read_text())  # noqa: SLF001
        # 没有新内容、状态没变：再同步一次不重复记
        attach.sync_one(self.name)
        events = sideagent._events_path(self.name).read_text().splitlines()  # noqa: SLF001
        self.assertEqual(sum('"result"' in line for line in events), 1)

    def test_waiting_is_marked(self):
        self.transcript.write_text("\n".join(self.lines) + "\n", encoding="utf-8")
        self._registry("waiting", "permission prompt")
        state = attach.sync_one(self.name)
        self.assertTrue(state["busy"])
        self.assertEqual((state["status"], state["waiting_for"]), ("waiting", "permission prompt"))

    def test_session_restarted_on_other_account_is_followed(self):
        # 实测（11-12）：机器重启后会话在别的号上 --resume，进程、名字都换了；原号登记表里没有它。
        # 面板要跟到新号上，不能当成已结束、名字也不能停在旧的。
        self.transcript.write_text("\n".join(self.lines) + "\n", encoding="utf-8")
        other = Path(self.tmp.name) / "other"
        (other / "sessions").mkdir(parents=True)
        entry = {"pid": os.getpid(), "sessionId": "s-1", "status": "idle", "name": "ham-fa",
                 "messagingSocketPath": "/nonexistent.sock"}
        (other / "sessions" / f"{os.getpid()}.json").write_text(json.dumps(entry), encoding="utf-8")
        dirs = {"003": self.account_dir, "b005": other}
        with mock.patch.object(native, "profile_dir", side_effect=lambda name: dirs[name]), \
             mock.patch.object(native, "discover_profiles", return_value=["003", "b005"]):
            state = attach.sync_one(self.name)
            self.assertEqual(native.registry_entry("003", "s-1")["account"], "b005")
        self.assertEqual((state["account"], state["label"], state["status"]), ("b005", "ham-fa", "idle"))
        self.assertEqual(state["pid"], os.getpid())

    def test_gone_session_is_ended(self):
        self.transcript.write_text("", encoding="utf-8")
        state = attach.sync_one(self.name)
        self.assertEqual(state["status"], "ended")
        self.assertFalse(state["busy"])

    def test_stop_owned_leaves_bg(self):
        with mock.patch.object(sideagent, "_stop") as stop:
            sideagent.stop_owned("owner")
        stop.assert_not_called()
        self.assertTrue(sideagent._state_path(self.name).exists())  # noqa: SLF001
        self.assertFalse(sideagent._read_state(self.name).get("finished_at"))  # noqa: SLF001

    def test_detach_removes_record_only(self):
        # 格式改了：放手只从我的名单里删；没有别的主人了才写 finished_at，文件夹留着（过期再清）
        self.transcript.write_text("\n".join(self.lines) + "\n", encoding="utf-8")
        attach.sync_one(self.name)
        with mock.patch.object(roster, "owner_alive", return_value=True):
            self.assertEqual(attach.detach(self.name, "owner"), 0)
        self.assertNotIn(self.name, roster.read("owner")["agents"])
        state = sideagent._read_state(self.name)  # noqa: SLF001
        self.assertGreater(state["finished_at"], 0)
        self.assertTrue(sideagent._events_path(self.name).exists())  # noqa: SLF001
        # 停了的不再同步
        self.assertEqual(attach.sync_one(self.name)["finished_at"], state["finished_at"])
        self.assertEqual(attach.detach("ds#not-attached", "owner"), -1)


class SubagentSyncTest(SyncTest):
    """挂上会话里它自己派的子代理：读 <会话>/subagents/agent-*.jsonl，事件带上 parent。"""

    def test_subagent_events_carry_parent(self):
        self.transcript.write_text("\n".join(self.lines) + "\n", encoding="utf-8")
        folder = attach.subagent_dir(self.transcript)
        folder.mkdir(parents=True)
        # 照实际格式：子代理记录每行 isSidechain、agentId；meta 里 toolUseId 是派它的 Agent 调用
        (folder / "agent-a1.meta.json").write_text(json.dumps({"toolUseId": "toolu_P", "description": "查文档"}),
                                                   encoding="utf-8")
        rows = [
            {"isSidechain": True, "agentId": "a1", "type": "user",
             "message": {"role": "user", "content": "去查文档"}},
            {"isSidechain": True, "agentId": "a1", "type": "assistant",
             "message": {"role": "assistant", "model": "m", "usage": {"input_tokens": 5, "output_tokens": 2},
                         "content": [{"type": "tool_use", "id": "t9", "name": "Bash", "input": {"command": "ls"}}]}},
        ]
        (folder / "agent-a1.jsonl").write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
        self._registry("busy")
        state = attach.sync_one(self.name)
        events = [json.loads(line) for line in sideagent._events_path(self.name).read_text().splitlines()]  # noqa: SLF001
        child = [event for event in events if event.get("parent") == "toolu_P"]
        # 交办那句不重复记（详情页用 Agent 调用的描述），工具调用带上 parent
        self.assertEqual([(event["kind"], event.get("name")) for event in child], [("tool", "Bash")])
        self.assertGreater(state["sub_offsets"]["a1"], 0)
        # 子代理的话不当成主会话的最后一句
        self.assertNotEqual(state.get("last_say", {}).get("parent"), "toolu_P")
        # 再同步一次，没有新行就不重复记
        attach.sync_one(self.name)
        again = sideagent._events_path(self.name).read_text()  # noqa: SLF001
        self.assertEqual(again.count('"toolu_P"'), 1)


class SummaryTest(SyncTest):
    """挂上会话的进度短语：在忙才写，用原会话那个号配置的小模型，写进状态和进度行。"""

    def test_busy_session_gets_a_label(self):
        self.transcript.write_text("\n".join(self.lines) + "\n", encoding="utf-8")
        self._registry("busy")
        state = attach.sync_one(self.name)
        self.assertTrue(attach.summary_due(state, 10**10))
        calls = []

        def runner(model, prompt, env, cwd):
            calls.append((model, env.get("CLAUDE_CONFIG_DIR")))
            return {"ok": True, "text": "Running the bash command"}

        with mock.patch("cca.dispatch.attach.summary.configured_model", return_value="haiku"), \
                mock.patch.object(attach.accounts, "summary_env",
                                  return_value=({"CLAUDE_CONFIG_DIR": str(self.account_dir)}, "")):
            self.assertEqual(attach.summarize_once(self.name, runner), "ok")
        state = sideagent._read_state(self.name)  # noqa: SLF001
        self.assertEqual(state["summary"], "Running the bash command")
        self.assertEqual(calls, [("haiku", str(self.account_dir))])
        self.assertIn("SUMMARY Running the bash command", sideagent._progress_path(self.name).read_text())  # noqa: SLF001
        # 同步不会把短语盖掉
        state = attach.sync_one(self.name)
        self.assertEqual(state["summary"], "Running the bash command")
        self.assertFalse(attach.summary_due(state, state["summary_at"] + 1))

    def test_idle_or_off_skips(self):
        self.assertEqual(attach.summarize_once(self.name, lambda *a: {}), "skip idle")
        self.transcript.write_text("\n".join(self.lines) + "\n", encoding="utf-8")
        self._registry("busy")
        attach.sync_one(self.name)
        with mock.patch("cca.dispatch.attach.summary.configured_model", return_value=""):
            self.assertEqual(attach.summarize_once(self.name, lambda *a: {}), "skip off")


class TellTest(unittest.TestCase):
    def test_frame_reaches_session_socket(self):
        with tempfile.TemporaryDirectory() as folder:
            path = str(Path(folder) / "s.sock")
            server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            server.bind(path)
            server.listen(1)
            got = []

            def accept():
                conn, _ = server.accept()
                got.append(conn.recv(65536).decode("utf-8"))
                conn.close()

            thread = threading.Thread(target=accept)
            thread.start()
            with mock.patch.object(sideagent, "_read_state", return_value={"account": "003", "session_id": "s"}), \
                 mock.patch.object(native, "registry_entry", return_value={"messagingSocketPath": path}):
                error = attach.tell("003#bg-x", "run: echo A > b", {"messagingSocketPath": "/me.sock",
                                                                    "name": "ham-76"})
            thread.join(5)
            server.close()
        self.assertEqual(error, "")
        frame = json.loads(got[0])
        self.assertEqual(frame["from"], "uds:/me.sock")
        # 不转义：对方看到的就是原话
        self.assertIn("run: echo A > b", frame["message"]["content"])
        self.assertIn('from-name="ham-76"', frame["message"]["content"])

    def test_not_running_says_so(self):
        with mock.patch.object(sideagent, "_read_state", return_value={"account": "003", "session_id": "s"}), \
             mock.patch.object(native, "registry_entry", return_value={}):
            self.assertIn("is not running", attach.tell("003#bg-x", "hi", {}))


ROWS = (
    {"account": "003", "id": "36709e4a", "session_id": "36709e4a-9666", "name": "exp-a"},
    {"account": "006", "id": "36700000", "session_id": "36700000-1111", "name": "train"},
)


class FindTest(unittest.TestCase):

    def test_exact_name_and_prefix(self):
        self.assertEqual([row["account"] for row in native.find("train", list(ROWS))], ["006"])
        self.assertEqual([row["id"] for row in native.find("36709", list(ROWS))], ["36709e4a"])
        self.assertEqual(len(native.find("367", list(ROWS))), 2)
        self.assertEqual(native.find("", list(ROWS)), [])

    def test_mcp_lists_takeover_tools(self):
        names = [tool["name"] for tool in mcp_sideagent.TOOLS]
        self.assertIn("sideagent_attach", names)
        self.assertIn("sideagent_detach", names)


if __name__ == "__main__":
    unittest.main()


class PickerTest(unittest.TestCase):
    """挂上挑选框的数据：默认只列is not running的、不列自己、带上最后一句和是否已挂上。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        projects = root / "projects" / "-w"
        projects.mkdir(parents=True)
        (projects / "s-idle.jsonl").write_text((FIXTURES / "bg-transcript.jsonl").read_text(encoding="utf-8"),
                                               encoding="utf-8")
        rows = [
            {"account": "006", "id": "s-idle", "session_id": "s-idle", "name": "", "kind": "background",
             "cwd": "/w", "state": "done", "running": False},
            {"account": "006", "id": "s-busy", "session_id": "s-busy", "name": "train", "kind": "background",
             "cwd": "/w", "state": "working", "running": True},
            {"account": "005", "id": "me", "session_id": "me", "name": "总控", "kind": "interactive",
             "cwd": "/w", "state": "idle", "running": True},
        ]
        side = root / "sideagents"
        side.mkdir()
        self.patches = [mock.patch.object(native, "PROJECTS_DIR", root / "projects"),
                        mock.patch.object(native, "candidates", return_value=rows),
                        mock.patch.object(sideagent, "SIDEAGENT_DIR", side)]
        for patch in self.patches:
            patch.start()
        self.addCleanup(self.tmp.cleanup)
        for patch in self.patches:
            self.addCleanup(patch.stop)

    def test_default_lists_idle_ones_but_not_myself(self):
        rows = attach.picker_rows(owner_session="me")
        self.assertEqual([row["id"] for row in rows], ["s-idle"])
        # 最后一句从对话记录末尾取（夹具里它最后说的是 OK）
        self.assertEqual(rows[0]["last"], "OK")
        self.assertFalse(rows[0]["taken_over"])
        self.assertGreater(rows[0]["active_at"], 0)   # 有对话记录就带上最后活动时间

    def test_all_includes_running_and_marks_taken_over(self):
        # 格式改了：被我挂上 = 我的名单里有它（kind=attached），不再看 state.json 的 owner_session
        sideagent._write_state("006#bg-s-busy", {"kind": "attached", "session_id": "s-busy"})  # noqa: SLF001
        write_roster("me", {"006#bg-s-busy": "attached"})
        with mock.patch.object(roster, "owner_alive", return_value=True):
            rows = {row["id"]: row for row in attach.picker_rows(include_running=True, owner_session="me")}
        self.assertEqual(set(rows), {"s-idle", "s-busy"})
        self.assertTrue(rows["s-busy"]["taken_over"])
        self.assertEqual(rows["s-busy"]["taken_by"], [])

    def test_taken_by_lists_other_owners(self):
        # M 对 N：别的会话挂上的也列出来（仍然能选），带上那个会话的标题或短编号；主人不在了的不算
        sideagent._write_state("006#bg-s-idle", {"kind": "attached", "session_id": "s-idle"})  # noqa: SLF001
        write_roster("other-session-1234", {"006#bg-s-idle": "attached"})
        write_roster("dead-session-5678", {"006#bg-s-idle": "attached"})
        alive = mock.patch.object(roster, "owner_alive", side_effect=lambda data: data["session"].startswith("other"))
        with alive:
            rows = {row["id"]: row for row in attach.picker_rows(owner_session="me")}
        self.assertFalse(rows["s-idle"]["taken_over"])
        self.assertEqual(rows["s-idle"]["taken_by"], ["other-se"])


class CardTest(unittest.TestCase):
    """挂上卡片：有没有 recap 都带上最近几轮问答的原话，再附对话记录路径。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        folder = Path(self.tmp.name) / "projects" / "-w"
        folder.mkdir(parents=True)
        self.path = folder / "s1.jsonl"
        patch = mock.patch.object(native, "PROJECTS_DIR", Path(self.tmp.name) / "projects")
        patch.start()
        self.addCleanup(patch.stop)

    def write(self, records):
        self.path.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in records), encoding="utf-8")

    @staticmethod
    def ask(text):
        return {"type": "user", "message": {"role": "user", "content": text}}

    @staticmethod
    def say(text):
        return {"type": "assistant", "message": {"content": [{"type": "text", "text": text}]}}

    def test_last_rounds_keep_final_answer_and_skip_noise(self):
        self.write([
            self.ask("第一件"), self.say("一的答"),
            self.ask("第二件"), self.say("先看看"), self.say("二的答"),
            self.ask("<command-name>/reload-plugins</command-name>"),
            {"type": "user", "message": {"content": [{"type": "tool_result", "content": "x"}]}},
            {"type": "user", "isMeta": True, "message": {"content": "元信息"}},
            self.ask("第三件"), self.say("三的答"),
            self.ask("第四件"),
        ])
        self.assertEqual(native.recent_rounds("s1", 3),
                         [("第二件", "二的答"), ("第三件", "三的答"), ("第四件", "")])

    def test_card_has_rounds_and_path_without_recap(self):
        self.write([self.ask("做 A"), self.say("A 做完了")])
        text = attach.card("s1", account="003", title="任务")
        self.assertIn('Attached 003/s1 "任务"', text)
        self.assertNotIn("Recap:", text)
        self.assertIn("  Q: 做 A", text)
        self.assertIn("  A: A 做完了", text)
        self.assertTrue(text.endswith(f"\nTranscript: {self.path}"))

    def test_card_is_capped(self):
        self.write([r for i in range(5) for r in (self.ask("问" * 500), self.say("答" * 500))])
        with mock.patch.object(attach, "ATTACH_CARD_TOTAL_CHARS", 400):
            text = attach.card("s1", account="003")
        self.assertLessEqual(len(text.split("\nTranscript:")[0]), 401)


class AskTextTest(unittest.TestCase):
    def test_system_injected_user_text_is_not_an_ask(self):
        for text in ("<task-notification>x</task-notification>", "<cross-session-message>hi",
                     "This session is being continued from a previous conversation that ran out of context."):
            self.assertEqual(native._ask_text({"type": "user", "message": {"content": text}}), "")  # noqa: SLF001
        self.assertEqual(native._ask_text({"type": "user", "message": {"content": " 查一下 "}}), "查一下")  # noqa: SLF001


SID = "3339d1d0-d064-473e-a682-41b731967700"


def _row(account: str, state: str, started: float, *, running: bool = False, kind: str = "background") -> dict:
    return {"account": account, "id": SID[:8], "session_id": SID, "name": "enhance-pure", "kind": kind,
            "cwd": "", "state": state, "running": running, "started_at": started}


class MessageTest(unittest.TestCase):
    """sideagent_send {session}：不挂上，自动找它现在挂的号；is not running就唤醒再送。"""

    SENDER = {"sessionId": "me-0000", "messagingSocketPath": "/me.sock",  # noqa: RUF012 - 只读夹具
              "name": "train", "account": "b004"}

    def send(self, rows, *, live=None, usable=None, wake_error="", account="", spare=""):  # noqa: PLR0913
        live = dict(live or {})
        woke, sent = [], []

        def registry(acct, _sid):
            return {"messagingSocketPath": f"/{acct}.sock"} if acct in live else {}

        def wake(row):
            woke.append((row["account"], row["kind"]))
            if not wake_error:
                live[row["account"]] = True
            return wake_error

        def deliver(entry, text, sender):
            sent.append((entry.get("messagingSocketPath"), text, sender["name"]))
            return ""

        with mock.patch.object(native, "candidates", return_value=[dict(r) for r in rows]), \
             mock.patch.object(native, "registry_entry", side_effect=registry), \
             mock.patch.object(native, "wake", side_effect=wake), \
             mock.patch.object(native, "deliver", side_effect=deliver), \
             mock.patch.object(attach, "_spawned_owner", return_value=""), \
             mock.patch.object(native, "WAKE_DELIVER_WAIT", 0), \
             mock.patch.object(attach.accounts, "unusable_reason", side_effect=usable or (lambda _name: "")), \
             mock.patch.object(attach.accounts, "move_target", return_value=spare):
            result = attach.message("enhance-pure", "跑 300/500 判官", self.SENDER, account=account)
        return result, woke, sent

    def test_running_session_gets_message_without_wake(self):
        result, woke, sent = self.send([_row("001", "done", 1), _row("b002", "working", 2, running=True)],
                                       live={"b002": True})
        self.assertEqual((result["account"], result["woke"]), ("b002", False))
        self.assertEqual(woke, [])
        self.assertEqual(sent, [("/b002.sock", "跑 300/500 判官", "train")])

    def test_done_session_is_woken_on_newest_registration(self):
        result, woke, sent = self.send([_row("001", "done", 1), _row("b002", "done", 5)])
        self.assertEqual(woke, [("b002", "background")])
        self.assertTrue(result["woke"])
        self.assertEqual(sent[0][0], "/b002.sock")

    def test_stopped_registration_is_the_last_resort(self):
        """handoff 把源号登记标成 stopped：即使它更新，也排在没停的那条后面。"""
        result, woke, _ = self.send([_row("001", "stopped", 9), _row("b002", "done", 1)])
        self.assertEqual(woke, [("b002", "background")])
        self.assertEqual(result["account"], "b002")

    def test_only_stopped_still_wakes(self):
        result, woke, _ = self.send([_row("001", "stopped", 9)])
        self.assertEqual(woke, [("001", "background")])
        self.assertTrue(result["woke"])

    def test_full_account_is_skipped(self):
        usable = {"001": "额度用满，等重置"}.get
        result, woke, _ = self.send([_row("001", "done", 9), _row("b002", "stopped", 1)],
                                    usable=lambda name: usable(name, ""))
        self.assertEqual(woke, [("b002", "background")])
        self.assertEqual(result["account"], "b002")

    def test_walled_account_moves_like_the_watchdog(self):
        """挂的号都用不了：按换号规则（accounts_api.move_target）挑号，按普通会话唤醒；不再退回发话人的号。"""
        result, woke, _ = self.send([_row("001", "done", 9)], spare="b005",
                                    usable=lambda name: "额度用满，等重置" if name == "001" else "")
        self.assertEqual(woke, [("b005", "session")])
        self.assertEqual(result["account"], "b005")

    def test_nowhere_to_wake_explains_why(self):
        result, woke, sent = self.send([_row("001", "done", 9)], usable=lambda name: "额度用满，等重置")
        self.assertIn("001 (额度用满，等重置)", result["error"])
        self.assertIn("no usable account", result["error"])
        self.assertEqual((woke, sent), ([], []))

    def test_explicit_account_does_not_fall_back(self):
        result, woke, _ = self.send([_row("001", "done", 9)], account="001",
                                    usable=lambda name: "额度用满，等重置")
        self.assertIn("001 (额度用满，等重置)", result["error"])
        self.assertNotIn("b004", result["error"])
        self.assertEqual(woke, [])

    def test_wake_failure_is_reported(self):
        result, _, sent = self.send([_row("001", "done", 9)], wake_error="起不来")
        self.assertIn("failed to wake", result["error"])
        self.assertEqual(sent, [])

    def test_refuses_myself_and_spawned_sideagents(self):
        mine = [{**_row("b004", "working", 1, running=True), "session_id": "me-0000"}]
        with mock.patch.object(native, "candidates", return_value=mine):
            self.assertEqual(attach.message("me-0000", "hi", self.SENDER)["error"], "This is yourself")
        with mock.patch.object(native, "candidates", return_value=[_row("ds", "done", 1)]), \
             mock.patch.object(attach, "_spawned_owner", return_value="cca-skill"):
            self.assertIn("started by", attach.message("enhance-pure", "hi", self.SENDER)["error"])

    def test_mcp_send_with_session_does_not_attach(self):
        entry = {"sessionId": "me-0000", "messagingSocketPath": "/me.sock", "name": "train", "pid": 1}
        with mock.patch.object(sideagent, "caller_now", return_value=entry), \
             mock.patch.object(sideagent, "_owner_account", return_value="b004"), \
             mock.patch.object(attach, "message", return_value={
                 "account": "b002", "session_id": SID, "label": "enhance-pure", "woke": True}) as sent, \
             mock.patch.object(attach, "attach") as attached:
            reply = mcp_sideagent._tool_send({"session": "enhance-pure", "message": "hi"})  # noqa: SLF001
        self.assertIn("b002/3339d1d0 (enhance-pure): was not running; woke and delivered", reply)
        self.assertEqual(sent.call_args.args[2]["account"], "b004")
        attached.assert_not_called()


class AttachPicksCurrentAccountTest(unittest.TestCase):
    def test_stale_stopped_registration_is_not_taken_over(self):
        """handoff 后旧号上是 stopped：不写 account 时接的是新号上那条，不去唤醒旧副本。"""
        rows = [_row("001", "stopped", 9), _row("b004", "done", 1)]
        woke = []
        with mock.patch.object(native, "candidates", return_value=rows), \
             mock.patch.object(attach, "_spawned_owner", return_value=""), \
             mock.patch.object(native, "registry_entry", return_value={}), \
             mock.patch.object(native, "wake", side_effect=lambda row: woke.append(row["account"]) or "停在这"):
            result = attach.attach("enhance-pure", {"session": "me", "account": "005"})
        self.assertEqual(woke, ["b004"])
        self.assertIn("b004/", result["error"])


class NarrowByNameTest(unittest.TestCase):
    """按名字发话：同名的几段对话里挑现在要找的那段（11-12 train-h004 旁边有一段从没活过的同名旧会话）。"""

    @staticmethod
    def row(session, account, *, running):
        return {"session_id": session, "id": session[:8], "account": account, "name": "train-h004",
                "running": running}

    def test_single_live_session_wins_over_stale_namesakes(self):
        hits = [self.row("e77b8edb-x", "002", running=False), self.row("bb183830-x", "b002", running=True),
                self.row("bb183830-x", "004", running=False), self.row("e77b8edb-x", "004", running=False)]
        rows, why = native.narrow_by_name(hits)
        self.assertEqual(why, "")
        self.assertEqual({r["session_id"] for r in rows}, {"bb183830-x"})
        self.assertEqual(len(rows), 2)        # 这段对话的全部登记都留着，后面按 _registration_rank 挑号

    def test_none_live_picks_most_recent_activity(self):
        hits = [self.row("old-1", "002", running=False), self.row("new-2", "004", running=False)]
        with mock.patch.object(native, "_last_activity", side_effect=lambda sid: {"old-1": 1.0, "new-2": 2.0}[sid]):
            rows, why = native.narrow_by_name(hits)
        self.assertEqual((why, rows[0]["session_id"]), ("", "new-2"))

    def test_several_live_is_still_ambiguous(self):
        rows, why = native.narrow_by_name([self.row("a-1", "002", running=True), self.row("b-2", "004", running=True)])
        self.assertEqual(rows, [])
        self.assertIn("running", why)


class LabelNameTest(unittest.TestCase):
    """面板上看到的名字（ham-fa）也能当记录名（005#bg-13ca09b7）用：实测拿掉死条目时写的是面板名字。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.side = Path(self.tmp.name)
        self.patch = mock.patch.object(sideagent, "SIDEAGENT_DIR", self.side)
        self.patch.start()
        self.name = "005#bg-13ca09b7"
        sideagent._write_state(self.name, {"kind": "attached", "account": "b005", "label": "ham-fa"})  # noqa: SLF001

    def tearDown(self):
        self.patch.stop()
        self.tmp.cleanup()

    def _resolve(self, value, mine):
        with mock.patch.object(mcp_sideagent.jobs, "my_roster", return_value=mine):
            return mcp_sideagent._named_by_label("sideagent_detach", {"name": value})["name"]  # noqa: SLF001

    def test_current_and_old_label_resolve(self):
        mine = {self.name: {"kind": "attached", "label": "ham-47"}}
        self.assertEqual(self._resolve("ham-fa", mine), self.name)
        self.assertEqual(self._resolve("ham-47", mine), self.name)
        self.assertEqual(self._resolve(self.name, mine), self.name)

    def test_not_mine_or_unknown_unchanged(self):
        self.assertEqual(self._resolve("ham-fa", {}), "ham-fa")
        self.assertEqual(self._resolve("ham-xx", {self.name: {"label": "ham-47"}}), "ham-xx")


class ShellStatusTest(unittest.TestCase):
    def test_shell_is_idle_not_ended(self):
        from cca.dispatch import backends  # noqa: PLC0415
        state = {"status": "shell", "account": "b005", "session_id": "s", "label": "ham-fa"}
        with mock.patch.object(attach, "sync_one", return_value=state):
            self.assertEqual(backends.BACKENDS[roster.ATTACHED].status("005#bg-13ca09b7")["state"], "idle")


class ReuseAttachedTest(unittest.TestCase):
    """换号重启前挂上过的会话再挂上一次：复用旧记录，面板上不出两条（实测 005#bg-… 和 b005#bg-…）。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.patch = mock.patch.object(sideagent, "SIDEAGENT_DIR", Path(self.tmp.name))
        self.patch.start()
        sideagent._write_state("005#bg-13ca09b7", {"kind": "attached", "session_id": "13ca09b7-x"})  # noqa: SLF001
        sideagent._write_state("ds#abc", {"kind": "spawned", "session_id": "13ca09b7-x"})  # noqa: SLF001

    def tearDown(self):
        self.patch.stop()
        self.tmp.cleanup()

    def test_existing_attached_record_is_reused(self):
        self.assertEqual(attach._attached_name_for("13ca09b7-x"), "005#bg-13ca09b7")  # noqa: SLF001
        self.assertEqual(attach._attached_name_for("other"), "")  # noqa: SLF001

    def test_detach_command_removes_from_roster(self):
        from cca.dispatch import sideagent_cli  # noqa: PLC0415
        with mock.patch.object(attach, "detach", return_value=0) as detach:
            self.assertEqual(sideagent_cli._detach_command(["005#bg-13ca09b7", "owner"]), 0)  # noqa: SLF001
        detach.assert_called_once_with("005#bg-13ca09b7", "owner")


class AttachedTurnEndNotifyTest(unittest.TestCase):
    """挂上的会话一轮结束：每个挂着它的主会话的收件箱里各一条；同一轮同步几次也只一条。"""

    def test_each_holder_gets_one(self):
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.object(inbox, "INBOX_DIR", Path(tmp) / "inbox"), \
                mock.patch.object(attach.roster, "holders", return_value=[{"session": "s1"}, {"session": "s2"}]):
            state = {"label": "ham-25"}
            event = {"text": "改完了", "token_count": 10, "seconds": 3}
            attach._post_turn_end("b005#bg-1", state, event, 4096)  # noqa: SLF001
            attach._post_turn_end("b005#bg-1", state, event, 4096)  # noqa: SLF001
            self.assertEqual(len(inbox.pending(["s1"])), 1)
            self.assertEqual(len(inbox.pending(["s2"])), 1)
            self.assertIn("改完了", inbox.read(inbox.pending(["s1"])[0])["text"])
