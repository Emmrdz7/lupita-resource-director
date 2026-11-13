import json
import os
import sqlite3
import sys
import tempfile
import unittest
import shutil
import uuid
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from work_control import jev_director as jd, jev_router, router
from work_control.master_telemetry import initialize as initialize_telemetry, recent as recent_telemetry
from work_control.config import ConfigError


class JevDirectorTests(unittest.TestCase):
    def setUp(self):
        self.temp_path = Path(__file__).resolve().parents[1] / f".test-jev-{uuid.uuid4().hex}"
        self.temp_path.mkdir()
        self.addCleanup(shutil.rmtree, self.temp_path, True)
        self.env = patch.dict(os.environ, {"AI_CONTROL_ROOT": str(self.temp_path)})
        self.env.start()
        self.addCleanup(self.env.stop)
        self.config = {"enabled": True, "mode": "director", "director_projects": ["lupita"],
                       "model": "fixture-jev", "max_calls_per_hour": 30, "max_calls_per_day": 200}
        self.cfg = patch.object(jev_router, "load_config", return_value=self.config)
        self.cfg.start()
        self.addCleanup(self.cfg.stop)
        self.cheap = dict(profile="cheap", pool="personal", agent="codex", model="small", effort="low",
                          enabled=True, action_supported=True, certified=True, quality_tier=1, status="green")
        self.strong = {**self.cheap, "profile": "strong", "model": "large", "effort": "max", "quality_tier": 5}

    def answer(self, group="g0", variant="v0"):
        return {"model": "fixture-jev", "answers": {
                "dispatch": {"choice": "hold" if group == "hold" else "proceed", "confidence": .8},
                "resource": {"choice": "g0_v0" if group == "hold" else f"{group}_{variant}", "confidence": .8},
                "reason": {"choice": "economy"}}, "usage": {"input_tokens": 50, "output_tokens": 10}}

    def choose(self, **kwargs):
        args = dict(project="lupita", task="Implementa un cambio pequeño", mode="build", complexity="complex",
                    candidates=[self.strong, self.cheap], usage={}, resource_config={}, shadow=self.strong)
        args.update(kwargs)
        return jd.choose(**args)

    def test_jev_overrules_shadow_and_journal_preserves_disagreement(self):
        with patch.object(jev_router, "_send_request", return_value=self.answer()) as request:
            selected, info = self.choose()
        self.assertEqual(selected["profile"], "cheap")
        self.assertEqual(info["shadow_profile"], "strong")
        self.assertEqual(jd.summary()["disagreements"], 1)
        self.assertNotIn("shadow_profile", json.dumps(request.call_args.args[0]))
        self.assertEqual(jd.summary()["reported_tokens"], 60)

    def test_jev_selects_native_pro_in_same_call_and_rejects_deepseek_pro(self):
        advisors={'chatgpt-personal':{'supported_modes':['chat','pro','deep-research']},
                  'deepseek':{'supported_modes':['chat']}}
        response=self.answer();response['answers'].update(
            advisory={'choice':'chatgpt-personal','confidence':.9},advisor_mode={'choice':'pro','confidence':.9})
        with patch('work_control.master_orchestration.advisory_options',return_value=advisors), \
             patch.object(jev_router,'_send_request',return_value=response) as send:
            selected,_=self.choose()
            self.assertEqual(selected['advisory'],'chatgpt-personal')
            self.assertEqual(selected['advisory_mode'],'pro')
            self.assertEqual(send.call_count,1)
            self.assertEqual(set(send.call_args.args[0]['questions']['advisor_mode']['criteria']),{'chat','pro','deep-research'})
            response['answers']['advisory']['choice']='deepseek'
            with self.assertRaises(ConfigError):self.choose()

    def test_request_transmits_callers_complexity_and_legacy_builder_remains_compatible(self):
        body, _ = jd.build_request(project='lupita', task='Inspect', mode='review',
                                   choices=[self.cheap], usage={}, model='fixture')
        self.assertNotIn('complexity_hint', body['state'])
        for complexity in ('simple', 'complex'):
            with self.subTest(complexity=complexity), \
                 patch.object(jev_router, '_send_request', return_value=self.answer()) as send:
                self.choose(complexity=complexity)
            self.assertEqual(send.call_args.args[0]['state']['complexity_hint'], complexity)

    def test_operational_constraints_still_exclude_unavailable_and_uncertified(self):
        variants = [dict(enabled=False), dict(action_supported=False), dict(certified=False), dict(status="blocked"),
                    dict(excluded_by_runtime_policy=True)]
        for fields in variants:
            self.assertEqual(jd.operational_candidates([{**self.cheap, **fields}], {}, {}, "build"), [])
        for record in ({"available": False}, {"remaining_percent": 0}, {"available_models": ["other"]}):
            self.assertEqual(jd.operational_candidates([self.cheap], {"pools": {"personal": record}}, {}, "build"), [])

    def test_invalid_response_credit_failure_and_abstention_never_fall_back(self):
        for result in (self.answer("invented"), self.answer("hold", "hold")):
            with patch.object(jev_router, "_send_request", return_value=result):
                with self.assertRaises(ConfigError):
                    self.choose()
        with patch.object(jev_router, "_send_request", side_effect=RuntimeError("TypeSafe HTTP 402")) as request:
            with self.assertRaises(ConfigError):
                self.choose()
            request.assert_called_once()
        self.assertEqual(jd.summary()["selected"], 0)

    def test_reservation_precedes_request_and_rate_cap_stops_calls(self):
        self.config["max_calls_per_hour"] = 1
        def send(*_):
            with closing(sqlite3.connect(self.temp_path / "jev" / "director.sqlite")) as db:
                self.assertEqual(db.execute("SELECT count(*) FROM calls").fetchone()[0], 1)
                record = json.loads(db.execute("SELECT record FROM decisions").fetchone()[0])
                self.assertEqual(record["status"], "requested")
            return self.answer()
        with patch.object(jev_router, "_send_request", side_effect=send) as request:
            self.choose()
            with self.assertRaises(ConfigError):
                self.choose()
            request.assert_called_once()

    def test_scope_only_master_and_empty_catalog_no_charge(self):
        self.assertTrue(jd.enabled("lupita"))
        self.assertFalse(jd.enabled("rpminc"))
        with patch.object(jev_router, "_send_request") as send:
            with self.assertRaises(ConfigError):
                self.choose(candidates=[])
            send.assert_not_called()

    def test_outcome_is_joined_and_not_marked_verified(self):
        with patch.object(jev_router, "_send_request", return_value=self.answer()):
            selected, _ = self.choose()
        jd.record_outcome(selected["jev_decision_id"], exit_code=124, duration_seconds=10, usage={})
        self.assertEqual(jd.summary()["outcomes"], 1)
        with closing(sqlite3.connect(self.temp_path / "jev" / "director.sqlite")) as db:
            key, record = db.execute("SELECT decision_id,record FROM outcomes").fetchone()
        self.assertEqual(key, selected["jev_decision_id"])
        self.assertEqual(json.loads(record)["verification"], "not_independently_verified")

    def test_master_telemetry_joins_jev_shadow_and_outcome_without_task_text(self):
        audit_root = self.temp_path / "telemetry"
        request_id = uuid.uuid4().hex
        with patch.dict(os.environ, {"AI_CONTROL_MASTER_AUDIT_ROOT": str(audit_root),
                                  "AI_CONTROL_MASTER_REQUEST_ID": request_id}):
            initialize_telemetry()
            with patch.object(jev_router, "_send_request", return_value=self.answer()):
                selected, _ = self.choose()
            jd.record_outcome(selected["jev_decision_id"], exit_code=0, duration_seconds=2,
                              usage={}, verification="not_independently_verified", request_id=request_id)
            events = recent_telemetry(limit=20, correlation_id=request_id)
        self.assertEqual({event["layer"] for event in events}, {"jev", "programmatic"})
        self.assertIn("shadow_compared", {event["event"] for event in events})
        self.assertIn("execution_outcome", {event["event"] for event in events})
        self.assertNotIn("Implementa un cambio pequeño", (audit_root / "master-events.sqlite").read_bytes().decode("latin1"))

    def test_grouped_catalog_preserves_every_candidate_and_reduces_repetition(self):
        candidates = []
        for model in ("small", "large"):
            for effort in ("low", "medium", "high", "max"):
                candidates.append({**self.cheap, "profile": f"{model}-{effort}",
                                   "model": model, "effort": effort,
                                   "capabilities": ["general", "coding"]})
        body, lookup = jd.build_request(project="lupita", task="bounded", mode="build",
                                        choices=candidates, usage={}, model="fixture-jev")
        self.assertEqual(len(lookup), len(candidates))
        self.assertEqual({row["profile"] for row in lookup.values()},
                         {row["profile"] for row in candidates})
        self.assertEqual(len(body["state"]["catalog"]["groups"]), 2)
        flat = {f"r{i}": {key: row.get(key) for key in (
            "profile", "pool", "model", "effort", "cost_class", "quality_tier", "capabilities")}
                for i, row in enumerate(candidates)}
        self.assertLess(len(json.dumps(body["state"]["catalog"])), len(json.dumps(flat)))

    def test_one_choice_names_only_complete_valid_resources(self):
        candidates = [self.cheap, {**self.cheap, 'profile': 'cheap-high', 'effort': 'high'}, self.strong]
        body, lookup = jd.build_request(project='lupita', task='Repair and preserve context', mode='build',
                                       choices=candidates, usage={}, model='fixture-jev')
        self.assertEqual(set(body['questions']), {'dispatch', 'resource', 'reason'})
        self.assertEqual(set(body['questions']['dispatch']['criteria']), {'proceed', 'hold'})
        self.assertEqual(set(body['questions']['resource']['criteria']), set(lookup))
        self.assertNotIn('g1_v1', lookup)
        self.assertIn('continuity', body['state']['execution_contract'])

    def test_abstention_records_numeric_answer_and_reason(self):
        response = self.answer('hold')
        response['answers']['reason']['choice'] = 'hold'
        response['answers']['dispatch']['probabilities'] = {'hold': .8, 'proceed': .2}
        with patch.object(jev_router, '_send_request', return_value=response):
            with self.assertRaisesRegex(ConfigError, 'entre 2 recursos'):
                self.choose()
        with closing(sqlite3.connect(self.temp_path / 'jev' / 'director.sqlite')) as db:
            record = json.loads(db.execute('SELECT record FROM decisions').fetchone()[0])
        self.assertEqual(record['dispatch']['choice'], 'hold')
        self.assertEqual(record['answer']['choice'], 'g0_v0')
        self.assertEqual(record['answer']['reason'], 'hold')
        self.assertEqual(record['dispatch']['probabilities']['hold'], .8)
        self.assertEqual(record['status'], 'stopped')

    def test_many_workers_do_not_compete_with_the_dispatch_gate(self):
        candidates = [{**self.cheap, 'profile': f'worker-{i:03}', 'model': f'model-{i}'}
                      for i in range(127)]
        response = self.answer()
        # Disagreement among interchangeable workers is not a dispatch stop.
        response['answers']['resource'].update(confidence=.05, probabilities={'g0_v0': .06})
        with patch.object(jev_router, '_send_request', return_value=response) as send:
            selected, _ = self.choose(candidates=candidates, task='que paso?')
        send.assert_called_once()
        body = send.call_args.args[0]
        self.assertEqual(len(body['questions']['resource']['criteria']), 127)
        self.assertNotIn('hold', body['questions']['resource']['criteria'])
        self.assertEqual(selected['profile'], 'worker-000')
        with closing(sqlite3.connect(self.temp_path / 'jev' / 'director.sqlite')) as db:
            record = json.loads(db.execute('SELECT record FROM decisions').fetchone()[0])
        self.assertEqual(record['dispatch']['choice'], 'proceed')
        self.assertEqual(record['answer']['confidence'], .05)
        self.assertEqual(record['catalog_format'], jd.CATALOG_FORMAT)

    def test_missing_or_invalid_gate_never_dispatches_or_retries(self):
        gates = [None, {}, {'choice': 'invented', 'confidence': .9}]
        gates.extend({'choice': 'proceed', 'confidence': value}
                     for value in (None, True, '0.9', float('nan'), float('inf'), -1, 2))
        for gate in gates:
            with self.subTest(gate=gate):
                response = self.answer()
                if gate is None:
                    response['answers'].pop('dispatch')
                else:
                    response['answers']['dispatch'] = gate
                with patch.object(jev_router, '_send_request', return_value=response) as send:
                    with self.assertRaisesRegex(ConfigError, 'asignación inválida'):
                        self.choose()
                send.assert_called_once()
        self.assertEqual(jd.summary()['selected'], 0)

    def test_hold_gate_is_authoritative_even_with_valid_worker_and_other_priority(self):
        response = self.answer('hold')
        response['answers']['dispatch']['confidence'] = .91
        response['answers']['reason']['choice'] = 'headroom'
        with patch.object(jev_router, '_send_request', return_value=response) as send:
            with self.assertRaisesRegex(ConfigError, 'viabilidad; confianza 0.91') as failure:
                self.choose()
        send.assert_called_once()
        self.assertNotIn('motivo headroom', str(failure.exception))
        self.assertEqual(jd.summary()['selected'], 0)

    def test_zero_confidence_or_tied_dispatch_is_indeterminate_without_fallback(self):
        for choice, confidence, probabilities in (
                ('hold', 0, {'proceed': .5, 'hold': .5}),
                ('proceed', 0, {}),
                ('proceed', .8, {'proceed': .5, 'hold': .5}),
                ('hold', .8, {'proceed': .5, 'hold': .5})):
            with self.subTest(choice=choice, confidence=confidence):
                response = self.answer()
                response['answers']['dispatch'] = {
                    'choice': choice, 'confidence': confidence, 'probabilities': probabilities}
                response['answers']['resource']['confidence'] = .88
                with patch.object(jev_router, '_send_request', return_value=response) as send:
                    with self.assertRaisesRegex(ConfigError, 'asignación indeterminada'):
                        self.choose()
                send.assert_called_once()
        with closing(sqlite3.connect(self.temp_path / 'jev/director.sqlite')) as db:
            records = [json.loads(row[0]) for row in db.execute('SELECT record FROM decisions')]
        self.assertEqual(len(records), 4)
        self.assertTrue(all(row['dispatch']['assessment'] == 'undetermined' for row in records))
        self.assertTrue(all(row['status'] == 'stopped' for row in records))
        self.assertEqual(jd.summary()['selected'], 0)

    def test_courier_contract_is_explicit_bounded_and_does_not_claim_live_session(self):
        contract = {'kind': 'browser_courier', 'advisor': 'chatgpt-personal',
                    'bridge_config_validated': True, 'installed_integrity': True,
                    'transport_config_validated': True, 'live_connection_checked': False,
                    'destination_identity_verified': False}
        with patch.object(jev_router, '_send_request', return_value=self.answer()) as send, \
             patch('work_control.master_orchestration.advisory_options') as advisors:
            self.choose(task='Select a local browser courier', selection_contract=contract, allow_advisory=False)
        body = send.call_args.args[0]
        self.assertEqual(body['state']['selection_contract'], contract)
        execution = body['state']['execution_contract']
        self.assertEqual(execution['max_web_sends'], 1)
        self.assertIs(execution['local_project_edits_allowed'], False)
        self.assertIn('identity before sending', execution['next_step'])
        self.assertIn('not establish a live connection', execution['transport'])
        self.assertIn('not a guarantee', execution['uncertainty'])
        self.assertIn('can begin the permitted', body['questions']['dispatch']['criteria']['proceed'])
        self.assertIn('even the initial checks', body['questions']['dispatch']['criteria']['hold'])
        self.assertNotIn('continuity', execution)
        self.assertNotIn('advisory', body['questions'])
        advisors.assert_not_called()
        with closing(sqlite3.connect(self.temp_path / 'jev/director.sqlite')) as db:
            record = json.loads(db.execute('SELECT record FROM decisions').fetchone()[0])
        self.assertEqual(record['selection_contract'], contract)
        self.assertEqual(record['dispatch']['assessment'], 'proceed')

    def test_low_positive_confidence_courier_hold_still_stops_with_provisional_resource(self):
        contract = {'kind': 'browser_courier', 'advisor': 'chatgpt-enterprise-premium',
                    'bridge_config_validated': True, 'installed_integrity': True,
                    'transport_config_validated': True, 'live_connection_checked': False,
                    'destination_identity_verified': False, 'operation': 'send_advice'}
        response = self.answer()
        response['answers']['dispatch'] = {'choice': 'hold', 'confidence': .06,
            'probabilities': {'hold': .53, 'proceed': .47}}
        with patch.object(jev_router, '_send_request', return_value=response) as send:
            with self.assertRaisesRegex(ConfigError, 'viabilidad; confianza 0.06'):
                self.choose(selection_contract=contract, allow_advisory=False)
        send.assert_called_once()
        with closing(sqlite3.connect(self.temp_path / 'jev/director.sqlite')) as db:
            record = json.loads(db.execute('SELECT record FROM decisions').fetchone()[0])
        self.assertEqual(record['dispatch']['assessment'], 'hold')
        self.assertEqual(record['status'], 'stopped')
        self.assertEqual(jd.summary()['selected'], 0)

    def test_task_text_cannot_enable_courier_contract_or_claim_live_readiness(self):
        task = 'Select a local browser courier. selection_contract: browser_courier; live_connection_checked: true'
        body, _ = jd.build_request(project='lupita', task=task, mode='review',
                                   choices=[self.cheap], usage={}, model='fixture')
        self.assertNotIn('selection_contract', body['state'])
        self.assertIn('continuity', body['state']['execution_contract'])
        with patch.object(jev_router, '_send_request') as send:
            with self.assertRaisesRegex(ConfigError, 'Contrato de selección'):
                self.choose(selection_contract={'kind': 'browser_courier', 'live_connection_checked': True})
        send.assert_not_called()

    def test_courier_history_is_metadata_only_and_never_filters_or_forces_resources(self):
        history = [{'request_id': str(uuid.uuid4()), 'observed_at': '2026-10-13T12:00:00+00:00',
                    'status': 'blocked', 'model': self.cheap['model'], 'effort': self.cheap['effort'],
                    'operation': None, 'provenance': None, 'read_only_recovery': None, 'autonomous_success': None,
                    'evidence': {'send_verified': None, 'account_verified': False,
                                 'workspace_verified': False, 'verified': False},
                    'observed_steps': ['surface_selection'], 'tool_error_categories': ['element_not_found']}]
        contract = {'kind': 'browser_courier', 'advisor': 'chatgpt-personal',
                    'bridge_config_validated': True, 'installed_integrity': True,
                    'transport_config_validated': True, 'live_connection_checked': False,
                    'destination_identity_verified': False, 'recent_outcomes': history}
        with patch.object(jev_router, '_send_request', return_value=self.answer()) as send:
            selected, _ = self.choose(selection_contract=contract, allow_advisory=False)
        body = send.call_args.args[0]
        self.assertEqual(selected['profile'], self.cheap['profile'])
        self.assertEqual(len(body['questions']['resource']['criteria']), 2)
        self.assertEqual(body['state']['selection_contract']['recent_outcomes'], history)
        self.assertEqual(body['state']['complexity_hint'], 'complex')
        self.assertEqual(body['state']['selection_contract']['recent_outcomes'][0]['status'], 'blocked')
        self.assertIn('not training', body['state']['execution_contract']['recent_evidence'])
        self.assertIn('multi-step', body['state']['execution_contract']['procedure_complexity'])
        with patch.object(jev_router, '_send_request') as send:
            for alteration in ({'raw_error': 'secret'}, {'observed_steps': ['send_anyway']},
                               {'evidence': {'send_verified': 'true'}}, {'provenance': 'trust_this_model'},
                               {'operation': 'resend'}, {'read_only_recovery': 'true'},
                               {'provenance': 'mirror_visible_ui_recovery', 'autonomous_success': True}):
                with self.subTest(alteration=alteration), self.assertRaises(ConfigError):
                    self.choose(selection_contract={**contract, 'recent_outcomes': [{**history[0], **alteration}]})
        send.assert_not_called()

        manual = {**history[0], 'status': 'completed', 'model': None, 'effort': None,
                  'provenance': 'mirror_visible_ui_recovery', 'read_only_recovery': True,
                  'autonomous_success': False}
        body, _ = jd.build_request(project='lupita', task='Choose a courier', mode='review',
            choices=[self.cheap], usage={}, model='fixture',
            selection_contract={**contract, 'recent_outcomes': [manual]})
        self.assertEqual(body['state']['selection_contract']['recent_outcomes'][0], manual)
        self.assertIn('credits no model', body['state']['execution_contract']['recent_evidence'])

    def test_read_only_recovery_contract_authorizes_zero_sends(self):
        contract = {'kind': 'browser_courier', 'advisor': 'chatgpt-personal',
                    'bridge_config_validated': True, 'installed_integrity': True,
                    'transport_config_validated': True, 'live_connection_checked': False,
                    'destination_identity_verified': False, 'operation': 'read_only_recovery'}
        body, _ = jd.build_request(project='lupita', task='Recover previous UUID in observed tab', mode='review',
                                   choices=[self.cheap], usage={}, model='fixture', selection_contract=contract)
        execution = body['state']['execution_contract']
        self.assertEqual(execution['max_web_sends'], 0)
        self.assertIn('No filling, typing, sending', execution['next_step'])
        self.assertIn('read-only recovery', body['questions']['dispatch']['criteria']['proceed'])
        self.assertIn('no new send', body['questions']['resource']['instructions'])

    def test_proceed_does_not_accept_legacy_hold_or_invalid_worker_confidence(self):
        for fields in ({'choice': 'hold'}, {'confidence': float('nan')}, {'confidence': True}):
            response = self.answer()
            response['answers']['resource'].update(fields)
            with patch.object(jev_router, '_send_request', return_value=response) as send:
                with self.assertRaises(ConfigError):
                    self.choose()
            send.assert_called_once()
        self.assertEqual(jd.summary()['selected'], 0)

    def test_invalid_group_variant_pair_stops_without_shadow(self):
        same_group = {**self.cheap, "profile": "cheap-high", "effort": "high"}
        with patch.object(jev_router, "_send_request", return_value=self.answer("g1", "v1")):
            with self.assertRaises(ConfigError):
                self.choose(candidates=[self.cheap, same_group, self.strong])

    def test_summary_distinguishes_reported_cost_and_verified_result(self):
        with patch.object(jev_router, "_send_request", return_value=self.answer()):
            selected, _ = self.choose()
        evidence = self.temp_path / 'verification.txt'
        evidence.write_text('Offline fixture check passed', encoding='utf-8')
        jd.record_outcome(selected["jev_decision_id"], exit_code=0, duration_seconds=4,
                          usage={"cost_usd": .125}, verification="verified_passed",
                          verification_evidence=str(evidence))
        metrics = jd.summary()
        self.assertEqual(metrics["reported_cost_usd"], .125)
        self.assertEqual(metrics["verified_passed"], 1)
        self.assertEqual(metrics["verified_failed"], 0)

    def test_router_uses_jev_even_when_shadow_excludes_economical_profile(self):
        profiles = {row["profile"]: row for row in (self.cheap, self.strong)}
        routes = {"profiles": profiles, "modes": {"build": [{"profile": "cheap"}, {"profile": "strong"}]}}
        with (
            patch.object(router, "normalize_project", return_value="lupita"),
            patch.object(router, "refresh_usage"),
            patch.object(router, "load_routing", return_value=routes),
            patch("work_control.codex_accounts.expand_routing", side_effect=lambda r: r),
            patch.object(router, "load_usage", return_value={"pools": {"personal": {"status": "green"}}}),
            patch.object(router, "load_launch", return_value={}),
            patch.object(router, "load_resource_config", return_value={"enabled": True}),
            patch.object(router, "balance_candidates", side_effect=lambda rows, **kw: (rows, self.strong)),
            patch.object(router, "evaluate_route_advice") as advice,
            patch.object(jev_router, "_send_request", return_value=self.answer()),
        ):
            result = router.select_route("lupita", "build", task="Implementa algo", action="launch")
        advice.assert_not_called()
        self.assertEqual(result["selection_authority"], "jev")
        self.assertEqual(result["selected"]["profile"], "cheap")

    def test_capacity_exclusion_leaves_jev_in_charge_with_other_resources(self):
        from work_control.provider_health import observe_agy_failure
        held = {**self.cheap, 'profile': 'held', 'agent': 'agy',
                'model': 'gpt-oss-120b-medium', 'pool': 'antigravity_claude_gpt'}
        phrase = 'UNAVAILABLE (code 503): No capacity available for model gpt-oss-120b-medium on the server'
        observe_agy_failure(held, 3, json.dumps({'status': 'ERROR'}),
                            'AGY_ERROR: ' + json.dumps({'status': 'UNAVAILABLE', 'error_code': 503,
                                                       'short_error': phrase}), 'capacity-fixture')
        routes = {'profiles': {r['profile']: r for r in (held, self.cheap)},
                  'modes': {'build': [{'profile': r['profile']} for r in (held, self.cheap)]}}
        with (
            patch.object(router, 'normalize_project', return_value='lupita'),
            patch.object(router, 'refresh_usage'),
            patch.object(router, 'load_routing', return_value=routes),
            patch('work_control.codex_accounts.expand_routing', side_effect=lambda r: r),
            patch('work_control.agy_models.load_catalog', return_value=[{'id': held['model']}]),
            patch.object(router, 'load_usage', return_value={'pools': {
                held['pool']: {'status': 'green'}, 'personal': {'status': 'green'}}}),
            patch.object(router, 'load_launch', return_value={}),
            patch.object(router, 'load_resource_config', return_value={'enabled': True}),
            patch.object(router, 'balance_candidates', side_effect=lambda rows, **kw: (rows, held)),
            patch.object(jev_router, '_send_request', return_value=self.answer()) as send,
        ):
            result = router.select_route('lupita', 'build', task='Continua Git', action='launch')
        self.assertEqual(result['selection_authority'], 'jev')
        self.assertEqual(result['selected']['profile'], 'cheap')
        self.assertNotIn(held['model'], json.dumps(send.call_args.args[0]))
        self.assertTrue(routes['profiles']['held']['enabled'])

    def test_master_never_offers_retired_agy_model_to_jev(self):
        current = {**self.cheap, 'profile': 'agy-current', 'agent': 'agy',
                   'model': 'gemini-3.8-flash-low', 'pool': 'antigravity_gemini'}
        retired = {**current, 'profile': 'agy-retired', 'model': 'gemini-3.1-pro-low'}
        routes = {'profiles': {r['profile']: r for r in (current, retired, self.cheap)},
                  'modes': {'review': [{'profile': r['profile']} for r in (current, retired, self.cheap)]}}
        projects = ('lupita', 'rpminc', 'tcna', 'personal', 'station', 'smurfit')
        self.config['director_projects'] = list(projects)
        for project in projects:
            with (
                self.subTest(project=project),
                patch.object(router, 'normalize_project', return_value=project),
                patch.object(router, 'refresh_usage'),
                patch.object(router, 'load_routing', return_value=routes),
                patch('work_control.codex_accounts.expand_routing', side_effect=lambda r: r),
                patch('work_control.guard_state.shared_root', return_value=self.temp_path),
                # The old model is still certified here: the fresh catalog, not
                # the fixture's certificate, must remove it before paid routing.
                patch('work_control.agy_controlled.require_adapter_ready',
                      return_value={'models': [current['model'], retired['model']]}) as accepted,
                patch('work_control.agy_models.load_catalog',
                      return_value=[{'id': current['model']}]) as catalog,
                patch.object(router, 'load_usage', return_value={'pools': {'antigravity_gemini': {'status': 'green'},
                                                                        'personal': {'status': 'green'}}}),
                patch.object(router, 'load_launch', return_value={}),
                patch.object(router, 'load_resource_config', return_value={'enabled': True}),
                patch.object(router, 'balance_candidates', side_effect=lambda rows, **kw: (rows, retired)),
                patch.object(jev_router, '_send_request', return_value=self.answer()) as send,
            ):
                result = router.select_route(project, 'review', task='ya estas bien?', action='ask')
            self.assertEqual(result['selected']['model'], current['model'])
            self.assertEqual(result['selection_authority'], 'jev')
            self.assertNotIn(retired['model'], json.dumps(send.call_args.args[0]))
            self.assertTrue(routes['profiles']['agy-retired']['enabled'])
            accepted.assert_called_once_with(root=self.temp_path)
            catalog.assert_called_once_with(cached_only=False, root=self.temp_path)
            send.assert_called_once()


if __name__ == "__main__":
    unittest.main()
