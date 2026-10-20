from __future__ import annotations

import io
import hashlib
import json
import os
import shutil
import sys
import unittest
import uuid
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from work_control.master_queue import (
    DirectorProcessResult,
    PersistentJobQueue,
    run_director_process,
)
from work_control import queue_delegate


class MasterQueueTests(unittest.TestCase):
    def setUp(self) -> None:
        self.workspace = (
            Path(__file__).resolve().parents[1] / ("queue-test-" + uuid.uuid4().hex)
        ).resolve()
        self.workspace.mkdir()
        self.addCleanup(shutil.rmtree, self.workspace, True)
        self.director = self.workspace / "director"
        (self.director / "src").mkdir(parents=True)
        self.queue_path = self.workspace / "pending-fixture.json"
        self.locked = False

    def write_jobs(self, jobs: list[dict[str, object]]) -> None:
        self.queue_path.write_text(
            json.dumps({"schema": 1, "jobs": jobs}, ensure_ascii=False),
            encoding="utf-8",
        )

    @staticmethod
    def job(job_id: str, state: str = "pending") -> dict[str, object]:
        return {
            "id": job_id,
            "title": "Fixture " + job_id,
            "task": "Implementa el fixture " + job_id,
            "state": state,
        }

    @contextmanager
    def lock(self):
        self.assertFalse(self.locked)
        self.locked = True
        try:
            yield
        finally:
            self.locked = False

    def queue(self, runner, *, preflight=lambda: None, max_jobs=4) -> PersistentJobQueue:
        return PersistentJobQueue(
            self.queue_path,
            workspace_root=self.workspace,
            director_root=self.director,
            runner=runner,
            preflight=preflight,
            lock_factory=self.lock,
            max_jobs=max_jobs,
            clock=lambda: "2026-10-10T01:00:00+00:00",
        )

    def manifest(self) -> dict[str, object]:
        return json.loads(self.queue_path.read_text(encoding="utf-8"))

    def test_running_is_written_atomically_before_send_and_success_is_returned(self) -> None:
        self.write_jobs([self.job("one")])

        def runner(job, receipt):
            self.assertTrue(self.locked)
            persisted = self.manifest()["jobs"][0]
            self.assertEqual(persisted["state"], "running")
            self.assertEqual(persisted["attempts"], 1)
            self.assertEqual(persisted["verification"], "not_verified")
            self.assertEqual(Path(persisted["receipt_path"]), receipt)
            durable_receipt = json.loads(receipt.read_text(encoding="utf-8"))
            self.assertEqual(durable_receipt["state"], "running")
            return DirectorProcessResult(
                0,
                {"result_dir": str(self.workspace / "evidence" / "one")},
            )

        outcome = self.queue(runner).continue_pending(output=lambda value: None)
        self.assertEqual(outcome.reason, "complete")
        final = self.manifest()["jobs"][0]
        self.assertEqual(final["state"], "returned")
        self.assertEqual(final["exit_code"], 0)
        self.assertEqual(final["verification"], "not_verified")
        self.assertIn("queue_receipt", final["evidence"])
        self.assertNotEqual(final["state"], "verified")

    def test_inherited_running_stops_and_returned_or_completed_are_not_repeated(self) -> None:
        self.write_jobs(
            [self.job("done", "returned"), self.job("uncertain", "running"), self.job("later")]
        )
        runner = Mock()
        outcome = self.queue(runner).continue_pending(output=lambda value: None)
        self.assertEqual(outcome.reason, "inherited_stop")
        runner.assert_not_called()
        self.assertEqual(self.manifest()["jobs"][2]["state"], "pending")

        self.write_jobs([self.job("done", "returned"), self.job("verified-elsewhere", "completed")])
        queue = self.queue(runner)
        outcome = queue.continue_pending(output=lambda value: None)
        self.assertEqual(outcome.reason, "complete")
        runner.assert_not_called()

    def test_failed_job_stops_following_pending_without_retry(self) -> None:
        self.write_jobs([self.job("bad"), self.job("later")])
        calls = []

        def runner(job, receipt):
            calls.append(job["id"])
            return DirectorProcessResult(9, {"result_dir": str(self.workspace / "bad")})

        queue = self.queue(runner)
        outcome = queue.continue_pending(output=lambda value: None)
        self.assertEqual(outcome.reason, "job_failed")
        self.assertEqual(calls, ["bad"])
        jobs = self.manifest()["jobs"]
        self.assertEqual(jobs[0]["state"], "failed")
        self.assertEqual(jobs[1]["state"], "pending")
        second = queue.continue_pending(output=lambda value: None)
        self.assertEqual(second.reason, "inherited_stop")
        self.assertEqual(calls, ["bad"])

    def test_emergency_preflight_and_recursion_guard_do_not_send(self) -> None:
        self.write_jobs([self.job("blocked")])
        runner = Mock()

        def emergency():
            raise RuntimeError("emergency stop fixture")

        outcome = self.queue(runner, preflight=emergency).continue_pending(
            output=lambda value: None
        )
        self.assertEqual(outcome.reason, "preflight_error")
        runner.assert_not_called()
        self.assertEqual(self.manifest()["jobs"][0]["state"], "pending")

        with patch.dict(os.environ, {"AI_CONTROL_AGENT_ACTIVE": "1"}):
            queue = PersistentJobQueue(
                self.queue_path,
                workspace_root=self.workspace,
                director_root=self.director,
                runner=runner,
                lock_factory=self.lock,
            )
            outcome = queue.continue_pending(output=lambda value: None)
        self.assertEqual(outcome.reason, "preflight_error")
        runner.assert_not_called()
        self.assertEqual(self.manifest()["jobs"][0]["state"], "pending")

    def test_keyboard_interrupt_is_durable_uncertain_and_not_retried(self) -> None:
        self.write_jobs([self.job("ctrl-c"), self.job("later")])

        def interrupt(job, receipt):
            raise KeyboardInterrupt

        queue = self.queue(interrupt)
        outcome = queue.continue_pending(output=lambda value: None)
        self.assertEqual(outcome.reason, "interrupted")
        jobs = self.manifest()["jobs"]
        self.assertEqual(jobs[0]["state"], "interrupted")
        self.assertTrue(jobs[0]["uncertain"])
        self.assertEqual(jobs[0]["exit_code"], 130)
        self.assertEqual(jobs[1]["state"], "pending")
        second = queue.continue_pending(output=lambda value: None)
        self.assertEqual(second.reason, "inherited_stop")

    def test_at_most_four_jobs_per_master_start(self) -> None:
        self.write_jobs([self.job(str(index)) for index in range(5)])
        calls = []

        def runner(job, receipt):
            calls.append(job["id"])
            return DirectorProcessResult(0, {})

        queue = self.queue(runner)
        outcome = queue.continue_pending(output=lambda value: None)
        self.assertEqual(outcome.reason, "startup_limit")
        self.assertEqual(calls, ["0", "1", "2", "3"])
        self.assertEqual(
            [job["state"] for job in self.manifest()["jobs"]],
            ["returned", "returned", "returned", "returned", "pending"],
        )
        second = queue.continue_pending(output=lambda value: None)
        self.assertEqual(second.reason, "startup_limit")
        self.assertEqual(calls, ["0", "1", "2", "3"])

    def test_fresh_director_command_is_single_and_keeps_gitlab_excluded(self) -> None:
        result_dir = self.workspace / "lupita" / ".lupita-state" / "runtime" / "results" / "fixture"
        job = self.job("fresh")
        job["state"] = "running"
        job["attempts"] = 1
        job["task_sha256"] = hashlib.sha256(job["task"].encode("utf-8")).hexdigest()
        process = Mock()
        process.stdout = io.StringIO(f"RESULTS: {result_dir}\nOUTBOX: accepted\n")
        process.wait.return_value = 0
        process.poll.return_value = 0
        with (
            patch("work_control.master_queue.subprocess.Popen", return_value=process) as popen,
            patch.dict(os.environ, {"AI_CONTROL_EXCLUDED_POOLS": "other"}, clear=False),
            patch("builtins.print"),
        ):
            result = run_director_process(
                job,
                director_root=self.director,
                workspace_root=self.workspace,
                queue_path=self.queue_path,
            )
        command = popen.call_args.args[0]
        environment = popen.call_args.kwargs["env"]
        self.assertEqual(command[1:3], ["-m", "work_control.queue_delegate"])
        self.assertIn("--manifest", command)
        self.assertIn("--task-sha256", command)
        self.assertNotIn(job["task"], command)
        self.assertIn("gitlab", environment["AI_CONTROL_EXCLUDED_POOLS"].split(","))
        self.assertEqual(result.exit_code, 0)
        self.assertEqual(result.evidence["result_dir"], str(result_dir.resolve()))
        popen.assert_called_once()

    def test_queue_delegate_reads_only_durable_running_job_and_forces_single(self) -> None:
        job = self.job("durable")
        job.update(state="running", attempts=1)
        job["task_sha256"] = hashlib.sha256(job["task"].encode("utf-8")).hexdigest()
        self.write_jobs([job])
        with (
            patch.dict(os.environ, {"AI_CONTROL_AGENT_ACTIVE": ""}),
            patch("work_control.master_runtime.assert_source_running"),
            patch("work_control.cli.main", return_value=0) as director,
        ):
            result = queue_delegate.main(
                [
                    "--manifest",
                    str(self.queue_path),
                    "--job-id",
                    "durable",
                    "--task-sha256",
                    job["task_sha256"],
                    "--project",
                    "lupita",
                ]
            )
        self.assertEqual(result, 0)
        arguments = director.call_args.args[0]
        self.assertEqual(arguments[0], "delegate")
        self.assertEqual(arguments[arguments.index("--strategy") + 1], "single")
        self.assertEqual(arguments[arguments.index("--task") + 1], job["task"])


if __name__ == "__main__":
    unittest.main()
