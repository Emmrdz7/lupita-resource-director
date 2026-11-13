from __future__ import annotations

import copy
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from work_control import provider_health as health
from work_control.config import ConfigError
from work_control.locks import ProjectLockError


class ProviderHealthTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parents[1])
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        env = patch.dict(os.environ, {"AI_CONTROL_ROOT": str(self.root)})
        env.start()
        self.addCleanup(env.stop)
        self.path = self.root / "runtime" / "provider-health.json"
        self.selected = {"agent": "agy", "pool": "antigravity_claude_gpt", "model": "gpt-oss-120b-medium"}
        self.stdout = json.dumps({"status": "ERROR", "conversation_id": "private-conversation",
                                  "num_turns": 1, "usage": {"input_tokens": 26760, "output_tokens": 694}})
        self.error = {"status": "UNAVAILABLE", "error_code": 503, "retryable": True,
                      "short_error": "UNAVAILABLE (code 503): No capacity available for model gpt-oss-120b-medium on the server"}
        self.stderr = "private prose\nAGY_ERROR: " + json.dumps(self.error)

    def observe(self, **changes):
        values = dict(selected=self.selected, exit_code=3, stdout=self.stdout,
                      stderr=self.stderr, packet_id="packet-1", now=1000.0)
        values.update(changes)
        return health.observe_agy_failure(**values)

    def test_confirmed_capacity_error_stores_only_metadata_and_remains_uncertain(self):
        with patch("subprocess.run", side_effect=AssertionError("Must not launch or retry")):
            row = self.observe()
            self.assertEqual(row["expires_at"], 1900.0)
            self.assertTrue(row["execution_uncertain"])
            self.assertEqual(health.active_cooldown(self.selected, now=1001), row)
        raw = self.path.read_text()
        self.assertNotIn("private-conversation", raw)
        self.assertNotIn("private prose", raw)
        self.assertNotIn("input_tokens", raw)
        self.assertEqual(list(self.path.parent.iterdir()), [self.path])

    def test_matching_variants_only_are_disabled_without_source_mutation(self):
        self.observe()
        profiles = {
            "one": {**self.selected, "enabled": True}, "two": {**self.selected, "effort": "medium"},
            "claude": {**self.selected, "model": "claude-opus-5-5-high", "enabled": True},
            "codex": {**self.selected, "agent": "codex", "enabled": True},
            "other_pool": {**self.selected, "pool": "other", "enabled": True},
            "disabled": {**self.selected, "model": "gemini-3.8-flash-low", "enabled": False},
        }
        routing = {"profiles": profiles, "modes": {"build": [{"profile": "one"}]}}
        original = copy.deepcopy(routing)
        result = health.apply_cooldowns(routing, now=1001)
        self.assertEqual(routing, original)
        for name in ("one", "two", "disabled"):
            self.assertFalse(result["profiles"][name]["enabled"])
        for name in ("claude", "codex", "other_pool"):
            self.assertEqual(result["profiles"][name], profiles[name])
        self.assertEqual(result["modes"], routing["modes"])

    def test_expiry_restores_eligibility_without_provider_calls(self):
        self.observe()
        routing = {"profiles": {"worker": {**self.selected, "enabled": True}}}
        with patch("subprocess.run", side_effect=AssertionError("Must not call provider")):
            self.assertIsNotNone(health.active_cooldown(self.selected, now=1899))
            self.assertIsNone(health.active_cooldown(self.selected, now=1900))
            self.assertEqual(health.apply_cooldowns(routing, now=1900), routing)

    def test_same_packet_replay_never_extends_existing_cooldown(self):
        first = self.observe()
        original = self.path.read_bytes()
        self.assertEqual(self.observe(now=1800), first)
        self.assertEqual(self.observe(now=2000), first)
        self.assertEqual(self.path.read_bytes(), original)
        self.assertIsNone(health.active_cooldown(self.selected, now=2000))

    def test_unconfirmed_capacity_auth_generic_errors_and_success_do_not_create_state(self):
        cases = [dict(exit_code=0), dict(selected={**self.selected, "agent": "codex"}),
                 dict(stdout='{"status":"SUCCESS"}'), dict(stdout="prose ERROR"),
                 dict(stderr="No capacity available for model gpt-oss-120b-medium on the server"),
                 dict(stderr="AGY_ERROR: {}"), dict(stderr="AGY_ERROR: invalid"),
                 dict(stderr="x" * (16 * 1024 + 1)), dict(stdout="x" * (128 * 1024 + 1))]
        for changes in ({"status": "UNAUTHENTICATED"}, {"error_code": "503"},
                        {"error_code": 401}, {"short_error": "Generic temporary outage"},
                        {"short_error": "No capacity available for model other-model on the server"}):
            cases.append(dict(stderr="AGY_ERROR: " + json.dumps({**self.error, **changes})))
        for changes in cases:
            with self.subTest(changes=changes):
                self.assertIsNone(self.observe(**changes))
                self.assertFalse(self.path.exists())

    def test_empty_response_and_zero_usage_still_do_not_prove_safe_replay(self):
        row = self.observe(stdout=json.dumps({"status": "ERROR", "response": "", "usage": {}}))
        self.assertTrue(row["execution_uncertain"])

    def test_corrupt_future_duplicate_and_invalid_timestamp_state_raise_explicitly(self):
        self.observe()
        valid = json.loads(self.path.read_text())
        row = valid["cooldowns"][0]
        cases = [None, {**valid, "schema": True},
                 {**valid, "cooldowns": [row, row]},
                 {**valid, "cooldowns": [{**row, "observed_at": 1001, "expires_at": 1901}]},
                 {**valid, "cooldowns": [{**row, "observed_at": float("nan")}]},
                 {**valid, "cooldowns": [{**row, "expires_at": 2000}]},
                 {**valid, "cooldowns": [{**row, "execution_uncertain": False}]},
                 {**valid, "cooldowns": [{**row, "stderr": "do not store"}]}]
        for state in cases:
            with self.subTest(state=state):
                self.path.write_text(json.dumps(state), encoding="utf-8")
                with self.assertRaises(ConfigError):
                    health.active_cooldown(self.selected, now=1000)
                with self.assertRaises(ConfigError):
                    health.apply_cooldowns({"profiles": {}}, now=1000)
        self.path.write_text("{malformed", encoding="utf-8")
        with self.assertRaises(ConfigError):
            health.apply_cooldowns({"profiles": {}}, now=1000)

    def test_invalid_clock_and_lock_failure_are_config_errors(self):
        for now in (True, float("inf"), float("nan"), -1, 4102444801, 10 ** 1000):
            with self.subTest(now=now), self.assertRaises(ConfigError):
                health.active_cooldown(self.selected, now=now)
        with patch.object(health, "project_writer_lock", side_effect=ProjectLockError("locked")):
            with self.assertRaises(ConfigError):
                self.observe()
        self.assertFalse(self.path.exists())


if __name__ == "__main__":
    unittest.main()
