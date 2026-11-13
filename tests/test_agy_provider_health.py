"""Provider errors stay separate from tool results and task text."""
import copy
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
from work_control import provider_health as health
from work_control.config import ConfigError
from work_control.guard_state import database_path


class Rejection(RuntimeError):
    def __init__(self, envelope, *, method='session/prompt', source='authenticated-acp-jsonrpc-error'):
        self.error = envelope
        self.provider = 'agy'; self.source = source; self.method = method


class ACPProviderHealthTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(); self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        setting = patch.dict(os.environ, {'AI_CONTROL_ROOT': str(self.root), 'AI_CONTROL_GUARD_ROOT': str(self.root)})
        setting.start(); self.addCleanup(setting.stop)
        self.selected = {'agent': 'agy', 'pool': 'antigravity_gemini',
                         'model': 'gemini-3.8-flash-low', 'provider_account_id': 'one-owner'}

    def observe(self, error, **kwargs):
        return health.observe_acp_failure(self.selected, error, 'packet-1', now=1000, root=self.root, **kwargs)

    def test_model_prose_tool_failures_and_generic_exception_never_suspend(self):
        examples = [RuntimeError(health._SUSPENDED_MESSAGE),
                    {'code': 403, 'message': health._SUSPENDED_MESSAGE},
                    Rejection({'code': 403, 'message': health._SUSPENDED_MESSAGE}, source='tool-output'),
                    Rejection({'code': 403, 'message': health._SUSPENDED_MESSAGE}, method='tools/call')]
        for example in examples:
            with self.subTest(error=type(example).__name__):
                self.assertIsNone(self.observe(example))
                self.assertFalse(database_path(self.root).exists())

    def test_opaque_rpc_failure_is_account_hold_not_unproven_tos(self):
        error = Rejection({'code': -32603, 'message': 'private provider detail including account'})
        with patch('subprocess.run', side_effect=AssertionError('No retries or provider calls')):
            row = self.observe(error)
            self.assertEqual(row['reason'], 'provider_rpc_requires_review')
            self.assertIsNone(health.active_suspension(self.selected))
            with self.assertRaises(ConfigError):
                health.require_available(self.selected)
        self.assertNotIn(b'private provider detail', database_path(self.root).read_bytes())

    def test_same_account_all_agy_pools_blocked_but_other_resources_remain(self):
        self.observe(Rejection({'code': -32603, 'message': 'opaque'}))
        claude = {**self.selected, 'pool': 'antigravity_claude_gpt', 'model': 'claude-example'}
        self.assertIsNotNone(health.active_incident(claude))
        with self.assertRaises(ConfigError):
            health.require_available(claude)
        health.require_available({**self.selected, 'agent': 'codex', 'pool': 'openai_personal'})
        self.assertIsNone(health.active_incident({**self.selected, 'provider_account_id': 'unrelated-owner'}))

    def test_raw_403_text_cannot_be_misclassified_as_confirmed_suspension(self):
        self.observe(Rejection({'code': 403, 'message': health._SUSPENDED_MESSAGE}))
        self.assertIsNone(health.active_suspension(self.selected))
        self.assertIsNotNone(health.active_incident(self.selected))

    def test_structured_correlated_provider_tos_stays_suspended_without_expiry(self):
        self.observe(Rejection({'code': -32603, 'data': {'providerError': {
            'code': 403, 'status': 'PERMISSION_DENIED', 'retryable': False,
            'message': health._SUSPENDED_MESSAGE}}}))
        self.assertEqual(health.active_suspension(self.selected)['reason'], 'account_suspended')
        self.assertIsNone(health.active_incident(self.selected))
        with self.assertRaises(ConfigError):
            health.require_available(self.selected, now=4000000000)

    def test_structured_capacity_only_cools_exact_model_without_automatic_replay(self):
        phrase = f"No capacity available for model {self.selected['model']} on the server"
        row = self.observe(Rejection({'code': -32603, 'data': {'providerError': {
            'code': 503, 'status': 'UNAVAILABLE', 'retryable': True, 'message': phrase}}}))
        self.assertEqual(row['reason'], 'capacity_unavailable')
        self.assertIsNone(health.active_incident(self.selected))
        self.assertIsNotNone(health.active_cooldown(self.selected, now=1001))
        self.assertIsNone(health.active_cooldown({**self.selected, 'model': 'gemini-other'}, now=1001))
        self.assertIsNone(health.active_cooldown(self.selected, now=1900))

    def test_bad_native_shape_remains_incident_not_suspension_or_capacity(self):
        row = self.observe(Rejection({'code': -32603, 'data': {'providerError': {
            'code': '403', 'status': 'PERMISSION_DENIED', 'retryable': False,
            'message': health._SUSPENDED_MESSAGE}}}))
        self.assertEqual(row['reason'], 'provider_rpc_requires_review')
        self.assertIsNone(health.active_suspension(self.selected))

    def test_account_hold_survives_repeated_error_and_preserves_first_evidence(self):
        first = self.observe(Rejection({'code': -32603, 'message': 'first'}))
        second = health.observe_acp_failure(self.selected, Rejection({'code': -32603, 'message': 'later'}),
                                            'packet-2', now=2000, root=self.root)
        self.assertEqual(first, second)

    def test_route_filter_does_not_mutate_source_or_block_codex(self):
        self.observe(Rejection({'code': -32603}))
        routing = {'profiles': {'agy': {**self.selected, 'enabled': True},
                               'codex': {'agent': 'codex', 'enabled': True}}}
        original = copy.deepcopy(routing)
        filtered = health.apply_cooldowns(routing, now=1000, root=self.root)
        self.assertEqual(routing, original)
        self.assertFalse(filtered['profiles']['agy']['enabled'])
        self.assertTrue(filtered['profiles']['codex']['enabled'])

    def test_corrupt_state_fails_closed(self):
        self.observe(Rejection({'code': -32603}))
        database_path(self.root).write_bytes(b'corrupt')
        with self.assertRaises(ConfigError):
            health.require_available(self.selected)


if __name__ == '__main__':
    unittest.main()
