"""The Master journal is durable, correlated and safe for concurrent layers."""
from __future__ import annotations

import os
import sys
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from work_control.master_telemetry import active_correlation, initialize, pool_snapshot, recent, write_event


class MasterTelemetryTest(unittest.TestCase):
    def setUp(self):
        workspace = Path(__file__).resolve().parents[1]
        self.temporary = tempfile.TemporaryDirectory(dir=workspace)
        if not Path(self.temporary.name).resolve().is_relative_to(workspace):
            raise RuntimeError("test_directory_outside_workspace")
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name) / "private" / "telemetry"
        self.environment = patch.dict(os.environ, {"AI_CONTROL_MASTER_AUDIT_ROOT": str(self.root)})
        self.environment.start()
        self.addCleanup(self.environment.stop)
        initialize()

    def test_many_layers_share_one_ordered_correlation_and_survive_reopen(self):
        request = "8a643fc8f9d94869aa96195612aae05f"
        jobs = [(layer, index) for layer in ("master", "pool", "jev", "programmatic", "worker", "bridge", "obsidian")
                for index in range(3)]

        def send(entry):
            layer, index = entry
            return write_event(layer, "step", correlation_id=request, attempt_count=index,
                               status="observed")

        with ThreadPoolExecutor(max_workers=7) as executor:
            ids = list(executor.map(send, jobs))
        self.assertEqual(len(ids), len(set(ids)))
        rows = recent(limit=100)
        self.assertEqual(len(rows), len(jobs))
        self.assertEqual({row["correlation_id"] for row in rows}, {request})
        self.assertEqual([row["seq"] for row in rows], sorted(ids, reverse=True))
        self.assertEqual(len(recent(layer="jev")), 3)
        self.assertEqual(len(recent(layer="bridge")), 3)
        self.assertEqual(len(recent(limit=100, correlation_id=request)), len(jobs))
        self.assertEqual(recent(correlation_id="other"), [])
        self.assertTrue((self.root / "master-events.sqlite").is_file())

    def test_rejects_prompt_answer_secret_and_path_fields_before_write(self):
        for fields in ({"prompt": "private client discussion"},
                       {"answer": "private response"},
                       {"status": "Bearer secret-token"},
                       {"source": "C:/Users/private/file.txt"}):
            with self.subTest(fields=fields), self.assertRaises(ValueError):
                write_event("bridge", "unsafe", **fields)
        self.assertEqual(recent(), [])

    def test_pool_snapshot_records_each_pool_and_real_windows_without_raw_metadata(self):
        usage = {"pools": {
            "openai_enterprise": {"status": "yellow", "remaining_percent": 68.0,
                "quota_windows": [{"kind": "weekly", "window_minutes": 10080,
                                   "remaining_percent": 68.0}],
                "account_email": "never-log@example.com"},
            "antigravity": {"status": "green", "remaining_percent": 90.0},
        }}
        self.assertEqual(pool_snapshot(usage, source="test", correlation_id="request1"), 2)
        rows = recent(layer="pool")
        self.assertEqual(len(rows), 3)
        self.assertEqual({row["correlation_id"] for row in rows}, {"request1"})
        self.assertEqual(len([row for row in rows if row["event"] == "window_observed"]), 1)
        self.assertNotIn("never-log@example.com", (self.root / "master-events.sqlite").read_bytes().decode("latin1"))

    def test_queue_correlation_is_stable_without_logging_arbitrary_job_text(self):
        with patch.dict(os.environ, {"AI_CONTROL_QUEUE_JOB_ID": "Unexpected job name with spaces"}):
            first = active_correlation()
            self.assertEqual(first, active_correlation())
            self.assertTrue(first.startswith("sha256-"))
            write_event("queue", "job_running", correlation_id=first, job_id=first)
        self.assertEqual(recent(correlation_id=first)[0]["layer"], "queue")

    def test_obsidian_read_logs_health_without_context(self):
        from work_control.master_memory import MasterMemory

        class Transport:
            def request(self, operation, **fields):
                self.operation = operation
                return {"available": True, "category": "ready", "context": "PRIVATE CONTEXT",
                        "revisions": {"state": "a" * 64}}

        memory = object.__new__(MasterMemory)
        memory.root = self.root.parent / "memory"
        memory.settings = {"context_chars": 4000}
        memory.revisions = {}
        memory.configured = True
        memory.transport = Transport()
        output = memory.retrieve()
        self.assertTrue(output["available"])
        events = recent(layer="obsidian")
        self.assertEqual(events[0]["details"]["operation"], "retrieve")
        self.assertTrue(events[0]["details"]["available"])
        self.assertNotIn("PRIVATE CONTEXT", (self.root / "master-events.sqlite").read_bytes().decode("latin1"))

    def test_bridge_request_logs_advisor_and_verified_result_without_prompt_or_answer(self):
        from work_control.master_bridge import MasterBridge

        identifier = "ce9516698cf44508af4424134c813191"

        class Broker:
            worker = None

            def submit(self, *args, **kwargs):
                return {"id": identifier}

            def run(self, request_id):
                return {"id": request_id, "status": "completed", "answer": "PRIVATE ANSWER",
                        "evidence": {"verified": True, "send_verified": True}}

        bridge = object.__new__(MasterBridge)
        bridge.call_lock = threading.RLock()
        bridge.broker = Broker()
        bridge.worker = None
        bridge.courier_defaults = (None, None, None)
        bridge._observe_send = lambda result: None
        output = bridge.ask("deepseek", "PRIVATE PROMPT", request_id=identifier)
        self.assertEqual(output["answer"], "PRIVATE ANSWER")
        events = recent(layer="bridge")
        self.assertEqual({event["event"] for event in events}, {"request_registered", "run_finished"})
        self.assertEqual({event["correlation_id"] for event in events}, {identifier})
        raw = (self.root / "master-events.sqlite").read_bytes().decode("latin1")
        self.assertNotIn("PRIVATE PROMPT", raw)
        self.assertNotIn("PRIVATE ANSWER", raw)


if __name__ == "__main__":
    unittest.main()
