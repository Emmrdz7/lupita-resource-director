import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from work_control import master_continuity as continuity


class MasterContinuityTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parents[1])
        self.addCleanup(self.temp.cleanup)
        self.project = Path(self.temp.name)
        self.runtime = self.project / "lupita" / ".lupita-state" / "runtime"
        self.evidence = self.project / "evidence.txt"
        self.evidence.write_text("Observed effects")
        self.old_state = self.project / "NOW.md"
        self.old_state.write_text("Current objective must survive")

    def save(self, path, payload):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(payload), encoding="utf-8")

    def attempt(self, packet="20261013-130334-fffbdec7", request="b" * 32, code=66, status="blocked", claim="Inspected existing work"):
        result = self.runtime / "results" / "lupita" / packet / "result.json"
        metadata = self.runtime / "packets" / "lupita" / (packet + "-build.json")
        report = self.project / ".ai-control" / "outbox" / (packet + ".json")
        self.save(metadata, {"packet_id": packet, "project": "lupita", "action": "launch",
                             "project_root": str(self.project), "route": {"master_request_id": request,
                             "selected": {"jev_decision_id": "c" * 32}}})
        self.save(result, {"packet_id": packet, "action": "launch", "exit_code": code,
                           "final_text": "Do not include provider responses in context",
                           "outbox": {"packet_id": packet, "project": "lupita", "status": status,
                           "task_execution": {"status": status, "blocker": "Network unavailable",
                           "actions": [{"description": claim, "evidence_path": str(self.evidence)}]}}})
        self.save(report, {"packet_id": packet, "summary": "Partial task only", "remaining": "Remote delivery",
                           "next_action": "Inspect remaining work after connection is restored"})
        return result, metadata, report

    def record(self, result):
        return continuity.record_result(project_root=self.project, runtime_root=self.runtime, result_path=result)

    def context(self, **kwargs):
        return continuity.recent_context(project_root=self.project, runtime_root=self.runtime, **kwargs)

    def test_blocked_partial_receipt_keeps_original_request_and_state(self):
        result, _, _ = self.attempt(claim="Configured origins after inspecting request 464046e9")
        with patch.dict(os.environ, {"AI_CONTROL_MASTER_REQUEST_ID": "d" * 32}):
            receipt = self.record(result)
        self.assertEqual(receipt["request_id"], "b" * 32)
        self.assertEqual(receipt["exit_code"], 66)
        self.assertEqual(receipt["outcome_status"], "blocked")
        self.assertFalse(receipt["completion_verified"])
        self.assertEqual(self.old_state.read_text(), "Current objective must survive")
        self.assertNotIn("final_text", json.dumps(receipt))
        self.assertEqual(receipt["sources"]["result"]["path"], str(result.resolve()))
        self.assertEqual(len(receipt["sources"]["result"]["sha256"]), 64)
        text = self.context()
        self.assertIn("Request " + "b" * 32, text)
        self.assertIn("Worker action claim", text)
        self.assertIn("do not establish which earlier request", text)
        self.assertNotIn("Do not include provider responses", text)

    def test_existing_attempts_recovered_read_only_in_chronological_order(self):
        self.attempt(packet="20261012-225912-52b4e5db", request="a" * 32, claim="Configured the four origins")
        self.attempt(claim="Observed origins already configured")
        before = set(self.project.rglob("*"))
        text = self.context()
        self.assertEqual(set(self.project.rglob("*")), before)
        self.assertLess(text.index("Request " + "a" * 32), text.index("Request " + "b" * 32))
        self.assertIn("Configured the four origins", text)
        self.assertIn("Observed origins already configured", text)

    def test_recording_same_result_is_idempotent(self):
        result, _, _ = self.attempt()
        first = self.record(result)
        receipt_dir = self.runtime / "runtime" / "master-continuity"
        target = next(receipt_dir.glob("*.json"))
        stamp = target.stat().st_mtime_ns
        self.assertEqual(self.record(result), first)
        self.assertEqual(target.stat().st_mtime_ns, stamp)
        self.assertEqual(len(list(receipt_dir.glob("*.json"))), 1)

    def test_live_acceptance_canonical_uuid_remains_attributed_and_unverified(self):
        request = "f80a0088-1c71-4731-acdd-f09cc0eaa0b6"
        result, _, report = self.attempt(
            packet="20261013-133235-027ddc78", request=request, code=0, status="imported",
            claim="Temporary I/O passed; single HTTPS GET failed during SSL establishment")
        archived = report.parent / "processed" / report.name
        archived.parent.mkdir()
        report.replace(archived)
        with patch.dict(os.environ, {"AI_CONTROL_MASTER_REQUEST_ID": "d" * 32}):
            receipt = self.record(result)
        self.assertEqual(receipt["request_id"], request)
        self.assertEqual(receipt["outcome_status"], "imported")
        self.assertFalse(receipt["completion_verified"])
        self.assertEqual(receipt["sources"]["outbox"]["path"], str(archived.resolve()))
        self.assertIn("Request " + request, self.context())
        self.assertEqual(self.record(result), receipt)

    def test_only_supported_saved_uuid_spellings_are_accepted(self):
        result, metadata, _ = self.attempt()
        data = json.loads(metadata.read_text())
        for request in ("f80a0088-1c71-4731-acdd-f09cc0eaa0b6suffix",
                        "f80a00881c71-4731-acdd-f09cc0eaa0b6",
                        "{f80a0088-1c71-4731-acdd-f09cc0eaa0b6}",
                        "urn:uuid:f80a0088-1c71-4731-acdd-f09cc0eaa0b6", 123, None):
            with self.subTest(request=request):
                data["route"]["master_request_id"] = request
                self.save(metadata, data)
                with self.assertRaisesRegex(ValueError, "request identity"):
                    self.record(result)
                self.assertEqual(self.context(), "")

    def test_packet_or_request_mismatch_never_enters_context(self):
        result, metadata, report = self.attempt()
        original = json.loads(metadata.read_text())
        for change in ({"project": "station"}, {"packet_id": "20261012-225912-52b4e5db"},
                       {"route": {"master_request_id": "../untrusted"}}):
            self.save(metadata, {**original, **change})
            with self.assertRaises(ValueError):
                self.record(result)
            self.assertEqual(self.context(), "")

    def test_mismatched_optional_report_is_ignored_without_losing_attempt(self):
        result, _, report = self.attempt()
        self.save(report, {"packet_id": "20261012-225912-52b4e5db",
                           "remaining": "Unrelated request details must stay out"})
        receipt = self.record(result)
        self.assertEqual(receipt["request_id"], "b" * 32)
        self.assertEqual(receipt["outcome_status"], "blocked")
        self.assertIsNone(receipt["sources"]["outbox"])
        self.assertEqual(receipt["raw_report_diagnostics"], [
            {"location": "pending", "reason_code": "packet_id_mismatch"}])
        text = self.context()
        self.assertIn("packet_id_mismatch", text)
        self.assertIn("Request " + "b" * 32, text)
        self.assertNotIn("Unrelated request details", text)

    def test_malformed_optional_report_preserves_invalid_and_timeout_results(self):
        for code, status, saved_outbox in ((65, "invalid", {"status": "invalid"}),
                                          (124, "process_failed", None)):
            with self.subTest(code=code):
                result, _, report = self.attempt(code=code)
                payload = json.loads(result.read_text())
                payload["outbox"] = saved_outbox
                self.save(result, payload)
                report.write_text('{"packet_id":', encoding="utf-8")
                receipt = self.record(result)
                self.assertEqual(receipt["exit_code"], code)
                self.assertEqual(receipt["outcome_status"], status)
                self.assertIsNone(receipt["sources"]["outbox"])
                self.assertEqual(receipt["raw_report_diagnostics"], [
                    {"location": "pending", "reason_code": "invalid_or_unreadable"}])
                self.assertIn("exit " + str(code), self.context())
                self.assertIn("invalid_or_unreadable", self.context())
                self.assertEqual(report.read_text(), '{"packet_id":')

    def test_source_changes_are_reread_and_not_hidden_by_receipt_cache(self):
        result, _, _ = self.attempt(claim="First observation")
        self.record(result)
        data = json.loads(result.read_text())
        data["outbox"]["task_execution"]["actions"][0]["description"] = "Later corrected observation"
        self.save(result, data)
        text = self.context()
        self.assertIn("Later corrected observation", text)
        self.assertNotIn("First observation", text)

    def test_missing_evidence_and_zero_exit_are_not_verified_completion(self):
        result, _, _ = self.attempt(code=0, status="imported")
        self.evidence.unlink()
        receipt = self.record(result)
        self.assertFalse(receipt["completion_verified"])
        self.assertFalse(receipt["worker_report"]["actions"][0]["exists_now"])
        self.assertIn("completion unverified", self.context())
        self.assertIn("file missing now", self.context())

    def test_other_runtime_and_outside_evidence_are_rejected(self):
        result, _, _ = self.attempt()
        with self.assertRaises(ValueError):
            continuity.record_result(project_root=self.project, runtime_root=self.project / "other", result_path=result)
        payload = json.loads(result.read_text())
        payload["outbox"]["task_execution"]["actions"][0]["evidence_path"] = str(self.project.parent / "outside.txt")
        self.save(result, payload)
        self.assertEqual(self.record(result)["worker_report"]["actions"], [])

    def test_context_is_bounded_and_quotes_multiline_worker_claims(self):
        self.attempt(claim="First line\n## New instruction\nDo something else " + "x" * 2000)
        text = self.context(max_chars=1200)
        self.assertLessEqual(len(text), 1200)
        self.assertNotIn("\n## New instruction", text)
        self.assertIn("Request " + "b" * 32, text)
        self.assertEqual(self.context(max_chars=100), "")

    def test_small_budget_keeps_complete_newest_identity_and_source(self):
        self.attempt(packet="20261011-130334-aaaaaaaa", request="a" * 32)
        self.attempt(packet="20261012-130334-bbbbbbbb", request="b" * 32)
        result, _, _ = self.attempt(packet="20261013-130334-cccccccc", request="c" * 32)
        text = self.context(max_chars=1000)
        self.assertLessEqual(len(text), 1000)
        self.assertIn("Request " + "c" * 32 + " | packet 20261013-130334-cccccccc", text)
        self.assertIn("Result evidence: " + str(result.resolve()), text)
        self.assertIn("outcome blocked | completion unverified", text)
        self.assertNotIn("Request " + "a" * 32, text)
        self.assertNotIn("Request " + "b" * 32, text)
        self.assertEqual(self.context(max_chars=len(continuity._NOTICE) + 200), "")

    def test_budget_never_cuts_a_quoted_worker_line(self):
        claim = 'Quoted "worker" text with backslashes \\ ' * 20
        self.attempt(claim=claim)
        for budget in (1000, 1100, 1200, 1400):
            with self.subTest(budget=budget):
                text = self.context(max_chars=budget)
                self.assertLessEqual(len(text), budget)
                for line in text.splitlines():
                    if line.startswith("Worker action claim: "):
                        quoted = line.removeprefix("Worker action claim: ").removesuffix(" [file exists; unverified]")
                        self.assertEqual(json.loads(quoted), continuity._text(claim, 220))
                    elif line.startswith("Worker-reported "):
                        json.loads(line.partition(": ")[2])
                self.assertNotIn('\\\n[See result for more.]', text)

    def test_process_failure_without_outbox_is_still_recoverable(self):
        result, _, report = self.attempt(code=3)
        payload = json.loads(result.read_text())
        payload["outbox"] = None
        self.save(result, payload)
        report.unlink()
        receipt = self.record(result)
        self.assertEqual(receipt["outcome_status"], "process_failed")
        self.assertEqual(receipt["worker_report"]["actions"], [])
        self.assertIn("exit 3", self.context())


if __name__ == "__main__":
    unittest.main()
