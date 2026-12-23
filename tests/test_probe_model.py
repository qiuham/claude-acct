"""cca doctor --probe-key 发的模型名去掉 Claude Code 的 [1m] 后缀（原样发给网关会被当成不认识的模型、回 503）。"""

from __future__ import annotations

import json
import sys
import unittest
import urllib.request
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import isolate  # noqa: F401 - 先于 cca 导入：HOME 指到临时目录

from cca.api import client


class ProbeModelTest(unittest.TestCase):
    def test_1m_suffix_is_not_sent(self):
        sent = []

        class Opener:
            def open(self, request, timeout=0):
                sent.append((json.loads(request.data), timeout))
                raise OSError

        marker = {"base_url": "https://gw.example:8080", "env": {"ANTHROPIC_MODEL": "gpt-6.2-astra[1m]"}}
        with mock.patch.object(urllib.request, "build_opener", return_value=Opener()):
            client.probe_endpoint(marker, "gpt")
        self.assertEqual(sent[0][0]["model"], "gpt-6.2-astra")


if __name__ == "__main__":
    unittest.main()
