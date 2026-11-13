"""Context/WAL preservation and offline activation/rollback fault tests."""
from __future__ import annotations

import base64
from contextlib import closing
from datetime import datetime, timezone
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import time
from types import SimpleNamespace, ModuleType
import unittest
from unittest.mock import patch, Mock

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"


def load(name, filename):
    spec = importlib.util.spec_from_file_location(name, SCRIPTS / filename)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


snap = load("prevention_snapshot_test", "snapshot_prevention_state.py")
deploy = load("prevention_deploy_test", "deploy_prevention_release.py")


def write(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value), encoding="utf-8")


class PreventionReleaseTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name).resolve()
        self.control = self.base / "control"
        self.scope = self.control / "projects/tcna"
        self.workspace = self.base / "workspace"
        self.workspace.mkdir()
        self.descriptor = {"schema": 1, "id": "tcna", "root": str(self.workspace),
                           "control_root_ref": str(self.control), "config_dir": str(self.scope / "config")}
        write(self.scope / "project-descriptor.json", self.descriptor)
        self.release = self.scope / "releases/test-release"
        write(self.release / "project-descriptor.json", self.descriptor)
        write(self.release / "release-manifest.json", {"files": [
            {"path": "project-descriptor.json", "sha256": snap.digest(self.release / "project-descriptor.json")}]})
        write(self.scope / "controller-binding.json", {"release_dir": str(self.release),
            "manifest_path": str(self.release / "release-manifest.json"),
            "manifest_sha256": snap.digest(self.release / "release-manifest.json")})
        self.launcher = self.scope / "Start-Current-AI.ps1"
        self.launcher.write_text("# old launch pointer", encoding="utf-8")
        write(self.scope / "config/console.json", {"schema": 1, "backend": "legacy", "keep_me": True})
        self.history = self.scope / "runtime/recovery-console/history.jsonl"
        self.history.parent.mkdir(parents=True)
        self.history.write_text('{"project":"tcna","message":"old context"}\n', encoding="utf-8")
        self.thread_id = "11111111-1111-4111-8111-111111111111"
        write(self.history.with_name("codex-thread.json"), {"thread_id": self.thread_id,
              "project": "tcna", "root": str(self.workspace)})
        self.host = self.control / "project-console/test-host"
        self.host.mkdir(parents=True)
        files = {}
        for name in deploy.FILES:
            (self.host / name).write_text("# inert fixture module\n", encoding="utf-8")
            files[name] = snap.digest(self.host / name)
        write(self.host / "manifest.json", {"schema": 1, "kind": "prevention-console-host",
                                           "files": files, "tests": "passed"})

    def snapshot(self):
        target = self.base / "snapshot"
        snap.snapshot(self.control, ["tcna"], target)
        return target

    def plan(self):
        return deploy.prepare_activation(self.control, "tcna", self.host, self.snapshot(), self.base / "deployment")

    def test_sqlite_online_backup_includes_uncheckpointed_wal(self):
        source = self.scope / "runtime/telemetry/events.sqlite"
        source.parent.mkdir(parents=True)
        writer = sqlite3.connect(source)
        self.addCleanup(writer.close)
        writer.execute("pragma journal_mode=WAL")
        writer.execute("pragma wal_autocheckpoint=0")
        writer.execute("create table events (message text)")
        writer.execute("insert into events values ('committed-only-in-wal')")
        writer.commit()
        wal = Path(str(source) + "-wal")
        self.assertGreater(wal.stat().st_size, 0)
        before = snap.digest(wal)
        backup = self.snapshot()
        manifest = snap.verify_snapshot(backup)
        entry = next(x for x in manifest["files"] if x["source"] == str(source))
        self.assertIn("including-wal", entry["method"])
        with closing(sqlite3.connect(backup / entry["snapshot"])) as target:
            self.assertEqual(target.execute("select * from events").fetchall(), [("committed-only-in-wal",)])
        self.assertEqual(before, snap.digest(wal))
        self.assertFalse(any(x["source"].endswith(("-wal", "-shm")) for x in manifest["files"]))

    def test_snapshot_only_owns_project_and_its_memory_namespace(self):
        vault = self.base / "vault"
        write(self.scope / "config/obsidian-bridge.json", {"vault": str(vault), "projects": {"tcna": "cli-tcna-test"}})
        (vault / "projects/cli-tcna-test").mkdir(parents=True)
        (vault / "projects/cli-tcna-test/STATE.md").write_text("own context", encoding="utf-8")
        (vault / "projects/another").mkdir(parents=True)
        (vault / "projects/another/STATE.md").write_text("other context", encoding="utf-8")
        write(self.history.with_name("auth.json"), {"token": "never-copy-test-secret"})
        self.history.with_name(".env").write_text("TOKEN=never-copy", encoding="utf-8")
        backup = self.snapshot()
        manifest = snap.verify_snapshot(backup)
        sources = [x["source"] for x in manifest["files"]]
        self.assertTrue(any("cli-tcna-test" in x for x in sources))
        self.assertFalse(any("another" in x or "auth.json" in x or x.endswith(".env") for x in sources))
        self.assertEqual(self.history.read_text(encoding="utf-8"), '{"project":"tcna","message":"old context"}\n')

    def test_existing_snapshot_is_never_reused_or_overwritten(self):
        self.snapshot()
        with self.assertRaises(FileExistsError):
            self.snapshot()

    def test_native_codex_snapshot_selects_exact_bound_thread_not_other_context(self):
        home = self.base / "user"
        folder = home / ".codex/sessions/2026/11/12"
        folder.mkdir(parents=True)
        own = folder / ("rollout-2026-11-12-" + self.thread_id + ".jsonl")
        own.write_text(json.dumps({"type": "session_meta", "payload": {
            "id": self.thread_id, "cwd": str(self.workspace)}}) + '\n{"context":"own"}\n', encoding="utf-8")
        other = folder / "rollout-other-thread.jsonl"
        other.write_text('{"secret":"unrelated history"}\n', encoding="utf-8")
        with patch.object(snap.Path, "home", return_value=home):
            manifest = snap.verify_snapshot(self.snapshot())
        rows = [row for row in manifest["files"] if "native-codex" in row["snapshot"]]
        self.assertEqual([row["source"] for row in rows], [str(own)])
        self.assertFalse(any(row["source"] == str(other) for row in manifest["files"]))
        self.assertEqual(own.read_bytes(), (self.base / "snapshot" / rows[0]["snapshot"]).read_bytes())

    def test_native_codex_rejects_matching_filename_with_wrong_root(self):
        home = self.base / "user"
        folder = home / ".codex/archived_sessions"
        folder.mkdir(parents=True)
        file = folder / ("rollout-" + self.thread_id + ".jsonl")
        file.write_text(json.dumps({"type": "session_meta", "payload": {
            "id": self.thread_id, "cwd": str(self.base / "another-project")}}) + "\n", encoding="utf-8")
        with patch.object(snap.Path, "home", return_value=home):
            with self.assertRaisesRegex(ValueError, "does not match"):
                snap.discover_codex_rollouts(self.control, "tcna")

    def test_snapshot_rejects_secret_scope_and_destination_within_source(self):
        with self.assertRaises(ValueError):
            snap.snapshot(self.control, [], self.base / "backup", extra_context={"bad": self.base / "auth.json"})
        with self.assertRaises(ValueError):
            snap.snapshot(self.control, ["tcna"], self.control / "backup")

    def test_snapshot_tamper_blocks_activation(self):
        plan = self.plan()
        manifest = snap.verify_snapshot(Path(plan["snapshot"]))
        (Path(plan["snapshot"]) / manifest["files"][0]["snapshot"]).write_bytes(b"tamper")
        with self.assertRaises(ValueError):
            deploy.apply_activation(plan)
        self.assertEqual(self.launcher.read_text(encoding="utf-8"), "# old launch pointer")

    def test_activation_and_rollback_never_restore_newer_context(self):
        plan = self.plan()
        old_thread = self.history.with_name("codex-thread.json").read_bytes()
        receipt = deploy.apply_activation(plan)
        self.assertEqual(receipt["status"], "activated")
        settings = json.loads((self.scope / "config/console.json").read_text(encoding="utf-8"))
        self.assertTrue(settings["keep_me"])
        self.assertEqual(settings["backend"], "conversation")
        self.assertIn("guarded_tools.py", self.launcher.read_text(encoding="utf-8-sig"))
        with self.history.open("a", encoding="utf-8") as history:
            history.write('{"message":"new context after deployment"}\n')
        current_history = self.history.read_bytes()
        rollback = deploy.rollback_activation(plan, receipt)
        self.assertFalse(rollback["history_restored"])
        self.assertEqual(self.history.read_bytes(), current_history)
        self.assertEqual(self.history.with_name("codex-thread.json").read_bytes(), old_thread)
        self.assertEqual(self.launcher.read_text(encoding="utf-8"), "# old launch pointer")
        self.assertTrue(self.host.exists())

    def test_active_console_blocks_activation_without_stopping_it(self):
        plan = self.plan()
        with deploy._lock(self.history.parent / "console.lock"):
            with self.assertRaisesRegex(RuntimeError, "active or locked"):
                deploy.apply_activation(plan)
        self.assertEqual(self.launcher.read_text(encoding="utf-8"), "# old launch pointer")
        self.assertFalse((self.base / "deployment").exists())

    def test_active_legacy_launcher_blocks_activation(self):
        plan = self.plan()
        with deploy._lock(self.scope / "runtime/remote-sessions/tcna/launcher.lock"):
            with self.assertRaises(RuntimeError):
                deploy.apply_activation(plan)

    def test_stale_plan_and_newer_settings_are_not_overwritten(self):
        plan = self.plan()
        config = self.scope / "config/console.json"
        config.write_text('{"backend":"other"}', encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "stale"):
            deploy.apply_activation(plan)
        self.assertEqual(config.read_text(encoding="utf-8"), '{"backend":"other"}')

    def test_rollback_refuses_newer_configuration(self):
        plan = self.plan()
        receipt = deploy.apply_activation(plan)
        config = self.scope / "config/console.json"
        config.write_text('{"new":"operator change"}', encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "Newer launcher/config"):
            deploy.rollback_activation(plan, receipt)
        self.assertEqual(config.read_text(encoding="utf-8"), '{"new":"operator change"}')

    def test_failure_after_config_write_restores_config_not_history(self):
        plan = self.plan()
        original = deploy._atomic
        calls = []
        def fail_once(path, data):
            if Path(path) == self.launcher and not calls:
                calls.append(True)
                raise OSError("injected activation failure")
            return original(path, data)
        before = self.history.read_bytes()
        with patch.object(deploy, "_atomic", side_effect=fail_once):
            with self.assertRaises(OSError):
                deploy.apply_activation(plan)
        self.assertEqual(self.launcher.read_text(encoding="utf-8"), "# old launch pointer")
        self.assertEqual(self.history.read_bytes(), before)
        self.assertEqual(json.loads((self.scope / "config/console.json").read_text())["backend"], "legacy")

    def test_recomputed_plan_hash_cannot_inject_executable_launcher(self):
        plan = self.plan()
        data = b"# changed by attacker\nWrite-Host 'do not execute'"
        plan["new_launcher"] = base64.b64encode(data).decode("ascii")
        plan["new_launcher_sha256"] = hashlib.sha256(data).hexdigest()
        plan["plan_sha256"] = deploy._seal(plan)
        with self.assertRaisesRegex(ValueError, "differs from verified"):
            deploy.apply_activation(plan)

    def test_host_tamper_or_controller_pointer_change_blocks_plan(self):
        plan = self.plan()
        (self.host / "guarded_tools.py").write_text("# changed", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "integrity"):
            deploy.apply_activation(plan)

    def controller_upgrade_fixture(self):
        descriptor_path = self.scope / "project-descriptor.json"
        binding_path = self.scope / "controller-binding.json"
        original = {path: path.read_bytes() for path in (descriptor_path, binding_path)}
        upgraded = {**self.descriptor, "controller_template_version": "fixture-new"}
        release = self.scope / "releases/new-controller"
        def check_lock():
            with self.assertRaisesRegex(RuntimeError, "active or locked"):
                with deploy._lock(self.history.parent / "console.lock"):
                    self.fail("Console lock was released between transaction steps")
        def apply(plan, *, session_stopped=False):
            self.assertTrue(session_stopped)
            check_lock()
            write(release / "project-descriptor.json", upgraded)
            write(release / "release-manifest.json", {"files": [{"path": "project-descriptor.json",
                  "sha256": snap.digest(release / "project-descriptor.json")}]})
            write(descriptor_path, upgraded)
            write(binding_path, {"release_dir": str(release),
                  "manifest_path": str(release / "release-manifest.json"),
                  "manifest_sha256": snap.digest(release / "release-manifest.json")})
            return {"status": "ready", "project": "tcna", "plan_id": "fixture"}
        def rollback(plan, receipt, *, session_stopped=False):
            self.assertTrue(session_stopped)
            check_lock()
            for path, data in original.items():
                path.write_bytes(data)
            return {"status": "rolled_back"}
        return SimpleNamespace(apply_upgrade=apply, rollback_upgrade=rollback), original

    def test_combined_activation_keeps_idle_lock_and_rollback_preserves_new_context(self):
        backup = self.snapshot()
        upgrade, original = self.controller_upgrade_fixture()
        plan = {"control_root": str(self.control), "project": "tcna", "plan_id": "fixture"}
        evidence = self.base / "combined"
        with patch.object(deploy, "_upgrade_module", return_value=upgrade):
            result = deploy.activate_release(plan, self.host, backup, evidence, supplemental_snapshots=[backup])
            self.assertEqual(result["status"], "activated")
            self.assertEqual(result["supplemental_snapshots"][0]["manifest_sha256"], snap.digest(backup / "manifest.json"))
            self.assertEqual(json.loads((self.scope / "project-descriptor.json").read_text())["controller_template_version"], "fixture-new")
            with self.history.open("a", encoding="utf-8") as stream:
                stream.write('{"message":"after deployment"}\n')
            newer_history = self.history.read_bytes()
            rollback = deploy.rollback_release(evidence)
        self.assertEqual(rollback["status"], "rolled_back")
        self.assertEqual(self.history.read_bytes(), newer_history)
        for path, data in original.items():
            self.assertEqual(path.read_bytes(), data)
        self.assertEqual(self.launcher.read_text(), "# old launch pointer")

    def test_combined_failed_host_activation_restores_controller_under_same_lock(self):
        backup = self.snapshot()
        upgrade, original = self.controller_upgrade_fixture()
        plan = {"control_root": str(self.control), "project": "tcna", "plan_id": "fixture"}
        before = self.history.read_bytes()
        with (patch.object(deploy, "_upgrade_module", return_value=upgrade),
              patch.object(deploy, "_apply_activation_locked", side_effect=RuntimeError("host refused"))):
            with self.assertRaisesRegex(RuntimeError, "host refused"):
                deploy.activate_release(plan, self.host, backup, self.base / "combined")
        self.assertEqual(self.history.read_bytes(), before)
        for path, data in original.items():
            self.assertEqual(path.read_bytes(), data)

    def test_expired_lease_cannot_bypass_idle_lock(self):
        plan = self.plan()
        with deploy.idle_guard(self.control, "tcna") as lease:
            pass
        with self.assertRaisesRegex(RuntimeError, "held project idle lock"):
            deploy._apply_activation_locked(plan, lease)

    def test_blank_template_uses_guarded_frontend_for_new_project_id(self):
        template = ROOT / "templates/project-cli-kit/runtime_templates.py"
        namespace = {}
        exec(compile(template.read_bytes(), str(template), "exec"), namespace)
        descriptor = {**self.descriptor, "id": "future-client"}
        package = ModuleType("work_control")
        config = ModuleType("work_control.config")
        config.project_descriptor = lambda: descriptor
        config.load_projects = Mock(return_value={"future-client": descriptor})
        frontend = ModuleType("project_console")
        frontend.main = Mock(return_value=17)
        sessions = ModuleType("console_session")
        console = self.release / "console"
        console.mkdir()
        for name in ("guarded_tools.py", "guarded_command.py", "guarded_worker.py", "agy_conversation.py", "console_display.py", "console_live.py"):
            (console / name).write_text("# guarded fixture", encoding="utf-8")
        launcher = {"__file__": str(self.release / "project_launcher.py"), "__name__": "fixture_launcher"}
        with (patch.dict(sys.modules, {"work_control": package, "work_control.config": config,
                                      "project_console": frontend, "console_session": sessions}),
              patch.object(sys, "argv", ["project_launcher.py", "--resume"]),
              patch.object(sys, "path", sys.path[:]), patch.dict(os.environ)):
            exec(compile(namespace["LAUNCHER"], launcher["__file__"], "exec"), launcher)
            self.assertEqual(launcher["main"](), 17)
            self.assertEqual(sys.argv[1:], ["--project", "future-client", "--control", str(self.control), "--resume"])
            self.assertEqual(frontend.IDS, {"future-client"})
            self.assertEqual(sessions.PROJECTS, {"future-client"})
            for required_name in ("guarded_worker.py", "console_display.py", "console_live.py"):
                required = console / required_name
                raw = required.read_bytes()
                required.unlink()
                with self.assertRaisesRegex(RuntimeError, "no native fallback"):
                    launcher["main"]()
                required.write_bytes(raw)
        frontend.main.assert_called_once()

    def certified_agy_fixture(self):
        repo = self.base / "certified-repo"
        source = repo / "src/work_control"
        source.mkdir(parents=True)
        (source / "__init__.py").write_text("", encoding="utf-8")
        (source / "config.py").write_text("from pathlib import Path\nclass ConfigError(RuntimeError): pass\ndef control_root(): return Path('.')\n", encoding="utf-8")
        (source / "guard_state.py").write_text("from pathlib import Path\ndef shared_root(root=None): return Path(root).resolve()\n", encoding="utf-8")
        (source / "codex_accounts.py").write_text("def normalized_email(value): return value.casefold() if isinstance(value, str) and '@' in value else None\n", encoding="utf-8")
        for name in ("agy_controlled.py", "agy_models.py"):
            (source / name).write_bytes((ROOT / "src/work_control" / name).read_bytes())
        runtime = self.base / "agy-inert.exe"
        runtime.write_bytes(b"not an executable; hash fixture only")
        approved = self.base / "approved-adapter.py"
        approved.write_bytes((self.host / "agy_conversation.py").read_bytes())
        model = "gemini-3.8-flash-low"
        gate = deploy._source_module(repo, "agy_controlled")
        proof = self.base / "accepted-agy.json"
        write(proof, {"adapter": gate.ADAPTER, "account_email": "fixture@example.invalid", "adapter_sha256": snap.digest(approved),
                      "runtime_sha256": snap.digest(runtime), "eligible_models": [model],
                      "checks": {key: True for key in gate.REQUIRED_CHECKS}})
        write(self.control / "config/agy-controlled.json", {
            "schema": 1, "adapter": gate.ADAPTER, "account_email": "fixture@example.invalid", "adapter_path": str(approved),
            "adapter_sha256": snap.digest(approved), "runtime_path": str(runtime),
            "runtime_sha256": snap.digest(runtime), "acceptance_path": str(proof),
            "acceptance_sha256": snap.digest(proof), "models": [model]})
        write(self.control / "runtime/agy-models.json", {"version": 1, "fetched_at": time.time(), "models": [
            {"id": model, "label": "Gemini Flash Low", "effort": "low", "pool": "antigravity_gemini"}]})
        return repo, model

    def test_agy_readiness_requires_certificate_fresh_catalog_and_exact_host_bytes(self):
        repo, model = self.certified_agy_fixture()
        before = self.history.read_bytes()
        configs = {p: p.read_bytes() for p in (self.control / "config/agy-controlled.json",
                                               self.control / "runtime/agy-models.json")}
        with patch("subprocess.run", side_effect=AssertionError("Provider process must not start")):
            report = deploy.verify_agy_reentry(repo, self.control, self.host)
        self.assertEqual(report["eligible_models"], [model])
        self.assertTrue(report["catalog_cached_only"])
        self.assertFalse(report["pool_flags_changed"])
        self.assertEqual(self.history.read_bytes(), before)
        for path, raw in configs.items():
            self.assertEqual(path.read_bytes(), raw)

    def test_agy_readiness_rejects_stale_catalog_without_refreshing(self):
        repo, _ = self.certified_agy_fixture()
        cache = self.control / "runtime/agy-models.json"
        value = json.loads(cache.read_text())
        value["fetched_at"] = time.time() - 3600
        write(cache, value)
        with patch("subprocess.run", side_effect=AssertionError("No refresh permitted")):
            with self.assertRaisesRegex(RuntimeError, "No fresh local AGY catalog"):
                deploy.verify_agy_reentry(repo, self.control, self.host)

    def test_retired_gpt_does_not_block_gemini_deployment_or_change_certificate(self):
        repo, gemini = self.certified_agy_fixture()
        certificate_path = self.control / "config/agy-controlled.json"
        certificate = json.loads(certificate_path.read_text())
        proof_path = Path(certificate["acceptance_path"])
        proof = json.loads(proof_path.read_text())
        gpt = "gpt-oss-120b-medium"
        certificate["models"].append(gpt)
        proof["eligible_models"].append(gpt)
        certificate["model_not_after"] = proof["model_not_after"] = {gpt: "2026-11-18T00:00:00Z"}
        write(proof_path, proof)
        certificate["acceptance_sha256"] = snap.digest(proof_path)
        write(certificate_path, certificate)
        before = {path: path.read_bytes() for path in (certificate_path, proof_path, self.history)}
        gate = deploy._source_module(repo, "agy_controlled")
        # The current cache contains Gemini only; no provider refresh is allowed.
        with patch("subprocess.run", side_effect=AssertionError("No provider call permitted")), \
             patch.object(gate, "_utc_now", return_value=datetime(2026, 11, 17, tzinfo=timezone.utc)):
            with self.assertRaisesRegex(ValueError, "absent from the current local catalog"):
                deploy.verify_agy_reentry(repo, self.control, self.host)
        with patch("subprocess.run", side_effect=AssertionError("No provider call permitted")), \
             patch.object(gate, "_utc_now", return_value=datetime(2026, 11, 18, tzinfo=timezone.utc)):
            report = deploy.verify_agy_reentry(repo, self.control, self.host)
        self.assertEqual(report["eligible_models"], [gemini])
        self.assertEqual(report["provider_calls"], 0)
        self.assertTrue(report["catalog_cached_only"])
        for path, raw in before.items():
            self.assertEqual(path.read_bytes(), raw)

    def test_agy_readiness_rejects_unaccepted_staged_adapter(self):
        repo, _ = self.certified_agy_fixture()
        adapter = self.host / "agy_conversation.py"
        adapter.write_bytes(b"# another adapter revision")
        manifest_path = self.host / "manifest.json"
        manifest = json.loads(manifest_path.read_text())
        manifest["files"][adapter.name] = snap.digest(adapter)
        write(manifest_path, manifest)
        with self.assertRaisesRegex(ValueError, "differs from the certified revision"):
            deploy.verify_agy_reentry(repo, self.control, self.host)

    def test_stage_rejects_stale_or_missing_test_evidence(self):
        receipt = self.base / "build-receipt.json"
        write(receipt, {"tests": "passed", "source_sha256": "stale"})
        with self.assertRaisesRegex(ValueError, "does not match"):
            deploy.build_host(ROOT, self.control, receipt)

    def test_stage_requires_current_test_receipt_and_seals_all_console_modules(self):
        repo = self.base / "repo"
        scripts = repo / "scripts"
        scripts.mkdir(parents=True)
        (repo / "pyproject.toml").write_text('[project]\nname="fixture"\nversion="1.0"\n', encoding="utf-8")
        (scripts / "module_ci.py").write_bytes((SCRIPTS / "module_ci.py").read_bytes())
        for name in (*deploy.FILES, *deploy.OPTIONAL_FILES):
            (scripts / name).write_text("# inert fixture\n", encoding="utf-8")
        receipt_dir = repo / ".artifacts"
        receipt_dir.mkdir()
        (receipt_dir / "tests.log").write_text("fixture tests passed\n", encoding="utf-8")
        ci = load("module_ci_fixture_hash", "module_ci.py")
        receipt = receipt_dir / "build-receipt.json"
        write(receipt, {"tests": "passed", "source_sha256": ci.source_digest(repo),
                        "test_log_sha256": snap.digest(receipt_dir / "tests.log")})
        host = deploy.build_host(repo, self.control, receipt)
        manifest = deploy.verify_host(host)
        self.assertEqual(set(manifest["files"]), set(deploy.FILES + deploy.OPTIONAL_FILES))
        self.assertEqual(deploy.build_host(repo, self.control, receipt), host)
        (scripts / "guarded_tools.py").write_text("# changed after tests", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "does not match"):
            deploy.build_host(repo, self.control, receipt)


if __name__ == "__main__":
    unittest.main()
