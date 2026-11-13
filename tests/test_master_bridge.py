from __future__ import annotations

import hashlib
import json
import os
import shutil
import sys
import tempfile
import unittest
import uuid
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from work_control import master_bridge
from work_control.config import ConfigError


class MasterBridgeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.install_temp = tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parents[1])
        cls.shared = Path(cls.install_temp.name)
        bridge = cls.shared / "web-chat-bridge"
        bridge.mkdir()
        source = Path(__file__).resolve().parents[1] / "src" / "bridges" / "web_chat"
        names = ("legacy_hold_resolutions.py", "web_chat_targets.py", "web_chat_bridge.py",
                 "web_chat_worker.py", "worker-response.schema.json",
                 'browser_transport.py', 'browser_app_server.py', 'browser_account_menu.py', 'browser_source.py', 'browser_receipts.py', 'browser_diagnostics.py', 'transport_health.py')
        entries = []
        for name in names:
            shutil.copyfile(source / name, bridge / name)
            entries.append({"path": name, "sha256": hashlib.sha256((bridge / name).read_bytes()).hexdigest()})
        (bridge / "manifest.json").write_text(json.dumps({"files": entries}), encoding="utf-8")
        cls.backend, _ = master_bridge._installed_broker(bridge)
        targets = {}
        for advisor in master_bridge.ADVISORS:
            enterprise = "enterprise" in advisor
            targets[advisor] = {
                "enabled": True,
                "provider": "deepseek" if advisor == "deepseek" else "chatgpt",
                "workspace_kind": "enterprise" if enterprise else "provider-account" if advisor == "deepseek" else "personal",
                "workspace_name": "Own Business" if enterprise else None if advisor == "deepseek" else "Cuenta personal",
                "resource_group": "chatgpt-enterprise" if enterprise else advisor,
                "identity_controls": [] if advisor == "deepseek" else [{"role": "menuitem", "name": "Own workspace", "selected": False}],
            }
            if advisor != "deepseek":
                targets[advisor].update(expected_email=master_bridge.EXPECTED_EMAILS[advisor], account_menus=["Own menu"])
            if enterprise:
                targets[advisor].update(seat_type=advisor.rsplit("-", 1)[1], seat_status="assigned", seat_verified_at="2026-01-01T00:00:00+00:00")
        cls.installed_config = {
            "schema": 1, "allowed_projects": ["personal", "station"],
            "binding": {"browser_family": "chrome", "profile_name": "Rodrigo Emmanuel", "extension_instance_id": "bound-extension"},
            "max_prompt_chars": 12000, "timeout_seconds": 180, "runner_path": "existing-supervisor.py",
            "advisors": targets, "research": {"project_bindings": {"other": "must not copy"}},
        }
        (bridge / "config.json").write_text(json.dumps(cls.installed_config), encoding="utf-8")

    @classmethod
    def tearDownClass(cls):
        for name in ("legacy_hold_resolutions", "web_chat_targets", "_master_installed_web_chat_bridge", "_master_installed_web_chat_worker"):
            module = sys.modules.get(name)
            if module is not None and Path(module.__file__).is_relative_to(cls.shared):
                sys.modules.pop(name, None)
        cls.install_temp.cleanup()

    def setUp(self):
        temp = tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parents[1])
        self.addCleanup(temp.cleanup)
        self.workspace = Path(temp.name)
        self.private = self.workspace / "lupita" / ".lupita-state" / "runtime"
        self.calls = []
        master_bridge.prepare_bridge(self.workspace, self.shared)

    def bridge(self, worker=None):
        def success(request, config):
            self.calls.append(request)
            target = request["target"]
            return {"status": "completed", "answer": "bounded answer",
                    "source": {"account_email": target.get("expected_email"), "workspace_name": target.get("workspace_name")},
                    "evidence": {"verified": True, "send_verified": request["tab_id"] is None,
                                 "workspace_verified": True, "account_verified": True}}
        return master_bridge.MasterBridge(self.workspace, self.shared,
            broker_factory=lambda root, config: self.backend.Bridge(root, config, worker=worker or success))

    def snapshot(self):
        return master_bridge.bridge_snapshot(self.private, self.shared)

    def test_private_enrollment_preserves_installed_files_and_state(self):
        before = {path: path.read_bytes() for path in self.shared.rglob("*") if path.is_file()}
        path = master_bridge.prepare_bridge(self.workspace, self.shared)
        config = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(config["allowed_projects"], ["lupita"])
        self.assertEqual(config["advisors"], self.installed_config["advisors"])
        self.assertNotIn("research", config)
        self.bridge().ask("deepseek", "Explicit text")
        master_bridge.prepare_bridge(self.workspace, self.shared)
        self.assertEqual(before, {path: path.read_bytes() for path in self.shared.rglob("*") if path.is_file()})
        self.assertEqual(self.snapshot()["projects"]["lupita"]["sources"]["deepseek"]["responses_completed"], 1)

    def test_four_exact_destinations_uuid_idempotence_and_private_counters(self):
        bridge = self.bridge()
        for advisor, key in master_bridge.ADVISORS.items():
            identity = str(uuid.uuid4())
            first = bridge.ask(advisor, "Explicit text", request_id=identity)
            second = bridge.ask(advisor, "Explicit text", request_id=identity)
            self.assertEqual(first, second)
            self.assertEqual(first["project"], "lupita")
            self.assertEqual(first["advisor"], advisor)
            self.assertEqual(self.snapshot()["projects"]["lupita"]["sources"][key]["requests_submitted"], 1)
            self.assertTrue(self.snapshot()["sources"][key]["identity_connected"])
        self.assertEqual(len(self.calls), 4)
        self.assertEqual(self.calls[1]["target"]["expected_email"], "emmanuel.rod.ar@hotmail.com")
        self.assertEqual(self.calls[2]["target"]["expected_email"], "emmanuel.rod.ar@gmail.com")
        self.assertEqual(self.calls[1]["target"]["resource_group"], self.calls[2]["target"]["resource_group"])

    def test_unknown_outcome_never_resends_and_counters_require_send_evidence(self):
        def unknown(request, config):
            self.calls.append(request)
            return {"status": "unknown_effect", "answer": "", "reason": "unknown",
                    "evidence": {"verified": False, "send_verified": False}}
        bridge = self.bridge(unknown)
        identity = str(uuid.uuid4())
        bridge.ask("deepseek", "Explicit text", request_id=identity)
        bridge.ask("deepseek", "Explicit text", request_id=identity)
        self.assertEqual(len(self.calls), 1)
        count = self.snapshot()["projects"]["lupita"]["sources"]["deepseek"]
        self.assertEqual(count, {"requests_submitted": 0, "responses_completed": 0, "requests_attempted": 1})
        self.assertFalse(self.snapshot()["sources"]["deepseek"]["verified"])

    def test_expired_receipt_keeps_configuration_history_and_counts(self):
        result = self.bridge().ask("chatgpt-personal", "Explicit text")
        observed = datetime.fromisoformat(result["updated_at"]).timestamp()
        snapshot = master_bridge.bridge_snapshot(self.private, self.shared, now=observed + 86401)
        source = snapshot["sources"]["chatgpt_personal"]
        self.assertTrue(source["configured"])
        self.assertEqual(source["readiness"], "receipt_stale")
        self.assertFalse(source["verification_fresh"])
        self.assertFalse(source["live_connection_checked"])
        self.assertEqual(source["last_verified_at"], result["updated_at"])
        self.assertEqual(snapshot["projects"]["lupita"]["sources"]["chatgpt_personal"]["responses_completed"], 1)

    def test_future_receipt_does_not_certify_identity_or_last_verified_time(self):
        result = self.bridge().ask("deepseek", "Explicit text")
        observed = datetime.fromisoformat(result["updated_at"]).timestamp()
        source = master_bridge.bridge_snapshot(self.private, self.shared, now=observed - 1)["sources"]["deepseek"]
        self.assertEqual(source["readiness"], "invalid_receipt_time")
        self.assertFalse(source["verification_fresh"])
        self.assertIsNone(source["last_verified_at"])

    def test_new_failed_exchange_keeps_historical_success_without_claiming_health(self):
        bridge = self.bridge()
        success = bridge.ask("deepseek", "First explicit text")
        failure = self.bridge(lambda request, config: {"status": "unknown_effect", "answer": "",
                     "evidence": {"verified": False}}).ask("deepseek", "Second explicit text")
        with bridge.broker.db() as connection:
            connection.execute("UPDATE jobs SET updated_at=? WHERE id=?", ("2090-01-02T00:00:00+00:00", failure["id"]))
        source = self.snapshot()["sources"]["deepseek"]
        self.assertEqual(source["readiness"], "unknown_effect")
        self.assertFalse(source["verified"])
        self.assertEqual(source["last_verified_at"], success["updated_at"])

    def test_bridge_health_is_read_only_and_never_probes_implicitly(self):
        from work_control import master_bridge_health
        self.bridge().ask("deepseek", "Explicit text")
        before = {path: path.read_bytes() for root in (self.shared, self.private)
                  for path in root.rglob("*") if path.is_file()}
        with patch.object(master_bridge_health, "_probe", side_effect=AssertionError("No implicit probe")):
            result = master_bridge_health.bridge_health(self.workspace, self.shared)
        self.assertEqual(set(result["advisors"]), set(master_bridge.ADVISORS))
        self.assertTrue(result["configured"])
        self.assertTrue(result["installed_integrity"])
        self.assertEqual(result["overall_status"], "configured_unverified")
        self.assertFalse(result["transport"]["checked"])
        self.assertIsNone(result["transport"]["available"])
        self.assertEqual(before, {path: path.read_bytes() for root in (self.shared, self.private)
                                for path in root.rglob("*") if path.is_file()})
        json.dumps(result)

    def test_bridge_health_probe_is_transport_only_and_does_not_refresh_receipt(self):
        from work_control import master_bridge_health
        with patch.object(master_bridge_health, "_probe", return_value={"initialized": True,
                "cua_status": "connected", "cua_tools": ["js", "turn_ended"], "model_started": False,
                "browser_called": False}) as probe:
            result = master_bridge_health.bridge_health(self.workspace, self.shared, probe_transport=True)
        probe.assert_called_once()
        self.assertTrue(result["transport"]["available"])
        self.assertEqual(result["overall_status"], "transport_ready_identity_unverified")
        self.assertTrue(all(not row["verification_fresh"] for row in result["advisors"].values()))
        self.assertTrue(all(row["last_verified_at"] is None for row in result["advisors"].values()))

    def test_bridge_health_integrity_failure_blocks_probe_without_importing_broker(self):
        from work_control import master_bridge_health
        with patch.object(master_bridge_health, "_integrity", return_value=False), \
             patch.object(master_bridge_health, "_probe", side_effect=AssertionError("No probe")):
            result = master_bridge_health.bridge_health(self.workspace, self.shared, probe_transport=True)
        self.assertEqual(result["overall_status"], "blocked")
        self.assertIn("installed_integrity_failed", result["errors"])

    def test_bridge_health_probe_failure_does_not_leak_exception_text(self):
        from work_control import master_bridge_health
        with patch.object(master_bridge_health, "_probe", side_effect=RuntimeError("private cookie=secretvalue")):
            result = master_bridge_health.bridge_health(self.workspace, self.shared, probe_transport=True)
        self.assertFalse(result["transport"]["available"])
        self.assertNotIn("secretvalue", json.dumps(result))
        self.assertIn("RuntimeError", result["errors"])

    def test_metadata_probe_uses_private_home_without_credentials(self):
        from work_control import master_bridge_health
        worker = SimpleNamespace(resolve_codex=lambda: "codex-test")
        with patch.object(master_bridge_health, "_installed_broker", return_value=(None, worker)), \
             patch.object(master_bridge_health, "_desktop_cua_overrides", return_value=[]), \
             patch.dict(os.environ, {"CODEX_HOME": "forbidden-desktop-home", "OPENAI_API_KEY": "do-not-inherit",
                                     "CODEX_EXTERNAL_AUTH_TEST": "do-not-inherit"}), \
             patch.object(master_bridge_health, "thread_metadata_probe", return_value={"initialized": True}) as probe:
            master_bridge_health._probe(self.workspace, self.shared)
        environment = probe.call_args.kwargs["env"]
        expected = self.private / "bridge-probe" / "codex-home"
        self.assertEqual(Path(environment["CODEX_HOME"]), expected)
        self.assertTrue(expected.is_dir())
        self.assertNotIn("OPENAI_API_KEY", environment)
        self.assertNotIn("CODEX_EXTERNAL_AUTH_TEST", environment)
        self.assertFalse((expected / "auth.json").exists())
        self.assertFalse((expected / "config.toml").exists())
        self.assertEqual(probe.call_args.args[0], ["codex-test", "app-server", "--listen", "stdio://"])

    def test_metadata_probe_never_reuses_a_home_containing_auth_or_config(self):
        from work_control import master_bridge_health
        home = self.private / "bridge-probe" / "codex-home"
        home.mkdir(parents=True)
        worker = SimpleNamespace(resolve_codex=lambda: "codex-test")
        for name in ("auth.json", "config.toml"):
            with self.subTest(name=name):
                path = home / name
                path.write_text("preserved", encoding="utf-8")
                with patch.object(master_bridge_health, "_installed_broker", return_value=(None, worker)), \
                     patch.object(master_bridge_health, "_desktop_cua_overrides", return_value=[]), \
                     patch.object(master_bridge_health, "thread_metadata_probe") as probe:
                    with self.assertRaises(ConfigError):
                        master_bridge_health._probe(self.workspace, self.shared)
                probe.assert_not_called()
                self.assertEqual(path.read_text(), "preserved")
                path.unlink()

    def test_probe_failure_has_reason_and_nonempty_errors(self):
        from work_control import master_bridge_health
        with patch.object(master_bridge_health, "_probe", return_value={"initialized": False,
                "model_started": False, "browser_called": False,
                "error": "Courier app-server closed its output", "reason_code": "runtime_write_denied"}):
            result = master_bridge_health.bridge_health(self.workspace, self.shared, probe_transport=True)
        self.assertEqual(result["transport"]["reason_code"], "runtime_write_denied")
        self.assertIn("runtime_write_denied", result["errors"])
        self.assertEqual(master_bridge_health._reason_code("failed initialize sqlite state runtime: Permission denied"),
                         "runtime_write_denied")

    def test_recovery_keeps_uuid_tab_and_counts_single_correlated_send(self):
        def pending_then_complete(request, config):
            self.calls.append(request.copy())
            if request["tab_id"] is None:
                return {"status": "pending", "tab_id": "verified-tab", "source": {"tab_id": "verified-tab"},
                        "evidence": {"verified": False, "send_verified": True}}
            return {"status": "completed", "answer": "same answer", "source": {"tab_id": request["tab_id"]},
                    "evidence": {"verified": True, "send_verified": False}}
        bridge = self.bridge(pending_then_complete)
        identity = bridge.ask("deepseek", "Explicit text")["id"]
        bridge.recover(identity)
        self.assertEqual(self.calls[0]["id"], self.calls[1]["id"])
        self.assertEqual(self.calls[1]["tab_id"], "verified-tab")
        self.assertEqual(self.snapshot()["projects"]["lupita"]["sources"]["deepseek"],
                         {"requests_submitted": 1, "responses_completed": 1, "requests_attempted": 1})

    def test_blocked_recovery_preserves_verified_send_fact_and_single_attempt(self):
        def pending_then_blocked(request, config):
            self.calls.append(request.copy())
            if request["tab_id"] is None:
                return {"status": "pending", "tab_id": "verified-tab", "source": {"tab_id": "verified-tab"},
                        "evidence": {"verified": False, "send_verified": True}}
            return {"status": "blocked", "reason": "Recovery identity check failed", "answer": "",
                    "source": {"tab_id": request["tab_id"]},
                    "evidence": {"verified": False, "send_verified": False}}

        bridge = self.bridge(pending_then_blocked)
        pending = bridge.ask("deepseek", "Explicit text")
        identity = pending["id"]
        expected = {"requests_submitted": 1, "responses_completed": 0, "requests_attempted": 1}
        self.assertEqual(pending["status"], "pending")
        self.assertEqual(self.snapshot()["projects"]["lupita"]["sources"]["deepseek"], expected)
        fact_path = self.private / "web-chat-bridge" / "runtime" / "send-facts" / (identity + ".json")
        original_fact = fact_path.read_bytes()

        blocked = bridge.recover(identity)
        self.assertEqual(blocked["status"], "blocked")
        self.assertFalse(blocked["evidence"]["send_verified"])
        self.assertEqual(fact_path.read_bytes(), original_fact)
        self.assertEqual(self.calls[0]["id"], self.calls[1]["id"])
        self.assertEqual(self.calls[1]["tab_id"], "verified-tab")
        self.assertEqual(self.snapshot()["projects"]["lupita"]["sources"]["deepseek"], expected)
        self.assertFalse(self.snapshot()["sources"]["deepseek"]["verified"])
        with self.assertRaises(self.backend.BridgeError):
            bridge.recover(identity)
        self.assertEqual(len(self.calls), 2)
        self.assertEqual(self.snapshot()["projects"]["lupita"]["sources"]["deepseek"], expected)

    def test_send_fact_requires_same_advisor_request_and_project(self):
        def unknown(request, config):
            self.calls.append(request.copy())
            return {"status": "unknown_effect", "reason": "No send evidence", "answer": "",
                    "evidence": {"verified": False, "send_verified": False}}

        identity = self.bridge(unknown).ask("deepseek", "Explicit text")["id"]
        fact_path = self.private / "web-chat-bridge" / "runtime" / "send-facts" / (identity + ".json")
        fact_path.parent.mkdir(parents=True, exist_ok=True)
        fact = {"schema": 1, "project": "lupita", "id": identity, "advisor": "deepseek", "send_verified": True}
        for field, other in (("advisor", "chatgpt-personal"), ("id", str(uuid.uuid4())), ("project", "station")):
            with self.subTest(foreign_field=field):
                fact_path.write_text(json.dumps({**fact, field: other}), encoding="utf-8")
                counters = self.snapshot()["projects"]["lupita"]["sources"]
                self.assertEqual(counters["deepseek"],
                                 {"requests_submitted": 0, "responses_completed": 0, "requests_attempted": 1})
                self.assertTrue(all(row["requests_submitted"] == 0 and row["responses_completed"] == 0
                                    for row in counters.values()))
        fact_path.write_text(json.dumps(fact), encoding="utf-8")
        self.assertEqual(self.snapshot()["projects"]["lupita"]["sources"]["deepseek"],
                         {"requests_submitted": 1, "responses_completed": 0, "requests_attempted": 1})

    def test_initial_zero_does_not_claim_connection_or_inherit_other_clients(self):
        bridge = self.bridge()
        other = {"id": str(uuid.uuid4()), "project": "personal", "provider": "deepseek", "advisor": "deepseek", "prompt": "private other-client text"}
        with bridge.broker.db() as conn:
            conn.execute("INSERT INTO jobs VALUES(?,?,?,?,?,?,?)", (other["id"], "hash", json.dumps(other), "completed",
                json.dumps({"evidence": {"verified": True, "send_verified": True}}), "date", "date"))
        snapshot = self.snapshot()
        self.assertEqual(set(snapshot["projects"]), {"lupita"})
        for key in master_bridge.ADVISORS.values():
            self.assertFalse(snapshot["sources"][key]["verified"])
            self.assertEqual(snapshot["projects"]["lupita"]["sources"][key]["responses_completed"], 0)
        with self.assertRaises(ValueError):
            bridge.get(other["id"])

    def test_read_only_mirror_resolves_one_answer_and_preserves_transport(self):
        source = {"provider": "codex-cua-extension", "browser_family": "chrome", "browser_id": "1",
                  "extension_instance_id": "bound-extension", "profile_name": None,
                  "tab_id": "original-tab", "url": "https://chat.deepseek.com/a/chat/s/own-conversation"}

        def pending(request, config):
            self.calls.append(request)
            return {"status": "pending", "tab_id": "original-tab", "source": source,
                    "evidence": {"verified": False, "send_verified": True}}

        bridge = self.bridge(pending)
        identity = bridge.ask("deepseek", "Explicit text")["id"]
        with bridge.broker.db() as connection:
            original = connection.execute("SELECT request,payload_hash,result FROM jobs WHERE id=?", (identity,)).fetchone()
        observation = {"full_state": True, "source": {**source, "tab_id": "observer-tab"},
            "body": f'- generic: "WEB_CHAT_REQUEST:{identity} Explicit text"\n'
                    f'- text: BEGIN_WEB_CHAT_RESPONSE:{identity}\n- text: bounded answer\n'
                    f'- text: END_WEB_CHAT_RESPONSE:{identity}\n- button "Read aloud"'}
        output = bridge.observe_same_conversation(identity, observation)
        self.assertEqual(output["status"], "completed")
        self.assertEqual(output["provenance"], "mirror_visible_ui_recovery")
        self.assertEqual(output["tab_id"], "original-tab")
        self.assertEqual(output["source"]["tab_id"], "observer-tab")
        self.assertFalse(output["original_transport_verified"])
        with bridge.broker.db() as connection:
            current = connection.execute("SELECT request,payload_hash FROM jobs WHERE id=?", (identity,)).fetchone()
        self.assertEqual(tuple(current), tuple(original)[:2])
        archived = list((bridge.runtime / "transport-history").glob("*.json"))
        self.assertEqual(json.loads(archived[0].read_text())["result_json"], original["result"])
        self.assertEqual(bridge.observe_same_conversation(identity, observation), output)
        self.assertEqual(bridge.ask("deepseek", "Explicit text", request_id=identity), output)
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(self.snapshot()["projects"]["lupita"]["sources"]["deepseek"],
                         {"requests_submitted": 1, "responses_completed": 1, "requests_attempted": 1})
        saved = json.loads((bridge.runtime / "read-observations" / (identity + ".json")).read_text())
        self.assertNotIn("body", saved)

    def test_read_only_mirror_without_original_send_does_not_change_job(self):
        def unknown(request, config):
            return {"status": "unknown_effect", "answer": "", "evidence": {"send_verified": False}}
        bridge = self.bridge(unknown)
        identity = bridge.ask("deepseek", "Explicit text")["id"]
        previous = bridge.get(identity)
        with self.assertRaises(ConfigError):
            bridge.observe_same_conversation(identity, {"full_state": True, "body": "unverified"})
        self.assertEqual(bridge.get(identity), previous)

    def test_visible_delivery_requires_the_exact_original_prompt_before_credit(self):
        def unknown(request, config):
            self.calls.append(request)
            return {"status": "unknown_effect", "answer": "", "evidence": {"send_verified": False}}
        bridge = self.bridge(unknown)
        identity = bridge.ask("deepseek", "Respuesta únicamente en español")["id"]
        expected = (f"WEB_CHAT_REQUEST:{identity} Respuesta únicamente en español "
            "Return the final answer enclosed by a begin marker formed by concatenating BEGIN_WEB_CHAT_RESPONSE: "
            "with this request UUID, and an end marker formed by concatenating END_WEB_CHAT_RESPONSE: "
            "with the same UUID. Put each marker on its own line. Do not echo these instructions or the request marker. "
            f"UUID: {identity}")
        body = f'- generic: {json.dumps(expected)}\n- text: BEGIN_WEB_CHAT_RESPONSE:{identity}\n- text: OK\n- text: END_WEB_CHAT_RESPONSE:{identity}\n- button "Read aloud"'
        observation = {"body": body, "full_state": True, "source": {"provider": "codex-cua-extension",
            "browser_family": "chrome", "browser_id": "actual", "profile_name": None,
            "extension_instance_id": "bound-extension", "tab_id": "visible-tab",
            "url": "https://chat.deepseek.com/a/chat/s/same-request"}}
        wrong = {**observation, "body": body.replace("Respuesta", "Otro texto")}
        with self.assertRaises(ConfigError):
            bridge.confirm_visible_delivery(identity, wrong)
        self.assertFalse((bridge.runtime / "send-facts" / (identity + ".json")).exists())
        result = bridge.confirm_visible_delivery(identity, observation)
        self.assertEqual(result["status"], "completed")
        self.assertEqual(len(self.calls), 1)
        fact = json.loads((bridge.runtime / "send-facts" / (identity + ".json")).read_text())
        self.assertEqual(fact["provenance"], "visible_ui_request_observation")
        self.assertFalse(fact["click_count_verified"])
        self.assertEqual(self.snapshot()["projects"]["lupita"]["sources"]["deepseek"]["requests_submitted"], 1)

    def test_wrong_identity_and_corrupt_state_fail_closed(self):
        config_path = self.private / "config" / "master-bridge.json"
        config = json.loads(config_path.read_text(encoding="utf-8"))
        config["advisors"]["chatgpt-enterprise-standard"]["expected_email"] = "another@example.com"
        config_path.write_text(json.dumps(config), encoding="utf-8")
        with self.assertRaises(ConfigError):
            self.bridge()
        config["advisors"]["chatgpt-enterprise-standard"]["expected_email"] = master_bridge.EXPECTED_EMAILS["chatgpt-enterprise-standard"]
        config_path.write_text(json.dumps(config), encoding="utf-8")
        self.bridge()
        (self.private / "web-chat-bridge" / "runtime" / "jobs.sqlite").write_bytes(b"corrupt database")
        counts = self.snapshot()["projects"]["lupita"]["sources"]
        self.assertTrue(all(row["counter_status"] == "unavailable" and row["requests_submitted"] is None for row in counts.values()))

    def test_courier_uses_selected_home_model_effort_without_global_mutation(self):
        bridge = self.bridge()
        account_home = self.workspace / "selected-codex-home"
        account_home.mkdir()
        (account_home / "config.toml").write_text('model = "home-default"', encoding="utf-8")
        captured = {}

        def supervisor(command, **options):
            captured.update(command=command, options=options)
            return SimpleNamespace(returncode=1, stderr="Access is denied. (os error 5); secret should not escape", stdout="")

        def build(executable, runtime, final, *, config_file=None):
            captured["config_file"] = config_file
            return [executable, "exec", "-C", str(runtime), "-s", "read-only", "--output-last-message", str(final), "-"]

        def run(request, config, *, runner):
            runner(["codex", "exec", "-C", str(self.private), "--output-last-message", str(self.private / "final.json"), "-"],
                env={"CODEX_HOME": "other-home"}, cwd=str(self.private), stdin_text="explicit text", timeout=30)
            return {"status": "unknown_effect", "diagnostics": {}}

        bridge.worker = SimpleNamespace(load_runner=lambda path: supervisor, build_argv=build, run=run, parse_events=lambda text: [])
        before = os.environ.get("CODEX_HOME")
        with patch.object(master_bridge, "_desktop_cua_overrides", return_value=["-c", "mcp_servers.cua_repl.enabled=true"]), \
             patch('work_control.master_bridge_runner.run_supervised', side_effect=supervisor):
            result = bridge._courier(account_home, "gpt-6-sol", "low")({}, bridge.config)
        self.assertEqual(os.environ.get("CODEX_HOME"), before)
        self.assertEqual(captured["options"]["env"]["CODEX_HOME"], str(account_home.resolve()))
        self.assertEqual(captured["config_file"], account_home / "config.toml")
        command = captured["command"]
        self.assertEqual(command[command.index("-m") + 1], "gpt-6-sol")
        self.assertIn('model_reasoning_effort="low"', command)
        self.assertIn("mcp_servers.cua_repl.enabled=true", command)
        self.assertEqual(command[-1], "-")
        self.assertEqual(result["diagnostics"]["courier_launch_error"], "Access is denied. (os error 5)")
        self.assertNotIn("secret", json.dumps(result))

    def test_menu_read_can_use_later_genuine_completion_but_not_partial_or_fabricated_state(self):
        from work_control import master_bridge_receipts as receipts
        identity = str(uuid.uuid4())
        final_body = f'- text: BEGIN_WEB_CHAT_RESPONSE:{identity}\n- text: OK\n- text: END_WEB_CHAT_RESPONSE:{identity}\n- button "Copy"'
        cases = [(final_body, 'nodeRepl.write(await chatTab.playwright.domSnapshot());', True),
                 (final_body.replace(identity, str(uuid.uuid4())), 'nodeRepl.write(await chatTab.playwright.domSnapshot());', False),
                 (final_body + '\n- button "Stop generating"', 'nodeRepl.write(await chatTab.playwright.domSnapshot());', False),
                 (final_body, 'nodeRepl.write("made up state");', False)]
        for body, code, expected in cases:
            with self.subTest(expected=expected, code=code):
                bridge = self.bridge()
                original_gate = lambda *args, **kwargs: False
                worker = SimpleNamespace(prompt_for=lambda *args, **kwargs: 'one explicit request', MAX_CALLS=32,
                    completion_for_menu=original_gate, response_from_state=receipts.response_from_state,
                    terminal_control=receipts.terminal_control, generation_active=receipts.generation_active,
                    full_dom_read=lambda code: code == 'nodeRepl.write(await chatTab.playwright.domSnapshot());',
                    call_text=lambda item: item['result']['content'][0]['text'], parse_events=lambda text: [json.loads(text)],
                    build_argv=lambda executable, runtime, final, **kwargs: [executable, 'exec', '-C', str(runtime), '--output-last-message', str(final), '-'])
                observed = []
                def run(request, config, *, runner):
                    observed.append(worker.completion_for_menu('partial', identity, full_state=False, stop_hidden=False))
                    runner(['codex', 'exec', '-C', str(self.private), '--output-last-message', str(self.private / 'last.json'), '-'],
                        cwd=str(self.private), env={}, stdin_text=worker.prompt_for(request, {}), timeout=30)
                    observed.append(worker.completion_for_menu('partial', identity, full_state=False, stop_hidden=False))
                    return {'status': 'unknown_effect', 'diagnostics': {}}
                worker.run = run
                bridge.worker = worker
                event = {'type': 'item.completed', 'item': {'type': 'mcp_tool_call', 'server': 'cua_repl', 'tool': 'js',
                    'status': 'completed', 'arguments': {'code': code}, 'result': {'content': [{'type': 'text', 'text': body}]}}}
                process = SimpleNamespace(returncode=0, stderr='', stdout=json.dumps(event))
                with patch('work_control.master_bridge_runner.run_supervised', return_value=process):
                    bridge._courier(None, None, None)({'id': identity, 'provider': 'chatgpt'}, bridge.config)
                self.assertEqual(observed, [False, expected])
                self.assertIs(worker.completion_for_menu, original_gate)
                self.assertEqual(worker.MAX_CALLS, 32)

    def test_short_account_reader_is_master_scoped_and_restored_even_on_failure(self):
        from work_control import master_bridge_menu
        for fail in (False, True):
            with self.subTest(fail=fail):
                bridge = self.bridge()
                old_code = lambda name: 'legacy:' + name
                old_read = lambda code, target: 'Own menu' if code == 'legacy:Own menu' else None
                worker = SimpleNamespace(account_menu_code=old_code, account_menu_read=old_read,
                    prompt_for=lambda *args, **kwargs: 'bounded prompt', MAX_CALLS=32)
                def run(request, config, *, runner):
                    generated = worker.account_menu_code('Own menu')
                    prompt = worker.prompt_for(request, {})
                    self.assertIn('At the FIRST tool error, stop all browser operations', prompt)
                    self.assertIn('This also applies to DeepSeek and read-only recovery', prompt)
                    self.assertIn('unknown_effect with an empty answer', prompt)
                    self.assertIn('may be paired ONLY with await chatTab.getAXState({disableDiffing:true});', prompt)
                    self.assertIn('Never pair a waitFor with domSnapshot or nodeRepl.write', prompt)
                    self.assertIn('any full DOM snapshot must be a separate exact standalone', prompt)
                    self.assertEqual(generated, master_bridge_menu.account_menu_code('Own menu'))
                    target = {'account_menus': ['Own menu']}
                    self.assertEqual(worker.account_menu_read(generated, target), 'Own menu')
                    self.assertEqual(worker.account_menu_read('legacy:Own menu', target), 'Own menu')
                    if fail:
                        raise ValueError('fixture failure')
                    return {'status': 'unknown_effect'}
                worker.run = run
                bridge.worker = worker
                if fail:
                    with self.assertRaises(ValueError):
                        bridge._courier(None, None, None)({}, bridge.config)
                else:
                    bridge._courier(None, None, None)({}, bridge.config)
                self.assertIs(worker.account_menu_code, old_code)
                self.assertIs(worker.account_menu_read, old_read)

    def _abandoned_synthetic_hold(self):
        from work_control import master_bridge_holds as holds
        bridge = self.bridge()
        target = {'provider': 'chatgpt', 'workspace_kind': 'personal', 'workspace_name': 'Cuenta personal',
            'resource_group': 'chatgpt-personal', 'enabled': True,
            'identity_controls': [{'role': 'menuitem', 'name': 'emmrdz Cuenta personal', 'selected': False}],
            'expected_email': 'emmanuel.rod.ar@gmail.com',
            'account_menus': ['Área de trabajo de Emmanuel Rodríguez Arguijo Business', 'emmrdz Cuenta personal']}
        request = {'id': holds.REQUEST_ID, 'project': 'lupita', 'provider': 'chatgpt', 'prompt': holds.SYNTHETIC_PROMPT,
            'deep_think': True, 'timeout_seconds': 180, 'tab_id': None, 'advisor': 'chatgpt-personal', 'target': target}
        digest = hashlib.sha256(json.dumps(request, ensure_ascii=False, sort_keys=True).encode()).hexdigest()
        self.assertEqual(digest, holds.PAYLOAD_HASH)
        bridge.config['advisors']['chatgpt-personal'] = target
        bridge.broker.config['advisors']['chatgpt-personal'] = target
        with bridge.broker.db() as db:
            db.execute('INSERT INTO jobs VALUES(?,?,?,?,?,?,?)', (holds.REQUEST_ID, digest,
                json.dumps(request, ensure_ascii=False), 'unknown_effect',
                json.dumps({'status': 'unknown_effect', 'source': None, 'answer': '',
                    'evidence': {'verified': False, 'send_verified': False}}), '2026-10-13T00:00:00+00:00', '2026-10-13T00:00:00+00:00'))
        return bridge

    def test_source_normalizer_is_scoped_and_original_validator_still_receives_status_answer_and_events(self):
        source = {'provider': 'codex-cua-extension', 'browser_family': 'chrome', 'browser_id': 'actual',
            'profile_name': None, 'extension_instance_id': 'bound-extension', 'tab_id': 'actual-tab',
            'url': 'https://chat.deepseek.com/a/chat/s/actual', 'advisor': 'deepseek',
            'workspace_name': None, 'account_email': None, 'resource_group': 'deepseek'}
        request = {'id': str(uuid.uuid4()), 'provider': 'deepseek', 'advisor': 'deepseek', 'tab_id': 'actual-tab',
            'target': {'resource_group': 'deepseek'}}
        binding = {'extension_instance_id': 'bound-extension', 'profile_name': 'Rodrigo Emmanuel'}
        events = [{'actual': 'tool-events-remain-unchanged'}]
        declared = {'status': 'pending', 'answer': '', 'source': {**source, 'profile_name': 'Rodrigo Emmanuel'}}
        for fails in (False, True):
            with self.subTest(fails=fails):
                bridge = self.bridge()
                def original_validate(result, actual_events, actual_request, actual_binding):
                    self.assertEqual(result['source'], source)
                    self.assertEqual(result['status'], 'pending')
                    self.assertEqual(result['answer'], '')
                    self.assertIs(actual_events, events)
                    self.assertIs(actual_request, request)
                    self.assertIs(actual_binding, binding)
                    if fails:
                        raise ValueError('Original strict validator failure')
                    return result
                worker = SimpleNamespace(validate_result=original_validate,
                    trace=lambda *_: {'source': source, 'failed_calls': 0, 'final_full': True,
                        'observations': [(source['url'], 'actual-state')], 'workspace': None})
                worker.run = lambda *args, **kwargs: worker.validate_result(declared, events, request, binding)
                bridge.worker = worker
                if fails:
                    with self.assertRaisesRegex(ValueError, 'Original strict validator failure'):
                        bridge._courier(None, None, None)(request, bridge.config)
                else:
                    result = bridge._courier(None, None, None)(request, bridge.config)
                    self.assertTrue(result['diagnostics']['courier_source_normalization']['applied'])
                self.assertIs(worker.validate_result, original_validate)
                self.assertEqual(declared['source']['profile_name'], 'Rodrigo Emmanuel')

    def _retire_test_hold(self, bridge, **changes):
        from work_control import master_bridge_holds as holds
        args = {'payload_hash': holds.PAYLOAD_HASH, 'reason': 'Retire this abandoned synthetic diagnostic hold only.',
            'authorization_evidence': {'source': 'direct_user', 'reference': 'test-fixture-explicit-authorization',
                'quote': 'Proceed with separate new synthetic tests; do not resend the old request.'}}
        args.update(changes)
        return bridge.retire_synthetic_account_hold(holds.REQUEST_ID, **args)

    def test_explicit_synthetic_hold_disposition_preserves_job_and_replay_and_is_revocable(self):
        from work_control import master_bridge_holds as holds
        bridge = self._abandoned_synthetic_hold()
        with bridge.broker.db() as db:
            before = tuple(db.execute('SELECT * FROM jobs WHERE id=?', (holds.REQUEST_ID,)).fetchone())
        with self.assertRaisesRegex(self.backend.BridgeError, 'workspace_busy'):
            bridge.ask('chatgpt-enterprise-standard', 'A separate authorized bounded test')
        hook_before = self.backend.account_switch_hold_released
        disposition = self._retire_test_hold(bridge)
        self.assertEqual(disposition['scope'], 'account_switch_hold_only')
        with bridge.broker.db() as db:
            row = db.execute('SELECT * FROM jobs WHERE id=?', (holds.REQUEST_ID,)).fetchone()
            self.assertEqual(tuple(row), before)
            self.assertTrue(holds.hold_released(bridge, bridge.runtime, row))
            self.assertFalse(holds.hold_released(bridge, self.shared, row))
        with bridge.broker.db() as db:
            db.execute('INSERT INTO lease VALUES(1,?,?)', ('another-active-request', 9999999999))
        with self.assertRaisesRegex(self.backend.BridgeError, 'browser_busy'):
            bridge.ask('chatgpt-enterprise-standard', 'Separate test cannot bypass an active lease')
        self.assertIs(self.backend.account_switch_hold_released, hook_before)
        with bridge.broker.db() as db:
            self.assertEqual(db.execute('SELECT job_id FROM lease WHERE id=1').fetchone()[0], 'another-active-request')
            db.execute('DELETE FROM lease')
        result = bridge.ask('chatgpt-enterprise-standard', 'A new separate authorized bounded test')
        self.assertEqual(result['status'], 'completed')
        self.assertIs(self.backend.account_switch_hold_released, hook_before)
        self.assertEqual(len(self.calls), 1)
        # Reusing the original UUID remains unknown and never reaches the worker.
        prior = bridge.ask('chatgpt-personal', holds.SYNTHETIC_PROMPT, request_id=holds.REQUEST_ID)
        self.assertEqual(prior['status'], 'unknown_effect')
        self.assertEqual(len(self.calls), 1)
        bridge.revoke_synthetic_account_hold(holds.REQUEST_ID)
        with bridge.broker.db() as db:
            row = db.execute('SELECT * FROM jobs WHERE id=?', (holds.REQUEST_ID,)).fetchone()
            self.assertEqual(tuple(row), before)
            self.assertFalse(holds.hold_released(bridge, bridge.runtime, row))
        with self.assertRaisesRegex(self.backend.BridgeError, 'workspace_busy'):
            bridge.ask('chatgpt-enterprise-standard', 'Another separate authorized bounded test')
        self.assertIs(self.backend.account_switch_hold_released, hook_before)

    def test_synthetic_hold_rejects_mismatches_lease_and_unconfirmed_authorization(self):
        from work_control import master_bridge_holds as holds
        bridge = self._abandoned_synthetic_hold()
        for fields in ({'payload_hash': 'a' * 64}, {'reason': ''},
                       {'authorization_evidence': {'source': 'model', 'reference': 'x', 'quote': 'x'}},
                       {'authorization_evidence': {'source': 'direct_user', 'reference': '', 'quote': 'x'}}):
            with self.subTest(fields=fields), self.assertRaises(ConfigError):
                self._retire_test_hold(bridge, **fields)
        with bridge.broker.db() as db:
            db.execute('INSERT INTO lease VALUES(1,?,?)', ('active-other-request', 9999999999))
        with self.assertRaisesRegex(ConfigError, 'active browser lease'):
            self._retire_test_hold(bridge)
        self.assertFalse((bridge.runtime / 'hold-dispositions' / (holds.REQUEST_ID + '.json')).exists())
        with bridge.broker.db() as db:
            db.execute('DELETE FROM lease')
            original = dict(db.execute('SELECT * FROM jobs WHERE id=?', (holds.REQUEST_ID,)).fetchone())
        for field, value in (('id', str(uuid.uuid4())), ('payload_hash', 'b' * 64), ('status', 'pending'), ('status', 'running')):
            self.assertFalse(holds._eligible({**original, field: value}))
        for field, value in (('project', 'rpminc'), ('research_id', 'research'),
                             ('prompt', holds.SYNTHETIC_PROMPT + ' Read a private project file.')):
            request = json.loads(original['request']); request[field] = value
            self.assertFalse(holds._eligible({**original, 'request': json.dumps(request)}))
        with bridge.broker.db() as db:
            db.execute('UPDATE jobs SET result=? WHERE id=?', (json.dumps({'source': {'tab_id': 'actual'},
                'evidence': {'send_verified': True}}), holds.REQUEST_ID))
        with self.assertRaisesRegex(ConfigError, 'confirmed delivery'):
            self._retire_test_hold(bridge)

    def test_synthetic_hold_hook_restores_on_exception_and_sidecar_tamper_fails_closed(self):
        from work_control import master_bridge_holds as holds
        bridge = self._abandoned_synthetic_hold()
        self._retire_test_hold(bridge)
        previous = self.backend.account_switch_hold_released
        with self.assertRaisesRegex(RuntimeError, 'fixture'):
            with holds.scoped_hold_dispositions(bridge):
                self.assertIsNot(self.backend.account_switch_hold_released, previous)
                raise RuntimeError('fixture')
        self.assertIs(self.backend.account_switch_hold_released, previous)
        path = bridge.runtime / 'hold-dispositions' / (holds.REQUEST_ID + '.json')
        value = json.loads(path.read_text(encoding='utf-8')); value['payload_hash'] = 'c' * 64
        path.write_text(json.dumps(value), encoding='utf-8')
        with bridge.broker.db() as db:
            row = db.execute('SELECT * FROM jobs WHERE id=?', (holds.REQUEST_ID,)).fetchone()
            self.assertFalse(holds.hold_released(bridge, bridge.runtime, row))


if __name__ == "__main__":
    unittest.main()
