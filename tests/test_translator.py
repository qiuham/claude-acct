"""cca translator：安装/配置命令和一次性 bridge（临时 HOME，不跑真 claude/DeepSeek）。"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import threading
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

    def test_install_account_sets_command_transport_and_key_path(self):
        configured = []
        with mock.patch.object(plugin, "install_package", return_value=True) as install, \
                mock.patch.object(plugin, "configure",
                                  side_effect=lambda name, package, values: configured.append(
                                      (name, package, values)) or (True, "")):
            self.assertTrue(translator.install_account("002", str(self.key)))
        install.assert_called_once_with("002", translator.TRANSLATOR_PACKAGE, "翻译插件")
        self.assertEqual(configured, [("002", translator.TRANSLATOR_PACKAGE,
                                       {"transport": "command", "key_file": str(self.key)})])

    def test_missing_key_file_dies(self):
        with self.assertRaises(SystemExit):
            translator._resolve_key_file(str(self.home / "missing.key"))  # noqa: SLF001

    def test_status_reads_plugin_config(self):
        settings = self.ds / "settings.json"
        settings.write_text(json.dumps({
            "enabledPlugins": {translator.TRANSLATOR_PACKAGE: True},
            "pluginConfigs": {translator.TRANSLATOR_PACKAGE: {"options": {
                "transport": "command", "key_file": str(self.key)}}},
        }), encoding="utf-8")
        with mock.patch("builtins.print") as printed:
            translator._status("ds")  # noqa: SLF001
        text = " ".join(str(call.args[0]) for call in printed.call_args_list)
        self.assertIn("已装", text)
        self.assertIn("command", text)
        self.assertIn("存在", text)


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


if __name__ == "__main__":
    unittest.main()
