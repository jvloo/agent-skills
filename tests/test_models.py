"""Unit checks of model resolution, same-tier fallback and CLI version reporting."""
import importlib.util
import json
import os
from pathlib import Path
import sys
import tempfile
import time
import unittest

ROOT = Path(__file__).resolve().parents[1]
TODAY = ["gpt-reserve", "gpt-6-astra", "gpt-6-sol", "gpt-6-luna", "gpt-5.6-sol",
         "gpt-5.6-terra", "gpt-5.6-luna", "codex-auto-review"]
# The event Codex CLI 0.155.1 emitted when the account catalog lacked the model.
REJECTION = {"type": "error", "message": json.dumps({
    "type": "error", "status": 400, "error": {
        "type": "invalid_request_error",
        "message": "The 'gpt-6.2-sol' model is not supported when using Codex with a ChatGPT account.",
        "code": "model_not_found", "subreason": "model_not_in_accessible_catalog"}})}


def load(skill):
    path = ROOT / "skills/meta-agent" / skill / "scripts/models.py"
    spec = importlib.util.spec_from_file_location("models_" + skill.replace("-", "_"), path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


models = load("use-codex")


class ModelTests(unittest.TestCase):
    def test_copies_identical(self):
        self.assertEqual(*[(ROOT / "skills/meta-agent" / s / "scripts/models.py").read_text()
                           for s in ("use-claude", "use-codex")])

    def test_parse(self):
        self.assertEqual(models.parse("gpt-5.6-terra", "codex")["version"], (5, 6))
        self.assertEqual(models.parse("gpt-6-astra", "codex")["tier"], "astra")
        for odd in ("gpt-5.3-codex-spark", "gpt-reserve", "codex-auto-review"):
            self.assertFalse(models.parse(odd, "codex")["routable"], odd)
        self.assertEqual(models.parse("claude-opus-5-5", "claude")["tier"], "opus")
        self.assertEqual(models.parse("claude-fable-5-2", "claude")["version"], (5, 2))
        self.assertTrue(models.parse("sonnet", "claude")["alias"])
        self.assertFalse(models.parse("gpt-6-sol", "claude")["routable"])

    def test_resolve_auto_tier_to_newest(self):
        self.assertEqual(models.resolve("auto:sol", TODAY, "codex"), "gpt-6-sol")
        self.assertEqual(models.resolve("auto:terra", TODAY, "codex"), "gpt-5.6-terra")
        self.assertEqual(models.resolve("gpt-5.6-sol", TODAY, "codex"), "gpt-5.6-sol")
        with self.assertRaises(ValueError):
            models.resolve("auto:sol", ["gpt-6-astra"], "codex")
        with self.assertRaises(ValueError):
            models.resolve("auto:opus", TODAY, "codex")

    def test_fallback_same_tier_only(self):
        self.assertEqual(models.fallback_chain("gpt-6.2-sol", TODAY, "codex"), ["gpt-6-sol", "gpt-5.6-sol"])
        self.assertEqual(models.fallback_chain("gpt-6.1-sol", TODAY, "codex")[0], "gpt-6-sol")
        self.assertEqual(models.fallback_chain("gpt-6-sol", TODAY, "codex"), ["gpt-5.6-sol"])
        # No cross-tier fallback: nothing older in astra, and terra/luna are never offered.
        self.assertEqual(models.fallback_chain("gpt-6-astra", TODAY, "codex"), [])
        self.assertEqual(models.fallback_chain("gpt-5.3-codex-spark", TODAY, "codex"), [])

    def test_claude_aliases_and_versions(self):
        catalog = models.list_available("claude", supplied=["claude-opus-5-5", "claude-opus-5-1", "claude-sonnet-5-5"])
        self.assertIn("opus", catalog["models"])
        self.assertEqual(models.resolve("auto:opus", catalog["models"], "claude"), "claude-opus-5-5")
        self.assertEqual(models.resolve("auto:haiku", catalog["models"], "claude"), "haiku")
        self.assertEqual(models.resolve("auto:fable", models.list_available("claude")["models"], "claude"), "fable")
        self.assertEqual(models.fallback_chain("claude-opus-5-5", catalog["models"], "claude"), ["claude-opus-5-1"])
        self.assertEqual(models.fallback_chain("opus", catalog["models"], "claude"), [])

    def test_codex_cache_shapes_and_staleness(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "models_cache.json"
            path.write_text(json.dumps({"models": [{"slug": "gpt-6-sol", "supported_reasoning_levels": [
                {"effort": "low"}, {"effort": "medium"}]}, {"id": "gpt-5.6-sol"}]}))
            report = models.list_available("codex", path)
            self.assertEqual(report["models"], ["gpt-6-sol", "gpt-5.6-sol"])
            self.assertFalse(report["stale"])
            self.assertEqual(report["efforts"]["gpt-6-sol"], ["low", "medium"])
            old = time.time() - 2 * 86400
            os.utime(path, (old, old))
            self.assertTrue(models.list_available("codex", path)["stale"])
            path.write_text(json.dumps(["gpt-6-sol"]))
            self.assertEqual(models.list_available("codex", path)["models"], ["gpt-6-sol"])
            missing = models.list_available("codex", Path(temp) / "absent.json")
            self.assertEqual(missing["models"], [])
            self.assertIsNone(missing["stale"])

    def test_access_error_detection(self):
        self.assertTrue(models.is_model_access_error(REJECTION, "codex"))
        self.assertTrue(models.is_model_access_error(json.dumps(REJECTION), "codex"))
        self.assertFalse(models.is_model_access_error({"type": "turn.failed", "error": {"message": "fixture failure"}}, "codex"))
        self.assertFalse(models.is_model_access_error({"type": "error", "message": "rate limit exceeded"}, "codex"))
        self.assertFalse(models.is_model_access_error({"type": "item.completed", "item": {
            "type": "agent_message", "text": "model_not_found in the logs"}}, "codex"))
        claude = {"type": "result", "subtype": "error_during_execution", "is_error": True,
                  "result": "There's an issue with the selected model (claude-opus-9). It may not exist "
                            "or you may not have access to it."}
        self.assertTrue(models.is_model_access_error(claude, "claude"))
        self.assertTrue(models.is_model_access_error(
            '{"type":"error","error":{"type":"not_found_error","message":"model: claude-x"}}', "claude"))
        self.assertFalse(models.is_model_access_error({"type": "result", "subtype": "error_max_budget_usd",
                                                       "is_error": True, "result": "budget"}, "claude"))

    def test_effort_step_down_is_reported(self):
        self.assertEqual(models.step_down_effort("high", ["low", "medium", "high"]), ("high", None))
        effort, change = models.step_down_effort("ultra", ["low", "medium", "max"])
        self.assertEqual(effort, "max")
        self.assertEqual(change["from"], "ultra")
        self.assertEqual(models.step_down_effort("low", ["medium", "high"])[0], "medium")
        self.assertEqual(models.step_down_effort("high", None), ("high", None))

    def test_cli_version_status_and_unknown(self):
        with tempfile.TemporaryDirectory() as temp:
            cli = Path(temp) / "cli"
            npm = Path(temp) / "npm"
            cli.write_text("#!/bin/sh\necho 'codex-cli 0.155.1'\n")
            npm.write_text("#!/bin/sh\necho 0.172.0\n")
            for path in (cli, npm):
                path.chmod(0o700)
            report = models.cli_version_status("codex", str(cli), str(npm))
            self.assertEqual((report["installed"], report["latest"], report["cli_outdated"]),
                             ("0.155.1", "0.172.0", True))
            npm.write_text("#!/bin/sh\nexit 1\n")
            self.assertIsNone(models.cli_version_status("codex", str(cli), str(npm))["cli_outdated"])
            self.assertIsNone(models.cli_version_status("claude", str(cli), str(Path(temp) / "no-npm"))["latest"])


if __name__ == "__main__":
    unittest.main()
