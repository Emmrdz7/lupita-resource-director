"""Explicit Bridge research reaches Jev once and keeps pending work pending."""
from __future__ import annotations

import importlib
import importlib.util
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch
import uuid


KIT = Path(__file__).resolve().parents[1] / 'templates/project-cli-kit/src/work_control'


class BridgeFrontdoorTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        name = 'bridge_frontdoor_test_' + uuid.uuid4().hex
        spec = importlib.util.spec_from_file_location(name, KIT / '__init__.py',
                                                    submodule_search_locations=[str(KIT)])
        module = importlib.util.module_from_spec(spec)
        sys.modules[name] = module
        spec.loader.exec_module(module)
        self.fd = importlib.import_module(name + '.frontdoor_dispatch')
        self.scope = self.root / 'control/projects/tcna'
        self.workspace = self.root / 'workspace'
        self.scope.mkdir(parents=True)
        self.workspace.mkdir()
        self.context = {'project': 'tcna', 'root': self.workspace, 'scope': self.scope,
                        'session_key': 'session', 'generation': 'generation', 'now': time.time()}
        text = 'Investiga con ChatGPT las alternativas de arquitectura; no es urgente.'
        self.human = {'step_index': 10, 'created_at': '2026-11-02T12:00:00Z', 'text': text,
                      'text_sha256': hashlib.sha256(text.encode()).hexdigest(),
                      'raw_content_sha256': 'a' * 64, 'envelope': 'plain'}
        self.descriptor = {'integration_contract': {'memory_namespace': 'cli-tcna-test'}}
        self.patch('_scope', return_value=self.context)
        self.patch('latest_human', return_value=self.human)
        self.patch('_cancel_older_prepared')
        self.patch('_meeting_decision', return_value=None)
        self.patch('_read_meeting_state', return_value=({'meeting_active': False}, None, False))
        self.patch('_command', return_value='fixed-command-without-task-text')

    def patch(self, name, **kwargs):
        replacement = patch.object(self.fd, name, **kwargs)
        self.addCleanup(replacement.stop)
        return replacement.start()

    def prepare(self):
        return self.fd._prepare_locked({'initialNumSteps': 11}, 'pre-invocation',
                                       self.descriptor, infer_mode=lambda *_: 'browser')

    def test_explicit_nonurgent_consultation_uses_managed_jev_route(self):
        for text in (self.human['text'], 'Research with DeepSeek algorithm alternatives; not urgent.'):
            result = self.fd.classify(text, lambda *_: 'browser')
            self.assertEqual('delegate', result['kind'])
            self.assertEqual('jev_managed_web_research', result['reason'])
            self.assertEqual('plan', result['mode'])
        steps = self.prepare()['injectSteps']
        self.assertEqual(1, sum('toolCall' in row for row in steps))
        job_id = self.fd._job_id(self.context, self.human)
        meta, _, _ = self.fd._paths(self.context, job_id)
        self.assertTrue(json.loads(meta.read_text())['managed_research'])
        second = self.prepare()
        self.assertFalse(any('toolCall' in row for row in second.get('injectSteps', [])))

    def test_exact_resource_control_injects_real_command_once_without_delegation(self):
        self.human.update(text='/command pool:openai_personal', text_sha256='b' * 64)
        result = self.prepare()
        calls = [row['toolCall'] for row in result['injectSteps'] if 'toolCall' in row]
        self.assertEqual(len(calls), 1)
        self.assertIn('command --project tcna pool:openai_personal', calls[0]['args']['CommandLine'])
        self.assertNotIn('BypassSandbox', calls[0]['args'])
        self.assertFalse(any('toolCall' in row for row in self.prepare().get('injectSteps', [])))
        job_id = self.fd._job_id(self.context, self.human)
        meta, task, _ = self.fd._paths(self.context, job_id)
        self.assertEqual(json.loads(meta.read_text())['reason'], 'local_resource_menu')
        self.assertFalse(task.exists())

    def test_pending_research_is_not_completed_and_cannot_run_twice(self):
        self.prepare()
        job_id = self.fd._job_id(self.context, self.human)
        calls = []

        def runner(argv, **kwargs):
            calls.append(argv)
            return subprocess.CompletedProcess(argv, 0, json.dumps({
                'state': 'PENDING_RESEARCH', 'final_text': 'Research still pending; UUID preserved.',
                'packet_id': 'packet', 'verification': {'status': 'not_verified'}}), '')

        result = self.fd._execute_locked(self.descriptor, job_id, runner=runner, emit=lambda *_a, **_k: None)
        self.assertEqual('PENDING', result['phase'])
        self.assertEqual('PENDING_RESEARCH', result['state'])
        self.assertFalse(result['response_is_verified'])
        self.assertEqual('plan', calls[0][calls[0].index('--mode') + 1])
        meta, task, _ = self.fd._paths(self.context, job_id)
        self.assertEqual('PENDING', json.loads(meta.read_text())['phase'])
        self.assertFalse(task.exists())
        second = self.fd._execute_locked(self.descriptor, job_id, runner=runner, emit=lambda *_a, **_k: None)
        self.assertEqual('PENDING', second['phase'])
        self.assertEqual(1, len(calls))
        self.assertFalse(any('toolCall' in row for row in self.prepare().get('injectSteps', [])))

    def test_legacy_gateway_turn_keeps_uuid_recovery_only_and_current_tcna_config(self):
        job_id = self.fd._job_id(self.context, self.human)
        meta, task, _ = self.fd._paths(self.context, job_id)
        old = {'schema': self.fd.VERSION, 'project': 'tcna', 'session_key': 'session',
               'generation': 'generation', 'human_step': 10,
               'human_sha256': self.human['text_sha256'], 'phase': 'GATEWAY',
               'reason': 'durable_web_research'}
        self.fd._atomic(meta, old)
        before = meta.read_bytes()
        steps = self.prepare()['injectSteps']
        self.assertTrue(all('toolCall' not in row for row in steps))
        message = steps[0]['ephemeralMessage']
        self.assertIn(str(self.root / 'control/web-chat-bridge/tcna.json'), message)
        self.assertNotIn('bridge-client-template.json', message)
        self.assertIn('Do not convert it to a new Jev task', message)
        self.assertEqual(before, meta.read_bytes())
        self.assertFalse(task.exists())

    def test_collection_commands_and_meetings_are_not_new_advisor_requests(self):
        for text in ('bridge-research collect --project tcna --request-id 11111111-1111-4111-8111-111111111111',
                     'web-research.ps1 get 11111111-1111-4111-8111-111111111111'):
            result = self.fd.classify(text)
            self.assertEqual('gateway', result['kind'])
            self.assertEqual('existing_research_continuation', result['reason'])
        self.assertEqual('gateway', self.fd.classify('meeting mode, introduce me quickly')['kind'])
        self.assertEqual('gateway', self.fd.classify('Investiga con ChatGPT token=abcdefghijklm')['kind'])


if __name__ == '__main__':
    unittest.main()
