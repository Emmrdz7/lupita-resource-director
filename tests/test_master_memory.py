from __future__ import annotations

import hashlib
import json
import shutil
import sys
import unittest
import uuid
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from work_control import master_memory as memory
from work_control.master_panel import _obsidian_identity


def response(data=None, error=""):
    return SimpleNamespace(is_error=bool(error), content=[SimpleNamespace(text=error)], structured_content=data)


class Client:
    def __init__(self, replies):
        self.replies, self.calls = list(replies), []

    async def call_tool(self, tool, arguments):
        self.calls.append((tool, arguments))
        return self.replies.pop(0)


class Transport:
    def __init__(self, replies):
        self.replies, self.calls = list(replies), []

    def request(self, operation, **fields):
        self.calls.append((operation, fields))
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply


class MasterMemoryTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(__file__).resolve().parents[1] / ("memory-test-" + uuid.uuid4().hex)
        self.root.mkdir()
        self.addCleanup(shutil.rmtree, self.root, True)
        self.settings = {
            "enabled": True, "projects": {"lupita": "lupita"},
            "python": str(self.root / "python.exe"), "server": str(self.root / "server.py"),
            "vault": str(self.root / "Work-Memory"), "timeout_seconds": 6.0, "context_chars": 1400,
        }
        (self.root / "config").mkdir()
        self.write_settings()
        self.payload = {"objective": "Reparar Master", "status": "en curso", "last_progress": "Corrección local verificada", "next_step": "Validar el cierre", "blockers": [], "updated": "2026-10-11"}
        self.args = memory._prepare("checkpoint", self.payload)
        self.ack = hashlib.sha256(memory._canonical("checkpoint", self.args).encode()).hexdigest()

    def write_settings(self):
        (self.root / "config" / "obsidian-bridge.json").write_text(json.dumps(self.settings), encoding="utf-8")

    def execute(self, client, operation="checkpoint", expected="a" * 64):
        return self.run_pure(memory._execute(client, {"operation": operation, "settings": self.settings, "payload": self.payload, "expected_revision": expected}))

    @staticmethod
    def run_pure(coroutine):
        # Fake client coroutines never suspend; no Windows socket event loop.
        try:
            coroutine.send(None)
        except StopIteration as result:
            return result.value
        finally:
            coroutine.close()
        raise AssertionError("unexpected asynchronous I/O")

    def test_private_namespace_is_required_and_panel_hash_matches(self):
        self.assertEqual(memory.settings_hash(self.settings), _obsidian_identity(self.settings))
        self.settings["projects"] = {"lupita": "station"}
        self.write_settings()
        bridge = memory.MasterMemory(self.root, transport=Transport([]))
        self.assertFalse(bridge.configured)
        self.assertEqual(bridge.retrieve()["category"], "invalid_memory_namespace")

    def test_read_is_bounded_scoped_and_marks_verified_health(self):
        client = Client([response({"path": memory.STATE_PATH, "revision": "a" * 64, "content": "x" * 5000})])
        out = self.execute(client, "retrieve")
        self.assertEqual(len(out["context"]), 1400)
        self.assertEqual(client.calls, [("get_memory_fragment", {"path": memory.STATE_PATH, "max_chars": 1400})])
        bridge = memory.MasterMemory(self.root, transport=Transport([out]))
        self.assertTrue(bridge.retrieve()["available"])
        health = json.loads((self.root / "runtime/memory-read-health/lupita.json").read_text())
        self.assertEqual(health["settings_hash"], _obsidian_identity(self.settings))
        self.assertEqual(health["category"], "ready")
        self.assertIn("last_success_at", health)
        self.assertNotIn("context", health)

    def test_failure_does_not_claim_connected_and_preserves_last_success(self):
        good = {"available": True, "category": "ready", "context": "Resumen comprobado", "revisions": {"state": "a" * 64}}
        bridge = memory.MasterMemory(self.root, transport=Transport([good, RuntimeError("private error")]))
        bridge.retrieve()
        first = json.loads((self.root / "runtime/memory-read-health/lupita.json").read_text())
        self.assertFalse(bridge.retrieve()["available"])
        failed = json.loads((self.root / "runtime/memory-read-health/lupita.json").read_text())
        self.assertEqual(failed["category"], "memory_unavailable")
        self.assertEqual(failed["last_success_at"], first["last_success_at"])
        self.assertNotIn("private error", json.dumps(failed))

    def test_missing_read_retains_cas_but_not_ready_health(self):
        client = Client([response(error="Memory file does not exist")])
        out = self.execute(client, "retrieve")
        self.assertFalse(out["available"])
        self.assertEqual(out["revisions"], {"state": "missing"})
        bridge = memory.MasterMemory(self.root, transport=Transport([out]))
        bridge.retrieve()
        self.assertEqual(bridge.revisions["state"], "missing")
        health = json.loads((self.root / "runtime/memory-read-health/lupita.json").read_text())
        self.assertNotIn("last_success_at", health)

    def test_explicit_mcp_permission_errors_do_not_become_summary_rejections(self):
        for error in ('PermissionError: private-vault-path', 'FilePermissionError: private-vault-path',
                      'AccessDenied: private-vault-path', 'Access is denied: private-vault-path',
                      '[WinError 5] private-vault-path', '[Errno 13] Permission denied: private-vault-path'):
            with self.subTest(error=error):
                self.assertEqual(memory._unpack(response(error=error)),
                                 {'ok': False, 'category': 'permission_denied'})

    def test_explicit_mcp_transport_errors_are_metadata_only(self):
        for error in ('ConnectionRefusedError: private-address', 'BrokenPipeError: private-address',
                      'TransportError: private-address', 'TimeoutError: private-address',
                      'EndOfStream', 'connection reset by peer: private-address', 'transport is closed'):
            with self.subTest(error=error):
                self.assertEqual(memory._unpack(response(error=error)),
                                 {'ok': False, 'category': 'transport_unavailable'})

    def test_validation_conflict_and_missing_categories_keep_their_meaning(self):
        for error, category in (
                ('ValueError: summary contains Access denied', 'summary_rejected'),
                ('ValidationError: summary contains PermissionError', 'summary_rejected'),
                ('Summary rejected: ConnectionError is not a valid status', 'summary_rejected'),
                ('Summary exceeds 500 words', 'summary_rejected'),
                ('Revision conflict', 'revision_conflict'),
                ('Memory file does not exist', 'missing')):
            with self.subTest(error=error):
                self.assertEqual(memory._unpack(response(error=error)), {'ok': False, 'category': category})

    def test_permission_failure_after_valid_checkpoint_is_blocked_without_retry(self):
        client = Client([response({'path': memory.STATE_PATH, 'revision': 'a' * 64}),
                         response(error='PermissionError: private-vault-path')])
        out = self.execute(client)
        self.assertEqual(out, {'phase': 'blocked', 'category': 'permission_denied'})
        self.assertEqual(len(client.calls), 2)
        self.assertNotIn('private-vault-path', json.dumps(out))

    def test_cross_project_response_and_concurrent_change_cannot_write(self):
        client = Client([response({"path": "projects/station/STATE.md", "revision": "a" * 64})])
        self.assertEqual(self.execute(client)["category"], "scope_mismatch")
        self.assertEqual(len(client.calls), 1)
        client = Client([response({"path": memory.STATE_PATH, "revision": "b" * 64})])
        self.assertEqual(self.execute(client)["category"], "revision_conflict")
        self.assertEqual(len(client.calls), 1)

    def test_first_project_bootstrap_adopts_only_official_empty_state(self):
        client = Client([
            response(error="Memory file does not exist"), response(error="Revision conflict"),
            response({"path": memory.STATE_PATH, "revision": memory.EMPTY_STATE_REVISION}),
            response({"project": "lupita", "path": memory.STATE_PATH, "revision": self.ack}),
        ])
        self.assertEqual(self.execute(client, expected="missing")["phase"], "delivered")
        self.assertEqual(client.calls[-1][1]["expected_revision"], memory.EMPTY_STATE_REVISION)
        client = Client([response(error="Memory file does not exist"), response(error="Revision conflict"), response({"path": memory.STATE_PATH, "revision": "c" * 64})])
        self.assertEqual(self.execute(client, expected="missing")["category"], "revision_conflict")
        self.assertEqual(len(client.calls), 3)

    def test_lost_ack_retry_recognizes_exact_document_without_new_write(self):
        client = Client([response({"path": memory.STATE_PATH, "revision": self.ack})])
        out = self.execute(client)
        self.assertEqual(out["category"], "already_delivered")
        self.assertEqual(len(client.calls), 1)

    def test_ack_requires_expected_path_project_and_document_revision(self):
        client = Client([response({"path": memory.STATE_PATH, "revision": "a" * 64}), response({"project": "station", "path": memory.STATE_PATH, "revision": self.ack})])
        self.assertEqual(self.execute(client)["phase"], "uncertain")
        self.assertEqual(client.calls[-1][1]["expected_revision"], "a" * 64)

    def test_secrets_and_transcripts_are_rejected_before_transport(self):
        transport = Transport([])
        bridge = memory.MasterMemory(self.root, transport=transport)
        for text in ("api_key=abcdef123456789", "=== TOOL OUTPUT === secret", '"role": "user"', "sk-" + "a" * 25):
            payload = dict(self.payload, last_progress=text)
            self.assertEqual(bridge.checkpoint(**payload, expected_revision="missing")["phase"], "blocked")
        self.assertEqual(transport.calls, [])

    def test_explicit_read_required_and_uncertain_receipt_has_no_summary(self):
        bridge = memory.MasterMemory(self.root, transport=Transport([RuntimeError("unavailable")]))
        self.assertEqual(bridge.checkpoint(**self.payload)["category"], "read_required")
        out = bridge.checkpoint(**self.payload, expected_revision="a" * 64)
        self.assertEqual(out["phase"], "uncertain")
        receipt = json.loads((self.root / "runtime/memory-write-receipts/checkpoint.json").read_text())
        self.assertEqual(receipt["summary_hash"], self.ack)
        self.assertNotIn(self.payload["last_progress"], json.dumps(receipt))

    def test_handoff_is_read_and_written_in_own_document(self):
        client = Client([response(error="Memory file does not exist")])
        out = self.run_pure(memory._execute(client, {"operation": "retrieve", "document": "handoff", "settings": self.settings}))
        self.assertEqual(out["revisions"], {"handoff": "missing"})
        self.assertEqual(client.calls[0][1]["path"], memory.HANDOFF_PATH)
        payload = {"what_was_done": "Corrección comprobada", "result": "Master conserva continuidad", "evidence": ["Pruebas locales"], "remaining": [], "exact_next_action": "Continuar pendientes", "updated": "2026-10-11"}
        revision = hashlib.sha256(memory._canonical("handoff", memory._prepare("handoff", payload)).encode()).hexdigest()
        bridge = memory.MasterMemory(self.root, transport=Transport([out, {"phase": "delivered", "category": "acknowledged", "revision": revision}]))
        bridge.retrieve(document="handoff")
        self.assertEqual(bridge.handoff(**payload)["phase"], "delivered")

    def test_request_receipt_uses_cas_and_only_reserved_knowledge_topic(self):
        payload = {"request_id": "request-001", "exit_code": 2, "evidence_path": str(self.root / "evidence.json")}
        client = Client([response({"path": memory.KNOWLEDGE_PATH, "revision": "a" * 64, "fragments": []}), response({"project": "lupita", "path": memory.KNOWLEDGE_PATH, "topic": "master-request-receipt", "revision": "b" * 64})])
        out = self.run_pure(memory._execute(client, {"operation": "record_request", "settings": self.settings, "payload": payload}))
        self.assertEqual(out["phase"], "delivered")
        self.assertEqual(client.calls[-1][0], "upsert_project_knowledge")
        self.assertEqual(client.calls[-1][1]["expected_revision"], "a" * 64)
        self.assertEqual(client.calls[-1][1]["topic"], "Master request receipt")
        self.assertNotIn("update_project_state", [tool for tool, _ in client.calls])
        self.assertNotIn("create_handoff", [tool for tool, _ in client.calls])
        self.assertIn("Exit code: 2", client.calls[-1][1]["knowledge"])

    def test_request_receipt_lost_ack_retry_and_conflict_preserve_other_content(self):
        payload = {"request_id": "request-001", "exit_code": 2, "evidence_path": str(self.root / "evidence.json")}
        marker = memory._request_receipt(payload)["knowledge"].splitlines()[0]
        client = Client([response({"path": memory.KNOWLEDGE_PATH, "revision": "b" * 64, "fragments": [{"heading": memory.RECEIPT_TOPIC, "content": marker}]})])
        request = {"operation": "record_request", "settings": self.settings, "payload": payload}
        self.assertEqual(self.run_pure(memory._execute(client, request))["category"], "already_delivered")
        self.assertEqual(len(client.calls), 1)
        client = Client([response({"path": memory.KNOWLEDGE_PATH, "revision": "a" * 64}), response(error="Revision conflict")])
        self.assertEqual(self.run_pure(memory._execute(client, request))["category"], "revision_conflict")
        self.assertEqual(len(client.calls), 2)

    def test_request_receipt_missing_bootstraps_only_known_empty_knowledge(self):
        payload = {"request_id": "request-001", "exit_code": 0, "evidence_path": str(self.root / "evidence.json")}
        client = Client([response(error="Memory file does not exist"), response(error="Revision conflict"), response({"path": memory.KNOWLEDGE_PATH, "revision": memory.EMPTY_KNOWLEDGE_REVISION}), response({"project": "lupita", "path": memory.KNOWLEDGE_PATH, "topic": "master-request-receipt", "revision": "b" * 64})])
        self.assertEqual(self.run_pure(memory._execute(client, {"operation": "record_request", "settings": self.settings, "payload": payload}))["phase"], "delivered")
        self.assertEqual(client.calls[-1][1]["expected_revision"], memory.EMPTY_KNOWLEDGE_REVISION)

    def test_record_request_rejects_unscoped_or_secret_metadata(self):
        bridge = memory.MasterMemory(self.root, transport=Transport([]))
        self.assertEqual(bridge.record_request("../station", 0, self.root / "evidence.json")["phase"], "blocked")
        self.assertEqual(bridge.record_request("request-001", 0, "relative.json")["phase"], "blocked")
        self.assertEqual(bridge.transport.calls, [])


if __name__ == "__main__":
    unittest.main()
