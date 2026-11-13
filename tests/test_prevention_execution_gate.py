from __future__ import annotations

import concurrent.futures
import importlib
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from work_control import execution_guard as guard, provider_health as health
from work_control.config import ConfigError


class PreventionGateTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        env = patch.dict(os.environ, {"AI_CONTROL_ROOT": str(self.root)}, clear=True)
        env.start(); self.addCleanup(env.stop)
        self.selected = {"agent": "agy", "pool": "antigravity_gemini", "model": "gemini-fixture"}
        self.stdout = json.dumps({"status": "ERROR", "response": "", "error": health._SUSPENDED_MESSAGE})
        self.stderr = "AGY_ERROR: " + json.dumps({"status": "PERMISSION_DENIED", "error_code": 403,
            "retryable": False, "short_error": "PERMISSION_DENIED (code 403): " + health._SUSPENDED_MESSAGE})

    def suspend(self, **changes):
        args = dict(selected=self.selected, exit_code=3, stdout=self.stdout, stderr=self.stderr,
                    packet_id="fixture-packet", root=self.root, now=1000)
        args.update(changes)
        return health.observe_agy_failure(**args)

    def test_suspension_blocks_other_project_family_and_survives_module_reload(self):
        with patch("subprocess.run", side_effect=AssertionError("No provider probes")):
            self.suspend()
            importlib.reload(health)
            other = {**self.selected, "pool": "antigravity_claude_gpt", "model": "claude-fixture"}
            for project in ("smurfit", "tcna", "rpminc", "personal", "station", "lupita"):
                with self.subTest(project=project), self.assertRaises(ConfigError):
                    guard.require_dispatch(project, "new-request", selected=other, root=self.root)
            self.assertIsNotNone(health.active_suspension(other, root=self.root))
            health.require_available({"agent": "codex"}, root=self.root)

    def test_bare_or_business_api_403_never_suspends_provider(self):
        for changes in ({"stderr": "HTTP 403 from business API"}, {"stdout": '{"status":"SUCCESS"}'},
                        {"selected": {"agent": "codex"}}, {"exit_code": 0},
                        {"stderr": self.stderr.replace('false', 'true')},
                        {"stdout": json.dumps({"status": "ERROR", "error": "Access denied to data resource"})}):
            with self.subTest(changes=changes):
                self.assertIsNone(self.suspend(**changes))
        self.assertIsNone(health.active_suspension(self.selected, root=self.root))

    def test_verified_account_binding_scopes_suspension_without_persisting_identity(self):
        selected = {**self.selected, "account_binding_id": "fixture-identity-one"}
        self.suspend(selected=selected)
        other = {**self.selected, "account_binding_id": "fixture-identity-two"}
        health.require_available(other, root=self.root)
        with self.assertRaises(ConfigError):
            health.require_available(selected, root=self.root)
        # Unknown binding cannot certify it belongs to a different account.
        with self.assertRaises(ConfigError):
            health.require_available(self.selected, root=self.root)
        blob = (self.root / "runtime/execution-guard.sqlite").read_bytes()
        self.assertNotIn(b"fixture-identity-one", blob)
        self.assertNotIn(health._SUSPENDED_MESSAGE.encode(), blob)

    def test_suspension_disables_cached_green_candidates_without_mutating_catalog(self):
        self.suspend()
        routing = {"profiles": {"g": {**self.selected, "enabled": True, "status": "green"},
                                "c": {"agent": "codex", "enabled": True}}}
        result = health.apply_cooldowns(routing, root=self.root, now=100000)
        self.assertFalse(result["profiles"]["g"]["enabled"])
        self.assertEqual(result["profiles"]["g"]["provider_status"], "account_suspended")
        self.assertTrue(routing["profiles"]["g"]["enabled"])
        self.assertTrue(result["profiles"]["c"]["enabled"])

    def test_claim_is_at_most_once_under_competing_dispatchers(self):
        def claim(_):
            try:
                guard.claim_operation("tcna", "workflow", "operation", root=self.root)
                return True
            except ConfigError:
                return False
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as workers:
            self.assertEqual(sorted(workers.map(claim, range(2))), [False, True])
        # A crash before finish does not authorize sending the same operation again.
        with self.assertRaises(ConfigError):
            guard.claim_operation("tcna", "workflow", "operation", root=self.root)

    def test_uncertain_effect_holds_same_workflow_but_not_unrelated_request(self):
        guard.claim_operation("smurfit", "flow", "create", root=self.root)
        guard.finish_operation("smurfit", "flow", "create", state="accepted", external_operation_id="remote-run", root=self.root)
        guard.finish_operation("smurfit", "flow", "create", state="uncertain", reason="timeout", root=self.root)
        for child in ("delegate", "native-tool", "async-callback"):
            with self.subTest(child=child), self.assertRaises(ConfigError):
                guard.require_dispatch("smurfit", "flow", operation_id=child, root=self.root)
        guard.require_dispatch("smurfit", "unrelated-read", root=self.root)
        state = guard.workflow_status("smurfit", "flow", root=self.root)
        self.assertEqual(state["operations"][0]["external_operation_id"], "remote-run")
        with self.assertRaises(ConfigError):
            guard.finish_operation("smurfit", "flow", "create", state="verified", evidence_ref="fake-success", root=self.root)

    def test_inprogress_is_not_a_completed_dependency_and_verified_requires_evidence(self):
        guard.claim_operation("tcna", "flow", "first", root=self.root)
        guard.finish_operation("tcna", "flow", "first", state="in_progress", root=self.root)
        with self.assertRaises(ConfigError):
            guard.require_dispatch("tcna", "flow", dependencies=["first"], root=self.root)
        with self.assertRaises(ConfigError):
            guard.finish_operation("tcna", "flow", "first", state="verified", root=self.root)
        guard.finish_operation("tcna", "flow", "first", state="verified", evidence_ref="synthetic-receipt.json", root=self.root)
        guard.require_dispatch("tcna", "flow", dependencies=["first"], root=self.root)

    def test_uncontrolled_agy_path_stops_before_any_process(self):
        with patch("subprocess.run", side_effect=AssertionError("No subprocess")):
            with self.assertRaisesRegex(ConfigError, "adaptador"):
                guard.require_controlled_route(self.selected)
        guard.require_controlled_route({"agent": "codex"})

    def test_corrupt_protection_store_fails_closed(self):
        p = self.root / "runtime/execution-guard.sqlite"
        p.parent.mkdir(); p.write_bytes(b"not a database")
        with self.assertRaises(ConfigError):
            guard.require_dispatch("tcna", "flow", root=self.root)


if __name__ == "__main__":
    unittest.main()
