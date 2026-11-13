import hashlib
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
from work_control import agy_controlled as adapter, execution_guard
from work_control.config import ConfigError


class ControlledAgyAcceptanceTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        (self.root / 'config').mkdir()
        self.path = self.root / 'config/agy-controlled.json'
        self.runtime = self.root / 'agy.exe'; self.runtime.write_bytes(b'tested-binary')
        self.code = self.root / 'agy_conversation.py'; self.code.write_bytes(b'tested-adapter')
        self.proof_path = self.root / 'acceptance.json'
        self.selected = {'agent': 'agy', 'pool': 'antigravity_gemini', 'model': 'gemini-fixture-low'}
        self.proof = {'adapter': adapter.ADAPTER, 'account_email': 'own@example.test', 'runtime_sha256': self.sha(self.runtime),
                      'adapter_sha256': self.sha(self.code), 'eligible_models': ['gemini-fixture-low'],
                      'checks': dict.fromkeys(adapter.REQUIRED_CHECKS, True)}
        self.config = {'schema': 1, 'adapter': adapter.ADAPTER, 'account_email': 'own@example.test', 'runtime_path': str(self.runtime),
                       'runtime_sha256': self.sha(self.runtime), 'adapter_path': str(self.code),
                       'adapter_sha256': self.sha(self.code), 'acceptance_path': str(self.proof_path),
                       'models': ['gemini-fixture-low']}
        env = patch.dict(os.environ, {'AI_CONTROL_ROOT': str(self.root), 'AI_CONTROL_GUARD_ROOT': str(self.root)})
        env.start(); self.addCleanup(env.stop)
        self.save()

    @staticmethod
    def sha(path):
        return hashlib.sha256(path.read_bytes()).hexdigest()

    def save(self):
        self.proof_path.write_text(json.dumps(self.proof), encoding='utf-8')
        self.config['acceptance_sha256'] = self.sha(self.proof_path)
        self.path.write_text(json.dumps(self.config), encoding='utf-8')

    def test_bound_acceptance_allows_exact_model_without_provider_calls(self):
        with patch('subprocess.run', side_effect=AssertionError('No provider probe')):
            self.assertTrue(adapter.available(self.root))
            execution_guard.require_controlled_route(self.selected)
        with self.assertRaises(ConfigError):
            adapter.require_adapter_ready({**self.selected, 'model': 'claude-unverified'})

    def test_enabled_profile_does_not_replace_missing_acceptance(self):
        self.path.unlink()
        self.assertFalse(adapter.available(self.root))
        with self.assertRaises(ConfigError):
            execution_guard.require_controlled_route({**self.selected, 'enabled': True})

    def test_binary_adapter_or_receipt_change_revokes_readiness(self):
        for target in (self.runtime, self.code, self.proof_path):
            with self.subTest(target=target):
                original = target.read_bytes()
                target.write_bytes(original + b'changed')
                self.assertFalse(adapter.available(self.root))
                target.write_bytes(original)

    def test_each_missing_or_false_check_blocks(self):
        for key in adapter.REQUIRED_CHECKS:
            with self.subTest(check=key):
                self.proof['checks'][key] = False; self.save()
                self.assertFalse(adapter.available(self.root))
                self.proof['checks'][key] = True
        self.save()

    def test_advertised_but_unaccepted_model_is_not_eligible(self):
        self.config['models'].append('claude-unaccepted-medium'); self.save()
        self.assertFalse(adapter.available(self.root))

    def test_acceptance_does_not_clear_workflow_hold(self):
        execution_guard.claim_operation('tcna', 'flow', 'operation', selected=self.selected)
        execution_guard.finish_operation('tcna', 'flow', 'operation', state='uncertain', reason='connection_lost')
        execution_guard.require_controlled_route(self.selected)
        with self.assertRaises(ConfigError):
            execution_guard.require_dispatch('tcna', 'flow', selected=self.selected)

    def test_selected_pool_must_be_agy(self):
        with self.assertRaises(ConfigError):
            adapter.require_adapter_ready({**self.selected, 'pool': 'openai_personal'})


if __name__ == '__main__':
    unittest.main()
