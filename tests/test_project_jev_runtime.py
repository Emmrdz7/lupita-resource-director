"""Regression checks for the project kit, not the distinct Master adapter."""
import importlib
import importlib.util
import json
import sqlite3
import subprocess
import sys
import tempfile
import unittest
import uuid
from contextlib import ExitStack, nullcontext
from datetime import datetime, timezone, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch


KIT = Path(__file__).resolve().parents[1] / "templates/project-cli-kit"


class ProjectJevRuntimeTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.scope = self.root / "projects/fixture"
        self.config_dir = self.scope / "config"
        self.config_dir.mkdir(parents=True)
        package = "private_jev_test_" + uuid.uuid4().hex
        self.package = package
        source = KIT / "src/work_control"
        spec = importlib.util.spec_from_file_location(package, source / "__init__.py",
                                                     submodule_search_locations=[str(source)])
        module = importlib.util.module_from_spec(spec)
        sys.modules[package] = module
        spec.loader.exec_module(module)
        self.config = importlib.import_module(package + ".config")
        for name, value in (("config_dir", self.config_dir), ("control_root", self.root),
                            ("project_descriptor", {"id": "fixture"})):
            replacement = patch.object(self.config, name, return_value=value)
            replacement.start()
            self.addCleanup(replacement.stop)
        normalized = patch.object(self.config, "normalize_project", side_effect=lambda project:
                                  project if project == "fixture" else (_ for _ in ()).throw(ValueError("scope")))
        normalized.start()
        self.addCleanup(normalized.stop)
        self.router = importlib.import_module(package + ".jev_router")
        self.director = importlib.import_module(package + ".jev_director")
        self.usage = importlib.import_module(package + ".jev_telemetry")
        self.telemetry = importlib.import_module(package + ".service_telemetry")
        self.settings = {"enabled": True, "mode": "director", "director_projects": ["fixture"],
                         "request_total_timeout_seconds": 8, "max_calls_per_hour": 30,
                         "max_calls_per_day": 200, "model": "jev-latest"}
        (self.config_dir / "jev.json").write_text(json.dumps(self.settings), encoding="utf-8")
        self.cheap = dict(profile="cheap", pool="openai_personal", agent="codex", model="small",
                          effort="low", enabled=True, action_supported=True, certified=True,
                          quality_tier=1, status="green", availability_confirmed=True,
                          account_pool_id="personal", account_binding_id="account-fixture",
                          account_binding_email="fixture@example.invalid")
        self.strong = {**self.cheap, "profile": "strong", "model": "large", "effort": "high"}
        self.observed = {"pools": {"openai_personal": {"available": True, "account_verified": True,
            "account_pool_id": "personal", "account_id": "account-fixture",
            "account_email": "fixture@example.invalid", "remaining_percent": 93,
            "models_observed_at": datetime.now(timezone.utc).isoformat(),
            "available_models": ["small", "large"],
            "available_model_efforts": {"small": ["low"], "large": ["high"]}}}}

    def response(self):
        return {"model": "jev-latest", "answers": {
            "dispatch": {"choice": "proceed", "confidence": .9},
            "resource": {"choice": "g0_v0", "confidence": .9}, "reason": {"choice": "economy"}},
            "usage": {"input_tokens": 12, "output_tokens": 3}}

    def choose(self):
        return self.director.choose(project="fixture", task="Repair a bounded fixture only", mode="build",
            complexity="normal", candidates=[self.cheap, self.strong], usage=self.observed, resource_config={},
            shadow=self.strong)

    def body(self):
        return self.director.build_request(project="fixture", task="synthetic routing test", mode="build",
            choices=[self.cheap, self.strong], usage={}, model="jev-latest")[0]

    def test_authority_uses_private_config_and_reports_director(self):
        global_dir = self.root / "config"
        global_dir.mkdir()
        (global_dir / "jev.json").write_text('{"enabled":true,"mode":"guarded"}')
        self.assertEqual(self.router._config_path(), self.config_dir / "jev.json")
        self.assertEqual(self.router.effective_mode(), "director")
        self.assertTrue(self.director.enabled("fixture"))
        self.assertFalse(self.director.enabled("another-project"))

    def test_absent_project_journal_reports_observed_zero_counters_without_writing(self):
        summary = self.director.summary(self.scope)
        for field in ("decisions", "selected", "outcomes", "learning_examples",
                      "learning_feedback", "learned_shadow_predictions"):
            self.assertEqual(summary[field], 0)
        self.assertIsNone(summary["reported_cost_usd"])
        self.assertFalse((self.scope / "jev/director.sqlite").exists())

    def test_director_transport_is_bounded_single_attempt_and_records_real_usage(self):
        stdout = json.dumps({"ok": True, "payload": self.response()})
        with patch.object(self.router.subprocess, "run", return_value=SimpleNamespace(returncode=0, stdout=stdout)) as send:
            result = self.router._send_request(self.body(), self.settings)
        self.assertEqual(send.call_count, 1)
        self.assertGreater(send.call_args.kwargs["timeout"], 0)
        self.assertLessEqual(send.call_args.kwargs["timeout"], 8)
        self.assertNotIn("synthetic routing test", json.dumps(send.call_args.args))
        self.assertEqual(result["usage"]["total_tokens"], 15)
        self.assertEqual(self.usage.summary(self.root, "fixture")["successful_provider_responses"], 1)

    def test_director_timeout_never_retries_and_is_not_a_success(self):
        with patch.object(self.router.subprocess, "run", side_effect=subprocess.TimeoutExpired("fixture", 1)) as send:
            with self.assertRaisesRegex(self.router.JevUnavailable, "deadline_exceeded"):
                self.router._send_request(self.body(), self.settings)
        self.assertEqual(send.call_count, 1)
        summary = self.usage.summary(self.root, "fixture")
        self.assertEqual(summary["failures"], 1)
        self.assertEqual(summary["successful_provider_responses"], 0)

    def test_director_endpoint_and_account_are_checked_before_transport(self):
        with patch.object(self.router.subprocess, "run") as send:
            with self.assertRaises(self.router.JevUnavailable):
                self.router._send_request(self.body(), {**self.settings, "api_url": "https://wrong.invalid"})
            body = self.body()
            body["state"]["project"] = "other"
            with self.assertRaises(ValueError):
                self.router._send_request(body, self.settings)
            send.assert_not_called()

    def test_invalid_catalog_choice_never_falls_back_to_programmatic(self):
        response = self.response()
        response["answers"]["resource"]["choice"] = "invented"
        with patch.object(self.router, "_send_request", return_value=response):
            with self.assertRaises(self.config.ConfigError):
                self.choose()
        self.assertEqual(self.director.summary()["selected"], 0)

    def test_journal_learns_teacher_choices_but_has_no_production_authority(self):
        with patch.object(self.router, "_send_request", return_value=self.response()):
            evidence = self.scope / "verified-fixture.json"
            evidence.write_text('{"checks":[{"passed":true}]}')
            for _ in range(3):
                observed, info = self.choose()
                self.assertEqual(info["shadow_profile"], "strong")
                self.director.record_outcome(observed["jev_decision_id"], exit_code=0,
                    duration_seconds=1, usage={}, verification="verified_passed",
                    verification_evidence=str(evidence))
            selected, info = self.choose()
        self.assertEqual(selected["selection_authority"], "jev")
        self.assertEqual(info["shadow_profile"], "cheap")
        self.assertEqual(info["shadow_learning"]["prediction_source"], "learned_teacher_choices")
        self.assertFalse(self.director.summary()["automatic_takeover"])
        self.assertEqual(self.director.summary()["learned_shadow_predictions"], 1)

    def test_negative_execution_feedback_is_excluded_from_imitation(self):
        with patch.object(self.router, "_send_request", return_value=self.response()):
            for _ in range(3):
                selected, _ = self.choose()
                self.director.record_outcome(selected["jev_decision_id"], exit_code=124,
                                             duration_seconds=1, usage={})
            _, info = self.choose()
        self.assertEqual(info["shadow_profile"], "strong")
        self.assertEqual(info["shadow_learning"]["examples"], 0)
        self.assertEqual(info["shadow_learning"]["outcome_feedback"], 3)

    def test_actual_executor_receipt_joins_decision_once_without_claiming_verification(self):
        with patch.object(self.router, "_send_request", return_value=self.response()):
            selected, _ = self.choose()
        folder = self.scope / "results/fixture"
        folder.mkdir(parents=True)
        (folder / "result.json").write_text('{"state":"RESPONSE_READY"}')
        args = dict(exit_code=0, duration_seconds=1.5, metrics={}, state="RESPONSE_READY",
                    result_dir=str(folder), request_id="request-1")
        route = {"selected": selected, "selection_authority": "jev"}
        self.assertTrue(self.director.record_execution_result(route, **args))
        self.director.record_execution_result(route, **args)
        summary = self.director.summary()
        self.assertEqual(summary["outcomes"], 1)
        self.assertEqual(summary["verified_passed"], 0)
        self.assertEqual(summary["learning_feedback"], 1)
        events = self.telemetry.recent(root=self.scope / "runtime/telemetry", limit=30)
        self.assertIn("learning_feedback", {event["event"] for event in events})

    def test_orphan_or_unsubstantiated_verified_outcome_is_rejected(self):
        with self.assertRaises(ValueError):
            self.director.record_outcome("missing", exit_code=0, duration_seconds=1, usage={})
        with patch.object(self.router, "_send_request", return_value=self.response()):
            selected, _ = self.choose()
        with self.assertRaises(ValueError):
            self.director.record_outcome(selected["jev_decision_id"], exit_code=0,
                                         duration_seconds=1, usage={}, verification="verified_passed")

    def test_no_provider_freeform_text_is_saved_as_director_evidence(self):
        response = self.response()
        response["thoughts"] = "private raw response"
        response["answers"]["resource"]["explanation"] = "private raw response"
        cleaned = self.router._safe_director_payload(response, self.body())
        self.assertNotIn("private raw response", json.dumps(cleaned))

    def test_dispatch_mass_does_not_compete_with_many_interchangeable_workers(self):
        choices = [{**self.cheap, "profile": f"worker-{i:02}", "model": f"model-{i:02}",
                    "agent": "agy", "pool": "antigravity_gemini"} for i in range(63)]
        body, lookup = self.director.build_request(project="fixture", task="Return an exact test token",
            mode="review", choices=choices, usage={}, model="jev-latest")
        self.assertEqual(len(lookup), 63)
        self.assertNotIn("hold", body["questions"]["resource"]["criteria"])
        self.assertEqual(set(body["questions"]["dispatch"]["criteria"]), {"proceed", "hold"})
        reply = self.response()
        reply["answers"]["dispatch"].update(confidence=.55, probabilities={"proceed": .55, "hold": .45})
        reply["answers"]["resource"]["confidence"] = .13
        with patch.object(self.router, "_send_request", return_value=reply) as send:
            selected, _ = self.director.choose(project="fixture", task="Return an exact test token", mode="review",
                complexity="simple", candidates=choices, usage={}, resource_config={}, shadow=choices[1])
        self.assertEqual(selected["profile"], "worker-00")
        self.assertEqual(send.call_count, 1)
        self.assertEqual(len(send.call_args.args[0]["questions"]["resource"]["criteria"]), 63)

    def test_unavailable_worker_never_enters_paid_catalog_even_with_positive_quota(self):
        unavailable = {**self.cheap, "profile": "unavailable", "agent": "agy",
                       "pool": "antigravity_gemini", "availability_confirmed": False}
        observed = {**self.observed, "pools": {**self.observed["pools"],
                    "antigravity_gemini": {"available": True, "remaining_percent": 99}}}
        candidates = self.director.operational_candidates([unavailable, self.cheap], observed, {}, "review")
        self.assertEqual([item["profile"] for item in candidates], ["cheap"])
        with patch.object(self.router, "_send_request") as send:
            with self.assertRaises(self.config.ConfigError):
                self.director.choose(project="fixture", task="synthetic only", mode="review", complexity="simple",
                    candidates=[unavailable], usage=observed, resource_config={}, shadow=unavailable)
            send.assert_not_called()

    def test_account_catalog_and_effort_must_match_observed_execution_identity(self):
        record = self.observed["pools"]["openai_personal"]
        for change in ({"account_verified": False}, {"available": False}, {"account_pool_id": "other"},
                       {"account_id": "other"}, {"account_email": "other@example.invalid"},
                       {"available_models": ["other-model"]}, {"available_model_efforts": {"small": ["high"]}},
                       {"models_observed_at": (datetime.now(timezone.utc) - timedelta(days=2)).isoformat()}):
            with self.subTest(change=change):
                result = self.director.operational_candidates([self.cheap],
                    {"pools": {"openai_personal": {**record, **change}}}, {}, "review")
                self.assertEqual(result, [])
        # Quality preference cannot silently eliminate a valid economical option.
        result = self.director.operational_candidates([self.cheap, self.strong], self.observed,
            {"quality_policy": {"floors": {"review": {"complex": 5}}}}, "review")
        self.assertEqual([item["profile"] for item in result], ["cheap", "strong"])

    def test_review_and_plan_result_memory_is_metadata_only_and_meeting_stays_transient(self):
        launcher = importlib.import_module(self.package + ".launcher")
        memory = importlib.import_module(self.package + ".memory")
        resources = importlib.import_module(self.package + ".global_resources")
        balancer = importlib.import_module(self.package + ".resource_balancer")
        metrics = importlib.import_module(self.package + ".task_metrics")
        result_dir = self.root / "execution-receipt"
        result_dir.mkdir()
        spec = SimpleNamespace(agent="agy", command=["synthetic-worker"], env={}, cwd=str(self.root),
            stdin_text="synthetic", result_dir=str(result_dir), stdout_path=str(result_dir / "stdout.txt"),
            stderr_path=str(result_dir / "stderr.txt"), final_output_path=None)
        packet = SimpleNamespace(project="fixture", packet_id="receipt-1", request_id="request-1",
            phase_times={}, route={"selected": self.cheap}, verification={}, outbox_path=None,
            text="private task content", local_packet_path=str(self.root / "packet.txt"))
        response = {"answer": "synthetic response", "confirmed_facts": [], "decisions": [],
                    "questions": [], "actions": [], "unconfirmed": []}
        with ExitStack() as stack:
            for name, value in (("_native_sandbox_preflight_spec", spec), ("_check_execution_authorization", None),
                                ("_resolve_program", ["synthetic-worker"]), ("load_launch", {}),
                                ("memory_revision", "fixture"), ("task_broker", nullcontext({})),
                                ("run_supervised", subprocess.CompletedProcess([], 0, json.dumps(response), "")),
                                ("_final_assistant_text", json.dumps(response)),
                                ("verify_result", {"status": "response_ready"}), ("record_execution", None)):
                stack.enter_context(patch.object(launcher, name, return_value=value))
            stack.enter_context(patch.object(launcher, "task_store"))
            stack.enter_context(patch.object(resources, "acquire_reservation", return_value={"reservation_id": "fixture"}))
            stack.enter_context(patch.object(resources, "release_reservation"))
            stack.enter_context(patch.object(balancer, "load_resource_config", return_value={}))
            stack.enter_context(patch.object(metrics, "task_metrics", return_value={}))
            stack.enter_context(patch.object(self.director, "record_execution_result"))
            receipt = stack.enter_context(patch.object(memory, "record_execution_memory"))
            for mode in ("review", "plan", "meeting"):
                with self.subTest(mode=mode):
                    packet.mode = mode
                    packet.packet_id = "receipt-" + mode
                    packet.request_id = "request-" + mode
                    receipt.reset_mock()
                    result = launcher.execute_packet(packet, action="ask")
                    self.assertEqual(result.state, "RESPONSE_READY")
                    if mode == "meeting":
                        receipt.assert_not_called()
                    else:
                        receipt.assert_called_once()
                        serialized = json.dumps(receipt.call_args.kwargs)
                        self.assertNotIn("private task content", serialized)
                        self.assertNotIn("synthetic response", serialized)
                        self.assertEqual(receipt.call_args.kwargs["verification_status"], "response_ready")

    def test_real_hold_tie_and_missing_dispatch_stop_without_retry_or_fallback(self):
        replies = []
        for dispatch in ({"choice": "hold", "confidence": .9},
                         {"choice": "proceed", "confidence": .5, "probabilities": {"proceed": .5, "hold": .5}},
                         {"choice": "proceed", "confidence": 0}, {}):
            response = self.response()
            response["answers"]["dispatch"] = dispatch
            replies.append(response)
        for response in replies:
            with patch.object(self.router, "_send_request", return_value=response) as send:
                with self.assertRaises(self.config.ConfigError):
                    self.choose()
                self.assertEqual(send.call_count, 1)
        self.assertEqual(self.director.summary()["selected"], 0)


if __name__ == "__main__":
    unittest.main()
