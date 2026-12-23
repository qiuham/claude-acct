"""续会话时的模型兼容：换号后会话沿用的旧模型目标号不认，就显式换成目标号默认模型。"""

from __future__ import annotations

import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import isolate  # noqa: F401 - 先于 cca 导入：HOME 指到临时目录

from cca.account import model_fit
from cca.account.store import read_marker
from cca.api.client import api_launch_args
from cca.config import PROFILE_MARKER
from cca.paths import profile_dir

SID = "abcd1234-0000-4000-8000-000000000001"


class ResumeModelTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.defaults = self.tmp / "defaults.json"
        self.pins = self.tmp / "pins.json"
        for target, value in (("cca.account.model_pin.default_settings_file", self.defaults),
                              ("cca.account.model_pin.pins_file", self.pins)):
            patcher = mock.patch(target, return_value=value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def api_account(self, name: str, models: dict) -> str:
        folder = profile_dir(name)
        folder.mkdir(parents=True)
        self.addCleanup(shutil.rmtree, folder, ignore_errors=True)
        marker = {"provider": "generic", "base_url": "https://api.example.invalid/anthropic",
                  "env": models}
        (folder / PROFILE_MARKER).write_text(json.dumps(marker), encoding="utf-8")
        return name

    def oauth_account(self, name: str, model: str = "") -> str:
        folder = profile_dir(name)
        folder.mkdir(parents=True)
        self.addCleanup(shutil.rmtree, folder, ignore_errors=True)
        settings = {"theme": "dark", **({"model": model} if model else {})}
        (folder / "settings.json").write_text(json.dumps(settings), encoding="utf-8")
        return name

    def transcript(self, account: str, model: str) -> None:
        folder = profile_dir(account) / "projects" / "proj"
        folder.mkdir(parents=True, exist_ok=True)
        lines = [
            {"type": "user", "message": {"role": "user", "content": "hi"}},
            {"type": "assistant", "message": {"model": model, "content": [{"type": "text", "text": "ok"}]}},
        ]
        (folder / f"{SID}.jsonl").write_text("\n".join(json.dumps(one) for one in lines) + "\n",
                                            encoding="utf-8")

    def launch(self, account: str, *args: str) -> list[str]:
        return api_launch_args(account, list(args))

    def test_api_target_switches_old_api_model_to_its_default(self):
        target = self.api_account("mglm", {"ANTHROPIC_MODEL": "glm-5.4",
                                           "ANTHROPIC_DEFAULT_OPUS_MODEL": "glm-5.4"})
        self.transcript(target, "MiniMax-M4")
        args = self.launch(target, "--bg", "--resume", SID, "/rename old")
        self.assertIn("--model glm-5.4", " ".join(args))
        self.assertIn("--bg --resume " + SID + " /rename old", " ".join(args))

    def test_oauth_target_switches_api_model_to_its_settings_model(self):
        target = self.oauth_account("moauth", "opus[1m]")
        self.transcript(target, "MiniMax-M4")
        self.assertEqual(self.launch(target, "--bg", "--resume", SID),
                         ["--model", "opus[1m]", "--bg", "--resume", SID])

    def test_oauth_target_without_settings_model_uses_cca_default(self):
        self.defaults.write_text(json.dumps({"model": "opus[1m]"}), encoding="utf-8")
        target = self.oauth_account("modefault")
        self.transcript(target, "MiniMax-M4")
        self.assertEqual(self.launch(target, "--bg", "--resume", SID),
                         ["--model", "opus[1m]", "--bg", "--resume", SID])

    def test_supported_plan_model_is_left_alone(self):
        target = self.api_account("mmini", {"ANTHROPIC_MODEL": "MiniMax-M4"})
        self.transcript(target, "MiniMax-M4")
        args = self.launch(target, "--bg", "--resume", SID)
        self.assertNotIn("--model", args)

    def test_plan_model_comparison_ignores_case_and_window_suffix(self):
        target = self.api_account("mgateway", {"ANTHROPIC_MODEL": "gpt-6.3-astra[1m]"})
        self.transcript(target, "GPT-6.3-Astra")
        self.assertNotIn("--model", self.launch(target, "--bg", "--resume", SID))
        self.transcript(target, "MiniMax-M4")
        args = self.launch(target, "--bg", "--resume", SID)
        self.assertEqual(args[args.index("--model") + 1], "gpt-6.3-astra[1m]")

    def test_oauth_model_choice_is_preserved_across_subscription_accounts(self):
        target = self.oauth_account("moauth2", "opus[1m]")
        self.transcript(target, "claude-sonnet-5-5")
        self.assertNotIn("--model", self.launch(target, "--bg", "--resume", SID))

    def test_explicit_model_flag_is_never_overridden(self):
        target = self.oauth_account("moauth3", "opus[1m]")
        self.transcript(target, "MiniMax-M4")
        args = ["--bg", "--resume", SID, "--model", "sonnet"]
        self.assertEqual(self.launch(target, *args), args)

    def test_no_transcript_or_no_resume_leaves_args_alone(self):
        target = self.oauth_account("moauth4", "opus[1m]")
        self.assertEqual(self.launch(target, "--bg", "--resume", SID), ["--bg", "--resume", SID])
        self.assertEqual(self.launch(target, "-p", "hi"), ["-p", "hi"])

    def test_fork_and_short_resume_flag_are_covered(self):
        target = self.api_account("mfork", {"ANTHROPIC_MODEL": "glm-5.4"})
        self.transcript(target, "MiniMax-M4")
        for argv in (["--bg", "--resume", SID, "--fork-session", "-n", "x", "do it"],
                     ["--bg", "-r", SID]):
            args = self.launch(target, *argv)
            self.assertEqual(args[args.index("--model") + 1], "glm-5.4")
            self.assertIn("--resume" if "--resume" in argv else "-r", args)

    def test_model_fit_helpers(self):
        api = self.api_account("mhelper", {"ANTHROPIC_MODEL": "glm-5.4",
                                           "CLAUDE_CODE_SUBAGENT_MODEL": "glm-4.5"})
        self.assertEqual(model_fit.default_model(api), "glm-5.4")
        self.assertTrue(model_fit.model_supported(api, "glm-4.5"))
        self.assertTrue(model_fit.model_supported(api, "opus"))
        self.assertFalse(model_fit.model_supported(api, "MiniMax-M4"))
        self.assertEqual(model_fit.resume_model(api, "MiniMax-M4"), "glm-5.4")
        self.assertEqual(model_fit.resume_model(api, "glm-5.4"), "")
        oauth = self.oauth_account("mhelper2", "opus[1m]")
        self.assertTrue(model_fit.model_supported(oauth, "claude-opus-5-5[1m]"))
        self.assertEqual(model_fit.resume_model(oauth, "MiniMax-M4"), "opus[1m]")
        self.assertEqual(read_marker(oauth)[0], None)


if __name__ == "__main__":
    unittest.main()
