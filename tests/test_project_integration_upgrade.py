"""Transaction checks for upgrading existing CLI bindings without business data."""
import importlib.util
import hashlib
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

REPO = Path(__file__).resolve().parents[1]
KIT = REPO / "templates/project-cli-kit"
sys.path.insert(0, str(KIT))
import upgrade_existing as upgrade
sys.path.pop(0)
spec = importlib.util.spec_from_file_location("repair_integration_test", REPO / "scripts/repair_project_integrations.py")
repair = importlib.util.module_from_spec(spec)
spec.loader.exec_module(repair)


class ProjectIntegrationUpgradeTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.control = self.root / "control"
        self.kit = self.root / "kit"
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
            path = self.kit / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("# isolated transaction fixture\n", encoding="utf-8")
            entries.append({"path": relative, "sha256": upgrade.sha_file(path)})
        self.write_json(self.kit / "kit-manifest.json", {"schema": 1, "template_version": "test",
            "base_release": "fixture", "native_execution_guard_required": True, "files": entries})

    def write_json(self, path, value, original=False):
        path.parent.mkdir(parents=True, exist_ok=True)
        text = json.dumps(value, indent=2) + "\n"
        data = (("\ufeff" + text.replace("\n", "\r\n")) if original else text).encode("utf-8")
        path.write_bytes(data)
        return data

    def fixture(self, project):
        scope = self.control / "projects" / project
        workspace = self.root / (project + "-workspace")
        workspace.mkdir()
        old = scope / "releases/old"
        old.mkdir(parents=True)
        namespace = "ultron-station" if project == "station" else project + "-private"
        local = "station" if project == "station" else namespace
        descriptor = {"schema": 1, "id": project, "name": project, "root": str(workspace),
            "control_root_ref": str(self.control), "config_dir": str(scope / "config"),
            "integration_contract": {"memory_namespace": namespace, "session_registry_root": str(scope)}}
        original = {}
        original[scope / "project-descriptor.json"] = self.write_json(scope / "project-descriptor.json", descriptor, True)
        (old / "project-descriptor.json").write_bytes(original[scope / "project-descriptor.json"])
        manifest_path = old / "release-manifest.json"
        self.write_json(manifest_path, {"schema": 1, "release_id": "old", "project": project,
            "files": [{"path": "project-descriptor.json", "sha256": upgrade.sha_file(old / "project-descriptor.json")}]})
        binding = {"schema": 1, "id": project, "release_id": "old", "release_dir": str(old),
                   "manifest_path": str(manifest_path), "manifest_sha256": upgrade.sha_file(manifest_path),
                   "entry": "project_entry.py", "source_relative": "src"}
        original[scope / "controller-binding.json"] = self.write_json(scope / "controller-binding.json", binding, True)
        original[scope / "config/jev-director.json"] = self.write_json(scope / "config/jev-director.json",
                                                                       {"enabled": False, "marker": "preserve"}, True)
        original[scope / "config/projects.json"] = self.write_json(scope / "config/projects.json",
            {project: {"root": str(workspace), "memory": str(self.control / "memory" / local), "enabled": True}}, True)
        original[scope / "config/obsidian-bridge.json"] = self.write_json(scope / "config/obsidian-bridge.json",
            {"enabled": True, "projects": {project: namespace}, "marker": "preserve memory binding"}, True)
        for path in (workspace / "CONTEXT.md", self.control / "memory" / local / "STATE.md"):
            path.parent.mkdir(parents=True, exist_ok=True)
            original[path] = b"\xef\xbb\xbfExisting context and history\r\nDo not change\r\n"
            path.write_bytes(original[path])
        return scope, workspace, original

    def test_four_targets_activate_same_sealed_descriptor_and_restore_original_bytes(self):
        for index, project in enumerate(("rpminc", "personal", "station", "tcna", "smurfit", "future-client"), 1):
            with self.subTest(project=project):
                scope, _, original = self.fixture(project)
                plan = upgrade.make_upgrade_plan(project, self.control, kit_dir=self.kit, plan_id=str(index)*32)
                receipt = upgrade.apply_upgrade(plan, session_stopped=True)
                self.assertEqual(receipt["status"], "ready")
                self.assertEqual((scope / "project-descriptor.json").read_bytes(),
                                 (Path(plan["release_dir"]) / "project-descriptor.json").read_bytes())
                installed = json.loads((scope / "project-descriptor.json").read_text(encoding="utf-8"))
                self.assertEqual(installed["integration_contract"]["local_memory_namespace"],
                                 "station" if project == "station" else project + "-private")
                for path, data in original.items():
                    if path.name not in {"project-descriptor.json", "controller-binding.json", "jev-director.json"}:
                        self.assertEqual(path.read_bytes(), data, str(path))
                upgrade.rollback_upgrade(plan, receipt, session_stopped=True)
                for path, data in original.items():
                    self.assertEqual(path.read_bytes(), data, str(path))

    def test_active_session_blocks_activation_and_writes_no_project_files(self):
        _, _, original = self.fixture("tcna")
        plan = upgrade.make_upgrade_plan("tcna", self.control, kit_dir=self.kit)
        with patch.object(upgrade, "_session_stopped", return_value=False):
            with self.assertRaises(upgrade.ProvisionError):
                upgrade.apply_upgrade(plan, session_stopped=True)
        self.assertFalse(Path(plan["release_dir"]).exists())
        for path, data in original.items():
            self.assertEqual(path.read_bytes(), data)

    def test_retired_reserved_and_traversal_projects_cannot_upgrade(self):
        for project in ('trr', 'therealreal', 'con', '../personal', 'UPPER', 'a'*49):
            with self.subTest(project=project), self.assertRaises(upgrade.ProvisionError):
                upgrade.make_upgrade_plan(project, self.control, kit_dir=self.kit)

    def test_future_project_requires_matching_sealed_descriptor(self):
        scope, _, _ = self.fixture('smurfit')
        descriptor = upgrade.read_json(scope / 'project-descriptor.json')
        descriptor['name'] = 'unsealed mutation'
        self.write_json(scope / 'project-descriptor.json', descriptor)
        with self.assertRaisesRegex(upgrade.ProvisionError, 'descriptors do not agree'):
            upgrade.make_upgrade_plan('smurfit', self.control, kit_dir=self.kit)

    def test_stale_descriptor_change_is_not_overwritten(self):
        scope, _, _ = self.fixture("personal")
        plan = upgrade.make_upgrade_plan("personal", self.control, kit_dir=self.kit)
        descriptor = upgrade.read_json(scope / "project-descriptor.json")
        descriptor["name"] = "New owner modification"
        updated = self.write_json(scope / "project-descriptor.json", descriptor)
        with self.assertRaises(upgrade.ProvisionError):
            upgrade.apply_upgrade(plan, session_stopped=True)
        self.assertEqual((scope / "project-descriptor.json").read_bytes(), updated)

    def test_integration_plan_preserves_frontdoor_generation_other_hooks_and_binds_real_entry(self):
        control = Path("C:/AI-Control")
        scope = control / "projects/tcna"
        release = scope / "releases/new"
        workspace = Path("D:/LupItA-Work/TCNA")
        plan = {"project": "tcna", "control_root": str(control), "release_dir": str(release),
                "binding": {"manifest_sha256": "a"*64},
                "descriptor_text": json.dumps({"root": str(workspace), "name": "TCNA AI",
                    "integration_contract": {"memory_namespace": "tcna-private"}})}
        frontdoor = {"schema": 1, "project": "tcna", "enabled": True,
                     "generation": "unchanged", "activated_utc": "2026-10-19T00:00:00+00:00"}
        other_hook = {"PostToolUse": [{"command": "preserve-existing"}]}
        registry_path = control / "project-cli-template/project-registry.json"
        registry = {"schema": 1, "projects": {
            "personal": {"root": "D:/LupItA-Work/PERSONAL", "release_dir": "preserve-private-release"},
            "tcna": {"root": "old", "release_dir": "old", "provisioned_by": "preserved-owner-metadata"}}}
        values = {str(scope / "config/jev.json"): {"mode": "guarded", "max_calls_per_day": 99},
                  str(scope / "config/frontdoor.json"): frontdoor,
                  str(workspace / ".agents/hooks.json"): {"other-hook": other_hook},
                  str(registry_path): registry}
        with patch.object(Path, "is_file", return_value=True), \
             patch.object(upgrade, "read_json", side_effect=lambda path: json.loads(json.dumps(values[str(path)]))), \
             patch.object(repair, "python_short_path", return_value="C:\\PYTHON~1\\python.exe"):
            changes = repair.integration_changes(plan)
        updated = json.loads(changes[scope / "config/frontdoor.json"])
        self.assertEqual(updated["generation"], frontdoor["generation"])
        self.assertEqual(updated["activated_utc"], frontdoor["activated_utc"])
        self.assertEqual(updated["native_hook_path"], str(release / "project_director_hook.py"))
        hooks = json.loads(changes[workspace / ".agents/hooks.json"])
        self.assertEqual(hooks["other-hook"], other_hook)
        config = json.loads(changes[scope / "config/jev.json"])
        self.assertEqual(config["mode"], "director")
        self.assertEqual(config["director_projects"], ["tcna"])
        self.assertEqual(config["max_calls_per_day"], 99)
        wrapper = changes[scope / "work-tcna.ps1"].decode()
        self.assertIn(str(release), wrapper)
        self.assertIn("project_entry.py", wrapper)
        self.assertNotIn("@@", wrapper)
        command_skill = changes[workspace / '.agents/skills/command/SKILL.md'].decode()
        self.assertIn(str(scope / 'work-tcna.ps1'), command_skill)
        self.assertIn('before inference', command_skill)
        self.assertIn('zero model calls', command_skill)
        self.assertIn('native_command_hook.py', hooks['project-director-continuity']['PreInvocation'][0]['command'])
        self.assertIn('project_director_hook.py', hooks['project-director-continuity']['Stop'][0]['command'])
        self.assertNotIn('work-rpm.ps1', command_skill)
        start = changes[scope / "Start-tcna-AI.ps1"].decode()
        self.assertIn("Start-Current-AI.ps1", start)
        published = json.loads(changes[registry_path])
        self.assertEqual(published["projects"]["personal"], registry["projects"]["personal"])
        target = published["projects"]["tcna"]
        self.assertEqual(target["provisioned_by"], "preserved-owner-metadata")
        self.assertEqual(target["release_dir"], str(release))
        self.assertEqual(target["root"], str(workspace))
        self.assertEqual(target["descriptor"], str(scope / "project-descriptor.json"))
        self.assertEqual(target["descriptor_sha256"], hashlib.sha256(plan["descriptor_text"].encode()).hexdigest())
        self.assertEqual(target["manifest_sha256"], plan["binding"]["manifest_sha256"])
        self.assertEqual(changes[control / "project-cli-template/statusline_dispatcher.py"],
                         (KIT / "statusline_dispatcher.py").read_text(encoding="utf-8").encode("utf-8"))

    def test_partial_integration_failure_restores_backups_byte_for_byte(self):
        scope, workspace, original = self.fixture("personal")
        integration = scope / "work-personal.ps1"
        original[integration] = b"\xef\xbb\xbf# original wrapper\r\nexit 0\r\n"
        integration.write_bytes(original[integration])
        fail_path = workspace / ".agents/hooks.json"
        failed = False
        original_atomic = upgrade._atomic_text
        def fail_once(path, text):
            nonlocal failed
            if Path(path) == fail_path and not failed:
                failed = True
                raise OSError("synthetic write failure")
            return original_atomic(path, text)
        with patch.object(repair, "KIT", self.kit), \
             patch.object(repair, "integration_changes", return_value={integration: b"# new wrapper\n", fail_path: b"{}\n"}), \
             patch.object(upgrade, "_atomic_text", side_effect=fail_once):
            with self.assertRaisesRegex(OSError, "synthetic write failure"):
                repair.apply("personal", self.control, self.root / "evidence")
        for path, data in original.items():
            self.assertEqual(path.read_bytes(), data, str(path))
        self.assertFalse(fail_path.exists())


if __name__ == "__main__":
    unittest.main()
