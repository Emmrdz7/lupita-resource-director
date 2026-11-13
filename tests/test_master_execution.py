from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from work_control import codex_accounts, launcher
from work_control.master_runtime import prepare_runtime
from work_control.packet import TaskPacket


class MasterExecutionTests(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parents[1])
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.runtime = self.root / "runtime"
        self.workspace = self.root / "workspace"
        self.workspace.mkdir()
        config = self.runtime / "config"
        config.mkdir(parents=True)
        (config / "launch.json").write_text(json.dumps({
            "execution_enabled": True, "headless_timeout_seconds": 13,
            "codex_windows_sandbox": "unelevated",
        }), encoding="utf-8")
        (config / "projects.json").write_text(json.dumps({
            "lupita": {"root": str(self.workspace), "enabled": True},
        }), encoding="utf-8")
        environment = patch.dict(os.environ, {
            "AI_CONTROL_ROOT": str(self.runtime), "AI_CONTROL_HEADLESS_WORKER": "1",
        }, clear=True)
        environment.start()
        self.addCleanup(environment.stop)
        self.packet = TaskPacket(
            packet_id="test-packet", project="lupita", mode="build", action="launch",
            task="Fix a local file", root=str(self.workspace), packet_path="packet.md",
            local_packet_path="packet.md", metadata_path="packet.json",
            outbox_path=str(self.workspace / ".ai-control" / "outbox" / "test-packet.json"),
            context_chars=0, packet_chars=10, text="Bounded task context",
            route={"complexity": "normal", "selected": {
                "agent": "codex", "pool": "openai", "profile": "test-profile",
                "model": "test-model", "effort": "medium", "status": "green",
                "cost_class": "standard",
            }},
        )

    def assert_receipt(self, result: launcher.LaunchResult, exit_code: int) -> None:
        receipt = json.loads((Path(result.result_dir) / "result.json").read_text(encoding="utf-8"))
        self.assertEqual(result.exit_code, exit_code)
        self.assertEqual(receipt["exit_code"], exit_code)
        self.assertEqual(receipt["completion_status"], "process_failed")
        self.assertTrue(receipt["accounting_recorded"])
        self.assertEqual(receipt["selected_route"]["profile"], "test-profile")

    def test_timeout_preserves_partial_output_and_failed_receipt(self) -> None:
        timeout = subprocess.TimeoutExpired("synthetic-worker", 13,
                                            output="avance parcial".encode(), stderr=b"partial error")
        with (
            patch.object(launcher, "_resolve_program", return_value=["synthetic-worker"]),
            patch.object(launcher.subprocess, "run", side_effect=timeout),
            patch.object(launcher, "record_execution") as account,
            patch.object(launcher, "consume_outbox") as consume,
        ):
            result = launcher.execute_packet(self.packet, action="launch")
        self.assert_receipt(result, 124)
        self.assertEqual(Path(result.stdout_path).read_text(encoding="utf-8"), "avance parcial")
        self.assertIn("Timeout after 13s", Path(result.stderr_path).read_text(encoding="utf-8"))
        self.assertEqual(account.call_args.kwargs["exit_code"], 124)
        consume.assert_not_called()

    def test_process_start_error_leaves_failed_receipt(self) -> None:
        with (
            patch.object(launcher, "_resolve_program", return_value=["synthetic-worker"]),
            patch.object(launcher.subprocess, "run", side_effect=OSError("synthetic start failure")),
            patch.object(launcher, "record_execution") as account,
            patch.object(launcher, "consume_outbox") as consume,
        ):
            result = launcher.execute_packet(self.packet, action="launch")
        self.assert_receipt(result, 127)
        self.assertIn("synthetic start failure", Path(result.stderr_path).read_text(encoding="utf-8"))
        self.assertEqual(account.call_args.kwargs["exit_code"], 127)
        consume.assert_not_called()

    def test_invalid_outbox_preserves_evidence_and_records_failure(self) -> None:
        outbox = Path(self.packet.outbox_path)
        outbox.parent.mkdir(parents=True)
        outbox.write_text("{invalid JSON", encoding="utf-8")
        with (
            patch.object(launcher, "_resolve_program", return_value=["synthetic-worker"]),
            patch.object(launcher.subprocess, "run", return_value=subprocess.CompletedProcess(
                ["synthetic-worker"], 0, "Worker finished", "")),
            patch.object(launcher, "record_execution") as account,
        ):
            result = launcher.execute_packet(self.packet, action="launch")
        self.assert_receipt(result, 65)
        self.assertEqual(result.outbox["status"], "invalid")
        self.assertEqual(outbox.read_text(encoding="utf-8"), "{invalid JSON")
        self.assertIn("Invalid handoff", Path(result.stderr_path).read_text(encoding="utf-8"))
        self.assertIn("MASTER: handoff rechazado", result.final_text)
        self.assertEqual(account.call_args.kwargs["exit_code"], 65)

    def test_failed_worker_does_not_import_outbox(self) -> None:
        with (
            patch.object(launcher, "_resolve_program", return_value=["synthetic-worker"]),
            patch.object(launcher.subprocess, "run", return_value=subprocess.CompletedProcess(
                ["synthetic-worker"], 9, "Partial work", "Worker failed")),
            patch.object(launcher, "record_execution"),
            patch.object(launcher, "consume_outbox") as consume,
        ):
            result = launcher.execute_packet(self.packet, action="launch")
        self.assert_receipt(result, 9)
        self.assertIsNone(result.outbox)
        consume.assert_not_called()

    def test_bound_worker_forces_matching_file_and_subscription_auth(self) -> None:
        account = {"home": str(self.root / "synthetic-codex-home"), "pool": "openai_personal"}
        self.packet.route["selected"].update({
            "pool": "openai_personal", "account_pool_id": "personal",
            "account_binding_id": "synthetic-workspace",
            "account_binding_email": "personal@example.test",
        })
        with (
            patch.object(codex_accounts, "accounts_configured", return_value=True),
            patch.object(codex_accounts, "get_account", return_value=account),
            patch.object(codex_accounts, "read_identity", return_value={
                "account_id": "synthetic-workspace", "email": "personal@example.test",
            }),
        ):
            spec = launcher.build_command_spec(self.packet, action="launch")
        descriptor = json.loads(Path(spec.command[spec.command.index('--job') + 1]).read_text(encoding='utf-8'))
        self.assertEqual(descriptor['selected']['account_binding_id'], 'synthetic-workspace')
        self.assertEqual(descriptor['selected']['account_pool_id'], 'personal')
        self.assertEqual(Path(spec.command[2]).name, 'guarded_worker.py')
        self.assertEqual(spec.env["CODEX_HOME"], account["home"])
        self.assertFalse(spec.interactive)

    def test_agy_model_and_effort_use_owned_worker_descriptor_in_any_launch_mode(self) -> None:
        self.packet.route['selected'].update(agent='agy', model='gemini-3.8-flash-low',
                                             effort='low', pool='antigravity_gemini')
        for action, headless in [('ask', '0'), ('launch', '1'), ('launch', '0')]:
            with (
                self.subTest(action=action, headless=headless),
                patch.dict(os.environ, {
                    'AI_CONTROL_HEADLESS_WORKER': headless, 'AI_CONTROL_REQUIRE_SANDBOX': '1'}),
                # Admission is covered independently; this test checks the
                # launch boundary after acceptance, without any provider call.
                patch('work_control.agy_controlled.require_adapter_ready') as admission,
            ):
                spec = launcher.build_command_spec(self.packet, action=action)
                self.assertEqual(Path(spec.command[2]).name, 'guarded_worker.py')
                for native_flag in ('--effort', '--model', '--agent', '--sandbox', '--dangerously-skip-permissions'):
                    self.assertNotIn(native_flag, spec.command)
                self.assertFalse(spec.interactive)
                raw = Path(spec.command[spec.command.index('--job') + 1]).read_bytes()
                self.assertEqual(spec.command[spec.command.index('--sha256') + 1], hashlib.sha256(raw).hexdigest())
                descriptor = json.loads(raw)
                self.assertEqual(descriptor['selected'], self.packet.route['selected'])
                self.assertEqual(descriptor['selected']['model'], 'gemini-3.8-flash-low')
                self.assertEqual(descriptor['selected']['effort'], 'low')
                self.assertEqual(descriptor['action'], action)
                self.assertEqual(descriptor['sandbox_policy']['type'],
                                 'readOnly' if action == 'ask' else 'workspaceWrite')
                if action == 'launch':
                    self.assertEqual(descriptor['sandbox_policy']['writableRoots'], [str(self.workspace)])
                self.assertEqual(spec.stdin_text, self.packet.text)
                admission.assert_called_with(self.packet.route['selected'])
        self.assertEqual(self.packet.route['selected']['profile'], 'test-profile')

    def test_agy_unsuffixed_model_retains_effort_in_owned_descriptor(self) -> None:
        self.packet.route['selected'].update(agent='agy', model='gemini-fixture', effort='high',
                                             pool='antigravity_gemini')
        with patch('work_control.agy_controlled.require_adapter_ready'):
            spec = launcher.build_command_spec(self.packet, action='ask')
        descriptor = json.loads(Path(spec.command[spec.command.index('--job') + 1]).read_text(encoding='utf-8'))
        self.assertEqual(descriptor['selected']['model'], 'gemini-fixture')
        self.assertEqual(descriptor['selected']['effort'], 'high')
        self.assertEqual(descriptor['sandbox_policy'], {'type': 'readOnly'})
        self.assertEqual(Path(spec.command[2]).name, 'guarded_worker.py')
        self.assertNotIn('--effort', spec.command)
        self.assertNotIn('--model', spec.command)

    def test_agy_startup_error_displays_the_actual_cause(self) -> None:
        error = 'invalid model selection: --effort is not supported for model gemini-3.1-pro-low'
        output = json.dumps({'conversation_id': '', 'status': 'ERROR', 'response': '', 'error': error})
        self.assertEqual(launcher._extract_general_text(output), 'ERROR: ' + error)
        output = json.dumps({'status': 'ERROR', 'error': 'api_key=fixture-secret-value'})
        self.assertNotIn('fixture-secret-value', launcher._extract_general_text(output))

    def test_agy_model_removed_after_selection_stops_before_worker_start(self) -> None:
        from work_control.config import ConfigError
        self.packet.route['selected'].update(agent='agy', model='gemini-3.1-pro-low', effort='low')
        with (
            patch('work_control.agy_models.load_catalog', return_value=[{'id': 'gemini-3.8-flash-low'}]),
            patch.object(launcher.subprocess, 'run') as run,
        ):
            with self.assertRaisesRegex(ConfigError, 'ya no está disponible'):
                launcher.execute_packet(self.packet, action='ask')
            run.assert_not_called()

    def test_master_launch_binds_worker_to_execution_but_review_does_not(self) -> None:
        from work_control.packet import _render_outbox_contract
        prompt = launcher._local_packet_prompt(self.packet)
        self.assertIn("Master's executing worker", prompt)
        self.assertIn('not merely prepare a handoff', prompt)
        contract = _render_outbox_contract(self.packet.packet_id, Path(self.packet.outbox_path), require_execution=True)
        self.assertIn('"task_execution"', contract)
        self.assertIn('writing this handoff alone does not perform', contract)
        self.packet.mode = 'review'
        self.packet.action = 'ask'
        self.assertNotIn("Master's executing worker", launcher._local_packet_prompt(self.packet))
        self.assertNotIn('"task_execution"', _render_outbox_contract('legacy', Path('outbox.json')))

    def test_capacity_error_preserves_failure_and_never_replays(self) -> None:
        from work_control.provider_health import active_cooldown
        model = 'gemini-3.8-flash-low'
        self.packet.route['selected'].update(agent='agy', model=model, effort='low', pool='antigravity_gemini')
        message = f'No capacity available for model {model} on the server'
        stdout = json.dumps({'status': 'ERROR', 'response': '', 'error': message,
                             'conversation_id': 'already-started', 'num_turns': 1,
                             'usage': {'output_tokens': 694}})
        stderr = 'AGY_ERROR: ' + json.dumps({'status': 'UNAVAILABLE', 'error_code': 503, 'short_error': message})
        with (
            # Exercise post-transport handling with a synthetic adapter only.
            patch('work_control.agy_controlled.require_adapter_ready'),
            patch('work_control.agy_models.load_catalog', return_value=[{'id': model}]),
            patch.object(launcher, '_resolve_program', return_value=['synthetic-worker']),
            patch.object(launcher.subprocess, 'run', return_value=subprocess.CompletedProcess(
                ['synthetic-worker'], 3, stdout, stderr)) as run,
            patch.object(launcher, 'consume_outbox') as consume,
            patch.object(launcher, 'record_execution'),
        ):
            result = launcher.execute_packet(self.packet, action='launch')
        self.assertEqual(result.exit_code, 3)
        self.assertEqual(result.completion_status, 'process_failed')
        self.assertIn('CAPACIDAD:', result.final_text)
        self.assertTrue(active_cooldown(self.packet.route['selected'])['execution_uncertain'])
        consume.assert_not_called()
        run.assert_called_once()
        with patch.object(launcher.subprocess, 'run') as second_run:
            with self.assertRaisesRegex(launcher.ConfigError, 'temporalmente excluido'):
                launcher.execute_packet(self.packet, action='launch')
        second_run.assert_not_called()

    def test_capacity_persistence_failure_does_not_erase_original_error(self) -> None:
        self.packet.route['selected'].update(agent='agy', model='gemini-3.8-flash-low',
                                             effort='low', pool='antigravity_gemini')
        with (
            patch('work_control.agy_controlled.require_adapter_ready'),
            patch('work_control.agy_models.load_catalog', return_value=[{'id': 'gemini-3.8-flash-low'}]),
            patch('work_control.provider_health.observe_agy_failure', side_effect=launcher.ConfigError('cannot persist')),
            patch.object(launcher, '_resolve_program', return_value=['synthetic-worker']),
            patch.object(launcher.subprocess, 'run', return_value=subprocess.CompletedProcess(
                ['synthetic-worker'], 3, 'Original provider error', '503')) as run,
            patch.object(launcher, 'record_execution'),
        ):
            result = launcher.execute_packet(self.packet, action='launch')
        self.assertEqual(result.exit_code, 3)
        self.assertIn('Original provider error', result.final_text)
        self.assertIn('no se pudo guardar', result.final_text)
        run.assert_called_once()

    def test_missing_execution_outbox_is_not_a_successful_task(self) -> None:
        with (
            patch.object(launcher, '_resolve_program', return_value=['synthetic-worker']),
            patch.object(launcher.subprocess, 'run', return_value=subprocess.CompletedProcess(
                ['synthetic-worker'], 0, 'Only prepared a handoff', '')),
            patch.object(launcher, 'record_execution') as account,
        ):
            result = launcher.execute_packet(self.packet, action='launch')
        self.assertEqual(result.exit_code, 66)
        self.assertEqual(result.completion_status, 'task_not_completed')
        self.assertEqual(result.outbox['status'], 'missing')
        self.assertEqual(account.call_args.kwargs['exit_code'], 66)

    def test_reported_blocker_stops_without_automatic_retry(self) -> None:
        with (
            patch.object(launcher, '_resolve_program', return_value=['synthetic-worker']),
            patch.object(launcher.subprocess, 'run', return_value=subprocess.CompletedProcess(
                ['synthetic-worker'], 0, 'Login required; could not continue', '')) as run,
            patch.object(launcher, 'consume_outbox', return_value={'status': 'blocked'}) as consume,
            patch.object(launcher, 'record_execution'),
        ):
            result = launcher.execute_packet(self.packet, action='launch')
        self.assertEqual(result.exit_code, 66)
        self.assertEqual(result.completion_status, 'task_not_completed')
        self.assertTrue(consume.call_args.kwargs['require_execution'])
        run.assert_called_once()

    def test_non_master_launch_keeps_legacy_outbox_contract(self) -> None:
        self.packet.project = 'fixture-other'
        with (
            patch.object(launcher, '_check_execution_authorization'),
            patch.object(launcher, '_resolve_program', return_value=['synthetic-worker']),
            patch.object(launcher.subprocess, 'run', return_value=subprocess.CompletedProcess(
                ['synthetic-worker'], 0, 'Legacy outcome', '')),
            patch.object(launcher, 'consume_outbox', return_value={'status': 'imported'}) as consume,
            patch.object(launcher, 'record_execution'),
        ):
            result = launcher.execute_packet(self.packet, action='launch')
        self.assertFalse(consume.call_args.kwargs['require_execution'])
        self.assertEqual(result.exit_code, 0)
        self.assertEqual(result.completion_status, 'response_received_unverified')

    def test_second_bootstrap_preserves_active_local_and_shared_state(self) -> None:
        source = self.root / "shared"
        (source / "config").mkdir(parents=True)
        source_launch = source / "config" / "launch.json"
        source_launch.write_text('{"execution_enabled":true,"headless_timeout_seconds":13}', encoding="utf-8")
        original_source = source_launch.read_bytes()
        runtime = prepare_runtime(self.workspace, source)
        local_launch = runtime / "config" / "launch.json"
        local_launch.write_text('{"execution_enabled":true,"active_marker":"keep"}', encoding="utf-8")
        local_browser = runtime / "config" / "browser.json"
        local_browser.write_text('{"execution_enabled":true,"projects":{"lupita":{}}}', encoding="utf-8")
        original_local = local_launch.read_bytes(), local_browser.read_bytes()

        self.assertEqual(prepare_runtime(self.workspace, source), runtime)

        self.assertEqual((local_launch.read_bytes(), local_browser.read_bytes()), original_local)
        self.assertEqual(source_launch.read_bytes(), original_source)
        self.assertEqual(set((source / "config").iterdir()), {source_launch})


if __name__ == "__main__":
    unittest.main()
