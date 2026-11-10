from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
import uuid
from unittest.mock import patch


REPO = Path(__file__).resolve().parents[1]
KIT = REPO / "templates" / "project-cli-kit"


def load_kit_package():
    name = "kit_work_control_" + uuid.uuid4().hex
    root = KIT / "src" / "work_control"
    spec = importlib.util.spec_from_file_location(
        name, root / "__init__.py", submodule_search_locations=[str(root)])
    package = importlib.util.module_from_spec(spec)
    sys.modules[name] = package
    spec.loader.exec_module(package)
    return name


class ProjectCliV3Tests(unittest.TestCase):
    def test_private_timeline_correlates_layers_and_rejects_content(self):
        package = load_kit_package()
        telemetry = __import__(package + ".service_telemetry", fromlist=["*"])
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            telemetry.initialize(root)
            telemetry.write_event("pool", "selected", root=root, correlation_id="request-1",
                                  pool="openai_enterprise", status="green")
            telemetry.write_event("jev", "decision_selected", root=root,
                                  correlation_id="request-1", decision_id="d1",
                                  profile="codex-high")
            rows = telemetry.recent(root=root, correlation_id="request-1")
            self.assertEqual({row["layer"] for row in rows}, {"pool", "jev"})
            with self.assertRaises(ValueError):
                telemetry.write_event("cli", "bad", root=root, prompt="secret task")
            raw = (root / "service-events.sqlite").read_bytes()
            self.assertNotIn(b"secret task", raw)

    def test_private_policy_enables_jev_and_keeps_programmatic_shadow(self):
        package = load_kit_package()
        director = __import__(package + ".jev_director", fromlist=["*"])
        config = __import__(package + ".config", fromlist=["*"])
        with tempfile.TemporaryDirectory() as folder:
            config_root = Path(folder)
            policy = {"schema": 1, "project": "personal", "enabled": True,
                      "authority": "jev", "programmatic_mode": "shadow",
                      "automatic_promotion": False}
            (config_root / "jev-director.json").write_text(json.dumps(policy), encoding="utf-8")
            with (patch.object(director.jev_router, "load_config",
                               return_value={"enabled": True, "mode": "director",
                                             "director_projects": []}),
                  patch.object(config, "config_dir", return_value=config_root)):
                self.assertTrue(director.enabled("personal"))
                self.assertFalse(director.enabled("station"))

    def test_existing_upgrade_changes_only_code_binding_and_function_policy(self):
        sys.path.insert(0, str(KIT))
        try:
            import upgrade_existing as upgrade
        finally:
            sys.path.pop(0)
        with tempfile.TemporaryDirectory() as folder:
            control = Path(folder).resolve()
            scope = control / "projects" / "personal"
            project_root = control / "workspace-personal"
            old_release = scope / "releases" / "old"
            for path in (scope / "config", old_release, project_root):
                path.mkdir(parents=True, exist_ok=True)
            descriptor = {"schema": 1, "id": "personal", "name": "Personal",
                          "root": str(project_root), "control_root_ref": str(control),
                          "config_dir": str(scope / "config"),
                          "integration_contract": {"memory_namespace": "personal-private",
                                                   "session_registry_root": str(scope)}}
            (scope / "project-descriptor.json").write_text(
                json.dumps(descriptor), encoding="utf-8")
            (old_release / "project-descriptor.json").write_bytes(
                (scope / "project-descriptor.json").read_bytes())
            manifest = {"schema": 1, "release_id": "old", "project": "personal", "files": [
                {"path": "project-descriptor.json",
                 "sha256": upgrade.sha_file(old_release / "project-descriptor.json")}]}
            manifest_path = old_release / "release-manifest.json"
            manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
            old_binding = {"schema": 1, "id": "personal", "release_id": "old",
                           "release_dir": str(old_release), "manifest_path": str(manifest_path),
                           "manifest_sha256": upgrade.sha_file(manifest_path),
                           "entry": "project_entry.py", "source_relative": "src"}
            binding_path = scope / "controller-binding.json"
            binding_path.write_text(json.dumps(old_binding), encoding="utf-8")
            context = scope / "context-sentinel.txt"
            context.write_bytes(b"must remain byte-identical")

            plan = upgrade.make_upgrade_plan("personal", control, kit_dir=KIT,
                                             plan_id="1" * 32)
            self.assertEqual(plan["context_files_read"], [])
            self.assertEqual(plan["context_files_written"], [])
            receipt = upgrade.apply_upgrade(plan, session_stopped=True)
            self.assertEqual(receipt["status"], "ready")
            self.assertEqual(context.read_bytes(), b"must remain byte-identical")
            self.assertEqual(json.loads(binding_path.read_text(encoding="utf-8"))["release_id"],
                             "v3-project-cli-111111111111")
            result = upgrade.rollback_upgrade(plan, receipt, session_stopped=True)
            self.assertEqual(result["status"], "rolled_back")
            self.assertEqual(context.read_bytes(), b"must remain byte-identical")
            self.assertEqual(json.loads(binding_path.read_text(encoding="utf-8"))["release_id"], "old")

    def test_release_is_context_free_and_profiles_share_runtime_bytes(self):
        manifest = json.loads((REPO / "releases/project-cli-capabilities-3.0.0/manifest.json")
                              .read_text(encoding="utf-8"))
        self.assertEqual(manifest["context_payloads"], [])
        self.assertEqual(set(manifest["targets"]), {"rpminc", "personal", "station", "tcna", "new-project"})
        for profile in ("personal", "station"):
            root = REPO / "profiles" / profile / "work_control"
            for source in (KIT / "src/work_control").glob("*.py"):
                self.assertEqual((root / source.name).read_bytes(), source.read_bytes(), source.name)


if __name__ == "__main__":
    unittest.main()
