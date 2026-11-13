from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from work_control import launcher
from work_control.packet import TaskPacket


class MasterCapabilitiesTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parents[1])
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.workspace = self.root / "workspace"
        self.workspace.mkdir()
        self.settings = {"execution_enabled": True, "codex_windows_sandbox": "unelevated"}
        environment = patch.dict(os.environ, {
            "AI_CONTROL_ROOT": str(self.root / "runtime"),
            "AI_CONTROL_HEADLESS_WORKER": "1", "AI_CONTROL_REQUIRE_SANDBOX": "1",
        }, clear=True)
        environment.start()
        self.addCleanup(environment.stop)
        config = patch.object(launcher, "load_launch", side_effect=lambda: dict(self.settings))
        config.start()
        self.addCleanup(config.stop)
        accounts = patch("work_control.codex_accounts.accounts_configured", return_value=False)
        accounts.start()
        self.addCleanup(accounts.stop)
        self.packet = TaskPacket(
            packet_id="capability-test", project="lupita", mode="build", action="launch",
            task="Inspect local readiness", root=str(self.workspace), packet_path="packet.md",
            local_packet_path="packet.md", metadata_path="packet.json", outbox_path=None,
            context_chars=0, packet_chars=20, text="Bounded task context",
            route={"approval_mode": "full", "selected": {
                "agent": "codex", "pool": "openai", "profile": "fixture", "model": "fixture-model",
                "effort": "medium", "status": "green",
            }},
        )

    def overrides(self, spec: launcher.CommandSpec) -> list[str]:
        return [spec.command[index + 1] for index, arg in enumerate(spec.command) if arg == "-c"]

    def descriptor(self, spec):
        return json.loads(Path(spec.command[spec.command.index('--job') + 1]).read_text(encoding='utf-8'))

    def test_full_alone_does_not_enable_network(self) -> None:
        spec = launcher.build_command_spec(self.packet, action="launch")
        self.assertFalse(self.descriptor(spec)['sandbox_policy']['networkAccess'])
        self.assertFalse(spec.capabilities["network"]["enabled"])
        self.assertEqual(spec.capabilities["network"]["verification"], "not_verified")

    def test_explicit_network_setting_preserves_sandbox_and_approval_boundary(self) -> None:
        self.settings["master_codex_network_access"] = True
        spec = launcher.build_command_spec(self.packet, action="launch")
        self.assertTrue(self.descriptor(spec)['sandbox_policy']['networkAccess'])
        self.assertEqual(self.descriptor(spec)['sandbox_policy']['type'], 'workspaceWrite')
        self.assertEqual(Path(spec.command[2]).name, 'guarded_worker.py')
        self.assertFalse(spec.interactive)
        self.assertNotIn("danger-full-access", spec.command)
        self.assertNotIn("--dangerously-bypass-approvals-and-sandbox", spec.command)
        if os.name == "nt":
            self.assertEqual(spec.capabilities['windows_sandbox'], 'unelevated')
        metadata = json.loads((Path(spec.result_dir) / "command.json").read_text(encoding="utf-8"))
        self.assertEqual(metadata["capabilities"], spec.capabilities)
        self.assertEqual(spec.capabilities["network"]["readiness"], "configured")
        self.assertEqual(spec.capabilities["network"]["verification"], "not_verified")
        self.assertIn("not proof of network", spec.stdin_text)
        self.assertEqual(self.packet.text, "Bounded task context")

    def test_read_only_ask_does_not_gain_launch_network_or_temporary_writes(self) -> None:
        self.settings["master_codex_network_access"] = True
        spec = launcher.build_command_spec(self.packet, action="ask")
        self.assertEqual(self.descriptor(spec)['sandbox_policy'], {'type': 'readOnly'})
        self.assertTrue(spec.capabilities["network"]["configured"])
        self.assertFalse(spec.capabilities["network"]["enabled"])
        self.assertEqual(spec.capabilities["network"]["readiness"], "read_only")
        self.assertNotIn("TEMP", spec.env)
        self.assertFalse((self.workspace / ".ai-control" / "worker-temp").exists())

    def test_temporary_readiness_probes_supervisor_only_and_does_not_mutate_environment(self) -> None:
        with patch.dict(os.environ, {"TEMP": "inherited", "TMP": "inherited", "TMPDIR": "inherited"}):
            spec = launcher.build_command_spec(self.packet, action="launch")
            self.assertEqual(os.environ["TEMP"], "inherited")
        expected = self.workspace / ".ai-control" / "worker-temp" / self.packet.packet_id
        self.assertEqual({spec.env[key] for key in ("TEMP", "TMP", "TMPDIR")}, {str(expected)})
        self.assertTrue(expected.is_dir())
        self.assertEqual(list(expected.iterdir()), [])
        self.assertEqual(spec.capabilities["temporary_directory"]["supervisor_probe"], "passed")
        self.assertEqual(spec.capabilities["temporary_directory"]["worker_probe"], "not_verified")
        self.assertIn("explicit test paths", spec.capabilities["temporary_directory"]["scope"])

    def test_worker_environment_preserves_every_inherited_proxy(self) -> None:
        proxies = {key: "http://127.0.0.1:9" for key in (
            "ALL_PROXY", "HTTP_PROXY", "HTTPS_PROXY", "GIT_HTTP_PROXY", "GIT_HTTPS_PROXY")}
        self.settings["master_codex_network_access"] = True
        with (
            patch.dict(os.environ, proxies),
            patch.object(launcher, "_check_execution_authorization"),
            patch.object(launcher, "_resolve_program", return_value=["synthetic-worker"]),
            patch.object(launcher.subprocess, "run", return_value=subprocess.CompletedProcess(
                ["synthetic-worker"], 7, "Readiness blocked", "")) as run,
            patch.object(launcher, "record_execution"),
        ):
            result = launcher.execute_packet(self.packet, action="launch")
        run.assert_called_once()
        self.assertEqual(result.exit_code, 7)
        actual = run.call_args.kwargs["env"]
        self.assertEqual({key: actual[key] for key in proxies}, proxies)
        self.assertTrue(Path(actual["TEMP"]).is_relative_to(self.workspace))

    def test_non_master_codex_unchanged(self) -> None:
        self.settings["master_codex_network_access"] = True
        self.packet.project = "fixture-other"
        spec = launcher.build_command_spec(self.packet, action="launch")
        self.assertIsNone(spec.capabilities)
        self.assertNotIn("TEMP", spec.env)
        self.assertEqual(spec.stdin_text, self.packet.text)
        self.assertFalse(any("network_access" in value for value in self.overrides(spec)))

    def transport_hint(self) -> tuple[Path, Path]:
        directory = self.workspace / "lupita" / ".lupita-state" / "repairs" / "diagnostic"
        directory.mkdir(parents=True)
        failure, success = directory / "failure.json", directory / "success.json"
        failure.write_text(json.dumps({"network": {
            "tls_validation_bypassed": False, "exception_chain": [{
                "type": "System.ComponentModel.Win32Exception",
                "message": "No credentials are available in the security package"}]}}), encoding="utf-8")
        success.write_text(json.dumps({"http_status": 200, "check_hostname": True,
            "verify_mode": "CERT_REQUIRED", "tls_validation_bypassed": False,
            "observed_utc": "2026-10-13T19:41:24Z"}), encoding="utf-8")
        self.settings.update(master_codex_network_access=True, master_codex_https_transport_hint={
            "kind": "python_stdlib", "trigger": "schannel_no_credentials",
            "evidence_paths": {"tls_failure": str(failure), "verified_https": str(success)},
        })
        return failure, success

    def test_private_transport_hint_requires_evidence_and_retains_tls_checks(self) -> None:
        self.transport_hint()
        hint = launcher._master_https_transport_hint(self.workspace, self.settings)
        self.assertEqual(hint["observed_at"], "2026-10-13T19:41:24Z")
        self.assertIn("other clients, Git and authenticated operations remain unverified", hint["scope"])
        context = launcher._capability_context({"https_transport_hint": hint})
        self.assertIn("No credentials are available in the security package", context)
        self.assertIn("ssl.create_default_context()", context)
        self.assertIn("check_hostname=True", context)
        self.assertIn("verify_mode=ssl.CERT_REQUIRED", context)
        self.assertIn("Do not disable certificate validation, change Git configuration", context)
        if os.name == "nt":
            spec = launcher.build_command_spec(self.packet, action="launch")
            self.assertEqual(spec.capabilities["https_transport_hint"], hint)
            self.assertEqual(spec.capabilities["network"]["verification"], "not_verified")
            self.assertIn("ssl.create_default_context()", spec.stdin_text)

    def test_transport_hint_does_not_apply_to_other_projects_or_read_only_calls(self) -> None:
        self.transport_hint()
        for project, action in (("fixture-other", "launch"), ("lupita", "ask")):
            with self.subTest(project=project, action=action):
                self.packet.project = project
                spec = launcher.build_command_spec(self.packet, action=action)
                self.assertNotIn("https_transport_hint", spec.capabilities or {})
                self.assertNotIn("ssl.create_default_context()", spec.stdin_text)

    def test_transport_hint_rejects_generic_tls_errors_and_unverified_clients(self) -> None:
        failure, success = self.transport_hint()
        original = success.read_text(encoding="utf-8")
        for override in ({"http_status": None}, {"check_hostname": False},
                         {"verify_mode": "CERT_NONE"}, {"tls_validation_bypassed": True}):
            with self.subTest(override=override):
                success.write_text(json.dumps({**json.loads(original), **override}), encoding="utf-8")
                with self.assertRaisesRegex(launcher.ConfigError, "valid local diagnostic evidence"):
                    launcher._master_https_transport_hint(self.workspace, self.settings)
        success.write_text(original, encoding="utf-8")
        failure.write_text(json.dumps({"network": {"tls_validation_bypassed": False,
            "exception_chain": [{"type": "System.ComponentModel.Win32Exception", "message": "Unknown TLS error"}]}}))
        with self.assertRaises(launcher.ConfigError):
            launcher._master_https_transport_hint(self.workspace, self.settings)

    def test_transport_hint_rejects_evidence_outside_private_repairs(self) -> None:
        self.transport_hint()
        self.settings["master_codex_https_transport_hint"]["evidence_paths"]["verified_https"] = str(self.workspace / "outside.json")
        with self.assertRaises(launcher.ConfigError):
            launcher._master_https_transport_hint(self.workspace, self.settings)

    def test_launch_cannot_restore_unguarded_native_tools_by_disabling_headless_flag(self) -> None:
        self.settings["master_codex_network_access"] = True
        with patch.dict(os.environ, {"AI_CONTROL_HEADLESS_WORKER": "0"}):
            spec = launcher.build_command_spec(self.packet, action="launch")
        self.assertFalse(spec.interactive)
        self.assertEqual(Path(spec.command[2]).name, 'guarded_worker.py')
        self.assertTrue(self.descriptor(spec)['sandbox_policy']['networkAccess'])
        self.assertIn("Master worker capabilities", spec.stdin_text)

    def test_network_configuration_requires_actual_boolean(self) -> None:
        for value in ("true", 1, None):
            self.settings["master_codex_network_access"] = value
            with self.subTest(value=value), self.assertRaisesRegex(launcher.ConfigError, "must be a boolean"):
                launcher.build_command_spec(self.packet, action="launch")

    def test_temporary_probe_failure_is_actionable_and_does_not_start_worker(self) -> None:
        original_open = Path.open
        def deny_probe(path: Path, *args, **kwargs):
            if path.name.startswith("readiness-"):
                raise PermissionError("synthetic Windows permission failure")
            return original_open(path, *args, **kwargs)
        with (
            patch.object(Path, "open", deny_probe),
            patch.object(launcher, "_check_execution_authorization"),
            patch.object(launcher.subprocess, "run") as run,
        ):
            with self.assertRaisesRegex(launcher.ConfigError, "Review Windows permissions"):
                launcher.execute_packet(self.packet, action="launch")
        run.assert_not_called()

    def test_redirected_temporary_directory_is_rejected_before_creation(self) -> None:
        base = self.workspace / ".ai-control" / "worker-temp"
        original_resolve = Path.resolve
        def redirect(path: Path, *args, **kwargs):
            return self.root / "outside" if path == base else original_resolve(path, *args, **kwargs)
        with patch.object(Path, "resolve", redirect):
            with self.assertRaisesRegex(launcher.ConfigError, "must not be redirected"):
                launcher.build_command_spec(self.packet, action="launch")
        self.assertFalse((self.root / "outside").exists())

    def test_unsafe_packet_id_is_not_used_for_temporary_path(self) -> None:
        self.packet.packet_id = "../escape"
        with self.assertRaisesRegex(launcher.ConfigError, "Invalid packet id"):
            launcher._master_codex_capabilities(
                self.packet, sandbox_mode="workspace-write", interactive=False, launch=self.settings)
        self.assertFalse((self.workspace / ".ai-control").exists())

    def test_continuity_failure_preserves_saved_receipt_and_exit_code(self) -> None:
        self.packet.route["master_request_id"] = "a" * 32
        def fail_after_save(**kwargs):
            saved = json.loads(kwargs["result_path"].read_text(encoding="utf-8"))
            self.assertEqual(saved["exit_code"], 7)
            self.assertEqual(kwargs["project_root"], self.workspace)
            raise OSError("synthetic continuity failure")
        with (
            patch.object(launcher, "_check_execution_authorization"),
            patch.object(launcher, "_resolve_program", return_value=["synthetic-worker"]),
            patch.object(launcher.subprocess, "run", return_value=subprocess.CompletedProcess(
                ["synthetic-worker"], 7, "Partial work", "Original error")) as run,
            patch.object(launcher, "record_execution") as accounting,
            patch("work_control.master_continuity.record_result", side_effect=fail_after_save) as record,
            self.assertLogs("work_control.launcher", level="WARNING") as logs,
        ):
            result = launcher.execute_packet(self.packet, action="launch")
        record.assert_called_once()
        self.assertEqual(accounting.call_args.kwargs["packet_id"], self.packet.packet_id)
        self.assertEqual(accounting.call_args.kwargs["request_id"], "a" * 32)
        self.assertEqual(accounting.call_args.kwargs["completion_status"], "process_failed")
        run.assert_called_once()
        self.assertEqual(result.exit_code, 7)
        self.assertEqual(Path(result.stderr_path).read_text(encoding="utf-8"), "Original error")
        self.assertIn("original result preserved", logs.output[0])

    def test_continuity_records_only_master_launch(self) -> None:
        for project, action in (("fixture-other", "launch"), ("lupita", "ask")):
            self.packet.project = project
            with (
                self.subTest(project=project, action=action),
                patch.object(launcher, "_check_execution_authorization"),
                patch.object(launcher, "_resolve_program", return_value=["synthetic-worker"]),
                patch.object(launcher.subprocess, "run", return_value=subprocess.CompletedProcess(
                    ["synthetic-worker"], 0, "Read-only outcome", "")),
                patch.object(launcher, "record_execution"),
                patch("work_control.master_continuity.record_result") as record,
            ):
                launcher.execute_packet(self.packet, action=action)
                record.assert_not_called()


if __name__ == "__main__":
    unittest.main()
