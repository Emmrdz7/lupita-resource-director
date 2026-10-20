from __future__ import annotations

from contextlib import ExitStack, redirect_stdout
import io
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
from work_control import master_health


class MasterHealthTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.workspace = Path('Master-test-workspace').absolute()
        self.shared = self.workspace / 'shared-read-only'
        self.memory = MagicMock(configured=True)
        self.memory.retrieve.return_value = {'available': True, 'category': 'retrieved',
                                             'context': 'PRIVATE PROJECT MEMORY MUST NOT APPEAR IN HEALTH'}
        stack.enter_context(patch.object(master_health, 'control_root', return_value=self.workspace / 'private'))
        stack.enter_context(patch.object(master_health, 'MasterMemory', return_value=self.memory))
        stack.enter_context(patch.object(master_health, 'load_launch', return_value={'master_codex_network_access': True}))
        stack.enter_context(patch('work_control.jev_router.load_config', return_value={'enabled': True, 'mode': 'director'}))
        stack.enter_context(patch('work_control.jev_director.enabled', return_value=True))
        stack.enter_context(patch('work_control.jev_director.summary', return_value={'decisions': 12, 'outcomes': 10}))
        self.bridge = stack.enter_context(patch.object(master_health, 'bridge_health', return_value={
            'configured': True, 'overall_status': 'configured_unverified', 'transport': {'checked': False}}))
        self.audit = stack.enter_context(patch.object(master_health, 'record'))
        self.choose = stack.enter_context(patch('work_control.jev_director.choose', side_effect=AssertionError('No paid selection')))
        self.provider = stack.enter_context(patch('work_control.jev_router._send_request', side_effect=AssertionError('No provider')))
        self.advice = stack.enter_context(patch('work_control.master_advice.ask', side_effect=AssertionError('No web advice')))

    def assert_no_model_calls(self):
        self.choose.assert_not_called()
        self.provider.assert_not_called()
        self.advice.assert_not_called()

    def test_default_is_offline_configuration_and_never_claims_replication_ready(self):
        result = master_health.health(self.workspace, self.shared)
        self.memory.retrieve.assert_not_called()
        self.bridge.assert_called_once_with(self.workspace, self.shared, probe_transport=False)
        self.assertEqual(result['model_turns'], 0)
        self.assertFalse(result['replication_ready'])
        self.assertEqual(result['acceptance'], 'pending_independent_end_to_end_checks')
        self.assertTrue(result['execution']['network_configured'])
        self.assertFalse(result['execution']['network_live_verified'])
        self.assertEqual(result['obsidian'], {'configured': True, 'checked': False, 'available': None})
        self.assert_no_model_calls()

    def test_probe_only_requests_memory_read_and_metadata_transport(self):
        result = master_health.health(self.workspace, self.shared, probe=True)
        self.memory.retrieve.assert_called_once_with()
        self.bridge.assert_called_once_with(self.workspace, self.shared, probe_transport=True)
        self.assertTrue(result['obsidian']['available'])
        self.assertNotIn('PRIVATE PROJECT MEMORY', json.dumps(result))
        self.assertEqual(result['model_turns'], 0)
        self.assert_no_model_calls()

    def test_successful_component_checks_are_not_an_end_to_end_acceptance(self):
        self.bridge.return_value = {'configured': True, 'installed_integrity': True,
            'overall_status': 'transport_ready_identity_unverified',
            'transport': {'checked': True, 'available': True},
            'advisors': {'deepseek': {'verification_fresh': True}}}
        result = master_health.health(self.workspace, self.shared, probe=True)
        self.assertTrue(result['director']['configured'])
        self.assertTrue(result['bridges']['transport']['available'])
        self.assertTrue(result['obsidian']['available'])
        self.assertFalse(result['replication_ready'])
        self.assertFalse(result['director']['automatic_takeover'])
        self.assertEqual(result['director']['shadow'], 'observer_only')
        self.assertEqual(result['director']['learning'], 'journal_and_comparison_not_trained_model')
        self.assert_no_model_calls()

    def test_memory_and_transport_failure_remain_visible_and_do_not_send(self):
        self.memory.retrieve.return_value = {'available': False, 'category': 'server_unavailable'}
        self.bridge.return_value = {'configured': True, 'overall_status': 'transport_unavailable',
            'transport': {'checked': True, 'available': False, 'reason_code': 'permission_denied'},
            'errors': ['permission_denied']}
        result = master_health.health(self.workspace, self.shared, probe=True)
        self.assertFalse(result['obsidian']['available'])
        self.assertEqual(result['obsidian']['category'], 'server_unavailable')
        self.assertFalse(result['bridges']['transport']['available'])
        self.assertIn('permission_denied', result['bridges']['errors'])
        self.assertFalse(result['replication_ready'])
        self.assert_no_model_calls()

    def test_render_is_serializable_and_audit_is_not_success_confirmation(self):
        output = io.StringIO()
        with redirect_stdout(output):
            result = master_health.render_health(self.workspace, self.shared)
        self.assertIn('"replication_ready": false', output.getvalue())
        self.assertIn('no declara 100%', output.getvalue())
        json.dumps(result)
        self.audit.assert_called_once_with('master', 'health_checked', status='checked', confirmed=False)
        self.assert_no_model_calls()
