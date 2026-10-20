import hashlib
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch
import zipfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from work_control import portable, request_api

REPO = Path(__file__).resolve().parents[1]


class PortableRuntimeTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.runtime = self.root / "runtime"
        self.workspace = self.root / "project"
        portable.initialize(self.runtime, self.workspace, "blank-project")
        self.environment = patch.dict(os.environ, {"AI_CONTROL_ROOT": str(self.runtime)}, clear=False)
        self.environment.start()
        self.addCleanup(self.environment.stop)
        self.request = {"schema_version": 1, "request_id": "test-request-1234", "project": "blank-project",
                        "task": "Explain the synthetic context", "context": [{"source": "fixture", "text": "Only the test fact"}],
                        "mode": "meeting", "complexity": "complex", "latency_budget_ms": 20000}

    def test_blank_bootstrap_has_no_live_identity_and_refuses_overwrite(self):
        files = list((self.runtime / "memory").rglob("*.md"))
        self.assertGreater(len(files), 0)
        accounts = json.loads((self.runtime / "config/codex-accounts.json").read_text())
        self.assertEqual(accounts["accounts"], {})
        jev = json.loads((self.runtime / "config/jev.json").read_text())
        self.assertEqual((jev["mode"], jev["programmatic_role"]), ("director", "shadow"))
        self.assertFalse(jev["automatic_takeover"])
        with self.assertRaises(ValueError):
            portable.initialize(self.runtime, self.workspace, "blank-project")

    def test_shell_status_never_contacts_a_provider(self):
        import io
        from contextlib import redirect_stdout
        with patch("builtins.input", side_effect=["/status", "/exit"]), \
             patch("work_control.request_api.dispatch_request") as dispatch, redirect_stdout(io.StringIO()) as output:
            self.assertEqual(portable.interactive(self.runtime, "blank-project"), 0)
        dispatch.assert_not_called()
        self.assertIn("unbound", output.getvalue())

    def test_bootstrap_catalog_excludes_enterprise_and_never_assumes_available_quota(self):
        catalog = self.root / "catalog.json"
        raw = {"profiles": {"external": {"agent": "codex", "pool": "openai_enterprise"}}, "modes": {}}
        catalog.write_text(json.dumps(raw), encoding="utf-8")
        with self.assertRaises(ValueError):
            portable.initialize(self.root / "second-runtime", self.root / "second-project", "new-project", catalog=catalog)
        self.assertFalse((self.root / "second-runtime").exists())
        raw["profiles"]["external"]["pool"] = "openai_personal"
        catalog.write_text(json.dumps(raw), encoding="utf-8")
        portable.initialize(self.root / "second-runtime", self.root / "second-project", "new-project", catalog=catalog)
        usage = json.loads((self.root / "second-runtime/config/usage.json").read_text())
        self.assertTrue(all(row["status"] == "unknown" and row["remaining_percent"] is None for row in usage["pools"].values()))

    def test_contract_context_scope_and_request_id_are_preserved(self):
        received = []
        def backend(request):
            received.append(request)
            self.assertEqual(os.environ["AI_CONTROL_HEADLESS_WORKER"], "1")
            return request_api.response(request["request_id"], "returned", answer="Fixture response",
                                        evidence=[{"kind": "offline_stub"}])
        first = request_api.dispatch_request(self.request, backend)
        self.assertEqual(request_api.dispatch_request(self.request, backend), first)
        self.assertEqual(len(received), 1)
        self.assertEqual(received[0]["context"], self.request["context"])
        self.assertEqual(first["status"], "returned")
        conflict = request_api.dispatch_request({**self.request, "task": "Different task"}, backend)
        self.assertEqual(conflict["error"]["code"], "request_id_conflict")

    def test_unknown_project_and_disabled_execution_never_reach_provider(self):
        with patch("work_control.jev_router._send_request") as provider:
            result = request_api.dispatch_request({**self.request, "project": "foreign"})
            self.assertEqual(result["status"], "blocked")
            result = request_api.dispatch_request(self.request)
            self.assertEqual(result["status"], "blocked")
            provider.assert_not_called()

    def test_interrupted_request_is_never_resent(self):
        def interrupt(request):
            raise KeyboardInterrupt()
        with self.assertRaises(KeyboardInterrupt):
            request_api.dispatch_request(self.request, interrupt)
        with patch("work_control.request_api.execute_existing") as backend:
            result = request_api.dispatch_request(self.request)
            backend.assert_not_called()
        self.assertEqual(result["error"]["code"], "outcome_unknown")

    def test_invalid_payloads_are_blocked(self):
        for mutation in ({"schema_version": True}, {"request_id": "../bad"}, {"context": [{"source": "x", "text": "x" * 48001}]},
                         {"latency_budget_ms": 0}, {"mode": "unsupported"}):
            result = request_api.dispatch_request({**self.request, **mutation}, lambda _: self.fail("dispatched"))
            self.assertEqual(result["status"], "blocked")

    def test_existing_executor_receives_context_and_receipt_without_reclassifying_it(self):
        from work_control import packet, launcher, jev_director
        launch_path = self.runtime / "config/launch.json"
        launch = json.loads(launch_path.read_text())
        launch["execution_enabled"] = True
        launch_path.write_text(json.dumps(launch), encoding="utf-8")
        primary = self.root / "packet.md"
        local = self.root / "local.md"
        metadata = self.root / "metadata.json"
        metadata.write_text("{}", encoding="utf-8")
        prepared = SimpleNamespace(text="Original project context", packet_path=str(primary), local_packet_path=str(local),
                                   metadata_path=str(metadata), packet_chars=24, context_chars=24,
                                   route={"selected": {"pool": "openai_personal", "agent": "codex"}})
        outcome = SimpleNamespace(exit_code=0, final_text="Actual executor response", packet_id="packet-id",
                                  result_dir=str(self.root), completion_status="response_ready", selected_route=None)
        with patch.object(jev_director, "enabled", return_value=True), \
             patch.object(packet, "create_task_packet", return_value=prepared) as create, \
             patch.object(launcher, "execute_packet", return_value=outcome) as execute:
            result = request_api.dispatch_request(self.request)
        self.assertEqual(create.call_args.kwargs["task"], self.request["task"])
        self.assertEqual(create.call_args.kwargs["complexity"], "complex")
        self.assertIn("Only the test fact", execute.call_args.args[0].text)
        self.assertEqual(primary.read_text(), local.read_text())
        self.assertEqual(json.loads(metadata.read_text())["caller_request_id"], self.request["request_id"])
        self.assertEqual(result["answer"], "Actual executor response")
        self.assertEqual(result["evidence"][0]["verification"], "not_independently_verified")

    def test_build_is_deterministic_install_is_isolated_and_seals_are_checked(self):
        first = self.root / "one.zip"
        second = self.root / "two.zip"
        receipt = portable.build(REPO, first, commit="a" * 40)
        portable.build(REPO, second, commit="a" * 40)
        self.assertEqual(first.read_bytes(), second.read_bytes())
        with zipfile.ZipFile(first) as bundle:
            self.assertFalse(any(name.startswith(("config/", "profiles/", "runtime/")) for name in bundle.namelist()))
            self.assertIn("project-cli-kit/kit-manifest.json", bundle.namelist())
            self.assertNotIn("bridge-source/legacy_hold_resolutions.py", bundle.namelist())
            bridge_source = b"\n".join(bundle.read(name) for name in bundle.namelist() if name.startswith("bridge-source/"))
            for private_marker in (b"emmanuel.rod", b"Rodrigo Emmanuel", b"8d709bed-ab8d", b"573e0168-d9af"):
                self.assertNotIn(private_marker, bridge_source)
        installation = self.root / "installation"
        current = portable.install(first, installation, expected_sha256=receipt["artifact_sha256"])
        release = installation / "releases" / current["release_id"]
        self.assertEqual(portable.verify_release(release, current["manifest_sha256"])["source_commit"], "a" * 40)
        # Import the actual distributed bridge without the owner's legacy module.
        probe = '''import web_chat_bridge as b, web_chat_targets as t, web_chat_worker as w
import uuid
assert b.account_switch_hold_released(None, {}) is False
assert b.DEFAULT_CONFIG['allowed_projects'] == []
assert all(not row['enabled'] and row.get('expected_email') is None for row in t.DEFAULT_ADVISORS.values())
try:
    t.target_for({}, 'chatgpt')
except t.TargetError:
    pass
else:
    raise AssertionError('Unenrolled account was available')
cfg={'allowed_projects':['new-owner'], 'binding':{'browser_family':'chrome','profile_name':'New Owner','extension_instance_id':'new-extension'},
     'advisors':{'chatgpt-personal':{'enabled':True,'expected_email':'owner@example.com','account_menus':['Owner menu'],
                                  'identity_controls':[{'role':'menuitem','name':'Personal','selected':True}]}}}
req, binding=w.validate_input({'id':str(uuid.uuid4()),'project':'new-owner','provider':'chatgpt','prompt':'Synthetic probe'}, cfg)
assert req['target']['expected_email']=='owner@example.com'
assert 'New Owner' in w.prompt_for(req,binding)
print('portable bridge enrollment boundaries OK')
'''
        probe_env = {**os.environ, "PYTHONPATH": str(release / "bridge-source"), "PYTHONDONTWRITEBYTECODE": "1"}
        probe_result = subprocess.run([sys.executable, "-c", probe], cwd=self.root, env=probe_env,
                                      capture_output=True, text=True, timeout=20)
        self.assertEqual(probe_result.returncode, 0, probe_result.stderr)
        preserve = self.runtime / "memory/blank-project/NOW.md"
        preserve.write_text("User context stays here", encoding="utf-8")
        portable.install(first, installation, expected_sha256=receipt["artifact_sha256"])
        self.assertEqual(preserve.read_text(), "User context stays here")
        (release / "src/work_control/request_api.py").write_text("changed", encoding="utf-8")
        with self.assertRaises(ValueError):
            portable.verify_release(release, current["manifest_sha256"])
        with self.assertRaises(ValueError):
            portable.install(first, self.root / "bad", expected_sha256="0" * 64)

    def test_install_rollback_and_new_machine_request(self):
        archive = self.root / "release.zip"
        receipt = portable.build(REPO, archive, commit="b" * 40)
        install = self.root / "install"
        first = portable.install(archive, install, expected_sha256=receipt["artifact_sha256"])
        # A second content release is made from an isolated source tree, no repo mutation.
        with zipfile.ZipFile(archive) as original:
            contents = {name: original.read(name) for name in original.namelist()}
        contents["PORTABLE-RUNTIME.txt"] += b"\nRelease fixture.\n"
        manifest = json.loads(contents["release-manifest.json"])
        for row in manifest["files"]:
            if row["path"] == "PORTABLE-RUNTIME.txt":
                row.update(sha256=portable.digest(contents[row["path"]]), bytes=len(contents[row["path"]]))
        manifest["content_sha256"] = portable.digest(json.dumps(manifest["files"], sort_keys=True, separators=(",", ":")).encode())
        manifest["release_id"] = "3.1.0-" + manifest["content_sha256"][:16]
        contents["release-manifest.json"] = json.dumps(manifest).encode()
        newer = self.root / "newer.zip"
        with zipfile.ZipFile(newer, "w") as bundle:
            for name, data in contents.items():
                bundle.writestr(name, data)
        second = portable.install(newer, install, expected_sha256=portable.digest(newer.read_bytes()))
        self.assertNotEqual(first["release_id"], second["release_id"])
        self.assertEqual(portable.rollback(install)["release_id"], first["release_id"])
        request_file, result_file = self.root / "request.json", self.root / "result.json"
        request_file.write_text(json.dumps(self.request), encoding="utf-8")
        env = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1"}
        completed = subprocess.run([sys.executable, str(install / "lupita.py"), "worker-task",
                                   "--runtime-root", str(self.runtime), "--request-file", str(request_file),
                                   "--result-file", str(result_file)], env=env, capture_output=True, text=True, timeout=30)
        self.assertEqual(completed.returncode, 2, completed.stderr)
        result = json.loads(result_file.read_text())
        self.assertEqual(result["request_id"], self.request["request_id"])
        self.assertEqual(result["status"], "blocked")
        self.assertIn("disabled", result["error"]["message"].lower())


if __name__ == "__main__":
    unittest.main()
