from __future__ import annotations

import copy
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from work_control import agy_models
from work_control.config import ConfigError


CATALOG = ("gemini-3.8-flash-low\tGemini 3.8 Flash (Low)\n"
           "claude-opus-5-5-high\tClaude Opus 5.5 (High)\n"
           "gpt-oss-120b-medium\tGPT-OSS 120B (Medium)\n")


class AgyModelsTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parents[1])
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.cache = self.root / "runtime" / "agy-models.json"
        for patcher in (
            patch.object(agy_models, "control_root", return_value=self.root),
            patch.object(agy_models.shutil, "which", return_value="synthetic-agy.exe"),
            patch.object(agy_models.time, "time", return_value=1000.0),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        process = patch.object(agy_models.subprocess, "run", return_value=subprocess.CompletedProcess(
            ["synthetic-agy.exe", "models"], 0, CATALOG, "private diagnostic"))
        self.run = process.start()
        self.addCleanup(process.stop)

    def test_fixed_effort_model_preserves_exact_identifier_without_effort_flag(self):
        for suffix in ("low", "medium", "high", "xhigh", "max"):
            model = "gemini-3.8-flash-" + suffix
            with self.subTest(suffix=suffix):
                self.assertEqual(agy_models.model_arguments(model, suffix), ["--model", model])
                self.assertEqual(agy_models.model_arguments(model, None), ["--model", model])
                with self.assertRaises(ConfigError):
                    agy_models.model_arguments(model, "conflicting")

    def test_legacy_unsuffixed_model_keeps_explicit_effort(self):
        self.assertEqual(agy_models.model_arguments("claude-sonnet", "high"),
                         ["--model", "claude-sonnet", "--effort", "high"])

    def test_live_catalog_parses_all_rows_and_caches_locally_without_quota(self):
        rows = agy_models.load_catalog()
        self.assertEqual([row["effort"] for row in rows], ["low", "high", "medium"])
        self.assertEqual([row["pool"] for row in rows],
                         ["antigravity_gemini", "antigravity_claude_gpt", "antigravity_claude_gpt"])
        self.assertTrue(all(set(row) == {"id", "label", "effort", "pool"} for row in rows))
        self.assertEqual(agy_models.load_catalog(), rows)
        self.run.assert_called_once()
        self.assertEqual(self.run.call_args.args[0], ["synthetic-agy.exe", "models"])
        self.assertEqual(self.run.call_args.kwargs["timeout"], 15)
        self.assertFalse(self.run.call_args.kwargs["shell"])
        self.assertEqual(list(self.cache.parent.iterdir()), [self.cache])

    def test_expired_cache_refreshes_and_cannot_hide_failure(self):
        agy_models.load_catalog()
        with patch.object(agy_models.time, "time", return_value=1300.0):
            agy_models.load_catalog()
        self.assertEqual(self.run.call_count, 2)
        self.run.side_effect = subprocess.TimeoutExpired("models", 15, stderr="private secret")
        with patch.object(agy_models.time, "time", return_value=1600.0):
            with self.assertRaises(ConfigError) as error:
                agy_models.load_catalog()
        self.assertNotIn("private secret", str(error.exception))

    def test_force_refresh_failure_uses_only_still_fresh_cache(self):
        expected = agy_models.load_catalog()
        self.run.side_effect = OSError("private failure")
        self.assertEqual(agy_models.load_catalog(force=True), expected)
        self.assertEqual(self.run.call_count, 2)

    def test_atomic_cache_failure_preserves_existing_cache_and_cleans_temporary_file(self):
        agy_models.load_catalog()
        original = self.cache.read_bytes()
        self.run.return_value = subprocess.CompletedProcess(
            [], 0, "gemini-3.8-flash-high\tGemini 3.8 Flash (High)\n", "")
        with patch.object(agy_models.os, "replace", side_effect=OSError("read only")):
            rows = agy_models.load_catalog(force=True)
        self.assertEqual(rows[0]["id"], "gemini-3.8-flash-high")
        self.assertEqual(self.cache.read_bytes(), original)
        self.assertEqual(list(self.cache.parent.iterdir()), [self.cache])

    def test_cached_only_never_starts_provider_when_cache_is_missing_or_stale(self):
        with self.assertRaises(ConfigError):agy_models.load_catalog(cached_only=True)
        self.run.assert_not_called()
        agy_models.load_catalog()
        self.run.reset_mock()
        self.assertTrue(agy_models.load_catalog(cached_only=True))
        self.run.assert_not_called()
        with patch.object(agy_models.time, 'time', return_value=2000.0):
            with self.assertRaises(ConfigError):agy_models.load_catalog(cached_only=True)
        self.run.assert_not_called()

    def test_missing_cli_does_not_run_a_process(self):
        with patch.object(agy_models.shutil, "which", return_value=None):
            with self.assertRaises(ConfigError):
                agy_models.load_catalog()
        self.run.assert_not_called()

    def test_catalog_that_expires_during_failed_refresh_is_not_reused(self):
        agy_models.load_catalog()
        self.run.side_effect = subprocess.TimeoutExpired("models", 15)
        with patch.object(agy_models.time, "time", side_effect=[1299.0, 1301.0]):
            with self.assertRaises(ConfigError):
                agy_models.load_catalog(force=True)

    def test_partial_unrecognized_empty_duplicate_or_failed_output_is_not_cached(self):
        outputs = ("", "ID\tLabel\n" + CATALOG, CATALOG + "unrecognized line\n",
                   CATALOG + "other-provider-low\tUnknown\n", CATALOG + CATALOG,
                   "gemini-3.8-flash-low\t\n")
        for stdout in outputs:
            with self.subTest(stdout=stdout):
                self.run.return_value = subprocess.CompletedProcess([], 0, stdout, "private secret")
                with self.assertRaises(ConfigError):
                    agy_models.load_catalog()
                self.assertFalse(self.cache.exists())
        self.run.return_value = subprocess.CompletedProcess([], 1, CATALOG, "private secret")
        with self.assertRaises(ConfigError) as error:
            agy_models.load_catalog()
        self.assertNotIn("private secret", str(error.exception))
        self.assertFalse(self.cache.exists())

    def test_invalid_cache_is_not_trusted(self):
        agy_models.load_catalog()
        valid = json.loads(self.cache.read_text())
        mutations = [
            {**valid, "fetched_at": True}, {**valid, "fetched_at": float("nan")},
            {**valid, "fetched_at": 1001}, {**valid, "models": []},
            {**valid, "models": [{**valid["models"][0], "pool": "openai"}]},
            {**valid, "models": [{**valid["models"][0], "effort": "high"}]},
            {**valid, "models": [valid["models"][0], valid["models"][0]]},
            {**valid, "models": [{**valid["models"][0], "remaining_percent": 100}]},
        ]
        self.run.side_effect = OSError("offline")
        for value in mutations:
            with self.subTest(value=value):
                self.cache.write_text(json.dumps(value), encoding="utf-8")
                with self.assertRaises(ConfigError):
                    agy_models.load_catalog()

    def test_filter_disables_only_unavailable_or_conflicting_agy_preserving_source(self):
        base = {"agent": "agy", "model": "gemini-3.8-flash-low", "effort": "low", "enabled": True}
        routing = {"profiles": {
            "current": base,
            "old": {**base, "model": "gemini-3.1-pro-low"},
            "conflict": {**base, "effort": "high"},
            "disabled": {**base, "enabled": False},
            "codex": {"agent": "codex", "model": "unchanged", "enabled": True},
        }, "modes": {"build": [{"profile": "old"}, {"profile": "current"}]}}
        original = copy.deepcopy(routing)
        filtered = agy_models.filter_available_profiles(routing, agy_models.load_catalog())
        self.assertEqual(routing, original)
        self.assertEqual(filtered["modes"], original["modes"])
        self.assertEqual(set(filtered["profiles"]), set(original["profiles"]))
        self.assertTrue(filtered["profiles"]["current"]["enabled"])
        self.assertEqual(filtered["profiles"]["codex"], original["profiles"]["codex"])
        for profile in ("old", "conflict", "disabled"):
            self.assertFalse(filtered["profiles"][profile]["enabled"])
        unavailable = agy_models.filter_available_profiles(routing, [])
        self.assertTrue(unavailable["profiles"]["codex"]["enabled"])
        self.assertFalse(unavailable["profiles"]["current"]["enabled"])


if __name__ == "__main__":
    unittest.main()
