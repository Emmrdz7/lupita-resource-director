"""Durable project research keeps one UUID and validates every send boundary."""
import importlib
import importlib.util
import hashlib
import json
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace
from unittest.mock import patch
import unittest
import uuid

import test_project_bridge_orchestration as fixtures


class ProjectBridgeResearchTests(unittest.TestCase):
    def setUp(self):
        # Reuse the isolated module loader without inheriting/repeating its tests.
        self.fixture = fixtures.ProjectBridgeOrchestrationTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.root, self.config = self.fixture.root, self.fixture.config
        self.module = importlib.import_module(self.fixture.package+'.bridge_research')
        self.target = self.fixture.target
        self.target['research'] = {'enabled': True, 'project_bindings': {'tcna': {
            'project_root': str(self.root), 'memory_namespace': 'tcna'}}}
        (self.fixture.bridge_root/'tcna.json').write_text(json.dumps(self.target))
        self.policy = {**self.fixture.policy, 'require_explicit_brief_authorization': False, 'timeout_seconds': 300}
        builder_path = Path(__file__).resolve().parents[1]/'src/bridges/web_chat/research_context.py'
        spec = importlib.util.spec_from_file_location('test_research_builder_'+uuid.uuid4().hex, builder_path)
        builder = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(builder)
        self.builder = builder.build_dossier
        self.calls = []
        self.identity = None
        self.change_send_id = False
        self.bad_hash = False
        self.fail_archive = False
        self.completed = False
        self.requested_mode = 'chat'

    def raw(self, status):
        value = {'id': self.identity, 'project': 'tcna', 'provider': 'chatgpt',
                 'advisor': 'chatgpt-personal', 'status': status, 'requested_mode': self.requested_mode,
                 'source': {'advisor': 'chatgpt-personal', 'provider': 'codex-cua-extension',
                            'browser_family': 'chrome', 'extension_instance_id': 'ext',
                            'workspace_name': 'Personal', 'account_email': 'fixture@example.invalid'},
                 'evidence': {'request_id': self.identity, 'requested_mode': self.requested_mode, 'context_match': True,
                              'profile_verified': True, 'mode_verified': True, 'account_verified': True,
                              'send_verified': status in {'pending', 'completed'}, 'verified': status == 'completed'}}
        if status == 'prepared':
            value['evidence'].update(prepared=True, preparation_verified=True)
            value['pending_action'] = {'kind': 'commit_prepared_request', 'preparation_sha256': 'x' if self.bad_hash else 'a'*64}
        if status == 'completed':
            value['answer'] = 'Complete synthetic research report with limitations.'
        return value

    def call(self, action, **kwargs):
        self.calls.append((action, kwargs))
        if action == 'submit':
            packet = json.loads(Path(kwargs['packet']).read_text())
            self.identity = packet['dossier']['manifest']['request_id']
            self.assertEqual(packet['requested_mode'], self.requested_mode)
            self.assertEqual(packet['dossier']['manifest']['project'], 'tcna')
            self.assertIn('OWN CONTEXT', packet['dossier']['prompt'])
            return self.raw('queued')
        self.assertEqual(kwargs['request_id'], self.identity)
        if action == 'send':
            value = self.raw('prepared')
            if self.change_send_id:
                value['id'] = str(uuid.uuid4())
            return value
        if action == 'commit':
            self.assertEqual(kwargs['preparation_sha256'], 'a'*64)
            return self.raw('completed' if self.completed else 'pending')
        if action == 'get':
            return self.raw('completed' if self.completed else 'pending')
        if action == 'archive':
            if self.fail_archive:
                raise OSError('synthetic archive unavailable')
            return {'directory': str(self.root), 'files': {}}
        raise AssertionError(action)

    def run_advice(self, **extra):
        kwargs = dict(project='tcna', task_id='stable-task', brief='OWN CONTEXT: synthetic research request.',
            workspace=self.root, selected_advisor='chatgpt-personal', policy=self.policy,
            bridge_root=self.fixture.bridge_root, transport=SimpleNamespace(call=self.call), context_builder=self.builder)
        kwargs.update(extra)
        return self.module.run_research_advice(**kwargs)

    def test_preparation_and_commit_keep_one_uuid_and_pending_reentry_only_reads(self):
        first = self.run_advice()
        self.assertEqual(first['status'], 'pending')
        self.assertEqual([c[0] for c in self.calls], ['submit', 'send', 'commit'])
        repeated = self.run_advice()
        self.assertEqual([c[0] for c in self.calls], ['submit', 'send', 'commit', 'get'])
        self.assertEqual(first['request_id'], repeated['request_id'])
        self.assertEqual(repeated['activity']['requests_submitted'], 0)

    def test_wrong_receipt_identity_or_invalid_preparation_never_commits(self):
        self.change_send_id = True
        result = self.run_advice()
        self.assertEqual(result['status'], 'unknown_effect')
        self.assertNotIn('commit', [c[0] for c in self.calls])
        self.assertEqual(result['request_id'], self.identity)
        # A separate task gets a separate permitted attempt; old UUID is retained.
        self.change_send_id = False
        self.bad_hash = True
        other = self.run_advice(task_id='another-task', shared_store=self.root/'another.sqlite')
        self.assertEqual(other['status'], 'pending')
        self.assertNotIn('commit', [c[0] for c in self.calls])

    def test_changed_brief_never_resubmits_existing_task(self):
        first = self.run_advice()
        calls = len(self.calls)
        changed = self.run_advice(brief='Different OWN CONTEXT')
        self.assertEqual(changed['status'], 'blocked')
        self.assertEqual(changed['request_id'], first['request_id'])
        self.assertEqual(len(self.calls), calls)

    def test_pro_choice_reaches_broker_and_mode_change_preserves_existing_uuid(self):
        self.requested_mode = 'pro'
        first = self.run_advice(requested_mode='pro')
        self.assertEqual(first['status'], 'pending')
        self.assertEqual(first['requested_mode'], 'pro')
        self.assertEqual([c[0] for c in self.calls], ['submit','send','commit'])
        before = len(self.calls)
        second = self.run_advice(requested_mode='deep-research')
        self.assertEqual(second['status'], 'blocked')
        self.assertEqual(second['request_id'], first['request_id'])
        self.assertEqual(len(self.calls), before)

    def test_completed_report_survives_archive_failure_as_unverified_advice(self):
        self.completed = self.fail_archive = True
        result = self.run_advice()
        self.assertEqual(result['status'], 'ready')
        self.assertEqual(result['advice'], 'Complete synthetic research report with limitations.')
        self.assertFalse(result['verified'])
        self.assertIn('archive_warning', result)

    def test_scope_mismatch_and_shared_budget_block_before_transport(self):
        config = dict(self.target)
        config['allowed_projects'] = ['rpminc']
        (self.fixture.bridge_root/'tcna.json').write_text(json.dumps(config))
        self.assertEqual(self.run_advice()['reason'], 'research_scope_not_bound')
        self.assertFalse(self.calls)
        (self.fixture.bridge_root/'tcna.json').write_text(json.dumps(self.target))
        self.policy['max_daily_attempts'] = 1
        self.run_advice()
        calls = len(self.calls)
        self.assertEqual(self.run_advice(task_id='second-task')['status'], 'blocked')
        self.assertEqual(len(self.calls), calls)

    def test_transport_uses_actual_completed_process_exit_code(self):
        runner = lambda *a, **kw: subprocess.CompletedProcess(a[0], 0, '{"status":"pending"}', '')
        transport = self.module.ResearchTransport(self.fixture.bridge_root, self.root, 'tcna', runner=runner)
        self.assertEqual(transport.call('get', request_id=str(uuid.uuid4()))['status'], 'pending')
        transport.runner = lambda *a, **kw: subprocess.CompletedProcess(a[0], 2, '{"status":"completed"}', '')
        with self.assertRaises(ValueError):
            transport.call('get', request_id=str(uuid.uuid4()))

    def test_main_collect_reads_own_scope_and_returns_object(self):
        self.identity = str(uuid.uuid4())
        args = SimpleNamespace(project='tcna', action='collect', request_id=self.identity,
                               packet=None, preparation_sha256=None, include_report=False)
        calls = []
        def transport_call(action, **kwargs):
            calls.append(action)
            return self.raw('pending')
        with patch.object(self.config, 'normalize_project', return_value='tcna'), \
             patch.object(self.config, 'project_root', return_value=self.root), \
             patch.object(self.module, 'ResearchTransport', return_value=SimpleNamespace(call=transport_call)):
            result = self.module.main_action(args)
        self.assertEqual(calls, ['get', 'collect'])
        self.assertIsInstance(result, dict)
        self.assertEqual(result['id'], self.identity)

    def test_main_collect_rejects_another_projects_request_before_browser_work(self):
        self.identity = str(uuid.uuid4())
        args = SimpleNamespace(project='tcna', action='collect', request_id=self.identity, include_report=False)
        with patch.object(self.config, 'normalize_project', return_value='tcna'), \
             patch.object(self.config, 'project_root', return_value=self.root), \
             patch.object(self.module, 'ResearchTransport') as factory:
            factory.return_value.call.return_value = {**self.raw('pending'), 'project': 'rpminc'}
            with self.assertRaisesRegex(ValueError, 'scope_mismatch'):
                self.module.main_action(args)
        self.assertEqual(factory.return_value.call.call_count, 1)

    def test_browser_phases_respect_fresh_and_old_denial_without_constructing_courier(self):
        for fresh in (True, False):
            for action in ('send', 'commit', 'collect'):
                with self.subTest(fresh=fresh, action=action):
                    args = SimpleNamespace(project='tcna', action=action, request_id=str(uuid.uuid4()))
                    with patch.object(self.config, 'normalize_project', return_value='tcna'), \
                         patch.object(self.config, 'project_root', return_value=self.root), \
                         patch.object(self.module, 'transport_health', return_value={
                             'status': 'browser_access_disabled', 'fresh': fresh}), \
                         patch.object(self.module, 'ResearchTransport') as transport:
                        result = self.module.main_action(args)
                    transport.assert_not_called()
                    self.assertEqual(result['status'], 'blocked')
                    self.assertEqual(result['request_id'], args.request_id)
                    self.assertEqual(result['effect'], 'not_sent')
                    self.assertEqual(result['reason'], 'browser_access_disabled' if fresh else 'browser_access_revalidation_required')

    def test_local_get_remains_available_while_browser_permission_is_denied(self):
        self.identity = str(uuid.uuid4())
        args = SimpleNamespace(project='tcna', action='get', request_id=self.identity, include_report=False)
        with patch.object(self.config, 'normalize_project', return_value='tcna'), \
             patch.object(self.config, 'project_root', return_value=self.root), \
             patch.object(self.module, 'transport_health', return_value={
                 'status': 'browser_access_disabled', 'fresh': False}), \
             patch.object(self.module, 'ResearchTransport') as transport:
            transport.return_value.call.return_value = self.raw('pending')
            result = self.module.main_action(args)
        self.assertEqual(result['id'], self.identity)
        self.assertEqual(transport.return_value.call.call_args.args[0], 'get')
        self.assertEqual(transport.return_value.call.call_count, 1)

    def test_archive_memory_contains_verified_artifact_provenance_not_research_claims(self):
        identity = str(uuid.uuid4())
        report = self.root/'.ai-control/research'/identity/'report.md'
        report.parent.mkdir(parents=True)
        report.write_text('UNREVIEWED MODEL CLAIMS', encoding='utf-8')
        archive = {'files': {'report.md': {'path': str(report),
                   'sha256': hashlib.sha256(report.read_bytes()).hexdigest()}}}
        memory = importlib.import_module(self.fixture.package+'.obsidian_bridge')
        with patch.object(memory, 'default_bridge') as factory:
            factory.return_value.settings = {}
            factory.return_value.enqueue.return_value = {'queued': True}
            factory.return_value.schedule_delivery.return_value = {'scheduled': True}
            result = self.module._archive_memory('tcna', identity, archive, self.root)
        self.assertTrue(result['scheduled'])
        payload = factory.return_value.enqueue.call_args.args[2]
        self.assertNotIn('UNREVIEWED MODEL CLAIMS', payload['knowledge'])
        self.assertIn(str(report), payload['knowledge'])
        self.assertIn('not been independently reviewed', payload['knowledge'])
        self.assertFalse(factory.return_value.enqueue.call_args.kwargs['verified'])


if __name__ == '__main__':
    unittest.main()
