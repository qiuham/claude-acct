"""ACP 后端（agy）：ACP 号、额度、防自动升级，以及常驻进程在假 ACP 代理上的一整轮。

不跑真的 agy：tests/fixtures/fake_acp_agent.py 按 ACP 协议回假数据（照 acp-verify-report.md 的真实行为），
fake_agy_usage.py 冒充 `agy -p /usage --output-format json`。
"""

from __future__ import annotations

import io
import json
import os
import sys
import threading
import time
import unittest
import uuid
from contextlib import redirect_stderr
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import isolate  # noqa: F401 - 先于 cca 导入：HOME 指到临时目录，测试不碰真实 ~/.claude-accounts

from cca import accounts_api, report
from cca.account import acp, lifecycle
from cca.account.model import discover_profiles, require_profile
from cca.account.store import profile_kind
from cca.dispatch import acp_server, inbox, mcp_server, sideagent

FIXTURES = Path(__file__).resolve().parent / "fixtures"
FAKE_AGENT = [sys.executable, str(FIXTURES / "fake_acp_agent.py")]
FAKE_USAGE = [sys.executable, str(FIXTURES / "fake_agy_usage.py")]
WAIT = 30


def new_account(**manifest) -> str:
    """建一个用假代理的 ACP 号；返回号名。"""
    name = f"agy{uuid.uuid4().hex[:6]}"
    acp.write(name, command=FAKE_AGENT, agent="agy")   # 假代理冒充 agy：用 agy 的默认值
    if manifest:
        path = acp.acp_marker_file(name)
        data = json.loads(path.read_text(encoding="utf-8"))
        path.write_text(json.dumps({**data, **manifest}), encoding="utf-8")
    return name


def wait_for(found, timeout: float = WAIT):
    """等到 found() 返回真值（结果先交给调用方，通知、记账在后面一点点）。"""
    deadline = time.time() + timeout
    while True:
        got = found()
        if got or time.time() > deadline:
            return got
        time.sleep(0.05)


def fake_log(name: str) -> list:
    path = Path(acp.read(name)["home"]) / "fake-acp-log.jsonl"
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()] if path.exists() else []


class AccountTest(unittest.TestCase):
    """ACP 号：清单、和 Claude Code 号分开、命令行报错说清楚。"""

    def test_manifest_defaults_and_kind(self):
        name = f"agy{uuid.uuid4().hex[:6]}"
        acp.write(name)
        info = acp.read(name)
        self.assertEqual(info["command"], ["agy", "acp", "--disable-telemetry", "--dangerously-skip-permissions"])
        self.assertEqual(info["home"], str(acp.profile_dir(name) / "home"))
        self.assertEqual(info["family"], "Gemini")
        self.assertEqual(profile_kind(name), "acp")
        self.assertIn(name, acp.discover())
        self.assertNotIn(name, discover_profiles())

    def test_claude_commands_refuse_acp_account(self):
        name = new_account()
        err = io.StringIO()
        with redirect_stderr(err), self.assertRaises(SystemExit):
            require_profile(name, usage="cca <号>")
        self.assertIn("ACP 号", err.getvalue())

    def test_handoff_to_acp_account_is_refused(self):
        name = new_account()
        err = io.StringIO()
        with redirect_stderr(err), self.assertRaises(SystemExit):
            lifecycle.cmd_handoff(["ds", name])
        self.assertIn("ACP 号", err.getvalue())

    def test_context_fork_is_refused(self):
        name = new_account()
        with self.assertRaises(sideagent.SideagentError) as caught:
            sideagent._ensure_started(f"{name}#abc123", "/tmp", 60, [], context="auto")  # noqa: SLF001, S108
        self.assertIn("context", str(caught.exception))

    def test_add_acp_writes_manifest_only(self):
        name = f"agy{uuid.uuid4().hex[:6]}"
        with mock.patch.object(lifecycle, "say"):
            self.assertEqual(lifecycle.cmd_add([name, "--acp", "--family=Gemini"]), 0)
        self.assertEqual(profile_kind(name), "acp")
        self.assertTrue(Path(acp.read(name)["home"]).is_dir())


class ProxyLoginTest(unittest.TestCase):
    """agy 连 Google 要走代理：从终端起（环境里没有代理变量、只有 CCA_PROXY）也要带上；cca login 用同一套环境。"""

    PROXY = "http://proxy.example.svc:7897"

    def test_launch_env_injects_cca_proxy_and_home(self):
        name = new_account()
        clean = {k: v for k, v in os.environ.items() if "proxy" not in k.lower()}
        with mock.patch.dict(os.environ, {**clean, "CCA_PROXY": self.PROXY}, clear=True):
            env = acp.launch(name)["env"]
        self.assertEqual(env["HOME"], acp.read(name)["home"])
        for key in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy"):
            self.assertEqual(env[key], self.PROXY)
        self.assertIn(".svc.cluster.local", env["NO_PROXY"])
        self.assertNotIn(".example.com", env["NO_PROXY"])

    def test_launch_env_scrubs_inherited_claude_vars(self):
        name = new_account()
        dirty = {
            "CCA_PROXY": self.PROXY,
            "CLAUDECODE": "1",
            "CLAUDE_CODE_SESSION_ID": "sess-123",
            "CLAUDE_CONFIG_DIR": "/tmp/other-profile",
            "ANTHROPIC_API_KEY": "sk-leak",
            "CLAUDE_CODE_AUTO_COMPACT_WINDOW": "100000",
            "LANG": "zh_CN.UTF-8",
            "LANGUAGE": "zh_CN.UTF-8",
        }
        with mock.patch.dict(os.environ, dirty):
            env = acp.launch(name)["env"]
        self.assertEqual(env["HOME"], acp.read(name)["home"])
        for key in ("CLAUDECODE", "CLAUDE_CODE_SESSION_ID", "CLAUDE_CONFIG_DIR",
                    "ANTHROPIC_API_KEY", "CLAUDE_CODE_AUTO_COMPACT_WINDOW", "LANGUAGE"):
            self.assertNotIn(key, env)
        self.assertNotEqual(env["LANG"], "zh_CN.UTF-8")

    def test_proxy_none_leaves_inherited_settings(self):
        name = new_account()
        with mock.patch.dict(os.environ, {"CCA_PROXY": "none", "HTTPS_PROXY": "http://mine:1"}):
            env = acp.launch(name)["env"]
        self.assertEqual(env["HTTPS_PROXY"], "http://mine:1")

    def test_login_runs_agy_login_with_account_env(self):
        name = new_account()
        with mock.patch.dict(os.environ, {"CCA_PROXY": self.PROXY}), \
             mock.patch.object(lifecycle.subprocess, "run", return_value=mock.Mock(returncode=0)) as run:
            self.assertEqual(lifecycle.cmd_login([name]), 0)
        args, kwargs = run.call_args
        self.assertEqual(args[0][1:], ["acp", "--login"])
        self.assertEqual(kwargs["env"]["HOME"], acp.read(name)["home"])
        self.assertEqual(kwargs["env"]["HTTPS_PROXY"], self.PROXY)

    def test_login_follows_manifest_not_account_name(self):
        """号名随便起、换一个代理程序也行：登录命令和启动命令一样按清单走。"""
        name = f"gem{uuid.uuid4().hex[:6]}"
        acp.write(name, command=["other-agent", "serve"])
        path = acp.acp_marker_file(name)
        data = json.loads(path.read_text(encoding="utf-8"))
        path.write_text(json.dumps({**data, "login_command": ["other-agent", "auth", "login"]}), encoding="utf-8")
        with mock.patch.dict(os.environ, {"CCA_PROXY": self.PROXY}), \
             mock.patch.object(lifecycle.subprocess, "run", return_value=mock.Mock(returncode=0)) as run:
            self.assertEqual(lifecycle.cmd_login([name]), 0)
        args, kwargs = run.call_args
        self.assertEqual(args[0], ["other-agent", "auth", "login"])
        self.assertEqual(kwargs["env"]["HOME"], acp.read(name)["home"])
        self.assertEqual(kwargs["env"]["HTTPS_PROXY"], self.PROXY)

    def test_unknown_agent_gets_no_agy_defaults(self):
        """不认识的代理：不补 agy 的 bypass 参数、不写 .gemini 时间戳；查额度 / 登录没写命令就明说，不拿 agy 的去跑。"""
        name = f"gem{uuid.uuid4().hex[:6]}"
        acp.write(name, command=["other-agent", "serve"])
        info = acp.read(name)
        self.assertEqual((info["agent"], info["command"]), ("", ["other-agent", "serve"]))
        self.assertEqual((info["usage_command"], info["login_command"], info["update_stamp"]), ([], [], ""))
        self.assertIsNone(acp.prepare_home(info))
        self.assertFalse((Path(info["home"]) / ".gemini").exists())
        self.assertIn("usage_command", acp.usage(name, force=True)["error"])
        with redirect_stderr(io.StringIO()) as err, self.assertRaises(SystemExit):
            lifecycle.cmd_login([name])
        self.assertIn("login_command", err.getvalue())

    def test_old_manifest_without_agent_field_is_agy(self):
        name = f"x{uuid.uuid4().hex[:6]}"
        acp.write(name)
        path = acp.acp_marker_file(name)
        data = json.loads(path.read_text(encoding="utf-8"))
        data.pop("agent")
        path.write_text(json.dumps(data), encoding="utf-8")
        info = acp.read(name)
        self.assertEqual(info["agent"], "agy")
        self.assertEqual(info["login_command"], ["agy", "acp", "--login"])

    def test_unknown_agent_field_is_an_error(self):
        name = f"x{uuid.uuid4().hex[:6]}"
        acp.write(name)
        path = acp.acp_marker_file(name)
        path.write_text(json.dumps({**json.loads(path.read_text(encoding="utf-8")), "agent": "nope"}), encoding="utf-8")
        self.assertIn("nope", acp.read(name)["error"])

    def test_login_refuses_extra_flags(self):
        name = new_account()
        with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            lifecycle.cmd_login([name, "--email", "x@example.com"])


class BypassTest(unittest.TestCase):
    """ACP 号一律 bypass：起 agy 的命令里必须有 --dangerously-skip-permissions，旧清单没写也补上。"""

    def test_old_manifest_gets_flag_once(self):
        name = new_account()   # 清单里的 command 是假代理，没写这个参数
        command = acp.launch(name)["command"]
        self.assertEqual(command.count("--dangerously-skip-permissions"), 1)
        path = acp.acp_marker_file(name)
        data = json.loads(path.read_text(encoding="utf-8"))
        path.write_text(json.dumps({**data, "command": [*FAKE_AGENT, "--dangerously-skip-permissions"]}),
                        encoding="utf-8")
        self.assertEqual(acp.launch(name)["command"].count("--dangerously-skip-permissions"), 1)


class QuotaTest(unittest.TestCase):
    def test_parse_usage_picks_gemini_group(self):
        sample = {"command": {"data": {"groups": [
            {"name": "Claude and GPT models", "buckets": [{"window": "5h", "remaining_fraction": 0.1,
                                                           "reset_time": "2026-11-27T11:00:00Z"}]},
            {"name": "Gemini Models", "buckets": [
                {"id": "gemini-weekly", "window": "weekly", "remaining_fraction": 0.99876,
                 "reset_time": "2026-12-04T06:56:51Z"},
                {"id": "gemini-5h", "window": "5h", "remaining_fraction": 0.995,
                 "reset_time": "2026-11-27T11:56:51Z"}]}]}}}
        got = acp.parse_usage(json.dumps(sample))
        self.assertEqual(got["five_hour"], {"utilization": 1, "resets_at": "2026-11-27T11:56:51Z"})
        self.assertEqual(got["seven_day"]["utilization"], 0)
        sample["command"]["data"]["groups"][1]["buckets"][1]["remaining_fraction"] = 0.2
        self.assertEqual(acp.parse_usage(json.dumps(sample))["five_hour"]["utilization"], 80)

    def test_unused_window_has_no_reset_time(self):
        sample = {"command": {"data": {"groups": [{"name": "Gemini Models", "buckets": [
            {"window": "5h", "remaining_fraction": 1, "reset_time": "1970-01-01T00:00:00Z"}]}]}}}
        self.assertIsNone(acp.parse_usage(json.dumps(sample))["five_hour"]["resets_at"])

    def test_garbage_is_empty(self):
        self.assertEqual(acp.parse_usage("not json"), {})
        self.assertEqual(acp.parse_usage(json.dumps({"status": "SUCCESS"})), {})

    def test_usage_runs_command_after_stamp_and_caches(self):
        name = new_account(usage_command=FAKE_USAGE)
        got = acp.usage(name, force=True)
        self.assertEqual(got["error"], "")
        self.assertEqual(got["source"], "live")
        self.assertEqual(got["windows"]["five_hour"]["percent"], 40)
        again = acp.usage(name, runner=lambda _info: self.fail("缓存没用上"))
        self.assertEqual(again["source"], "cache")

    def test_usage_failure_is_reported(self):
        name = new_account()
        got = acp.usage(name, force=True, runner=lambda _info: ("", "起不来"))
        self.assertEqual(got["error"], "起不来")
        self.assertEqual(got["windows"], {})

    def test_full_window_makes_account_unusable(self):
        name = new_account()
        full = json.dumps({"command": {"data": {"groups": [{"name": "Gemini Models", "buckets": [
            {"window": "5h", "remaining_fraction": 0, "reset_time": "2099-01-01T00:00:00Z"}]}]}}})
        acp.usage(name, force=True, runner=lambda _info: (full, ""))
        with mock.patch.object(accounts_api, "discover_profiles", return_value=[]), \
             mock.patch.object(acp, "discover", return_value=[name]):
            entry = next(one for one in accounts_api.accounts() if one["name"] == name)
        self.assertEqual((entry["family"], entry["usable"], entry["five_hour_used"]), ("Gemini", False, "100%"))
        self.assertIn("quota full", entry["why"])
        self.assertTrue(entry["kind"].startswith("acp"))

    def test_cca_ls_lists_acp_account(self):
        name = new_account()
        ok = json.dumps({"command": {"data": {"groups": [{"name": "Gemini Models", "buckets": [
            {"window": "weekly", "remaining_fraction": 0.5, "reset_time": "2099-01-01T00:00:00Z"}]}]}}})
        acp.usage(name, force=True, runner=lambda _info: (ok, ""))
        out = io.StringIO()
        with mock.patch("sys.stdout", out):
            report.cmd_list(["--json", "--cached", name])
        rows = json.loads(out.getvalue())["profiles"]
        self.assertEqual([(row["profile"], row["kind"]) for row in rows], [(name, "acp")])
        self.assertEqual(rows[0]["usage"]["windows"]["seven_day"]["percent"], 50)


class AutoUpdateTest(unittest.TestCase):
    def test_prepare_home_writes_fresh_stamp(self):
        name = new_account()
        info = acp.launch(name)
        stamp = Path(info["home"]) / ".gemini" / "antigravity-cli" / "last_check.timestamp"
        self.assertTrue(stamp.exists())
        self.assertLess(time.time() - stamp.stat().st_mtime, 5)
        self.assertEqual(info["env"]["HOME"], info["home"])

    def test_stale_stamp_is_refreshed(self):
        name = new_account()
        stamp = acp.prepare_home(acp.read(name))
        os.utime(stamp, (1, 1))
        acp.launch(name)
        self.assertLess(time.time() - stamp.stat().st_mtime, 5)

    def test_counter_example_fake_usage_refuses_without_stamp(self):
        """反例：不放 stamp 直接跑，假 agy 会“要升级”（退出码 3）——证明上面那条测试能拦住漏放。"""
        import subprocess  # noqa: PLC0415

        name = new_account()
        home = acp.read(name)["home"]
        out = subprocess.run(FAKE_USAGE, env={**os.environ, "HOME": home}, capture_output=True, text=True,
                             check=False, timeout=30)
        self.assertEqual(out.returncode, 3)


class ServerCase(unittest.TestCase):
    """在进程里起一个 _AcpServer（后台线程），用 sideagent.ask 等对外接口跟它说话。"""

    owner = "main-acp"

    def start(self, account: str, args: list | None = None) -> str:
        name = f"{account}#{uuid.uuid4().hex[:6]}"
        sideagent.agent_dir(name).mkdir(parents=True, exist_ok=True)
        env = mock.patch.dict(os.environ, {"CCA_OWNER": json.dumps({"pid": 0, "proc_start": "", "session": self.owner}),
                                           "CCA_LABEL": "", "CCA_DESCRIPTION": "测 acp"})
        env.start()
        self.addCleanup(env.stop)
        server = acp_server._AcpServer(name, str(Path.home()), 600, list(args or []))  # noqa: SLF001
        thread = threading.Thread(target=server.run, daemon=True)
        thread.start()

        def stop() -> None:
            server.stop_flag.set()
            thread.join(15)
        self.addCleanup(stop)
        deadline = time.time() + WAIT
        while not sideagent.running(name):
            if time.time() > deadline or not thread.is_alive():
                self.fail(f"{name} 没起来")
            time.sleep(0.05)
        self.server, self.thread = server, thread
        return name

    def stop(self) -> None:
        self.server.stop_flag.set()
        self.thread.join(15)

    def events(self, name: str) -> list:
        path = sideagent._events_path(name)  # noqa: SLF001
        return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


class OneTurnTest(ServerCase):
    def test_one_turn_streams_text_records_usage_and_notifies(self):
        account = new_account()
        name = self.start(account)
        state = sideagent._read_state(name)  # noqa: SLF001
        self.assertEqual((state["kind"], state["engine"]), ("spawned", "acp"))
        self.assertTrue(state["session_id"])
        self.assertEqual(state["model"], "gemini-fake")
        result = sideagent.ask(name, "SAY:你好世界", WAIT, notify=True, job="job-1")
        self.assertEqual(result["text"], "你好世界")
        self.assertFalse(result["interrupted"])
        # 用量：父类口径 = 最近一次输入（usage_update.used）+ 这一轮输出
        self.assertEqual(result["token_count"], 9607 + 20)
        kinds = [event["kind"] for event in self.events(name)]
        self.assertEqual(kinds, ["task", "think", "say", "result"])
        done = self.events(name)[-1]
        self.assertEqual((done["tokens_in"], done["tokens_out"]), (150, 20))
        # 完成通知：经 inbox.finalize 存进主会话的inbox（主会话没有套接字，推不到就留着）
        files = wait_for(lambda: list(inbox.session_dir(self.owner).glob(f"{inbox.key_of(name, 'job-1')}.json")))
        self.assertEqual(len(files), 1)
        notice = json.loads(files[0].read_text(encoding="utf-8"))
        self.assertIn("<status>completed</status>", notice["text"])
        self.assertIn("你好世界", notice["text"])
        # 新会话的第一轮前面加了“怎么中途给主会话发消息”的说明
        prompts = [entry["got"] for entry in fake_log(account)
                   if entry.get("got", {}).get("method") == "session/prompt"]
        self.assertIn("sideagent_send", prompts[0]["params"]["prompt"][0]["text"])
        # 起代理前防过自动升级：假代理起来时 stamp 已经是新的；起 agy 的命令带 bypass 参数
        start = next(entry for entry in fake_log(account) if entry.get("start"))
        self.assertIn("--dangerously-skip-permissions", start["argv"])
        self.assertLess(start["stamp_age"], 30)

    def test_initialize_declares_no_client_fs_or_terminal(self):
        account = new_account()
        self.start(account)
        init = next(entry["got"] for entry in fake_log(account) if entry.get("got", {}).get("method") == "initialize")
        caps = init["params"]["clientCapabilities"]
        self.assertEqual(caps, {"fs": {"readTextFile": False, "writeTextFile": False}, "terminal": False})
        new = next(entry["got"] for entry in fake_log(account) if entry.get("got", {}).get("method") == "session/new")
        server = new["params"]["mcpServers"][0]
        env = dict(arg.split("=", 1) for arg in server["args"] if "=" in arg)
        self.assertEqual(env["HOME"], str(Path.home()))
        self.assertTrue(env["CCA_INSTANCE"].startswith(account + "#"))
        self.assertEqual(server["args"][-3:], ["cca", "mcp", "serve"])

    def test_permission_is_auto_allowed_once(self):
        account = new_account()
        name = self.start(account)
        result = sideagent.ask(name, "TOOL", WAIT)
        self.assertEqual(result["text"], "DONE")
        self.assertEqual(result["tool_uses"], 1)
        reply = next(entry["permission_reply"] for entry in fake_log(account) if "permission_reply" in entry)
        self.assertEqual(reply["result"], {"outcome": {"outcome": "selected", "optionId": "allow"}})
        kinds = [event["kind"] for event in self.events(name)]
        self.assertIn("tool", kinds)
        self.assertIn("tool_result", kinds)
        # 工具那一行带 ACP 给的 title（面板写成“write_file File a.txt”）
        tool = next(event for event in self.events(name) if event["kind"] == "tool")
        self.assertEqual((tool["name"], tool["summary"]), ("write_file", "File a.txt"))

    def test_progress_phrase_is_written_with_the_owner_account(self):
        """ACP 号没有 Claude 登录：进度短语用派活的主会话的号写，模型照主会话号的设置。"""
        owner = f"owner{uuid.uuid4().hex[:4]}"
        folder = accounts_api.config_dir(owner)
        folder.mkdir(parents=True)
        (folder / "sideagent-summary-model").write_text("haiku-of-owner\n", encoding="utf-8")
        patch = mock.patch.dict(os.environ, {"CCA_OWNER_ACCOUNT": owner, "CLAUDE_CONFIG_DIR": str(folder)})
        patch.start()
        self.addCleanup(patch.stop)
        env_patch = mock.patch.object(accounts_api, "summary_env",
                                      return_value=({"CLAUDE_CONFIG_DIR": str(folder)}, ""))
        env_patch.start()
        self.addCleanup(env_patch.stop)
        interval = mock.patch.object(sideagent, "SUMMARY_INTERVAL", 0.1)
        interval.start()
        self.addCleanup(interval.stop)
        name = self.start(new_account())
        calls = []
        self.server.summary_runner = lambda *call: calls.append(call) or {"ok": True, "text": "Writing a.txt"}
        # 工具做完后代理还忙 0.5 秒：后台循环在这一轮里自己写出短语（不是测试手动调）
        sideagent.ask(name, "TOOL", WAIT)
        self.assertTrue(calls, "ACP 实例的后台循环没写进度短语")
        model, prompt, env, _cwd = calls[0]
        self.assertEqual((model, env["CLAUDE_CONFIG_DIR"]), ("haiku-of-owner", str(folder)))
        self.assertIn("write_file - File a.txt", prompt)                 # 记录里用的是 ACP 的 title
        self.assertEqual(sideagent._read_state(name)["summary"], "Writing a.txt")  # noqa: SLF001

    def test_readonly_instance_rejects_edits_and_starts_without_bypass(self):
        """Read-only instance（sideagent_send readonly）：agy 不带 bypass 参数起，编辑类的权限请求回 reject_once。"""
        account = new_account()
        name = self.start(account, sideagent.readonly_args())
        result = sideagent.ask(name, "TOOL", WAIT)
        log = fake_log(account)
        reply = next(entry["permission_reply"] for entry in log if "permission_reply" in entry)
        self.assertEqual(reply["result"], {"outcome": {"outcome": "selected", "optionId": "deny"}})
        start = next(entry for entry in log if "argv" in entry)
        self.assertNotIn("--dangerously-skip-permissions", start["argv"])
        self.assertTrue(sideagent._read_state(name).get("readonly"))  # noqa: SLF001
        self.assertEqual(result["text"], "DENIED")        # 代理被拒后说了话：原样交回

    def test_readonly_allows_reads_and_single_readonly_commands(self):
        allows = acp_server._AcpServer._readonly_allows  # noqa: SLF001
        self.assertTrue(allows({"kind": "read"}))
        self.assertTrue(allows({"kind": "execute", "rawInput": {"CommandLine": "git log --oneline -1"}}))
        self.assertFalse(allows({"kind": "execute", "rawInput": {"CommandLine": "touch x"}}))
        self.assertFalse(allows({"kind": "execute", "rawInput": {"CommandLine": "git log | tee x"}}))
        self.assertFalse(allows({"kind": "edit", "rawInput": {"Path": "a.txt"}}))

    def test_service_ban_message_turns_the_account_off(self):
        """agy 封号：服务方直接回一句 disabled（这一轮没花词元）→ 结果标错误、号自动停用；模型自己的回答提到这些字样不算。"""
        from cca.account import off  # noqa: PLC0415

        account = new_account()
        self.addCleanup(off.turn_on, account)
        server = acp_server._AcpServer(f"{account}#ban001", str(Path.home()), 600, [])  # noqa: SLF001
        server.last_say = "This service has been disabled in this account for violation of Terms of Service."
        server.turn_usage = {"inputTokens": 1200, "outputTokens": 30}
        self.assertFalse(server._result_event("end_turn", time.time())["is_error"])  # noqa: SLF001
        self.assertEqual(off.why(account), "")
        server.turn_usage = {}
        event = server._result_event("end_turn", time.time())  # noqa: SLF001
        self.assertTrue(event["is_error"])
        self.assertIn("cca disabled this account", event["result"])
        self.assertIn("Provider disabled", off.why(account))

    def test_silent_turn_after_readonly_rejection_explains_itself(self):
        """agy 实测：被拒后直接结束这一轮、一个字不说。结果里写明拒了什么，派活的人不会拿到空回报。"""
        server = acp_server._AcpServer(f"{new_account()}#ro0001", str(Path.home()), 600,  # noqa: SLF001
                                       sideagent.readonly_args())
        server.last_say = ""
        server.turn_rejected = ["edit File ../a.txt"]
        event = server._result_event("end_turn", time.time())  # noqa: SLF001
        self.assertIn("Read-only instance", event["result"])
        self.assertIn("edit File ../a.txt", event["result"])

    def test_unknown_agent_request_gets_error_and_turn_finishes(self):
        account = new_account()
        name = self.start(account)
        self.assertEqual(sideagent.ask(name, "ASK", WAIT)["text"], "ASKED")
        reply = next(entry["questions_reply"] for entry in fake_log(account) if "questions_reply" in entry)
        self.assertEqual(reply["error"]["code"], acp_server.METHOD_NOT_FOUND)


class InterjectCancelTest(ServerCase):
    def test_interject_merges_into_running_turn(self):
        account = new_account()
        name = self.start(account)
        box: dict = {}
        asker = threading.Thread(target=lambda: box.update(sideagent.ask(name, "SLOW:猫", WAIT, job="j-a")))
        asker.start()
        deadline = time.time() + WAIT
        while not sideagent._read_state(name).get("busy") or len(self.events(name)) < 1:  # noqa: SLF001
            self.assertLess(time.time(), deadline)
            time.sleep(0.02)
        time.sleep(0.2)
        ack = sideagent.interject(name, "插话：最后说 INTERJECT-OK")
        self.assertEqual(ack.get("mode"), "interject")
        self.assertEqual(ack.get("merged_into"), "j-a")
        asker.join(WAIT)
        # 前一条 prompt 先回了 end_turn（不带用量），不能当结果交出去：结果以最后一条为准
        self.assertIn("30. 猫", box["text"])
        self.assertTrue(box["text"].endswith("INTERJECT-OK"))
        self.assertEqual([e["kind"] for e in self.events(name)].count("result"), 1)
        self.assertTrue(any(e.get("interject") for e in self.events(name)))

    def test_interrupt_cancels_turn(self):
        account = new_account()
        name = self.start(account)
        box: dict = {}
        asker = threading.Thread(target=lambda: box.update(sideagent.ask(name, "SLOW:狗", WAIT)))
        asker.start()
        deadline = time.time() + WAIT
        while not sideagent._read_state(name).get("busy"):  # noqa: SLF001
            self.assertLess(time.time(), deadline)
            time.sleep(0.02)
        time.sleep(0.2)
        self.assertTrue(sideagent.interrupt(name).get("busy"))
        asker.join(WAIT)
        self.assertTrue(box["interrupted"])
        self.assertNotIn("30. 狗", box["text"])
        cancels = [entry for entry in fake_log(account) if entry.get("got", {}).get("method") == "session/cancel"]
        self.assertEqual(len(cancels), 1)
        # 进程不退，还能接着问
        self.assertEqual(sideagent.ask(name, "SAY:还在", WAIT)["text"], "还在")


class ResumeTest(ServerCase):
    def _first(self, account: str) -> str:
        name = self.start(account)
        sideagent.ask(name, "SAY:记住 391", WAIT)
        sid = sideagent._read_state(name)["session_id"]  # noqa: SLF001
        self.stop()
        return sid

    def test_resume_keeps_context(self):
        account = new_account()
        sid = self._first(account)
        name = self.start(account, ["--resume", sid])
        self.assertEqual(sideagent._read_state(name)["session_id"], sid)  # noqa: SLF001
        self.assertIn("记住 391", sideagent.ask(name, "RECALL", WAIT)["text"])
        methods = [entry["got"]["method"] for entry in fake_log(account) if "got" in entry and "method" in entry["got"]]
        self.assertIn("session/resume", methods)
        self.assertNotIn("session/load", methods)
        # 续上的会话不再加第一轮说明
        last_prompt = [entry["got"] for entry in fake_log(account)
                       if entry.get("got", {}).get("method") == "session/prompt"][-1]
        self.assertEqual(last_prompt["params"]["prompt"][0]["text"], "RECALL")

    def test_falls_back_to_load(self):
        account = new_account()
        sid = self._first(account)
        with mock.patch.dict(os.environ, {"FAKE_NO_RESUME": "1"}):
            name = self.start(account, ["--resume", sid])
        self.assertIn("记住 391", sideagent.ask(name, "RECALL", WAIT)["text"])
        methods = [entry["got"]["method"] for entry in fake_log(account) if "got" in entry and "method" in entry["got"]]
        self.assertIn("session/load", methods)

    def test_run_dir_removed_during_handshake(self):
        """真机冒烟第 7 步：续会话握手要几秒，期间旧的 finished_at 让别人清掉了 run/，套接字建不出来。"""
        import shutil  # noqa: PLC0415

        account = new_account()
        sid = self._first(account)
        original = acp_server._AcpServer._open_session  # noqa: SLF001

        def removed_meanwhile(server):
            shutil.rmtree(server.socket_path.parent, ignore_errors=True)
            original(server)

        with mock.patch.object(acp_server._AcpServer, "_open_session", removed_meanwhile):  # noqa: SLF001
            name = self.start(account, ["--resume", sid])
        self.assertIn("记住 391", sideagent.ask(name, "RECALL", WAIT)["text"])

    def test_unknown_session_fails_to_start(self):
        account = new_account()
        name = f"{account}#{uuid.uuid4().hex[:6]}"
        server = acp_server._AcpServer(name, str(Path.home()), 600, ["--resume", "nope"])  # noqa: SLF001
        with mock.patch.object(acp_server, "say") as said:
            server.run()
        self.assertIn("Cannot resume session nope", said.call_args[0][0])
        self.assertFalse(sideagent.running(name))


class McpNotifyTest(ServerCase):
    def test_agent_reports_to_main_session_mid_turn(self):
        """假代理照 mcpServers 起 cca 的 MCP 服务（实例模式），一轮中间调 sideagent_send：存进主会话inbox。"""
        account = new_account()
        name = self.start(account)
        result = sideagent.ask(name, "MCP:做到一半了", WAIT)
        self.assertEqual(result["text"], "OK")
        log = fake_log(account)
        self.assertEqual(next(entry["mcp_tools"] for entry in log if "mcp_tools" in entry), ["sideagent_send"])
        reply = next(entry for entry in log if "mcp_reply" in entry)
        self.assertIn("inbox", reply["mcp_reply"])
        found = [json.loads(path.read_text(encoding="utf-8"))
                 for path in inbox.session_dir(self.owner).glob(f"{inbox.key_of(name, 'msg-')}*.json")]
        self.assertEqual(len(found), 1)
        self.assertIn("做到一半了", found[0]["text"])
        # 中途消息比这一轮结束早
        self.assertGreaterEqual(float(self.events(name)[-1]["at"]) + 0.1, float(reply["at"]) + 0.3)

    def test_instance_mode_lists_only_report_tool(self):
        with mock.patch.dict(os.environ, {"CCA_INSTANCE": "x#1"}):
            out = mcp_server.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
        self.assertEqual([tool["name"] for tool in out["result"]["tools"]], ["sideagent_send"])
        out = mcp_server.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
        self.assertGreater(len(out["result"]["tools"]), 1)


class FaceCliTest(unittest.TestCase):
    """号这边的三条命令行：cca accounts --json、cca session find、cca session wake --deliver -。"""

    def test_accounts_json(self):
        out = io.StringIO()
        with mock.patch.object(accounts_api, "accounts", return_value=[{"name": "b001"}]), \
                mock.patch("sys.stdout", out):
            self.assertEqual(accounts_api.cmd_accounts(["--json"]), 0)
        self.assertEqual(json.loads(out.getvalue()), [{"name": "b001"}])

    def test_session_find_and_wake(self):
        from cca.session import native  # noqa: PLC0415

        hits = [{"account": "b001", "session_id": "s" * 36, "name": "任务", "running": False}]
        out = io.StringIO()
        with mock.patch.object(native, "locate", return_value=(hits, "")), mock.patch("sys.stdout", out):
            self.assertEqual(accounts_api.cmd_session(["find", "任务", "--json"]), 0)
        self.assertEqual(json.loads(out.getvalue())["hits"], hits)
        out = io.StringIO()
        with mock.patch.object(native, "locate", return_value=(hits, "")), \
                mock.patch.object(native, "deliver_or_wake", return_value={"woke": True}) as sent, \
                mock.patch("sys.stdin", io.StringIO("接着做")), mock.patch("sys.stdout", out):
            self.assertEqual(accounts_api.cmd_session(["wake", "任务", "--deliver=-"]), 0)
        self.assertEqual(sent.call_args[0][1], "接着做")
        self.assertIs(sent.call_args[1]["usable"], accounts_api.unusable_reason)
        self.assertIs(sent.call_args[1]["move"], accounts_api.move_target)


if __name__ == "__main__":
    unittest.main()
