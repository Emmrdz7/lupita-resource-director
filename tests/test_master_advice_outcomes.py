from __future__ import annotations

import copy
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
from work_control import master_advice_outcomes as outcomes
from work_control.config import ConfigError


class AdviceOutcomeTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parents[1])
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        env = patch.dict(os.environ, {'AI_CONTROL_ROOT': str(self.root)}, clear=True)
        env.start(); self.addCleanup(env.stop)
        audit = patch.object(outcomes, 'record')
        self.audit = audit.start(); self.addCleanup(audit.stop)
        jev = patch('work_control.jev_director.record_outcome')
        self.jev = jev.start(); self.addCleanup(jev.stop)
        self.selected = {'jev_decision_id': 'decision-1', 'pool': 'openai_enterprise', 'model': 'courier-model'}
        self.result = {'id': 'request-1', 'project': 'lupita', 'provider': 'deepseek', 'advisor': 'deepseek',
            'status': 'completed', 'answer': 'Reference answer', 'source': {'advisor': 'deepseek'},
            'evidence': {'verified': True, 'profile_verified': True, 'response_envelope_verified': True, 'generation_active': False}}

    def run_outcome(self, result=None, **kwargs):
        return outcomes.record_courier_outcome(self.selected, advisor='deepseek', request_id='request-1',
            result=self.result if result is None else result, duration_seconds=kwargs.pop('duration_seconds', 2.5), **kwargs)

    def test_actual_reported_usage_and_delivery_are_separate_from_local_success(self):
        self.result['usage'] = {'input_tokens': 22, 'output_tokens': 7, 'cached_input_tokens': 10,
                                'cost_usd': 0.003, 'unsafe': 'DO NOT RETAIN'}
        receipt = self.run_outcome()
        self.assertTrue(receipt['delivery_verified'])
        self.assertFalse(receipt['local_task_verified'])
        self.assertEqual(receipt['scope'], 'bridge_delivery')
        self.assertEqual(receipt['usage'], {'tokens': {'input_tokens': 22, 'output_tokens': 7, 'cached_input_tokens': 10},
                                           'reported_cost_usd': 0.003})
        self.assertNotIn('Reference answer', json.dumps(receipt))
        self.assertNotIn('DO NOT RETAIN', json.dumps(receipt))
        args = self.jev.call_args.kwargs
        self.assertEqual(args['request_id'], 'request-1')
        self.assertEqual(args['completion_status'], 'courier_delivery_verified')
        self.assertEqual(args['verification'], 'not_independently_verified')
        self.assertTrue(Path(args['verification_evidence']).is_file())

    def test_absent_usage_is_unknown_not_zero_and_exception_is_recorded(self):
        receipt = self.run_outcome({'status': 'unknown_effect'}, error_type='TimeoutError')
        self.assertEqual(receipt['usage'], {})
        self.assertFalse(receipt['usage_reported'])
        self.assertFalse(receipt['delivery_verified'])
        self.assertEqual(receipt['operation_exit_code'], 2)
        self.assertEqual(receipt['error_type'], 'TimeoutError')

    def test_read_only_recovery_preserves_provenance_without_new_send_credit(self):
        self.result['provenance'] = 'verified_read_only_courier_recovery'
        self.result['evidence'].update(read_only_recovery=True, request_visible=True,
                                       submitted=False, send_verified=False)
        receipt = self.run_outcome(operation='read_only_recovery')
        self.assertTrue(receipt['delivery_verified'])
        self.assertEqual(receipt['operation'], 'read_only_recovery')
        self.assertEqual(receipt['provenance'], 'verified_read_only_courier_recovery')
        self.assertFalse(receipt['local_task_verified'])
        self.assertNotIn('send_count', self.audit.call_args.kwargs)

    def test_recovery_cannot_verify_a_result_that_reports_a_new_send(self):
        self.result['provenance'] = 'verified_read_only_courier_recovery'
        self.result['evidence'].update(read_only_recovery=True, request_visible=True, submitted=True)
        receipt = self.run_outcome(operation='read_only_recovery')
        self.assertFalse(receipt['delivery_verified'])

    def test_repeated_record_uses_original_duration_usage_and_evidence(self):
        first = self.run_outcome()
        second = self.run_outcome(duration_seconds=999)
        self.assertEqual(first, second)
        self.assertEqual(self.jev.call_args.kwargs['duration_seconds'], 2.5)
        self.assertEqual(len(list((self.root / 'runtime/courier-outcomes').glob('*.json'))), 1)
        with self.assertRaises(ConfigError):
            outcomes.record_courier_outcome(self.selected, advisor='deepseek', request_id='different',
                result=self.result, duration_seconds=1)

    def test_only_exact_identity_and_complete_browser_evidence_are_verified(self):
        self.assertTrue(outcomes.verified_delivery(self.result, 'request-1', 'deepseek'))
        variants = []
        for field, value in [('id', 'other'), ('project', 'rpminc'), ('advisor', 'chatgpt-personal'), ('provider', 'chatgpt')]:
            altered = copy.deepcopy(self.result); altered[field] = value; variants.append(altered)
        for field in ['verified', 'profile_verified', 'response_envelope_verified']:
            altered = copy.deepcopy(self.result); altered['evidence'][field] = False; variants.append(altered)
        altered = copy.deepcopy(self.result); altered['evidence']['generation_active'] = True; variants.append(altered)
        altered = copy.deepcopy(self.result); altered['source']['advisor'] = 'chatgpt-personal'; variants.append(altered)
        for variant in variants:
            self.assertFalse(outcomes.verified_delivery(variant, 'request-1', 'deepseek'))

    def test_chatgpt_requires_exact_member_and_workspace(self):
        self.result.update(advisor='chatgpt-enterprise-standard', provider='chatgpt')
        self.result['source'].update(advisor='chatgpt-enterprise-standard', account_email='emmanuel.rod.ar@hotmail.com',
                                     workspace_name='Own Business')
        self.result['evidence'].update(account_verified=True, workspace_verified=True)
        target = {'workspace_name': 'Own Business'}
        self.assertTrue(outcomes.verified_delivery(self.result, 'request-1', 'chatgpt-enterprise-standard', target))
        self.assertFalse(outcomes.verified_delivery(self.result, 'request-1', 'chatgpt-enterprise-standard'))
        self.result['source']['account_email'] = 'emmanuel.rod.ar@gmail.com'
        self.assertFalse(outcomes.verified_delivery(self.result, 'request-1', 'chatgpt-enterprise-standard', target))

    def test_invalid_reported_numbers_are_not_accounted(self):
        self.result['usage'] = {'input_tokens': -1, 'output_tokens': True, 'cached_input_tokens': 1.5,
                                'cost_usd': float('nan')}
        self.assertEqual(self.run_outcome()['usage'], {})
