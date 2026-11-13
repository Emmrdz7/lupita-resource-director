"""Resume TCNA's own saved native session without accepting another workspace."""
import hashlib
from contextlib import closing
import importlib.util
import io
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch


RUNTIME = Path(__file__).resolve().parents[1] / "templates/project-cli-kit/chat/session-runtime"


def load_module(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class LaunchIntercepted(Exception):
    """Stop before creating a process, thread or replacement session record."""


@unittest.skipUnless(os.name == "nt", "The installed AGY session launcher targets Windows")
class ProjectSessionResumeTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name).resolve()
        self.home = self.base / "home"
        self.workspace = self.base / "TCNA Workspace"
        self.workspace.mkdir()
        self.control = self.base / "control"
        self.runtime = self.control / "runtime/remote-sessions/tcna"
        self.runtime.mkdir(parents=True)
        self.conversation = "12345678-1234-4234-9234-123456789abc"
        self.remote = "87654321-4321-4321-8321-cba987654321"
        self.pid = 2468
        self.token = "a" * 32
        self.log = self.runtime / ("20261102T180000-" + self.token + ".log")
        self.record = {
            "conversation_binding": "native_fresh_log",
            "conversation_id": self.conversation,
            "session_token": self.token,
            "pid": self.pid,
            "log_file": str(self.log),
            "started_utc": "2026-11-02T18:00:10+00:00",
        }
        self.database = self.home / ".gemini/antigravity-cli/conversation_summaries.db"
        self.database.parent.mkdir(parents=True)
        with closing(sqlite3.connect(self.database)) as connection, connection:
            connection.execute("CREATE TABLE conversation_summaries (conversation_id TEXT, workspace_uris TEXT, killed INTEGER)")
            connection.execute("INSERT INTO conversation_summaries VALUES (?, '', 0)", (self.conversation,))
        self.saved = self.database.parent / "conversations" / (self.conversation + ".db")
        self.saved.parent.mkdir()
        with closing(sqlite3.connect(self.saved)) as connection, connection:
            connection.execute("CREATE TABLE steps (number INTEGER)")
            connection.executemany("INSERT INTO steps VALUES (?)", ((i,) for i in range(4385)))
        self.log.write_text(self.native_log(), encoding="utf-8")
        registry = load_module("resume_fixture_registry", RUNTIME / "remote_registry.py")
        registry.PROJECTS = frozenset({"tcna"})
        stderr = load_module("resume_fixture_filter", RUNTIME / "stderr_filter.py")
        with patch.dict(sys.modules, {"remote_registry": registry, "stderr_filter": stderr}):
            self.launcher = load_module("resume_fixture_launcher", RUNTIME / "session_launcher.py")
        self.home_patch = patch.object(Path, "home", return_value=self.home)
        self.home_patch.start()
        self.addCleanup(self.home_patch.stop)

    def native_log(self, workspace=None, conversation=None, pid=None):
        prefix = "I1102 18:00:00.000000 123 "
        return "\n".join((
            prefix + f"server.go:1] Starting language server process with pid {pid or self.pid}",
            prefix + f"server.go:2] Creating CLI server backend: product=antigravity workspaceDirs=[{workspace or self.workspace}] appDataDir=fixture",
            prefix + f"conversation_manager.go:3] Created conversation {conversation or self.conversation}",
            prefix + f"remote_control_v2.go:4] [remote-control-{self.remote}-v2] Connection status: Connected",
            "",
        ))

    def verify_native(self, record=None, workspace=None):
        return self.launcher.verify_registered_fresh_conversation(
            self.conversation, workspace or self.workspace, self.runtime,
            self.record if record is None else record)

    def set_summary(self, workspace_uris="", killed=0):
        with closing(sqlite3.connect(self.database)) as connection, connection:
            connection.execute("UPDATE conversation_summaries SET workspace_uris=?, killed=?", (workspace_uris, killed))

    def test_registered_blank_summary_preserves_4385_saved_steps_and_native_evidence(self):
        paths = (self.database, self.saved, self.log)
        before = {path: hashlib.sha256(path.read_bytes()).hexdigest() for path in paths}
        self.assertIsNone(self.verify_native())
        self.assertEqual(before, {path: hashlib.sha256(path.read_bytes()).hexdigest() for path in paths})
        with closing(sqlite3.connect(self.saved)) as connection:
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM steps").fetchone()[0], 4385)
        # This is not a blanket relaxation of ordinary explicit conversation checks.
        with self.assertRaises(ValueError):
            self.launcher.verify_conversation(self.conversation, self.workspace)

    def test_native_binding_rejects_foreign_workspace_conversation_and_process(self):
        cases = (
            {"workspace": self.base / "RPM Workspace"},
            {"conversation": "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"},
            {"pid": self.pid + 1},
        )
        for case in cases:
            with self.subTest(case=case):
                self.log.write_text(self.native_log(**case), encoding="utf-8")
                with self.assertRaises(ValueError):
                    self.verify_native()
        self.log.write_text(self.native_log(), encoding="utf-8")
        with self.assertRaises(ValueError):
            self.verify_native(workspace=self.base / "Other Project")

    def test_registered_identity_time_and_log_scope_are_required(self):
        for change in (
            {"conversation_binding": "workspace_database"},
            {"conversation_id": "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"},
            {"session_token": "b" * 32},
            {"pid": True},
            {"started_utc": "2026-11-02T18:02:00+00:00"},
            {"started_utc": "2026-11-02T18:00:10"},
            {"log_file": str(self.base / self.log.name)},
        ):
            with self.subTest(change=change), self.assertRaises(ValueError):
                self.verify_native({**self.record, **change})

    def test_native_exception_refuses_dead_missing_or_nonempty_summary(self):
        for uris, killed in (("", 1), ("[]", 0), (json.dumps([self.workspace.as_uri()]), 0)):
            with self.subTest(uris=uris, killed=killed):
                self.set_summary(uris, killed)
                with self.assertRaises(ValueError):
                    self.verify_native()
        self.set_summary()
        self.saved.unlink()
        with self.assertRaises(ValueError):
            self.verify_native()

    def test_fresh_registration_requires_complete_matching_native_evidence(self):
        monitor = self.launcher.ConnectionMonitor(self.pid, str(self.workspace))
        state = monitor.poll(self.log)
        self.assertEqual(self.launcher.verify_fresh_conversation(
            self.conversation, self.workspace, monitor, state, self.log, self.pid), "native_fresh_log")
        self.log.write_text(self.native_log() + self.native_log(workspace=self.base / "RPM"), encoding="utf-8")
        contaminated = self.launcher.ConnectionMonitor(self.pid, str(self.workspace))
        state = contaminated.poll(self.log)
        with self.assertRaises(ValueError):
            self.launcher.verify_fresh_conversation(
                self.conversation, self.workspace, contaminated, state, self.log, self.pid)

    def test_default_launch_reuses_own_registered_conversation_without_new_session(self):
        registry = self.control / "runtime/remote-control.json"
        registry.write_text(json.dumps({"sessions": {"tcna": self.record,
            "rpminc": {"conversation_id": "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"}}}), encoding="utf-8")
        original = registry.read_bytes()
        args = SimpleNamespace(project="tcna", conversation="", control_root=self.control)
        with patch.object(self.launcher.shutil, "which", return_value="fixture-agy.exe"), \
                patch.object(self.launcher.subprocess, "Popen", side_effect=LaunchIntercepted) as popen, \
                patch.object(self.launcher, "update_session") as update:
            with self.assertRaises(LaunchIntercepted):
                self.launcher.run(args, self.workspace, self.runtime)
            command = popen.call_args.args[0]
            self.assertEqual(command[command.index("--conversation") + 1], self.conversation)
            self.assertEqual(popen.call_args.kwargs["cwd"], self.workspace)
            update.assert_not_called()
        self.assertEqual(registry.read_bytes(), original)

    def test_explicit_blank_summary_cannot_borrow_registered_exception(self):
        args = SimpleNamespace(project="tcna", conversation=self.conversation, control_root=self.control)
        with patch.object(self.launcher.subprocess, "Popen") as popen:
            with self.assertRaises(ValueError):
                self.launcher.run(args, self.workspace, self.runtime)
            popen.assert_not_called()

    def test_explicit_exact_uuid_uses_own_native_proof_without_changing_history(self):
        registry = self.control / 'runtime/remote-control.json'
        registry.write_text(json.dumps({'sessions': {'tcna': self.record}}), encoding='utf-8')
        original = {path: path.read_bytes() for path in (registry, self.database, self.saved, self.log)}
        args = SimpleNamespace(project='tcna', conversation=self.conversation, control_root=self.control)
        with patch.object(self.launcher.shutil, 'which', return_value='fixture-agy.exe'), \
             patch.object(self.launcher.subprocess, 'Popen', side_effect=LaunchIntercepted) as popen, \
             patch.object(self.launcher, 'update_session') as update:
            with self.assertRaises(LaunchIntercepted):
                self.launcher.run(args, self.workspace, self.runtime)
            command = popen.call_args.args[0]
            self.assertEqual(command[command.index('--conversation') + 1], self.conversation)
            update.assert_not_called()
        self.assertEqual(original, {path: path.read_bytes() for path in original})

    def test_explicit_uuid_never_borrows_other_project_or_different_conversation_proof(self):
        registry = self.control / 'runtime/remote-control.json'
        args = SimpleNamespace(project='tcna', conversation=self.conversation, control_root=self.control)
        for sessions in ({'rpminc': self.record}, {'tcna': {**self.record,
                'conversation_id': 'aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa'}}):
            with self.subTest(sessions=list(sessions)):
                registry.write_text(json.dumps({'sessions': sessions}), encoding='utf-8')
                with patch.object(self.launcher.subprocess, 'Popen') as popen:
                    with self.assertRaises(ValueError):
                        self.launcher.run(args, self.workspace, self.runtime)
                    popen.assert_not_called()

    def test_ordinary_workspace_summary_resumes_only_matching_project(self):
        self.set_summary(json.dumps([self.workspace.as_uri()]))
        self.assertIsNone(self.launcher.verify_conversation(self.conversation, self.workspace))
        with self.assertRaises(ValueError):
            self.launcher.verify_conversation(self.conversation, self.base / "RPM Workspace")

    def test_invalid_workspace_metadata_is_a_controlled_validation_error(self):
        own_uri = self.workspace.as_uri()
        invalid = (None, "", "[", "null", "42", "false", "{}",
                   json.dumps(own_uri), json.dumps([None]),
                   json.dumps([own_uri, None]), json.dumps([own_uri, 12]),
                   json.dumps([own_uri, {}]))
        for value in invalid:
            with self.subTest(value=value):
                self.set_summary(value)
                with self.assertRaises(ValueError) as error:
                    self.launcher.verify_conversation(self.conversation, self.workspace)
                self.assertNotIsInstance(error.exception, json.JSONDecodeError)

    def test_native_proof_cannot_override_nonempty_or_null_workspace_metadata(self):
        registry = self.control / "runtime/remote-control.json"
        registry.write_text(json.dumps({"sessions": {"tcna": self.record}}), encoding="utf-8")
        args = SimpleNamespace(project="tcna", conversation="", control_root=self.control)
        for value in (None, "[", "null", "{}", "[]",
                      json.dumps([(self.base / "RPM Workspace").as_uri()])):
            with self.subTest(value=value):
                self.set_summary(value)
                with patch.object(self.launcher.subprocess, "Popen") as popen:
                    with self.assertRaises(ValueError):
                        self.launcher.run(args, self.workspace, self.runtime)
                    popen.assert_not_called()

    def test_retained_proof_can_survive_missing_latest_session_log(self):
        record = {**self.record, "session_token": "b" * 32, "pid": self.pid + 1,
                  "log_file": str(self.runtime / ("20261103T180000-" + "b" * 32 + ".log")),
                  "started_utc": "2026-11-03T18:00:10+00:00",
                  "conversation_proof": dict(self.record)}
        self.assertFalse(Path(record["log_file"]).exists())
        original = json.dumps(record, sort_keys=True)
        self.assertIsNone(self.verify_native(record))
        self.assertEqual(json.dumps(record, sort_keys=True), original)
        with self.assertRaises(ValueError):
            self.verify_native(record, workspace=self.base / "RPM Workspace")

    def test_retained_proof_must_match_outer_conversation_and_cannot_fallback(self):
        foreign = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
        invalid = (
            {**self.record, "conversation_proof": {**self.record, "conversation_id": foreign}},
            {**self.record, "conversation_id": foreign, "conversation_proof": dict(self.record)},
            *({**self.record, "conversation_proof": value} for value in (None, {}, [], "invalid")),
        )
        for record in invalid:
            with self.subTest(record=record), self.assertRaises(ValueError):
                self.verify_native(record)

    def test_missing_native_proof_log_does_not_scan_other_logs_or_launch(self):
        registry = self.control / "runtime/remote-control.json"
        registry.write_text(json.dumps({"sessions": {"tcna": self.record}}), encoding="utf-8")
        # Another log with the same content must not replace the specifically bound evidence.
        (self.runtime / "unbound.log").write_bytes(self.log.read_bytes())
        self.log.unlink()
        args = SimpleNamespace(project="tcna", conversation="", control_root=self.control)
        before = registry.read_bytes()
        with patch.object(self.launcher.subprocess, "Popen") as popen:
            with self.assertRaises(ValueError):
                self.launcher.run(args, self.workspace, self.runtime)
            popen.assert_not_called()
        self.assertEqual(registry.read_bytes(), before)

    def test_two_failed_child_starts_preserve_verified_proof_and_all_saved_steps(self):
        registry = self.control / "runtime/remote-control.json"
        peer = {"conversation_id": "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa", "marker": "untouched"}
        registry.write_text(json.dumps({"sessions": {"tcna": self.record, "rpminc": peer}}), encoding="utf-8")
        paths = (self.database, self.saved, self.log)
        before = {path: hashlib.sha256(path.read_bytes()).hexdigest() for path in paths}
        args = SimpleNamespace(project="tcna", conversation="", control_root=self.control)
        for index in (1, 2):
            with open(os.devnull, "rb") as stderr:
                child = SimpleNamespace(pid=self.pid + index, stderr=stderr, wait=lambda **kwargs: 3)
                with patch.object(self.launcher.shutil, "which", return_value="fixture-agy.exe"), \
                        patch.object(self.launcher.subprocess, "Popen", return_value=child) as popen, \
                        patch.object(self.launcher.signal, "signal"):
                    self.assertEqual(self.launcher.run(args, self.workspace, self.runtime), 3)
                command = popen.call_args.args[0]
                self.assertEqual(command[command.index("--conversation") + 1], self.conversation)
                self.assertEqual(popen.call_args.kwargs["cwd"], self.workspace)
            saved_registry = json.loads(registry.read_text(encoding="utf-8"))
            row = saved_registry["sessions"]["tcna"]
            self.assertEqual(row["conversation_id"], self.conversation)
            self.assertEqual(row["pid"], self.pid + index)
            self.assertEqual(row["exit_code"], 3)
            self.assertEqual(row["connection_status"], "stopped")
            self.assertFalse(Path(row["log_file"]).exists())
            self.assertEqual(row["conversation_proof"], self.record)
            self.assertEqual(saved_registry["sessions"]["rpminc"], peer)
            self.assertIsNone(self.verify_native(row))
        self.assertEqual(before, {path: hashlib.sha256(path.read_bytes()).hexdigest() for path in paths})
        with closing(sqlite3.connect(self.saved)) as connection:
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM steps").fetchone()[0], 4385)

    def test_exported_main_reports_missing_proof_without_traceback_or_new_session(self):
        registry = self.control / "runtime/remote-control.json"
        registry.write_text(json.dumps({"sessions": {"tcna": self.record}}), encoding="utf-8")
        self.log.unlink()
        stderr = io.StringIO()
        argv = ["project_launcher.py", "--project", "tcna", "--control-root", str(self.control)]
        with patch.object(self.launcher, "ROOTS", {"tcna": self.workspace}), \
                patch.object(sys, "argv", argv), patch.object(sys, "stderr", stderr), \
                patch.object(self.launcher.subprocess, "Popen") as popen:
            self.assertEqual(self.launcher.main(), 2)
            popen.assert_not_called()
        self.assertTrue(stderr.getvalue().strip())
        self.assertNotIn("Traceback", stderr.getvalue())


if __name__ == "__main__":
    unittest.main()
