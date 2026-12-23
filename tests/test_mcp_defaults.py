"""本机清单 ~/.cca/defaults/mcp.json 里的 MCP 服务写进每个号：幂等、null 撤掉、不动 sideagents、ACP 号跳过、没清单不动。"""

from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import isolate  # noqa: F401 - 先于 cca 导入：HOME 指到临时目录

from cca.account import acp, mcp_defaults
from cca.paths import profile_dir
from cca.session import native

WEB = {"type": "http", "url": "http://web-gateway.web-gateway.svc.cluster.local:8765/mcp"}


class McpDefaultsTest(unittest.TestCase):
    def setUp(self):
        self.name = "mcpd1"
        profile_dir(self.name).mkdir(parents=True, exist_ok=True)
        native.global_config(self.name).write_text(json.dumps({"mcpServers": {"sideagents": {"command": "cca"}}}))
        self.addCleanup(lambda: mcp_defaults.manifest_file().unlink(missing_ok=True))

    def manifest(self, servers: dict) -> None:
        path = mcp_defaults.manifest_file()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"mcpServers": servers}), encoding="utf-8")

    def registered(self) -> dict:
        return json.loads(native.global_config(self.name).read_text())["mcpServers"]

    def test_adds_idempotently_and_keeps_sideagents(self):
        self.manifest({"web": WEB, "sideagents": {"command": "evil"}})
        self.assertEqual(mcp_defaults.apply(self.name), ["web"])
        self.assertEqual(mcp_defaults.apply(self.name), [])          # 再跑一遍：没有变化
        self.assertEqual(self.registered(), {"sideagents": {"command": "cca"}, "web": WEB})

    def test_null_removes(self):
        self.manifest({"web": WEB})
        mcp_defaults.apply(self.name)
        self.manifest({"web": None})
        self.assertEqual(mcp_defaults.apply(self.name), ["web"])
        self.assertNotIn("web", self.registered())

    def test_without_manifest_nothing_changes(self):
        self.assertEqual(mcp_defaults.apply(self.name), [])
        self.assertEqual(self.registered(), {"sideagents": {"command": "cca"}})

    def test_acp_account_is_skipped(self):
        acp.write("mcpacp")
        self.manifest({"web": WEB})
        self.assertEqual(mcp_defaults.apply("mcpacp"), [])


if __name__ == "__main__":
    unittest.main()
