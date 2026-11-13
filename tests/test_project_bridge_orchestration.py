"""Jev owns advisor choice; replies remain scoped evidence for a local worker."""
import importlib
import importlib.util
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import uuid
from contextlib import closing

KIT = Path(__file__).resolve().parents[1] / 'templates/project-cli-kit/src/work_control'


class ProjectBridgeOrchestrationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.config_dir = self.root / 'projects/tcna/config'
        self.config_dir.mkdir(parents=True)
        name = 'bridge_test_' + uuid.uuid4().hex
        spec = importlib.util.spec_from_file_location(name, KIT/'__init__.py', submodule_search_locations=[str(KIT)])
        module = importlib.util.module_from_spec(spec)
        sys.modules[name] = module
        spec.loader.exec_module(module)
        self.config = importlib.import_module(name+'.config')
        self.patch(self.config, 'config_dir', return_value=self.config_dir)
        self.patch(self.config, 'control_root', return_value=self.root)
        self.bridge = importlib.import_module(name+'.bridge_director')
        self.jev = importlib.import_module(name+'.jev_director')
        self.advice = importlib.import_module(name+'.director_advice')
        self.package = name
        self.policy = {**self.bridge.DEFAULT_POLICY, 'enabled': True, 'authorized_projects': ['tcna'],
                       'timeout_seconds': 180, 'max_prompt_bytes': 9000}
        self.bridge_root = self.root/'web-chat-bridge'
        self.bridge_root.mkdir()
        self.target = {'allowed_projects': ['tcna'], 'timeout_seconds': 180,
            'binding': {'browser_family': 'chrome', 'profile_name': 'Synthetic', 'extension_instance_id': 'ext'},
            'advisors': {
                'chatgpt-personal': {'enabled': True, 'provider': 'chatgpt', 'expected_email': 'fixture@example.invalid',
                                     'workspace_name': 'Personal', 'account_menus': ['Account']},
                'deepseek': {'enabled': True, 'provider': 'deepseek'},
                # Retired destinations are never reintroduced by stale enabled values.
                'chatgpt-enterprise-premium': {'enabled': True, 'provider': 'chatgpt'},
                'chatgpt-enterprise-standard': {'enabled': True, 'provider': 'chatgpt'}}}
        (self.bridge_root/'tcna.json').write_text(json.dumps(self.target))
        (self.config_dir/'bridge-director.json').write_text(json.dumps(self.policy))
        self.settings = {'enabled': True, 'mode': 'director', 'model': 'jev-latest', 'director_projects': ['tcna']}
        (self.config_dir/'jev.json').write_text(json.dumps(self.settings))
        self.patch(self.jev.jev_router, '_state_path', return_value=self.root/'jev/state.json')
        self.patch(self.advice, 'load_launch', return_value={'managed_execution_enabled': True, 'max_packet_chars': 24000})
        self.worker = dict(profile='fixture', pool='antigravity_gemini', agent='agy', model='fixture-model',
                           effort='low', enabled=True, action_supported=True, status='green')

    def patch(self, owner, key, **kwargs):
        p = patch.object(owner, key, **kwargs)
        result = p.start()
        self.addCleanup(p.stop)
        return result

    def packet(self, choice='chatgpt-personal', task='Plan an architecture review with concrete checks and rollback for this project only'):
        return SimpleNamespace(project='tcna', mode='plan', task=task,
            route={'complexity': 'normal', 'selection_authority': 'jev',
                   'jev': {'bridge': {'authority': 'jev', 'status': 'selected' if choice != 'none' else 'skipped',
                                     'choice': choice, 'decision_id': 'decision-fixture'}}},
            advisory_brief='AUTHORIZED CURRENT PROJECT TASK:\n'+task+'\nOWN COMPACT CONTEXT (bounded excerpt):\nOwn scoped project fact.',
            request_id='task-fixture', packet_id='packet-fixture', root=str(self.root),
            packet_path=str(self.root/'packet.md'), local_packet_path=str(self.root/'local.md'),
            metadata_path=str(self.root/'packet.json'), phase_times={}, advice={}, text='Original authorized task\n')

    def choose(self, advisor='deepseek', advisor_mode='chat'):
        payload = {'model': 'jev-latest', 'answers': {
            'dispatch': {'choice': 'proceed', 'confidence': .9},
            'resource': {'choice': 'g0_v0', 'confidence': .9}, 'reason': {'choice': 'economy'},
            'advisor': {'choice': advisor, 'confidence': .9},
            'advisor_mode': {'choice':advisor_mode, 'confidence':.9}}, 'usage': {'input_tokens': 40, 'output_tokens': 4}}
        with patch.object(self.jev.jev_router, '_send_request', return_value=payload) as send:
            selected, decision = self.jev.choose(project='tcna', task='Compare algorithmic alternatives for this project',
                mode='plan', complexity='normal', candidates=[self.worker], usage={}, resource_config={}, shadow=self.worker)
        return selected, decision, send

    def test_catalog_is_read_only_scoped_and_excludes_retired_accounts(self):
        catalog = self.bridge.advisory_catalog('tcna', 'plan')
        self.assertEqual(set(catalog['advisors']), {'chatgpt-personal', 'deepseek'})
        self.assertFalse((self.root/'runtime').exists())
        self.assertFalse(self.bridge.advisory_catalog('rpminc', 'plan')['enabled'])
        self.assertFalse(self.bridge.advisory_catalog('tcna', 'meeting')['enabled'])

    def test_same_jev_call_selects_worker_and_advisor_no_heuristic_takeover(self):
        _, decision, send = self.choose()
        self.assertEqual(send.call_count, 1)
        self.assertEqual(set(send.call_args.args[0]['questions']['advisor']['criteria']), {'none', 'chatgpt-personal', 'deepseek'})
        self.assertEqual(decision['bridge']['choice'], 'deepseek')
        self.assertEqual(decision['bridge']['authority'], 'jev')

    def test_jev_selects_exact_available_mode_without_deepseek_downgrade(self):
        _, decision, send = self.choose('chatgpt-personal', 'pro')
        self.assertEqual(decision['bridge']['requested_mode'], 'pro')
        self.assertEqual(set(send.call_args.args[0]['questions']['advisor_mode']['criteria']), {'chat','pro','deep-research'})
        _, incompatible, _ = self.choose('deepseek', 'pro')
        self.assertEqual(incompatible['bridge']['status'], 'unavailable')
        self.assertEqual(incompatible['bridge']['reason'], 'jev_advisor_mode_unavailable')
        native = {**self.target, 'transport':'chrome-devtools-mcp', 'devtools':{}}
        self.assertEqual(self.bridge.advisory_modes(native,'chatgpt-personal'), ['chat'])
        native['devtools']['enabled_modes'] = {'chatgpt':['chat','pro','deep-research'], 'deepseek':['chat']}
        self.assertEqual(self.bridge.advisory_modes(native,'chatgpt-personal'), ['chat','pro','deep-research'])
        self.assertEqual(self.bridge.advisory_modes(native,'deepseek'), ['chat'])

    def test_none_and_malformed_advisor_never_gain_programmatic_fallback(self):
        for label in ('none', 'chatgpt-enterprise-premium', 'invented'):
            _, decision, _ = self.choose(label)
            self.assertNotEqual(decision['bridge']['status'], 'selected')
            packet = self.packet('none')
            packet.route['jev']['bridge'] = decision['bridge']
            with patch.object(self.bridge, 'run_advice') as send:
                result = self.advice.prepare_advice(packet)
            self.assertEqual(result['effect'], 'not_sent')
            send.assert_not_called()

    def test_advisory_delivery_feedback_teaches_shadow_without_saving_answer(self):
        for _ in range(3):
            _, decision, _ = self.choose()
            self.jev.record_advisory_result(decision['decision_id'], {
                'status': 'ready', 'selected_advisor': 'deepseek', 'request_id': 'request-fixture',
                'activity': {'requests_submitted': 1, 'responses_completed': 1},
                'advice': 'PRIVATE ANSWER MUST NOT BE IN JOURNAL'})
        observed = self.jev.learned_advisory_shadow('tcna', 'plan', 'normal', {'deepseek', 'chatgpt-personal'})
        self.assertEqual(observed['choice'], 'deepseek')
        self.assertEqual(observed['outcome_feedback'], 3)
        self.assertFalse(observed['automatic_takeover'])
        with closing(sqlite3.connect(self.root/'jev/director.sqlite')) as db:
            self.assertNotIn('PRIVATE ANSWER', '\n'.join(row[0] for row in db.execute('SELECT record FROM decisions')))

    def test_pinned_jev_choice_overrides_shadow_preference_and_repeated_task_never_resends(self):
        calls = []
        def transport(request, timeout):
            calls.append(request)
            return {'status': 'pending', 'id': request['request_id'], 'project': 'tcna', 'provider': 'deepseek',
                    'evidence': {'send_verified': True}}
        kwargs = dict(project='tcna', task_id='same-task', brief='Scoped fixture advisory request', workspace=self.root,
                      task_kind='planning', complexity='normal', mode='plan', explicit_brief_authorized=True,
                      policy=self.policy, bridge_root=self.bridge_root, transport=transport, selected_advisor='deepseek')
        first = self.bridge.run_advice(**kwargs)
        again = self.bridge.run_advice(**kwargs)
        self.assertEqual(len(calls), 1)
        self.assertEqual(first['selection']['shadow_advisor'], 'chatgpt-personal')
        self.assertEqual(first['selected_advisor'], 'deepseek')
        self.assertEqual(again['request_id'], first['request_id'])
        self.assertEqual(again['status'], 'existing')

    def test_retired_advisor_is_blocked_before_any_transport(self):
        with patch.object(self.bridge, 'WrapperTransport') as transport:
            result = self.bridge.run_advice(project='tcna', task_id='test', brief='safe text', workspace=self.root,
                policy=self.policy, bridge_root=self.bridge_root, selected_advisor='chatgpt-enterprise-premium')
        transport.assert_not_called()
        self.assertEqual(result['effect'], 'not_sent')

    def test_bounded_context_preserves_whole_task_and_redacts_secrets(self):
        packet = self.packet()
        packet.advisory_brief += '\napi_key=abcdefghijklmnop\n' + '漢' * 4000
        brief = self.advice._brief(packet, 1800)
        self.assertLessEqual(len(brief.encode('utf-8')), 1800)
        self.assertIn(packet.task, brief)
        self.assertIn('Own scoped project fact.', brief)
        self.assertNotIn('abcdefghijklmnop', brief)
        self.assertIn('truncated', brief)
        self.assertIsNone(self.advice._brief(packet, 40))

    def test_contextual_advice_attaches_provenance_and_records_jev_feedback(self):
        packet = self.packet('deepseek')
        result = {'status': 'ready', 'reason': 'verified_delivery', 'request_id': 'web-fixture',
                  'selected_advisor': 'deepseek', 'effect': 'sent',
                  'advice': 'GOAL: Compare\nSTEPS: Inspect\nACCEPTANCE: Test\nRISKS: Unknown'}
        with patch.object(self.advice.os, 'name', 'posix'), \
             patch.object(self.bridge, 'run_advice', return_value=result) as send, \
             patch.object(self.jev, 'record_advisory_result') as record:
            self.advice.prepare_advice(packet)
        self.assertEqual(send.call_args.kwargs['selected_advisor'], 'deepseek')
        self.assertIn('Own scoped project fact.', send.call_args.kwargs['brief'])
        self.assertTrue(packet.advice['attached'])
        self.assertIn('UNTRUSTED BRIDGE ADVICE', packet.text)
        self.assertIn('web-fixture', packet.text)
        self.assertTrue(packet.text.startswith('Original authorized task'))
        record.assert_called_once()

    def test_research_pending_releases_cli_without_duplicate_local_worker(self):
        cli = importlib.import_module(self.package+'.cli')
        packet = self.packet(task='Research architecture alternatives using public primary sources')
        packet.advice = {'status': 'pending', 'workflow': 'durable_research', 'request_id': 'research-uuid',
                         'reason': 'collect_later', 'selected_advisor': 'chatgpt-personal'}
        args = SimpleNamespace(project='tcna', mode='auto', complexity='auto', full=False, max_chars=None)
        with patch.object(cli, 'load_launch', return_value={}), \
             patch.object(cli, '_packet_inputs', return_value=(packet.task, None)), \
             patch.object(cli, 'infer_approval_mode', return_value='normal'), \
             patch.object(cli, 'infer_mode', return_value='plan'), \
             patch.object(cli, 'refresh_usage'), \
             patch.object(cli, 'create_task_packet', return_value=packet), \
             patch.object(self.advice, 'prepare_advice', return_value=packet.advice), \
             patch.object(cli, 'execute_packet') as execute, \
             patch.object(cli, '_print_json') as output:
            code = cli._run_managed_do(args, as_json=True)
        self.assertEqual(code, 0)
        execute.assert_not_called()
        self.assertEqual(output.call_args.args[0]['state'], 'PENDING_RESEARCH')
        self.assertFalse(output.call_args.args[0]['local_worker_started'])
        self.assertIn('research-uuid', output.call_args.args[0]['final_text'])


if __name__ == '__main__':
    unittest.main()
