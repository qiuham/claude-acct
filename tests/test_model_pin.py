"""订阅号默认模型由 cca 管：会话里的 /model 改了整个号的默认，起会话前对回去。"""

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

from cca.account import model_pin


class ModelPinTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.defaults = self.root / "defaults.json"
        self.pins = self.root / "pins.json"
        patches = [mock.patch.object(model_pin, "default_settings_file", return_value=self.defaults),
                   mock.patch.object(model_pin, "pins_file", return_value=self.pins),
                   mock.patch.object(model_pin, "profile_dir", side_effect=lambda n: self.root / n),
                   mock.patch("cca.account.store.profile_kind", side_effect=lambda n: "api" if n == "gpt" else "oauth")]
        for one in patches:
            one.start()
            self.addCleanup(one.stop)

    def account(self, name: str, model: str | None) -> Path:
        folder = self.root / name
        folder.mkdir(exist_ok=True)
        data = {"theme": "dark", **({"model": model} if model else {})}
        (folder / "settings.json").write_text(json.dumps(data, indent=2), encoding="utf-8")
        return folder / "settings.json"

    def test_slash_model_drift_is_restored_to_default(self):
        self.defaults.write_text(json.dumps({"model": "opus[1m]"}), encoding="utf-8")
        path = self.account("b001", "claude-fable-5-2")
        self.assertEqual(model_pin.enforce("b001"), "claude-fable-5-2")
        self.assertEqual(json.loads(path.read_text())["model"], "opus[1m]")
        self.assertEqual(json.loads(path.read_text())["theme"], "dark")
        self.assertEqual(model_pin.enforce("b001"), "")          # 已经一致：不动

    def test_cca_model_pin_wins_over_default(self):
        self.defaults.write_text(json.dumps({"model": "opus[1m]"}), encoding="utf-8")
        path = self.account("b002", "opus[1m]")
        model_pin.record_pin("b002", "claude-fable-5-2[1m]")
        self.assertEqual(model_pin.enforce("b002"), "opus[1m]")
        self.assertEqual(json.loads(path.read_text())["model"], "claude-fable-5-2[1m]")

    def test_api_accounts_and_no_default_are_left_alone(self):
        self.account("gpt", "gpt-6.2-astra[1m]")
        self.defaults.write_text(json.dumps({"model": "opus[1m]"}), encoding="utf-8")
        self.assertEqual(model_pin.enforce("gpt"), "")
        self.defaults.write_text(json.dumps({}), encoding="utf-8")
        self.account("b003", "claude-fable-5-2")
        self.assertEqual(model_pin.enforce("b003"), "")

    def test_autocompact_window_drift_is_restored_without_touching_effort(self):
        self.defaults.write_text(json.dumps({
            "model": "opus[1m]",
            "modelSettings": {"claude-opus-5-5": {"effortLevel": "high", "autoCompactWindow": 1000000}},
        }), encoding="utf-8")
        folder = self.root / "b004"
        folder.mkdir()
        path = folder / "settings.json"
        path.write_text(json.dumps({
            "model": "opus[1m]",
            "modelSettings": {
                "claude-opus-5-5": {"effortLevel": "xhigh", "autoCompactWindow": "auto"},
                "claude-fable-5-2": {"autoCompactWindow": "auto"},
            },
        }), encoding="utf-8")
        self.assertIn("claude-opus-5-5: auto → 1000000", model_pin.enforce_compact_window("b004"))
        data = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(data["modelSettings"]["claude-opus-5-5"],
                         {"effortLevel": "xhigh", "autoCompactWindow": 1000000})
        self.assertEqual(data["modelSettings"]["claude-fable-5-2"], {"autoCompactWindow": "auto"})  # 默认没写的不动
        self.assertEqual(model_pin.enforce_compact_window("b004"), "")           # 一致就不动
        self.assertEqual(model_pin.enforce_compact_window("gpt"), "")            # API 号不归这里管


if __name__ == "__main__":
    unittest.main()
