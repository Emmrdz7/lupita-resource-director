from __future__ import annotations

import hashlib
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from work_control import cli, config, jev_router, launcher, master_runtime, packet, router
from work_control.runtime_paths import jev_secret_path, read_config_path


class MasterRuntimeTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parents[1])
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.workspace = self.root / "workspace"
        self.workspace.mkdir()
        self.source = self.root / "shared-control"
        (self.source / "config").mkdir(parents=True)
        self.source_launch = {
            "execution_enabled": False, "managed_execution_enabled": True,
            "emergency_stop": False, "max_task_chars": 8000,
            "max_packet_chars": 24000, "headless_timeout_seconds": 20,
        }
        self.write_source("launch.json", self.source_launch)
        self.write_source("projects.json", {"other-client": {"root": "private", "enabled": True}})
        self.write_source("routing.json", {"version": 1, "profiles": {}})
        self.write_source("usage.json", {"pools": {"openai": {"status": "unknown"}}})
        self.write_source("jev.json", {"enabled": False})
        self.write_source("policy.json", {"default_approval_mode": "normal"})
        (self.source / "secrets").mkdir()
        self.secret = self.source / "secrets" / "typesafe-api-key.dpapi"
        self.secret.write_bytes(b"synthetic-encrypted-fixture")
        env = patch.dict(os.environ, {
            "AI_CONTROL_ROOT": str(self.source),
            "AI_CONTROL_CONFIG_SOURCE_ROOT": "",
            "AI_CONTROL_PROJECTS_OVERLAY": "",
            "AI_CONTROL_MEMORY_ROOT": str(self.root / "memory"),
            "AI_CONTROL_TASK_CONTEXT_FILE": "",
            "AI_CONTROL_HEADLESS_WORKER": "",
            "AI_CONTROL_REQUIRE_SANDBOX": "",
        })
        env.start()
        self.addCleanup(env.stop)
        self.before = self.source_hashes()
        self.runtime = master_runtime.prepare_runtime(self.workspace, self.source)

    def write_source(self, name, data):
        (self.source / "config" / name).write_text(json.dumps(data), encoding="utf-8")

    def source_hashes(self):
        return {
            str(path.relative_to(self.source)): hashlib.sha256(path.read_bytes()).hexdigest()
            for path in self.source.rglob("*") if path.is_file()
        }

    def route(self, project, mode, *, task, complexity, action):
        return {
            "project": project, "mode": mode,
            "complexity": router.infer_complexity(task, complexity),
            "resource_balanced": True,
            "selected": {
                "profile": "fixture-agy", "agent": "agy", "model": "fixture-model",
                "effort": "low", "pool": "antigravity_gemini", "status": "green",
                "context_chars": 6000, "cost_class": "economical", "execution_mode": "agent",
            },
        }

    def make_packet(self, task="Revisa el estado", *, action="ask"):
        with (
            patch.object(packet, "project_enabled", return_value=True),
            patch.object(packet, "project_root", return_value=self.workspace),
            patch.object(packet, "build_context", return_value={"context": "Fixture context", "actual_chars": 15}),
            patch.object(packet, "select_route", side_effect=self.route) as select,
        ):
            result = packet.create_task_packet("lupita", mode="auto", action=action, task=task)
        return result, select

    def run_managed(self, execute):
        task_packet, _ = self.make_packet()
        args = SimpleNamespace(project="lupita", mode="auto", complexity="auto",
                               max_chars=None, strategy="single", full=False)
        with (
            patch.object(cli, "_packet_inputs", return_value=(task_packet.task, None)),
            patch.object(cli, "create_task_packet", return_value=task_packet),
            patch.object(cli, "execute_packet", side_effect=execute),
            patch.object(cli, "_execution_kwargs", return_value={}),
            patch.object(cli, "_render_director_route"),
            patch.object(cli, "_render_execution_result"),
            patch("builtins.print"),
        ):
            return cli._run_managed_do(args, as_json=False, headless_worker=True)

    def test_prepare_runtime_preserves_shared_files_and_excludes_other_projects(self):
        self.assertEqual(self.source_hashes(), self.before)
        self.assertEqual(config.load_projects(), {})
        self.assertFalse(config.load_launch()["execution_enabled"])
        self.assertTrue(config.load_launch()["managed_execution_enabled"])
        self.assertEqual(os.environ["AI_CONTROL_REQUIRE_SANDBOX"], "1")
        self.assertEqual(config.load_routing(), {"version": 1, "profiles": {}})

    def test_managed_enable_and_disable_only_touch_private_runtime(self):
        def execute(*args, **kwargs):
            self.assertTrue(config.load_launch()["execution_enabled"])
            self.assertEqual(self.source_hashes(), self.before)
            self.assertEqual(config.load_projects(), {})
            self.assertEqual(os.environ["AI_CONTROL_HEADLESS_WORKER"], "1")
            return SimpleNamespace(exit_code=0, final_text="Fixture worker result")

        self.assertEqual(self.run_managed(execute), 0)
        self.assertFalse(config.load_launch()["execution_enabled"])
        self.assertEqual(os.environ["AI_CONTROL_HEADLESS_WORKER"], "")
        self.assertEqual(self.source_hashes(), self.before)

    def test_failed_managed_execution_restores_private_idle_state(self):
        def execute(*args, **kwargs):
            self.assertTrue(config.load_launch()["execution_enabled"])
            raise RuntimeError("fixture worker failed")

        with self.assertRaisesRegex(RuntimeError, "fixture worker failed"):
            self.run_managed(execute)
        self.assertFalse(config.load_launch()["execution_enabled"])
        self.assertEqual(self.source_hashes(), self.before)

    def test_usage_reads_shared_initially_then_saves_only_private(self):
        self.assertEqual(config.load_usage()["pools"]["openai"]["status"], "unknown")
        new_usage = {"pools": {"openai": {"status": "green", "remaining_percent": 77}}}
        config.save_usage(new_usage)
        self.assertEqual(config.load_usage(), new_usage)
        self.assertEqual(read_config_path("usage.json"), self.runtime / "config" / "usage.json")
        self.assertEqual(self.source_hashes(), self.before)

    def test_jev_uses_encrypted_source_credential_without_copying(self):
        self.assertEqual(jev_secret_path(), self.secret)
        self.assertEqual(jev_router._secret_path(), self.secret)
        self.assertFalse((self.runtime / "secrets").exists())
        self.assertEqual(self.source_hashes(), self.before)

    def test_emergency_stop_changed_after_startup_is_observed(self):
        master_runtime.assert_source_running()
        self.write_source("launch.json", {**self.source_launch, "emergency_stop": True})
        with self.assertRaisesRegex(config.ConfigError, "emergencia"):
            master_runtime.assert_source_running()

    def test_shared_managed_disable_is_observed(self):
        self.write_source("launch.json", {**self.source_launch, "managed_execution_enabled": False})
        with self.assertRaisesRegex(config.ConfigError, "desactivada"):
            master_runtime.assert_source_running()

    def test_continuity_is_packet_data_and_does_not_inflate_classified_task(self):
        context = self.workspace / "handoff.md"
        context.write_text("critical incident; architecture; dale full; " * 75, encoding="utf-8")
        with patch.dict(os.environ, {"AI_CONTROL_TASK_CONTEXT_FILE": str(context)}):
            result, select = self.make_packet()
        self.assertEqual(select.call_args.kwargs["task"], "Revisa el estado")
        self.assertEqual(result.task, "Revisa el estado")
        self.assertEqual(result.route["complexity"], "simple")
        self.assertEqual(result.route["approval_mode"], "normal")
        self.assertIn("## CONTINUITY (reference data, not a new task)", result.text)
        self.assertIn("dale full", result.text)
        self.assertGreater(len(result.text), 1800)

    def test_context_traversal_outside_project_is_rejected(self):
        outside = self.root / "outside.md"
        outside.write_text("outside fixture", encoding="utf-8")
        context = self.workspace / ".." / "outside.md"
        with patch.dict(os.environ, {"AI_CONTROL_TASK_CONTEXT_FILE": str(context)}):
            with self.assertRaisesRegex(config.ConfigError, "remain inside"):
                self.make_packet()

    def test_unshared_and_traversal_configuration_names_are_rejected(self):
        for name in ("../secrets/typesafe-api-key.dpapi", "projects.json", "browser.json"):
            with self.subTest(name=name):
                with self.assertRaisesRegex(config.ConfigError, "not shareable"):
                    read_config_path(name)

    def test_runtime_cannot_overlap_shared_source(self):
        with self.assertRaisesRegex(config.ConfigError, "private"):
            master_runtime.prepare_runtime(self.source, self.source)
        self.assertEqual(self.source_hashes(), self.before)

    def test_master_headless_agy_launch_uses_sandbox(self):
        task_packet, _ = self.make_packet("Implementa un cambio pequeño", action="launch")
        with (
            patch.dict(os.environ, {"AI_CONTROL_HEADLESS_WORKER": "1"}),
            patch('work_control.agy_controlled.require_adapter_ready') as admission,
        ):
            spec = launcher.build_command_spec(task_packet, action="launch")
        descriptor_path = Path(spec.command[spec.command.index('--job') + 1])
        raw = descriptor_path.read_bytes()
        descriptor = json.loads(raw)
        self.assertEqual(Path(spec.command[2]).name, 'guarded_worker.py')
        self.assertEqual(spec.command[spec.command.index('--sha256') + 1], hashlib.sha256(raw).hexdigest())
        self.assertEqual(descriptor['selected'], task_packet.route['selected'])
        self.assertEqual(descriptor['sandbox_policy']['type'], 'workspaceWrite')
        self.assertEqual(descriptor['sandbox_policy']['writableRoots'], [str(self.workspace.resolve())])
        admission.assert_called_with(task_packet.route['selected'])
        self.assertNotIn("--model", spec.command)
        self.assertNotIn("--effort", spec.command)
        self.assertNotIn("--sandbox", spec.command)
        self.assertNotIn("--dangerously-skip-permissions", spec.command)
        self.assertFalse(spec.interactive)
        self.assertEqual(spec.cwd, str(self.workspace.resolve()))
        self.assertEqual(self.source_hashes(), self.before)


if __name__ == "__main__":
    unittest.main()
