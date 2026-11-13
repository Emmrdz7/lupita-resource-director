from __future__ import annotations

import copy
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from work_control import outbox
from work_control.config import ConfigError


class MasterOutboxTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parents[1])
        self.addCleanup(temporary.cleanup)
        self.area = Path(temporary.name).resolve()
        self.root = self.area / "project"
        self.path = self.root / ".ai-control" / "outbox" / "fixture.json"
        self.path.parent.mkdir(parents=True)
        self.now = self.root / "NOW.md"
        self.handoff = self.root / "HANDOFF.md"
        self.now.write_text("Existing objective and authorization", encoding="utf-8")
        self.handoff.write_text("Existing actionable continuation", encoding="utf-8")
        self.original_memory = (self.now.read_bytes(), self.handoff.read_bytes())
        root_patch = patch.object(outbox, "project_root", return_value=self.root)
        root_patch.start()
        self.addCleanup(root_patch.stop)
        checkpoint_patch = patch.object(outbox, "checkpoint", return_value=self.now)
        self.checkpoint = checkpoint_patch.start()
        self.addCleanup(checkpoint_patch.stop)
        handoff_patch = patch.object(outbox, "update_handoff", return_value=self.handoff)
        self.update_handoff = handoff_patch.start()
        self.addCleanup(handoff_patch.stop)
        self.payload = {
            "packet_id": "fixture", "summary": "Read task packet and prepared handoff JSON for Master",
            "next_step": "Master: execute Git continuation in lupita/docs/MASTER-CLI-HANDOFF.md",
            "blockers": "None", "evidence": "Read packet file; inspected docs/MASTER-CLI-HANDOFF.md",
            "completed": "Packet read and handoff prepared", "result": "Handoff JSON written",
            "remaining": "Git continuation execution by Master", "next_action": "Master execute Git continuation",
        }

    def write_payload(self, execution=None):
        payload = copy.deepcopy(self.payload)
        if execution is not None:
            payload["task_execution"] = execution
        self.path.write_text(json.dumps(payload), encoding="utf-8")
        return self.path.read_bytes()

    def consume(self, **kwargs):
        return outbox.consume_outbox("lupita", packet_id="fixture", outbox_path=self.path, **kwargs)

    def assert_memory_preserved(self, original_outbox):
        self.checkpoint.assert_not_called()
        self.update_handoff.assert_not_called()
        self.assertEqual((self.now.read_bytes(), self.handoff.read_bytes()), self.original_memory)
        self.assertEqual(self.path.read_bytes(), original_outbox)
        self.assertFalse((self.path.parent / "processed").exists())

    def performed(self, evidence):
        return {"status": "performed", "actions": [{"description": "Ran a targeted source check",
                "evidence_path": str(evidence)}], "blocker": ""}

    def test_actual_handoff_only_response_cannot_overwrite_master_memory(self):
        original = self.write_payload()
        with self.assertRaisesRegex(ConfigError, "requires task_execution"):
            self.consume(require_execution=True)
        self.assert_memory_preserved(original)

    def test_packet_and_outbox_metadata_cannot_count_as_execution(self):
        packet = self.root / ".ai-control" / "packets" / "fixture.md"
        packet.parent.mkdir()
        packet.write_text("Task packet", encoding="utf-8")
        older = self.path.parent / "older.json"
        older.write_text("{}", encoding="utf-8")
        for evidence in (self.path, packet, older):
            with self.subTest(evidence=evidence):
                original = self.write_payload(self.performed(evidence))
                with self.assertRaises(ConfigError):
                    self.consume(require_execution=True)
                self.assert_memory_preserved(original)

    def test_path_escape_missing_file_and_directory_are_rejected(self):
        outside = self.area / "outside.txt"
        outside.write_text("Outside evidence", encoding="utf-8")
        for evidence in (outside, "../outside.txt", "missing.txt", self.root):
            with self.subTest(evidence=evidence):
                original = self.write_payload(self.performed(evidence))
                with self.assertRaises(ConfigError):
                    self.consume(require_execution=True)
                self.assert_memory_preserved(original)

    def test_symlink_escape_and_alias_to_packet_are_rejected(self):
        outside = self.area / "outside.txt"
        outside.write_text("Outside", encoding="utf-8")
        packet = self.root / ".ai-control" / "packets" / "fixture.md"
        packet.parent.mkdir()
        packet.write_text("Packet", encoding="utf-8")
        for index, target in enumerate((outside, packet)):
            alias = self.root / f"alias-{index}.txt"
            try:
                alias.symlink_to(target)
            except OSError as exc:
                self.skipTest(f"Local symlinks unavailable: {exc.winerror if hasattr(exc, 'winerror') else exc.errno}")
            original = self.write_payload(self.performed(alias))
            with self.assertRaises(ConfigError):
                self.consume(require_execution=True)
            self.assert_memory_preserved(original)

    def test_resolved_alias_escape_and_packet_metadata_are_rejected(self):
        outside = self.area / "outside.txt"
        outside.write_text("Outside", encoding="utf-8")
        packet = self.root / ".ai-control" / "packets" / "fixture.md"
        packet.parent.mkdir()
        packet.write_text("Packet", encoding="utf-8")
        alias = self.root / "alias.txt"
        alias.write_text("Simulated link for systems without symlink permission", encoding="utf-8")
        resolve = Path.resolve
        for target in (outside, packet):
            with self.subTest(target=target):
                original = self.write_payload(self.performed(alias))
                def resolve_alias(candidate, *args, **kwargs):
                    return target if candidate == alias else resolve(candidate, *args, **kwargs)
                with patch.object(Path, "resolve", autospec=True, side_effect=resolve_alias):
                    with self.assertRaises(ConfigError):
                        self.consume(require_execution=True)
                self.assert_memory_preserved(original)

    def test_valid_command_evidence_needs_no_code_change_and_is_still_unverified(self):
        evidence = self.root / "checks" / "source-review.txt"
        evidence.parent.mkdir()
        evidence.write_text("Targeted source review: inspected two source files; no changes needed", encoding="utf-8")
        original = self.write_payload(self.performed("checks/source-review.txt"))
        result = self.consume(require_execution=True)
        self.assertEqual(result["status"], "imported")
        self.assertEqual(result["task_execution"]["status"], "performed")
        self.assertEqual(result["task_execution"]["actions"][0]["evidence_path"], str(evidence))
        self.assertFalse(result["evidence_checks"]["independently_verified"])
        self.checkpoint.assert_called_once()
        self.update_handoff.assert_called_once()
        self.assertFalse(self.path.exists())
        self.assertEqual(Path(result["archived_path"]).read_bytes(), original)

    def test_blocked_and_not_performed_preserve_memory_and_evidence(self):
        for status, blocker in (("blocked", "Login prompt requires owner action"), ("not_performed", "")):
            with self.subTest(status=status):
                original = self.write_payload({"status": status, "actions": [], "blocker": blocker})
                result = self.consume(require_execution=True)
                self.assertEqual(result["status"], status)
                self.assertEqual(result["task_execution"]["blocker"], blocker)
                self.assertEqual(result["outbox_path"], str(self.path))
                self.assert_memory_preserved(original)

    def test_execution_schema_is_typed_bounded_and_requires_blocker_or_actions(self):
        valid_action = {"description": "Review", "evidence_path": "NOW.md"}
        cases = [
            {}, {"status": "done", "actions": [], "blocker": ""},
            {"status": "performed", "actions": [], "blocker": ""},
            {"status": "blocked", "actions": [], "blocker": " "},
            {"status": "blocked", "actions": [], "blocker": 2},
            {"status": "not_performed", "actions": "none", "blocker": ""},
            {"status": "performed", "actions": [valid_action] * 17, "blocker": ""},
            {"status": "performed", "actions": [{**valid_action, "description": "x" * 1001}], "blocker": ""},
            {"status": "performed", "actions": [{**valid_action, "evidence_path": "x" * 2049}], "blocker": ""},
            {"status": "performed", "actions": [{**valid_action, "description": 2}], "blocker": ""},
            {"status": "blocked", "actions": [], "blocker": "x" * 2001},
        ]
        for execution in cases:
            with self.subTest(execution=execution):
                original = self.write_payload(execution)
                with self.assertRaises(ConfigError):
                    self.consume(require_execution=True)
                self.assert_memory_preserved(original)

    def test_legacy_consumer_still_imports_existing_contract(self):
        original = self.write_payload()
        result = self.consume()
        self.assertEqual(result["status"], "imported")
        self.assertNotIn("task_execution", result)
        self.checkpoint.assert_called_once()
        self.update_handoff.assert_called_once()
        self.assertEqual(Path(result["archived_path"]).read_bytes(), original)


if __name__ == "__main__":
    unittest.main()
