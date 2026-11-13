"""The offline incident gate must stop both inference and tool execution."""
import contextlib
import importlib.util
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch


SOURCE = Path(__file__).resolve().parents[1] / "scripts/incident_guard.py"
SPEC = importlib.util.spec_from_file_location("local_incident_guard_test", SOURCE)
guard = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(guard)


class IncidentGuardTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.marker = Path(self.temp.name) / "incident.json"

    def write(self, value):
        self.marker.write_text(json.dumps(value), encoding="utf-8")

    def assert_blocked(self):
        tool = guard.evaluate(self.marker, "pre-tool")
        invocation = guard.evaluate(self.marker, "pre-invocation")
        self.assertEqual(tool["decision"], "deny")
        self.assertEqual(invocation["terminationBehavior"], "terminate")
        self.assertEqual(len(invocation["injectSteps"]), 1)
        self.assertEqual(set(invocation["injectSteps"][0]), {"errorMessage"})
        return tool, invocation

    def test_missing_marker_allows_without_creating_any_file(self):
        self.assertEqual(guard.evaluate(self.marker, "pre-tool"), {"decision": "allow"})
        self.assertEqual(guard.evaluate(self.marker, "pre-invocation"), {})
        self.assertFalse(self.marker.exists())

    def test_explicit_stop_blocks_tools_and_terminates_before_inference(self):
        self.write({"schema": 1, "emergency_stop": True})
        tool, _ = self.assert_blocked()
        self.assertEqual(tool["reason"], guard.STOP_REASON)

    def test_explicit_resume_allows_without_modifying_marker(self):
        self.write({"schema": 1, "emergency_stop": False})
        before = self.marker.read_bytes()
        self.assertEqual(guard.evaluate(self.marker, "pre-tool"), {"decision": "allow"})
        self.assertEqual(guard.evaluate(self.marker, "pre-invocation"), {})
        self.assertEqual(self.marker.read_bytes(), before)

    def test_malformed_or_non_object_marker_fails_closed(self):
        for raw in (b"{broken", b"[]", b"null", b"\xff\xfe"):
            with self.subTest(raw=raw):
                self.marker.write_bytes(raw)
                self.assert_blocked()

    def test_schema_and_boolean_must_have_exact_types(self):
        values = ({"schema": 2, "emergency_stop": False},
                  {"schema": True, "emergency_stop": False},
                  {"schema": 1},
                  {"schema": 1, "emergency_stop": 0},
                  {"schema": 1, "emergency_stop": "false"})
        for value in values:
            with self.subTest(value=value):
                self.write(value)
                self.assert_blocked()

    def test_unreadable_marker_fails_closed_without_leaking_error(self):
        with patch.object(Path, "open", side_effect=PermissionError("PRIVATE TOKEN MUST NOT LEAK")):
            results = self.assert_blocked()
        self.assertNotIn("PRIVATE", json.dumps(results))

    def test_oversized_marker_fails_closed(self):
        self.marker.write_bytes(b" " * (guard.MAX_MARKER_BYTES + 1))
        self.assert_blocked()

    def test_relative_marker_is_not_authoritative(self):
        self.assertEqual(guard.evaluate("relative.json", "pre-tool")["decision"], "deny")
        self.assertEqual(guard.evaluate("relative.json", "pre-invocation")["terminationBehavior"], "terminate")

    def test_cli_prints_only_documented_decision_and_no_marker_data(self):
        self.write({"schema": 1, "emergency_stop": True, "private": "DO_NOT_PRINT"})
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            code = guard.main(["--marker", str(self.marker), "--event", "pre-tool"])
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(output.getvalue())["decision"], "deny")
        self.assertNotIn("DO_NOT_PRINT", output.getvalue())

    def test_unknown_event_is_rejected_instead_of_allowing(self):
        with self.assertRaises(ValueError):
            guard.evaluate(self.marker, "unknown")


if __name__ == "__main__":
    unittest.main()
