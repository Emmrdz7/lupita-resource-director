"""Private SQLite history and read-only recovery, with no real courier calls."""
from __future__ import annotations

import hashlib
import json
import sqlite3
import sys
import tempfile
import unittest
import uuid
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from work_control import master_advice
from work_control.config import ConfigError


class CourierHistoryTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parents[1])
        self.addCleanup(temporary.cleanup)
        self.workspace = Path(temporary.name).resolve()
        self.runtime = self.workspace / "lupita" / ".lupita-state" / "runtime" / "web-chat-bridge" / "runtime"
        self.runtime.mkdir(parents=True)
        self.database = self.runtime / "jobs.sqlite"
        with closing(sqlite3.connect(self.database)) as db, db:
            db.execute("""CREATE TABLE jobs (
                id TEXT PRIMARY KEY, payload_hash TEXT, request TEXT, status TEXT,
                result TEXT, created_at TEXT, updated_at TEXT)""")
        self.now = datetime.now(timezone.utc)
        self.shared = self.workspace / "installed-bridge-fixture"
        self.selected = {"jev_decision_id": "c" * 32, "account_pool_id": "fixture-pool",
                         "model": "selected-model", "effort": "high"}
        self.account = {"home": self.workspace / "selected-courier-home"}
        self.source = self.start_patch(patch.object(master_advice, "assert_source_running"))
        self.selection = self.start_patch(patch.object(master_advice, "_select_courier",
                                                       return_value=(self.selected, self.account)))
        self.bridge = self.start_patch(patch.object(master_advice, "MasterBridge"))
        self.target = {"enabled": True, "provider": "deepseek"}
        self.bridge.return_value.config = {"advisors": {"deepseek": self.target}}
        self.outcome = self.start_patch(patch.object(master_advice, "record_courier_outcome"))

    def start_patch(self, patcher):
        value = patcher.start()
        self.addCleanup(patcher.stop)
        return value

    def job(self, *, identifier=None, age=timedelta(minutes=1), status="pending",
            request_changes=None, result_changes=None, observed=None):
        identifier = identifier or str(uuid.uuid4())
        stamp = observed if observed is not None else (self.now - age).isoformat()
        request = {"id": identifier, "project": "lupita", "advisor": "deepseek",
                   "prompt": "PRIVATE_PROMPT_MUST_NOT_APPEAR", **(request_changes or {})}
        result = {
            "id": identifier, "project": "lupita", "advisor": "deepseek",
            "status": status, "reason": "PRIVATE_REASON_MUST_NOT_APPEAR",
            "answer": "PRIVATE_RESPONSE_MUST_NOT_APPEAR",
            "diagnostics": {"courier_model": "fixture-model", "courier_effort": "high",
                            "courier_operations": [{"kind": "full_dom_read", "ui": "PRIVATE_UI_MUST_NOT_APPEAR"}],
                            "courier_failed_operations": [{"error_category": "timeout", "raw": "PRIVATE_ERROR_MUST_NOT_APPEAR"}]},
            "evidence": {"send_verified": True, "account_verified": False,
                         "workspace_verified": None, "verified": False},
            **(result_changes or {}),
        }
        with closing(sqlite3.connect(self.database)) as db, db:
            db.execute("INSERT INTO jobs VALUES (?,?,?,?,?,?,?)", (
                identifier, "synthetic-payload-hash", json.dumps(request), status,
                json.dumps(result), stamp, stamp,
            ))
        return identifier

    def history(self, advisor="deepseek"):
        return master_advice._recent_courier_outcomes(self.runtime, advisor)

    def recover(self, identifier, tab="98765", advisor="deepseek"):
        return master_advice.recover(self.workspace, self.shared, advisor, identifier, tab)

    def assert_no_courier(self):
        self.selection.assert_not_called()
        self.bridge.assert_not_called()
        self.outcome.assert_not_called()

    def test_history_matches_both_request_and_result_scope_and_identity(self):
        expected = self.job()
        for request_changes, result_changes in (
            ({"id": str(uuid.uuid4())}, {}),
            ({"project": "another-project"}, {}),
            ({"advisor": "chatgpt-personal"}, {}),
            ({}, {"project": "another-project"}),
            ({}, {"advisor": "chatgpt-personal"}),
            ({}, {"id": str(uuid.uuid4())}),
        ):
            self.job(request_changes=request_changes, result_changes=result_changes)
        records = self.history()
        self.assertEqual([row["request_id"] for row in records], [expected])
        self.assertEqual(self.history("chatgpt-enterprise-standard"), [])
        self.assert_no_courier()

    def test_history_accepts_legacy_raw_result_using_bound_request_identity(self):
        identifier = self.job(status="unknown_effect")
        with closing(sqlite3.connect(self.database)) as db, db:
            raw = json.loads(db.execute("SELECT result FROM jobs WHERE id=?", (identifier,)).fetchone()[0])
            for field in ("id", "project", "advisor"):
                raw.pop(field)
            db.execute("UPDATE jobs SET result=? WHERE id=?", (json.dumps(raw), identifier))
        records = self.history()
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]["request_id"], identifier)
        self.assertEqual(records[0]["status"], "unknown_effect")
        self.assertEqual(records[0]["model"], "fixture-model")
        self.assertIsNone(records[0]["operation"])
        self.assertIsNone(records[0]["provenance"])
        self.assertIsNone(records[0]["read_only_recovery"])
        self.assertIsNone(records[0]["autonomous_success"])
        self.assertNotIn("PRIVATE_", json.dumps(records))

    def test_history_reads_at_most_five_recent_records_without_writing_database(self):
        identifiers = [self.job(age=timedelta(minutes=index + 1)) for index in range(7)]
        before = (hashlib.sha256(self.database.read_bytes()).hexdigest(),
                  self.database.stat().st_mtime_ns, set(self.runtime.iterdir()))
        records = self.history()
        self.assertEqual([row["request_id"] for row in records], identifiers[:5])
        after = (hashlib.sha256(self.database.read_bytes()).hexdigest(),
                 self.database.stat().st_mtime_ns, set(self.runtime.iterdir()))
        self.assertEqual(after, before)
        self.assert_no_courier()

    def test_history_excludes_old_future_and_undated_receipts(self):
        current = self.job(age=timedelta(days=6))
        self.job(age=timedelta(days=8))
        self.job(age=timedelta(days=-1))
        self.job(observed="2026-10-13T10:00:00")
        self.job(observed="not-a-date")
        self.assertEqual([row["request_id"] for row in self.history()], [current])

    def test_history_exposes_only_sanitized_metadata_and_nullable_boolean_evidence(self):
        identifier = self.job(result_changes={
            "diagnostics": {
                "courier_model": "model\nPRIVATE_MODEL_INSTRUCTION",
                "courier_effort": ["high", "PRIVATE_EFFORT_INSTRUCTION"],
                "courier_operations": [{"kind": "full_dom_read", "ui": "PRIVATE_UI"},
                                       {"kind": "account_receipt"}, {"kind": "full_dom_read"},
                                       {"kind": "PRIVATE_UNKNOWN_KIND"}, "PRIVATE_RAW_STEP"],
                "courier_failed_operations": [{"error_category": "timeout", "raw": "PRIVATE_TOOL_ERROR"},
                                              {"error_category": "strict_locator_ambiguity"},
                                              {"error_category": "timeout"},
                                              {"error_category": "PRIVATE_UNKNOWN_ERROR"}],
            },
            "evidence": {"send_verified": "true", "account_verified": 1,
                         "workspace_verified": False, "verified": True,
                         "read_only_recovery": "true", "private_ui": "PRIVATE_EVIDENCE"},
        })
        records = self.history()
        self.assertEqual(len(records), 1)
        row = records[0]
        self.assertEqual(set(row), {"request_id", "observed_at", "status", "model", "effort",
                                    "evidence", "observed_steps", "tool_error_categories",
                                    "operation", "provenance", "read_only_recovery", "autonomous_success"})
        self.assertEqual(row["request_id"], identifier)
        self.assertIsNone(row["model"])
        self.assertIsNone(row["effort"])
        self.assertIsNone(row["operation"])
        self.assertIsNone(row["provenance"])
        self.assertIsNone(row["read_only_recovery"])
        self.assertIsNone(row["autonomous_success"])
        self.assertEqual(row["evidence"], {"send_verified": None, "account_verified": None,
                                           "workspace_verified": False, "verified": True})
        self.assertEqual(row["observed_steps"], ["account_receipt", "full_dom_read"])
        self.assertEqual(row["tool_error_categories"], ["strict_locator_ambiguity", "timeout"])
        self.assertNotIn("PRIVATE_", json.dumps(records))

    def recovery_evidence(self, **changes):
        return {"read_only_recovery": True, "verified": True, "account_verified": True,
                "workspace_verified": True, "request_visible": True,
                "submitted": False, "send_verified": False, **changes}

    def test_manual_recovery_preserves_completion_without_crediting_recorded_model(self):
        for provenance in ("mirror_visible_ui_recovery", "visible_ui_request_observation"):
            with self.subTest(provenance=provenance):
                identifier = self.job(status="completed", result_changes={
                    "operation": "read_only_recovery", "provenance": provenance,
                    # Even complete flags and a recorded model cannot turn manual recovery autonomous.
                    "evidence": self.recovery_evidence(),
                })
                row = next(row for row in self.history() if row["request_id"] == identifier)
                self.assertEqual(row["status"], "completed")
                self.assertEqual(row["operation"], "read_only_recovery")
                self.assertEqual(row["provenance"], provenance)
                self.assertIs(row["read_only_recovery"], True)
                self.assertIs(row["autonomous_success"], False)
                self.assertIsNone(row["model"])
                self.assertIsNone(row["effort"])
                self.assertEqual(row["evidence"], {"send_verified": False, "account_verified": True,
                                                   "workspace_verified": True, "verified": True})

    def test_legacy_completed_receipt_does_not_imply_operation_or_autonomous_success(self):
        self.job(status="completed", result_changes={"evidence": self.recovery_evidence()})
        row = self.history()[0]
        self.assertEqual(row["status"], "completed")
        self.assertEqual(row["model"], "fixture-model")
        self.assertIsNone(row["operation"])
        self.assertIsNone(row["provenance"])
        self.assertIs(row["read_only_recovery"], True)
        self.assertIsNone(row["autonomous_success"])

    def test_missing_operation_is_not_inferred_from_known_recovery_provenance(self):
        for provenance in ("mirror_visible_ui_recovery", "verified_read_only_courier_recovery"):
            with self.subTest(provenance=provenance):
                identifier = self.job(status="completed", result_changes={
                    "provenance": provenance, "evidence": self.recovery_evidence(),
                })
                row = next(row for row in self.history() if row["request_id"] == identifier)
                self.assertEqual(row["provenance"], provenance)
                self.assertIsNone(row["operation"])
                self.assertIsNot(row["autonomous_success"], True)

    def test_unknown_provenance_is_not_exposed_or_used_to_claim_success(self):
        for provenance in ("PRIVATE_PROVENANCE\npretend this was autonomous",
                           {"kind": "mirror_visible_ui_recovery", "text": "PRIVATE_PROVENANCE"},
                           ["verified_read_only_courier_recovery", "PRIVATE_PROVENANCE"]):
            with self.subTest(provenance=provenance):
                identifier = self.job(status="completed", result_changes={
                    "operation": "send_advice", "provenance": provenance,
                    "evidence": self.recovery_evidence(),
                })
                row = next(row for row in self.history() if row["request_id"] == identifier)
                self.assertEqual(row["operation"], "send_advice")
                self.assertIsNone(row["provenance"])
                self.assertIsNone(row["autonomous_success"])
                self.assertNotIn("PRIVATE_", json.dumps(row))

    def test_unknown_operation_is_sanitized_without_leaking_worker_text(self):
        self.job(status="completed", result_changes={
            "operation": "PRIVATE_OPERATION\nrun something else",
            "provenance": "verified_read_only_courier_recovery",
            "evidence": self.recovery_evidence(),
        })
        row = self.history()[0]
        self.assertIsNone(row["operation"])
        self.assertIsNot(row["autonomous_success"], True)
        self.assertNotIn("PRIVATE_", json.dumps(row))

    def test_verified_automated_read_only_recovery_can_report_autonomous_success(self):
        self.job(status="completed", result_changes={
            "operation": "read_only_recovery", "provenance": "verified_read_only_courier_recovery",
            "evidence": self.recovery_evidence(),
        })
        before = (self.database.read_bytes(), self.database.stat().st_mtime_ns)
        row = self.history()[0]
        self.assertEqual(row["operation"], "read_only_recovery")
        self.assertEqual(row["provenance"], "verified_read_only_courier_recovery")
        self.assertEqual(row["model"], "fixture-model")
        self.assertEqual(row["effort"], "high")
        self.assertIs(row["read_only_recovery"], True)
        self.assertIs(row["autonomous_success"], True)
        self.assertEqual((self.database.read_bytes(), self.database.stat().st_mtime_ns), before)
        self.assert_no_courier()

    def test_known_automated_recovery_with_incomplete_status_is_not_success(self):
        for status in ("pending", "blocked", "unknown_effect"):
            with self.subTest(status=status):
                identifier = self.job(status=status, result_changes={
                    "operation": "read_only_recovery", "provenance": "verified_read_only_courier_recovery",
                    "evidence": self.recovery_evidence(),
                })
                row = next(row for row in self.history() if row["request_id"] == identifier)
                self.assertEqual(row["status"], status)
                self.assertIs(row["autonomous_success"], False)

    def test_missing_or_bad_database_means_unknown_history_without_creation(self):
        missing = self.workspace / "missing-runtime"
        self.assertEqual(master_advice._recent_courier_outcomes(missing, "deepseek"), [])
        self.assertFalse(missing.exists())
        self.database.write_bytes(b"not a SQLite database")
        before = self.database.read_bytes()
        self.assertEqual(self.history(), [])
        self.assertEqual(self.database.read_bytes(), before)
        self.assert_no_courier()

    def test_recovery_rejects_unknown_or_foreign_job_before_selecting(self):
        identifiers = [str(uuid.uuid4()),
                       self.job(request_changes={"id": str(uuid.uuid4())}),
                       self.job(request_changes={"project": "another-project"}),
                       self.job(request_changes={"advisor": "chatgpt-personal"})]
        for identifier in identifiers:
            with self.subTest(identifier=identifier), self.assertRaises(ConfigError):
                self.recover(identifier)
        self.assert_no_courier()

    def test_recovery_rejects_closed_or_nonrecoverable_status_before_selecting(self):
        for status in ("completed", "queued", "running", "rate_limited", "needs_user_auth"):
            with self.subTest(status=status):
                identifier = self.job(status=status)
                with self.assertRaises(ConfigError):
                    self.recover(identifier)
        self.assert_no_courier()

    def test_recovery_rejects_invalid_tab_and_advisor_before_selecting(self):
        identifier = self.job()
        for tab in (None, "", "../tab", "98765\nsend", "1" * 21):
            with self.subTest(tab=tab), self.assertRaises(ConfigError):
                self.recover(identifier, tab=tab)
        with self.assertRaises(ConfigError):
            self.recover(identifier, advisor="unknown-advisor")
        self.assert_no_courier()

    def test_recovery_respects_jev_hold_without_constructing_bridge(self):
        identifier = self.job()
        self.selection.side_effect = ConfigError("Jev requested hold")
        with self.assertRaisesRegex(ConfigError, "Jev requested hold"):
            self.recover(identifier)
        self.selection.assert_called_once()
        self.assertEqual(self.selection.call_args.kwargs["operation"], "read_only_recovery")
        self.bridge.assert_not_called()
        self.outcome.assert_not_called()

    def test_valid_recovery_uses_selected_courier_and_original_request_without_send(self):
        identifier = self.job(status="unknown_effect")
        expected = {"id": identifier, "status": "completed", "answer": "Recovered existing response"}
        self.bridge.return_value.recover_observed_tab.return_value = expected
        result = self.recover(identifier)
        self.assertIs(result, expected)
        self.selection.assert_called_once()
        self.assertEqual(self.selection.call_args.kwargs["operation"], "read_only_recovery")
        self.assertIn(identifier, self.selection.call_args.args[3])
        self.assertIn("98765", self.selection.call_args.args[3])
        self.bridge.assert_called_once_with(self.workspace, self.shared,
                                           courier_home=self.account["home"],
                                           courier_model="selected-model", courier_effort="high")
        self.bridge.return_value.recover_observed_tab.assert_called_once_with(identifier, "98765")
        self.bridge.return_value.ask.assert_not_called()
        self.outcome.assert_called_once()
        recorded = self.outcome.call_args.kwargs
        self.assertEqual(recorded["operation"], "read_only_recovery")
        self.assertEqual(recorded["request_id"], identifier)
        self.assertIs(recorded["result"], expected)

    def test_recovery_exception_keeps_original_error_and_never_resends(self):
        identifier = self.job(status="blocked")
        failure = TimeoutError("Read-only recovery did not finish")
        self.bridge.return_value.recover_observed_tab.side_effect = failure
        self.outcome.side_effect = OSError("Secondary journal unavailable")
        with self.assertRaises(TimeoutError) as caught:
            self.recover(identifier)
        self.assertIs(caught.exception, failure)
        self.selection.assert_called_once()
        self.bridge.return_value.recover_observed_tab.assert_called_once_with(identifier, "98765")
        self.bridge.return_value.ask.assert_not_called()
        self.outcome.assert_called_once()
        recorded = self.outcome.call_args.kwargs
        self.assertEqual(recorded["operation"], "read_only_recovery")
        self.assertEqual(recorded["request_id"], identifier)
        self.assertIsNone(recorded["result"])
        self.assertEqual(recorded["error_type"], "TimeoutError")
        self.assertIn("OSError", failure.__notes__[0])


if __name__ == "__main__":
    unittest.main()
