from __future__ import annotations

from copy import deepcopy
from datetime import datetime, timezone
import importlib
import importlib.util
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch


REPO = Path(__file__).resolve().parents[1]
FORMAL = REPO / "templates" / "project-cli-kit"
SOURCE = Path(os.environ.get("PROJECT_PROVISION_SOURCE", FORMAL / "provision_project.py"))
SUPPORT = Path(os.environ.get("PROJECT_PROVISION_SUPPORT_DIR", FORMAL))
sys.path.insert(0, str(SUPPORT))
try:
    spec = importlib.util.spec_from_file_location("provision_time_under_test", SOURCE)
    provision = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(provision)
finally:
    sys.path.pop(0)


class Clock(datetime):
    current = datetime(2026, 10, 19, 12, tzinfo=timezone.utc)

    @classmethod
    def now(cls, tz=None):
        return cls.current.astimezone(tz) if tz else cls.current.replace(tzinfo=None)


class ProvisioningTimeTests(unittest.TestCase):
    """Disposable sealed fixture; never launches MCP, a CLI or any provider."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name).resolve()
        self.control = self.base / "control"
        self.kit = self.base / "kit"
        self.workspace = self.base / "workspace"
        self.control.mkdir()
        self.kit.mkdir()
        (self.control / "config").mkdir()
        (self.control / "statusline").mkdir()
        for filename in provision.SHARED:
            data = {}
            if filename == "obsidian-bridge.json":
                data = {"python": str(self.base / "python.exe"),
                        "server": str(self.base / "memory.py"),
                        "vault": str(self.base / "vault"),
                        "timeout_seconds": 2, "context_chars": 1200}
            self.write(self.control / "config" / filename, data)
        (self.control / "statusline/usage_status.py").write_text("# fixture\n", encoding="utf-8")
        required = ["src/work_control/" + name + ".py" for name in (
            "project_binding", "config", "launcher", "verification", "frontdoor_dispatch",
            "acceptance", "bridge_director", "director_advice", "task_metrics", "obsidian_bridge")]
        required += ["project_director_hook.py", "chat/session-runtime/session_launcher.py",
                     "chat/session-runtime/remote_registry.py"]
        required += ["console/" + name + ".py" for name in (
            "project_console", "console_input", "console_display", "console_live", "project_agent", "codex_conversation", "console_session",
            "guarded_tools", "guarded_command", "guarded_worker", "agy_conversation")]
        entries = []
        for relative in required:
            target = self.kit / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text("# inert fixture\n", encoding="utf-8")
            entries.append({"path": relative, "sha256": provision.sha_file(target)})
        self.write(self.kit / "kit-manifest.json", {
            "template_version": "test", "base_release": "test", "files": entries,
            "native_execution_guard_required": True})
        Clock.current = datetime(2026, 10, 19, 12, tzinfo=timezone.utc)
        self.memory = Mock(side_effect=lambda request: {
            "ok": True, "created": True, "namespace": request["namespace"],
            "initial_context": "empty"})

    @staticmethod
    def write(path, value):
        path.write_text(json.dumps(value), encoding="utf-8")

    def plan(self):
        with patch.object(provision, "datetime", Clock):
            return provision.make_plan("fixture", "Fixture AI", self.workspace,
                                       control_root=self.control, kit_dir=self.kit,
                                       plan_id="1" * 32)

    def apply(self, plan):
        with patch.object(provision, "datetime", Clock):
            return provision.apply_plan(plan, memory_initializer=self.memory)

    def test_saved_plan_applies_after_clock_advance_and_retains_sealed_time(self):
        plan = self.plan()
        saved = self.base / "saved-plan.json"
        self.write(saved, plan)
        reloaded = json.loads(saved.read_text(encoding="utf-8"))
        Clock.current = datetime(2026, 10, 20, 15, tzinfo=timezone.utc)
        receipt = self.apply(reloaded)
        self.assertEqual(receipt["status"], "ready")
        self.assertEqual(receipt["model_calls"], 0)
        self.assertEqual(receipt["provider_calls"], 0)
        self.assertFalse(receipt["cli_started"])
        self.memory.assert_called_once()
        frontdoor = json.loads((self.control / "projects/fixture/config/frontdoor.json")
                               .read_text(encoding="utf-8"))
        self.assertEqual(frontdoor["activated_utc"], "2026-10-19T12:00:00+00:00")
        self.assertEqual(receipt["started_at"], "2026-10-20T15:00:00+00:00")
        self.assertEqual(reloaded, plan)

    def test_unsealed_tampering_is_rejected_before_memory(self):
        plan = self.plan()
        plan["files"][0]["sha256"] = "0" * 64
        with self.assertRaisesRegex(provision.ProvisionError, "Plan seal mismatch"):
            self.apply(plan)
        self.memory.assert_not_called()

    def test_changed_shared_prerequisite_is_rejected_before_memory(self):
        plan = self.plan()
        self.write(self.control / "config/usage.json", {"changed": True})
        with self.assertRaisesRegex(provision.ProvisionError, "Plan became stale"):
            self.apply(plan)
        self.memory.assert_not_called()

    def test_resealed_generated_content_change_still_fails_regeneration(self):
        plan = self.plan()
        record = next(row for row in plan["files"] if row["destination"].endswith("frontdoor.json"))
        data = json.loads(record["text"])
        data["enabled"] = False
        record["text"] = provision.json_text(data)
        record["sha256"] = provision.sha_bytes(record["text"].encode())
        plan["plan_sha256"] = provision.seal_plan(plan)
        with self.assertRaisesRegex(provision.ProvisionError, "Plan became stale"):
            self.apply(plan)
        self.memory.assert_not_called()

    def test_changed_kit_bytes_fail_original_seal(self):
        plan = self.plan()
        (self.kit / "src/work_control/config.py").write_text("# changed\n", encoding="utf-8")
        with self.assertRaisesRegex(provision.ProvisionError, "Kit file seal changed"):
            self.apply(plan)
        self.memory.assert_not_called()

    def test_reconstruction_with_saved_timestamp_is_deterministic(self):
        plan = self.plan()
        Clock.current = datetime(2026, 10, 21, 13, tzinfo=timezone.utc)
        with patch.object(provision, "datetime", Clock):
            again = provision.make_plan("fixture", "Fixture AI", self.workspace,
                                        control_root=self.control, kit_dir=self.kit,
                                        plan_id=plan["plan_id"], created_utc=plan["created_utc"])
        self.assertEqual(provision.canonical(again), provision.canonical(plan))

    def test_invalid_saved_timestamp_is_rejected_before_memory(self):
        original = self.plan()
        for value in (False, "2026-10-19T12:00:00", "not a timestamp", "2026-10-19T12:00:00-06:00"):
            with self.subTest(value=value):
                plan = deepcopy(original)
                plan["created_utc"] = value
                plan["plan_sha256"] = provision.seal_plan(plan)
                with self.assertRaisesRegex(provision.ProvisionError, "Invalid plan creation timestamp"):
                    self.apply(plan)
        self.memory.assert_not_called()

    def test_new_project_has_working_private_jev_authority_without_copying_secrets(self):
        global_config = self.control / "config/jev.json"
        self.write(global_config, {"enabled": False, "mode": "guarded",
                                  "api_key": "SYNTHETIC-SECRET-DO-NOT-COPY",
                                  "unknown_future_field": "PRIVATE-FIXTURE-VALUE"})
        original_shared = global_config.read_bytes()
        plan = self.plan()
        self.assertNotIn(b"SYNTHETIC-SECRET-DO-NOT-COPY", provision.canonical(plan))
        self.assertNotIn(b"PRIVATE-FIXTURE-VALUE", provision.canonical(plan))
        self.apply(plan)
        private = self.control / "projects/fixture/config"
        settings = json.loads((private / "jev.json").read_text(encoding="utf-8"))
        self.assertEqual(settings["director_projects"], ["fixture"])
        self.assertFalse(settings["automatic_promotion"])
        self.assertFalse(settings["auto_promote_to_guarded"])
        self.assertEqual(settings["request_total_timeout_seconds"], 10.0)
        self.assertEqual(global_config.read_bytes(), original_shared)
        references = json.loads((private / "shared-resources.json").read_text(encoding="utf-8"))
        self.assertEqual(Path(references["jev_config_ref"]), private / "jev.json")

        # Load the real runtime, while all configuration and state remain inside
        # the disposable project. No credential decryption or provider calls.
        package = "provisioned_jev_fixture"
        source = FORMAL / "src/work_control"
        spec = importlib.util.spec_from_file_location(package, source / "__init__.py",
                                                     submodule_search_locations=[str(source)])
        module = importlib.util.module_from_spec(spec)
        sys.modules[package] = module
        spec.loader.exec_module(module)
        try:
            config = importlib.import_module(package + ".config")
            with patch.object(config, "config_dir", return_value=private), \
                    patch.object(config, "control_root", return_value=self.control):
                router = importlib.import_module(package + ".jev_router")
                director = importlib.import_module(package + ".jev_director")
                self.assertTrue(director.enabled("fixture"))
                self.assertFalse(director.enabled("another-project"))
                loaded = router.load_config()
                self.assertEqual(router.effective_mode(loaded, {"fixture": True}), "director")
                self.assertEqual(loaded["api_url"], router.DEFAULT_CONFIG["api_url"])
                self.assertEqual(loaded["model"], router.DEFAULT_CONFIG["model"])
                self.assertEqual(router._secret_path(),
                                 self.control / "secrets/typesafe-api-key.dpapi")
                self.assertFalse(router._secret_path().exists())
        finally:
            for name in list(sys.modules):
                if name == package or name.startswith(package + "."):
                    del sys.modules[name]


if __name__ == "__main__":
    unittest.main()
