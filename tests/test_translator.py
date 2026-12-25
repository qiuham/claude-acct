"""cca translator：安装/配置命令和一次性 bridge（临时 HOME，不跑真 claude/DeepSeek）。"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import isolate  # noqa: E402,F401 - 先于 cca 导入：HOME 指到临时目录

from cca.dispatch import plugin, translator  # noqa: E402


class TranslatorInstallTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)
        self.ds = self.home / ".claude-accounts" / "ds"
        self.ds.mkdir(parents=True)
        self.key = self.ds / ".api-key"
        self.key.write_text("sk-test\n", encoding="utf-8")
        self.env = mock.patch.dict(os.environ, {"HOME": str(self.home)})
        self.env.start()

    def tearDown(self):
        self.env.stop()
        self.tmp.cleanup()

    def test_default_key_file_from_ds_account(self):
        self.assertEqual(translator.default_key_file(), str(self.key))

    def test_install_account_writes_minimal_options(self):
        configured = []
        with mock.patch.object(plugin, "install_package", return_value=True) as install, \
                mock.patch.object(plugin, "ensure_enabled", return_value=True) as enable, \
                mock.patch.object(plugin, "replace_options",
                                  side_effect=lambda name, package, values: configured.append(
                                      (name, package, values)) or True):
            self.assertTrue(translator.install_account("002", str(self.key), "http://127.0.0.1:7890"))
        install.assert_called_once_with("002", translator.TRANSLATOR_PACKAGE, "翻译插件")
        enable.assert_called_once_with("002", translator.TRANSLATOR_PACKAGE)
        self.assertEqual(configured, [("002", translator.TRANSLATOR_PACKAGE,
                                       {"enabled": True, "key_file": str(self.key),
                                        "proxy": "http://127.0.0.1:7890"})])

    def test_options_parse_proxy_and_disable(self):
        rest, key, proxy = translator._options(["--all", "--proxy=http://p:1"])  # noqa: SLF001
        self.assertEqual((rest, key, proxy), (["--all"], "", "http://p:1"))
        rest, key, proxy = translator._options(["--all", "--proxy", "none"])  # noqa: SLF001
        self.assertEqual((rest, key, proxy), (["--all"], "", "none"))

    def test_bridge_proxy_modes(self):
        self.assertEqual(translator._bridge_proxy(""), "inherit")  # noqa: SLF001
        self.assertEqual(translator._bridge_proxy("none"), "none")  # noqa: SLF001
        self.assertEqual(translator._bridge_proxy("http://p:1"), "http://p:1")  # noqa: SLF001
        self.assertEqual(translator._mask_proxy(""), "跟随 CCA 环境代理")  # noqa: SLF001
        self.assertEqual(translator._mask_proxy("none"), "直连")  # noqa: SLF001

    def test_missing_key_file_dies(self):
        with self.assertRaises(SystemExit):
            translator._resolve_key_file(str(self.home / "missing.key"))  # noqa: SLF001

    def test_status_reads_plugin_config(self):
        settings = self.ds / "settings.json"
        settings.write_text(json.dumps({
            "enabledPlugins": {translator.TRANSLATOR_PACKAGE: True},
            "pluginConfigs": {translator.TRANSLATOR_PACKAGE: {"options": {
                "enabled": "true", "key_file": str(self.key),
                "proxy": "http://user:pass@p:1"}}},
        }), encoding="utf-8")
        with mock.patch("builtins.print") as printed:
            translator._status("ds")  # noqa: SLF001
        text = " ".join(str(call.args[0]) for call in printed.call_args_list)
        self.assertIn("已装", text)
        self.assertIn("存在", text)
        self.assertIn("***@p:1", text)
        self.assertNotIn("user:pass", text)

    def test_replace_options_cleans_legacy_fields(self):
        settings = self.ds / "settings.json"
        settings.write_text(json.dumps({
            "enabledPlugins": {"other@mods": True},
            "pluginConfigs": {translator.TRANSLATOR_PACKAGE: {"options": {
                "transport": "command", "translate_output": "true", "endpoint": "x"}},
                "other@mods": {"options": {"keep": "yes"}}},
        }), encoding="utf-8")
        ok = plugin.replace_options("ds", translator.TRANSLATOR_PACKAGE, {
            "enabled": True, "key_file": str(self.key), "proxy": "http://p:1"})
        self.assertTrue(ok)
        data = json.loads(settings.read_text(encoding="utf-8"))
        self.assertEqual(data["pluginConfigs"][translator.TRANSLATOR_PACKAGE]["options"], {
            "enabled": True, "key_file": str(self.key), "proxy": "http://p:1"})
        self.assertEqual(data["pluginConfigs"]["other@mods"], {"options": {"keep": "yes"}})
        self.assertTrue(data["enabledPlugins"]["other@mods"])

    def test_invalid_settings_json_is_not_overwritten(self):
        settings = self.ds / "settings.json"
        original = '{"broken": '
        settings.write_text(original, encoding="utf-8")
        self.assertFalse(plugin.ensure_enabled("ds", translator.TRANSLATOR_PACKAGE))
        self.assertFalse(plugin.replace_options("ds", translator.TRANSLATOR_PACKAGE, {"enabled": True}))
        self.assertEqual(settings.read_text(encoding="utf-8"), original)

    def test_replace_options_preserves_boolean_and_status_disabled(self):
        settings = self.ds / "settings.json"
        settings.write_text(json.dumps({
            "enabledPlugins": {translator.TRANSLATOR_PACKAGE: True},
        }), encoding="utf-8")
        self.assertTrue(plugin.replace_options("ds", translator.TRANSLATOR_PACKAGE, {
            "enabled": True, "key_file": str(self.key), "proxy": ""}))
        data = json.loads(settings.read_text(encoding="utf-8"))
        self.assertIs(data["pluginConfigs"][translator.TRANSLATOR_PACKAGE]["options"]["enabled"], True)
        plugin.replace_options("ds", translator.TRANSLATOR_PACKAGE, {
            "enabled": False, "key_file": str(self.key), "proxy": ""})
        with mock.patch("builtins.print") as printed:
            translator._status("ds")  # noqa: SLF001
        text = " ".join(str(call.args[0]) for call in printed.call_args_list)
        self.assertIn("enabled=false", text)
        self.assertNotIn("user:pass", text)

    def test_install_refuses_proxy_credentials(self):
        with mock.patch.object(plugin, "install_package") as install:
            self.assertFalse(translator.install_account("ds", str(self.key), "http://user:secret@host:1"))
            install.assert_not_called()

    def test_mask_proxy_edge_cases(self):
        self.assertEqual(translator._mask_proxy("http://user:secret@host:1"), "http://***@host:1")  # noqa: SLF001
        self.assertNotIn("secret", translator._mask_proxy("user:secret@host:7890"))  # noqa: SLF001
        self.assertEqual(translator._mask_proxy("http://user:secret@host:abc"), "<invalid proxy>")  # noqa: SLF001
        self.assertNotIn("secret", translator._mask_proxy("http://user:secret@[::1]:7890"))  # noqa: SLF001

    def test_test_command_respects_explicit_direct_proxy(self):
        settings = self.ds / "settings.json"
        settings.write_text(json.dumps({
            "pluginConfigs": {translator.TRANSLATOR_PACKAGE: {"options": {
                "key_file": str(self.key), "proxy": ""}}},
        }), encoding="utf-8")
        with mock.patch.object(translator, "test_bridge", return_value=0) as bridge:
            self.assertEqual(translator.cmd_translator(["test", "--profile", "ds"]), 0)
            bridge.assert_called_with(str(self.key), "", "ds")

    def test_test_command_uses_profile_proxy_override(self):
        settings = self.ds / "settings.json"
        settings.write_text(json.dumps({
            "pluginConfigs": {translator.TRANSLATOR_PACKAGE: {"options": {
                "key_file": str(self.key), "proxy": "http://configured:1"}}},
        }), encoding="utf-8")
        with mock.patch.object(translator, "test_bridge", return_value=0) as bridge:
            self.assertEqual(translator.cmd_translator(["test", "--profile", "ds"]), 0)
            bridge.assert_called_with(str(self.key), "http://configured:1", "ds")
            bridge.reset_mock()
            self.assertEqual(translator.cmd_translator(["test", "--profile", "ds", "--proxy=none"]), 0)
            bridge.assert_called_with(str(self.key), "none", "ds")


class _MockDeepSeek(BaseHTTPRequestHandler):
    seen: dict = {}

    def log_message(self, *_args):
        return

    def do_POST(self):
        length = int(self.headers.get("content-length", "0"))
        type(self).seen["body"] = json.loads(self.rfile.read(length))
        type(self).seen["auth"] = self.headers.get("authorization")
        raw = json.dumps({
            "choices": [{"message": {"content": "Please check the file"}, "finish_reason": "stop"}]
        }).encode("utf-8")
        self.send_response(200)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)


class _SlowDeepSeek(BaseHTTPRequestHandler):
    def log_message(self, *_args):
        return

    def do_POST(self):
        length = int(self.headers.get("content-length", "0"))
        if length:
            self.rfile.read(length)
        time.sleep(2)
        try:
            raw = json.dumps({
                "choices": [{"message": {"content": "late"}, "finish_reason": "stop"}]
            }).encode("utf-8")
            self.send_response(200)
            self.send_header("content-type", "application/json")
            self.send_header("content-length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)
        except OSError:
            pass


class _LeakContextDeepSeek(BaseHTTPRequestHandler):
    def log_message(self, *_args):
        return

    def do_POST(self):
        length = int(self.headers.get("content-length", "0"))
        body = json.loads(self.rfile.read(length))
        user = body["messages"][1]["content"]
        match = re.search(r"<(CTX_[0-9a-f]+)>", user)
        content = f"leaked <{match.group(1)}> translation" if match else "no tag"
        raw = json.dumps({
            "choices": [{"message": {"content": content}, "finish_reason": "stop"}]
        }).encode("utf-8")
        self.send_response(200)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)


class _CtxGenericDeepSeek(BaseHTTPRequestHandler):
    def log_message(self, *_args):
        return

    def do_POST(self):
        length = int(self.headers.get("content-length", "0"))
        if length:
            self.rfile.read(length)
        raw = json.dumps({
            "choices": [{"message": {"content": "Result<Ctx, Error>"}, "finish_reason": "stop"}]
        }).encode("utf-8")
        self.send_response(200)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)


class BridgeOnceTest(unittest.TestCase):
    def setUp(self):
        _MockDeepSeek.seen = {}
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), _MockDeepSeek)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.tmp = tempfile.TemporaryDirectory()
        self.key = Path(self.tmp.name) / "key"
        self.key.write_text("sk-test\n", encoding="utf-8")
        self.script = REPO / "mods" / "cca-translator" / "bridge" / "translator_bridge.py"

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.tmp.cleanup()

    def _run(self, request):
        upstream = f"http://127.0.0.1:{self.server.server_port}/chat/completions"
        return subprocess.run(
            [sys.executable, str(self.script), "--once", "--key-file", str(self.key), "--upstream", upstream],
            input=json.dumps(request), text=True, capture_output=True, timeout=10, check=False)

    def test_once_stdin_json_stdout_json(self):
        result = self._run({"text": "请检查文件", "target": "en", "purpose": "prompt"})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout), {"text": "Please check the file"})
        self.assertEqual(_MockDeepSeek.seen["auth"], "Bearer sk-test")
        self.assertEqual(_MockDeepSeek.seen["body"]["thinking"], {"type": "disabled"})

    def test_once_bad_input_fails_without_calling_upstream(self):
        upstream = f"http://127.0.0.1:{self.server.server_port}/chat/completions"
        result = subprocess.run(
            [sys.executable, str(self.script), "--once", "--key-file", str(self.key), "--upstream", upstream],
            input="not json", text=True, capture_output=True, timeout=10, check=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(_MockDeepSeek.seen, {})

    def test_once_segments_and_repair(self):
        request = {
            "protocol": 1, "target": "en", "purpose": "prompt", "proxy": "",
            "segments": [{"id": "s0", "text": "请检查 [[X_0]]"}],
        }
        result = self._run(request)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout), {"protocol": 1, "segments": [{"id": "s0", "text": "Please check the file"}]})
        repair = {
            "protocol": 1, "target": "en", "purpose": "prompt",
            "segments": [{"id": "s0", "text": "请检查 [[X_0]]", "previousOutput": "Please check", "reason": "missing placeholder [[X_0]]"}],
        }
        result2 = self._run(repair)
        self.assertEqual(result2.returncode, 0, result2.stderr)
        self.assertEqual(len(_MockDeepSeek.seen["body"]["messages"]), 4)

    def test_once_multiple_segments_preserve_order(self):
        request = {
            "protocol": 1, "target": "en", "purpose": "reply", "proxy": "",
            "segments": [
                {"id": "s0", "text": "第一段"},
                {"id": "s1", "text": "第二段"},
                {"id": "s2", "text": "第三段"},
            ],
        }
        result = self._run(request)
        self.assertEqual(result.returncode, 0, result.stderr)
        data = json.loads(result.stdout)
        self.assertEqual([x["id"] for x in data["segments"]], ["s0", "s1", "s2"])
        self.assertEqual([x["text"] for x in data["segments"]], ["Please check the file"] * 3)
        for _ in range(4):
            again = self._run(request)
            self.assertEqual(again.returncode, 0, again.stderr)
            self.assertEqual([x["id"] for x in json.loads(again.stdout)["segments"]], ["s0", "s1", "s2"])

    def test_once_coding_prompt_and_context_in_user(self):
        request = {
            "protocol": 1, "target": "en", "purpose": "reply", "proxy": "",
            "text": "请检查钩子",
            "context": [
                "项目使用流式翻译钩子。",
                "```secret code```",
                "[[CCA:v1:abc:0]]",
                "Use <SRC_dead> tags",
            ],
        }
        result = self._run(request)
        self.assertEqual(result.returncode, 0, result.stderr)
        body = _MockDeepSeek.seen["body"]
        system = body["messages"][0]["content"]
        user = body["messages"][1]["content"]
        self.assertIn("software-development", system)
        self.assertNotIn("项目使用", system)
        self.assertIn("<CTX_", user)
        self.assertIn("项目使用流式翻译钩子。", user)
        self.assertNotIn("secret code", user)
        self.assertNotIn("[[CCA", user)
        self.assertNotIn("<SRC_", user)
        self.assertIn("<SRC", user)

    def test_once_repair_omits_context(self):
        request = {
            "protocol": 1, "target": "en", "purpose": "prompt", "proxy": "",
            "context": ["项目总结：使用流式钩子"],
            "segments": [{
                "id": "s0", "text": "请检查", "previousOutput": "Please check",
                "reason": "missing placeholder",
            }],
        }
        result = self._run(request)
        self.assertEqual(result.returncode, 0, result.stderr)
        body = _MockDeepSeek.seen["body"]
        serialized = json.dumps(body["messages"], ensure_ascii=False)
        self.assertNotIn("项目总结", serialized)
        self.assertNotIn("<CTX_", serialized)

    def test_once_rejects_leaked_context_tag(self):
        server = ThreadingHTTPServer(("127.0.0.1", 0), _LeakContextDeepSeek)
        server.daemon_threads = True
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            upstream = f"http://127.0.0.1:{server.server_port}/chat/completions"
            result = subprocess.run(
                [sys.executable, str(self.script), "--once", "--key-file", str(self.key), "--upstream", upstream],
                input=json.dumps({"text": "请检查", "target": "en", "context": ["project context"]}),
                text=True, capture_output=True, timeout=10, check=False)
        finally:
            server.shutdown()
            server.server_close()
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(json.loads(result.stderr)["code"], "bad_response")

    def test_once_instructions_and_sanitized_context(self):
        request = {
            "protocol": 1, "target": "en", "purpose": "prompt", "proxy": "",
            "text": "请检查",
            "context": [
                "first line\n    secret_indented()\nsecond line",
                "``secret ` code`` ordinary result",
                "Result<Ctx, Error>",
                "Keep <SrcFile> and <CtxData>.",
            ],
            "instructions": "Prefer concise terms.\n- keep API names\n<SRC_evil> drop\n[[CCA:v1:x:0]] ok\x7f end",
        }
        result = self._run(request)
        self.assertEqual(result.returncode, 0, result.stderr)
        body = _MockDeepSeek.seen["body"]
        system = body["messages"][0]["content"]
        user = body["messages"][1]["content"]
        self.assertNotIn("secret_indented", user)
        self.assertIn("first line second line", user)
        self.assertNotIn("secret ` code", user)
        self.assertIn("ordinary result", user)
        self.assertIn("Result<Ctx, Error>", user)
        self.assertIn("Keep <SrcFile> and <CtxData>.", user)
        self.assertIn("Prefer concise terms.\n- keep API names", system)
        self.assertNotIn("<SRC_evil>", system)
        self.assertNotIn("[[CCA:v1:x:0]]", system)
        self.assertNotIn("\x7f", system)
        self.assertGreater(system.index("Optional user-provided translation preferences"),
                           system.index("reference block with conversation context"))

    def test_once_repair_omits_instructions(self):
        request = {
            "protocol": 1, "target": "en", "purpose": "prompt", "proxy": "",
            "text": "请检查",
            "context": ["project context"],
            "instructions": "Prefer concise terms.",
            "segments": [{
                "id": "s0", "text": "请检查", "previousOutput": "Please check",
                "reason": "missing placeholder",
            }],
        }
        result = self._run(request)
        self.assertEqual(result.returncode, 0, result.stderr)
        serialized = json.dumps(_MockDeepSeek.seen["body"]["messages"], ensure_ascii=False)
        self.assertNotIn("project context", serialized)
        self.assertNotIn("Prefer concise terms.", serialized)

    def test_once_ctx_generic_output_not_rejected(self):
        server = ThreadingHTTPServer(("127.0.0.1", 0), _CtxGenericDeepSeek)
        server.daemon_threads = True
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            upstream = f"http://127.0.0.1:{server.server_port}/chat/completions"
            result = subprocess.run(
                [sys.executable, str(self.script), "--once", "--key-file", str(self.key), "--upstream", upstream],
                input=json.dumps({"text": "请检查", "target": "en", "context": ["project context"]}),
                text=True, capture_output=True, timeout=10, check=False)
        finally:
            server.shutdown()
            server.server_close()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)["text"], "Result<Ctx, Error>")

    def test_once_sigalrm_reports_timeout_not_bad_response(self):
        server = ThreadingHTTPServer(("127.0.0.1", 0), _SlowDeepSeek)
        server.daemon_threads = True
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            upstream = f"http://127.0.0.1:{server.server_port}/chat/completions"
            result = subprocess.run(
                [sys.executable, str(self.script), "--once", "--key-file", str(self.key),
                 "--upstream", upstream, "--timeout", "1"],
                input=json.dumps({"text": "请检查", "target": "en", "purpose": "prompt"}),
                text=True, capture_output=True, timeout=10, check=False)
        finally:
            server.shutdown()
            server.server_close()
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(json.loads(result.stderr)["code"], "timeout")

    def test_once_rejects_bad_protocol_or_target_without_upstream(self):
        result = self._run({"protocol": 2, "text": "x", "target": "en"})
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(json.loads(result.stderr)["code"], "bad_response")
        result2 = self._run({"protocol": 1, "text": "x", "target": "evil"})
        self.assertNotEqual(result2.returncode, 0)
        self.assertEqual(json.loads(result2.stderr)["code"], "bad_response")
        self.assertEqual(_MockDeepSeek.seen, {})

    def test_once_structured_error_without_leaking(self):
        upstream = f"http://127.0.0.1:{self.server.server_port}/chat/completions"
        env = {key: value for key, value in os.environ.items() if key.upper() != "NO_PROXY"}
        result = subprocess.run(
            [sys.executable, str(self.script), "--once", "--key-file", str(self.key), "--upstream", upstream],
            input=json.dumps({"text": "x", "target": "en", "proxy": "http://user:secret@127.0.0.1:1"}),
            text=True, capture_output=True, timeout=10, check=False, env=env,
        )
        self.assertNotEqual(result.returncode, 0)
        data = json.loads(result.stderr)
        self.assertEqual(data["code"], "proxy")
        self.assertNotIn("secret", result.stderr)
        self.assertNotIn("secret", result.stdout)


if __name__ == "__main__":
    unittest.main()
