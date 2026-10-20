import json
import os
import sqlite3
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from work_control import jev_director as jd, resource_balancer as balance


class JevOutcomeTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parents[1])
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.env = patch.dict(os.environ, {"AI_CONTROL_ROOT": str(self.root)})
        self.env.start()
        self.addCleanup(self.env.stop)
        self.audit = patch("work_control.master_telemetry.record")
        self.audit_mock = self.audit.start()
        self.addCleanup(self.audit.stop)
        self.evidence = self.root / "checked.txt"
        self.evidence.write_text("Actual local fixture check passed", encoding="utf-8")

    def record(self, **changes):
        values = dict(exit_code=0, duration_seconds=2.5, usage={"cost_usd": .125},
                      packet_id="20261013-130334-fffbdec7", request_id="a" * 32,
                      completion_status="response_received_unverified")
        values.update(changes)
        jd.record_outcome("b" * 32, **values)

    def rows(self):
        with closing(sqlite3.connect(self.root / "jev" / "director.sqlite")) as db:
            return [json.loads(row[0]) for row in db.execute("SELECT record FROM outcomes ORDER BY created,rowid")]

    def test_duplicate_delivery_counts_one_execution_and_one_charge(self):
        self.record()
        self.record()
        self.assertEqual(len(self.rows()), 1)
        report = jd.summary()
        self.assertEqual(report["outcomes"], 1)
        self.assertEqual(report["outcome_events"], 1)
        self.assertEqual(report["reported_cost_usd"], .125)
        self.assertEqual(report["average_execution_seconds"], 2.5)

    def test_verification_revision_keeps_history_without_duplicate_execution(self):
        self.record()
        self.record(verification="verified_passed", verification_evidence=str(self.evidence))
        self.record()  # delayed duplicate cannot downgrade verification
        rows = self.rows()
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["verification"], "not_independently_verified")
        self.assertEqual(rows[1]["verification"], "verified_passed")
        self.assertEqual(len(rows[1]["verification_evidence_sha256"]), 64)
        report = jd.summary()
        self.assertEqual(report["outcomes"], 1)
        self.assertEqual(report["outcome_events"], 2)
        self.assertEqual(report["verified_passed"], 1)
        self.assertEqual(report["reported_cost_usd"], .125)

    def test_verified_outcome_requires_real_bounded_evidence_and_matching_exit(self):
        for evidence in (None, "offline:test", str(self.root / "missing.txt"), str(self.root)):
            with self.subTest(evidence=evidence), self.assertRaises(ValueError):
                self.record(verification="verified_passed", verification_evidence=evidence)
        with self.assertRaises(ValueError):
            self.record(exit_code=66, verification="verified_passed", verification_evidence=str(self.evidence))

    def test_identity_and_execution_facts_cannot_change_on_delayed_update(self):
        self.record()
        for change in ({"request_id": "c" * 32}, {"packet_id": "20261012-225912-52b4e5db"},
                       {"exit_code": 66}, {"duration_seconds": 8}):
            with self.subTest(change=change), self.assertRaises(ValueError):
                self.record(**change)
        self.assertEqual(len(self.rows()), 1)

    def test_delayed_verification_uses_original_correlation_not_active_environment(self):
        self.record()
        with patch.dict(os.environ, {"AI_CONTROL_MASTER_REQUEST_ID": "e" * 32}):
            self.record(request_id=None, packet_id=None, verification="verified_passed",
                        verification_evidence=str(self.evidence))
        self.assertEqual(self.audit_mock.call_args.kwargs["correlation_id"], "a" * 32)
        self.assertEqual(self.rows()[-1]["request_id"], "a" * 32)

    def test_usage_enrichment_preserves_tokens_and_cannot_revert_reported_cost(self):
        self.record(usage={"tokens": {"input_tokens": 12}})
        self.record(usage={"tokens": {"output_tokens": 3}, "cost_usd": .07})
        self.record(usage={"tokens": {"input_tokens": 12}})
        row = self.rows()[-1]
        self.assertEqual(row["usage"]["tokens"], {"input_tokens": 12, "output_tokens": 3})
        self.assertEqual(row["reported_cost_usd"], .07)
        self.assertEqual(len(self.rows()), 2)
        with self.assertRaises(ValueError):
            self.record(usage={"reported_cost_usd": .1})
        with self.assertRaises(ValueError):
            self.record(usage={"tokens": {"input_tokens": 20}})

    def test_missing_request_id_keeps_event_under_honest_decision_identity(self):
        with patch.dict(os.environ, {"AI_CONTROL_MASTER_REQUEST_ID": "e" * 32}):
            self.record(request_id=None)
        self.assertEqual(self.audit_mock.call_args.kwargs["correlation_id"], "b" * 32)

    def test_summary_deduplicates_legacy_history_without_mutating_it(self):
        self.record()
        with closing(sqlite3.connect(self.root / "jev" / "director.sqlite")) as db, db:
            db.execute("INSERT INTO outcomes SELECT decision_id,created+1,record FROM outcomes")
        self.assertEqual(jd.summary()["outcomes"], 1)
        self.assertEqual(jd.summary()["outcome_events"], 2)
        self.assertEqual(len(self.rows()), 2)
        self.assertFalse(jd.summary()["trained"])
        self.assertFalse(jd.summary()["automatic_takeover"])

    def execution(self, agent, stdout, **extra):
        with patch.object(balance, "load_resource_config", return_value={"enabled": False}):
            balance.record_execution(project="lupita", mode="build", complexity="normal", action="launch",
                                     selected={"agent": agent, "jev_decision_id": "b" * 32},
                                     exit_code=66, duration_seconds=3, stdout=stdout,
                                     packet_id="20261013-130334-fffbdec7", request_id="a" * 32,
                                     completion_status="task_not_completed", **extra)

    def test_codex_terminal_usage_cost_and_metadata_reach_actual_journal(self):
        stdout = "\n".join(json.dumps(value) for value in (
            {"type": "item.completed", "cost_usd": 999},
            {"type": "turn.completed", "usage": {"input_tokens": 12, "output_tokens": 3, "cost_usd": .07}}))
        self.execution("codex", stdout)
        row = self.rows()[0]
        self.assertEqual(row["reported_cost_usd"], .07)
        self.assertEqual(row["usage"]["tokens"]["input_tokens"], 12)
        self.assertEqual(row["request_id"], "a" * 32)
        self.assertEqual(row["completion_status"], "task_not_completed")
        self.assertEqual(row["exit_code"], 66)

    def test_agy_reported_usage_cost_is_not_lost_in_tokens(self):
        self.execution("agy", json.dumps({"usage": {"input_tokens": 9, "charged_usd": .03}}))
        self.assertEqual(self.rows()[0]["reported_cost_usd"], .03)

    def test_repeated_execution_receipt_does_not_duplicate_shadow_consumption(self):
        ledger = {"events": []}
        def save(value):
            ledger.update(value)
        arguments = dict(project="lupita", mode="build", complexity="normal", action="launch",
                         selected={"agent": "codex", "jev_decision_id": "b" * 32},
                         exit_code=66, duration_seconds=3, stdout="", packet_id="20261013-130334-fffbdec7")
        with (patch.object(balance, "load_resource_config", return_value={"enabled": True}),
              patch.object(balance, "load_resource_ledger", return_value=ledger),
              patch.object(balance, "save_resource_ledger", side_effect=save)):
            balance.record_execution(**arguments)
            balance.record_execution(**arguments)
        self.assertEqual(len(ledger["events"]), 1)
        self.assertEqual(len(self.rows()), 1)

    def test_unknown_or_invalid_cost_is_never_estimated_from_worker_text(self):
        self.execution("codex", json.dumps({"type": "item.completed", "usage": {"cost_usd": 500}}))
        self.assertIsNone(self.rows()[0]["reported_cost_usd"])
        self.assertIsNone(jd.summary()["reported_cost_usd"])
        self.assertEqual(jd.summary()["recent_outcomes"][0]["packet_id"], "20261013-130334-fffbdec7")


if __name__ == "__main__":
    unittest.main()
