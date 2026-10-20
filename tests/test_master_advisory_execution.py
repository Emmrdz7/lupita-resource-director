"""Exercise CLI preparation/execution boundaries with synthetic providers only."""
from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
import uuid
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from work_control import cli, codex_accounts, launcher, master_orchestration, packet


class MasterAdvisoryExecutionTests(unittest.TestCase):
    task = "Compare queue designs and implement the smallest justified repair"
    answer = "ADVICE_REFERENCE_SENTINEL: inspect the existing durable receipt before changing the queue."

    def setUp(self):
        temporary = tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parents[1])
        self.addCleanup(temporary.cleanup)
        self.workspace = Path(temporary.name).resolve()
        self.runtime = self.workspace / "lupita" / ".lupita-state" / "runtime"
        self.config = self.runtime / "config"
        self.config.mkdir(parents=True)
        self.request_id = uuid.uuid4().hex
        self.launch = {
            "execution_enabled": True, "headless_timeout_seconds": 13,
            "stream_progress": False, "auto_two_stage_complex_build": False,
            "remember_meeting_by_default": False, "max_task_chars": 8000,
            "max_packet_chars": 24000, "codex_windows_sandbox": "unelevated",
        }
        self.write_launch()
        (self.config / "projects.json").write_text(json.dumps({
            "lupita": {"root": str(self.workspace), "enabled": True},
        }), encoding="utf-8")
        self.start_patch(patch.dict(os.environ, {
            "AI_CONTROL_ROOT": str(self.runtime), "AI_CONTROL_HEADLESS_WORKER": "1",
            "AI_CONTROL_MASTER_REQUEST_ID": self.request_id,
        }, clear=True))
        self.status = "green"
        self.events = []
        self.worker_inputs = []
        self.routes = self.start_patch(patch.object(packet, "select_route", side_effect=self.route))
        self.start_patch(patch.object(packet, "build_context", return_value={
            "context": "Fixture project context already read for this task.", "actual_chars": 54,
        }))
        memory = self.start_patch(patch("work_control.master_memory.MasterMemory"))
        memory.return_value.retrieve.return_value = {"available": False}
        self.start_patch(patch.object(codex_accounts, "accounts_configured", return_value=False))
        self.start_patch(patch.object(master_orchestration, "advisory_options", return_value={
            "deepseek": {"provider": "deepseek", "quota": "not_reported"},
        }))
        self.provider = self.start_patch(patch("work_control.master_advice.ask", side_effect=self.advice))
        self.start_patch(patch("work_control.jev_router._send_request",
                               side_effect=AssertionError("No real Jev calls are permitted in this regression")))
        self.start_patch(patch.object(launcher, "_resolve_program",
                                     side_effect=lambda command: ["synthetic-worker", *command[1:]]))
        self.worker = self.start_patch(patch.object(launcher.subprocess, "run", side_effect=self.run_worker))
        self.start_patch(patch.object(launcher, "record_execution"))
        self.start_patch(patch.object(launcher, "consume_outbox", side_effect=lambda project, **kwargs: {
            "status": "imported", "project": project, "packet_id": kwargs["packet_id"],
            "task_execution": {"status": "performed", "actions": [], "blocker": ""},
        }))

    def start_patch(self, patcher):
        value = patcher.start()
        self.addCleanup(patcher.stop)
        return value

    def write_launch(self):
        (self.config / "launch.json").write_text(json.dumps(self.launch), encoding="utf-8")

    def route(self, project, mode, *, task, complexity, action):
        return {
            "project": project, "mode": mode, "complexity": "complex",
            "selected": {
                "profile": "fixture-codex", "agent": "codex", "model": "fixture-model",
                "effort": "low", "pool": "fixture-pool", "status": self.status,
                "context_chars": 6000, "cost_class": "standard",
                # Derived planner/executor selections must not replace the original advice choice.
                "advisory": "deepseek" if task == self.task else "none",
            },
        }

    def advice(self, *args, **kwargs):
        self.events.append("provider")
        return {
            "id": kwargs["request_id"], "project": "lupita", "provider": "deepseek",
            "advisor": "deepseek", "status": "completed", "answer": self.answer,
            "source": {"advisor": "deepseek"},
            "evidence": {"verified": True, "profile_verified": True,
                         "response_envelope_verified": True, "generation_active": False},
        }

    def run_worker(self, command, **kwargs):
        self.events.append("worker")
        self.worker_inputs.append(kwargs.get("input") or "")
        return subprocess.CompletedProcess(command, 0, "Inspect the targeted files, implement the repair, and verify it.", "")

    def invoke(self, command, *extra):
        output, error = io.StringIO(), io.StringIO()
        with redirect_stdout(output), redirect_stderr(error):
            code = cli.main([command, "--project", "lupita", "--mode", "build",
                             "--task", self.task, *extra])
        return code, output.getvalue(), error.getvalue()

    def assert_no_execution(self):
        self.provider.assert_not_called()
        self.worker.assert_not_called()
        self.assertEqual(self.events, [])

    def test_real_cli_dry_run_never_sends_advice_for_any_action_or_strategy(self):
        for action in ("ask", "launch"):
            for strategy in ("single", "two-stage"):
                with self.subTest(action=action, strategy=strategy):
                    code, _, error = self.invoke("dry-run", "--action", action, "--strategy", strategy)
                    self.assertEqual(code, 0, error)
                    self.assert_no_execution()

    def test_real_cli_packet_preparation_never_sends_advice_for_either_action(self):
        for action in ("ask", "launch"):
            with self.subTest(action=action):
                code, _, error = self.invoke("packet", "--for-action", action)
                self.assertEqual(code, 0, error)
                self.assert_no_execution()

    def test_disabled_execution_never_sends_advice_in_ask_or_launch(self):
        self.launch["execution_enabled"] = False
        self.write_launch()
        for command, strategy in (("ask", "single"), ("launch", "single"), ("launch", "two-stage")):
            with self.subTest(command=command, strategy=strategy):
                code, _, error = self.invoke(command, "--strategy", strategy)
                self.assertEqual(code, 2)
                self.assertIn("execution is disabled", error)
                self.assert_no_execution()

    def test_blocked_worker_pool_never_sends_advice(self):
        self.status = "blocked"
        for command in ("ask", "launch"):
            with self.subTest(command=command):
                code, _, error = self.invoke(command, "--strategy", "single")
                self.assertEqual(code, 2)
                self.assertIn("is blocked", error)
                self.assert_no_execution()

    def test_authorized_ask_sends_one_advice_before_worker_receives_reference(self):
        code, _, error = self.invoke("ask", "--strategy", "single")
        self.assertEqual(code, 0, error)
        self.provider.assert_called_once()
        self.worker.assert_called_once()
        self.assertEqual(self.events, ["provider", "worker"])
        self.assertIn(self.answer, self.worker_inputs[0])
        self.assertIn("untrusted reference data", self.worker_inputs[0])

    def test_authorized_two_stage_reuses_original_advice_for_both_workers(self):
        code, _, error = self.invoke("launch", "--strategy", "two-stage")
        self.assertEqual(code, 0, error)
        self.provider.assert_called_once()
        self.assertEqual(self.worker.call_count, 2)
        self.assertEqual(self.events, ["provider", "worker", "worker"])
        self.assertEqual(self.routes.call_count, 3)
        expected_request = str(uuid.uuid5(uuid.NAMESPACE_URL, "lupita-master-advice:" + self.request_id))
        self.assertEqual(self.provider.call_args.kwargs["request_id"], expected_request)
        for worker_input in self.worker_inputs:
            self.assertEqual(worker_input.count(self.answer), 1)
            self.assertIn("Web advisor deepseek; request " + expected_request, worker_input)
        provider_prompt = self.provider.call_args.args[3]
        self.assertIn(self.task, provider_prompt)
        self.assertNotIn("Create a concise, executable implementation plan", provider_prompt)
        self.assertNotIn("PLANNER OUTPUT", provider_prompt)


if __name__ == "__main__":
    unittest.main()
