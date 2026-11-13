import hashlib
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from datetime import datetime, timezone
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

    def third_party(self):
        models = ['gemini-fixture-low', 'claude-sonnet-5-5-medium', 'gpt-oss-120b-medium']
        dates = {'gpt-oss-120b-medium': '2026-11-18T00:00:00Z'}
        self.config.update(models=models, model_not_after=dict(dates))
        self.proof.update(eligible_models=list(models), model_not_after=dict(dates))
        self.save()
        return models

    def test_third_party_exact_models_and_pools_use_the_same_guarded_adapter(self):
        models = self.third_party()
        with patch.object(adapter, '_utc_now', return_value=datetime(2026, 11, 13, tzinfo=timezone.utc)), \
             patch('subprocess.run', side_effect=AssertionError('No provider probe')):
            for model in models:
                pool = 'antigravity_gemini' if model.startswith('gemini-') else 'antigravity_claude_gpt'
                value = adapter.require_adapter_ready({'agent': 'agy', 'model': model, 'pool': pool})
                self.assertEqual(value['models'], models)
                self.assertIn(model, value['eligible_models'])
                with self.assertRaises(ConfigError):
                    adapter.require_adapter_ready({'agent': 'agy', 'model': model, 'pool': 'other'})
            for model in ('claude-opus-unaccepted-high', 'gpt-oss-unaccepted-medium', 'gpt-6-astra'):
                with self.assertRaises(ConfigError):
                    adapter.require_adapter_ready({'agent': 'agy', 'model': model, 'pool': 'antigravity_claude_gpt'})

    def test_retirement_excludes_only_expired_model_without_mutating_session_models(self):
        models = self.third_party()
        before = self.path.read_bytes()
        with patch.object(adapter, '_utc_now', return_value=datetime(2026, 11, 17, 23, 59, 59, tzinfo=timezone.utc)):
            self.assertEqual(adapter.require_adapter_ready()['eligible_models'], models)
        for now in (datetime(2026, 11, 18, tzinfo=timezone.utc), datetime(2026, 12, 1, tzinfo=timezone.utc)):
            with self.subTest(now=now), patch.object(adapter, '_utc_now', return_value=now):
                ready = adapter.require_adapter_ready()
                self.assertEqual(ready['models'], models)
                self.assertEqual(ready['eligible_models'], models[:2])
                adapter.require_adapter_ready(self.selected)
                adapter.require_adapter_ready({'agent': 'agy', 'model': models[1], 'pool': 'antigravity_claude_gpt'})
                with self.assertRaises(ConfigError):
                    execution_guard.require_controlled_route({'agent': 'agy', 'model': models[2], 'pool': 'antigravity_claude_gpt'})
        self.assertEqual(self.path.read_bytes(), before)

    def test_third_party_requires_explicit_bound_policy_and_gpt_requires_deadline(self):
        self.third_party()
        for value in (None, {}, {'unaccepted-model': '2026-11-18T00:00:00Z'}):
            with self.subTest(value=value):
                if value is None:
                    self.config.pop('model_not_after', None); self.proof.pop('model_not_after', None)
                else:
                    self.config['model_not_after'] = self.proof['model_not_after'] = value
                self.save()
                self.assertFalse(adapter.available(self.root))
        self.third_party()
        self.proof['model_not_after']['gpt-oss-120b-medium'] = '2026-11-19T00:00:00Z'
        self.save()
        self.assertFalse(adapter.available(self.root))

    def test_retirement_metadata_must_be_valid_canonical_utc(self):
        self.third_party()
        for value in ('2026-11-18', '2026-11-18T00:00:00', '2026-11-18T00:00:00+00:00',
                      '2026-11-18T00:00:00z', '2026-02-30T00:00:00Z',
                      '2026-11-18T25:00:00Z', '2026-11-18T00:00:00.000Z', 1794950400, True):
            with self.subTest(value=value):
                self.config['model_not_after'] = {'gpt-oss-120b-medium': value}
                self.proof['model_not_after'] = dict(self.config['model_not_after'])
                self.save()
                self.assertFalse(adapter.available(self.root))

    def test_claude_without_announced_expiry_still_requires_explicit_policy(self):
        self.config['models'] = ['claude-sonnet-5-5-medium']
        self.proof['eligible_models'] = list(self.config['models'])
        self.save()
        self.assertFalse(adapter.available(self.root))
        self.config['model_not_after'] = self.proof['model_not_after'] = {}
        self.save()
        self.assertEqual(adapter.require_adapter_ready()['eligible_models'], self.config['models'])

    def test_non_supported_provider_prefix_cannot_be_certified(self):
        for model in ('gpt-6-astra', 'deepseek-fixture', 'other-fixture'):
            with self.subTest(model=model):
                self.config.update(models=[model], model_not_after={})
                self.proof.update(eligible_models=[model], model_not_after={})
                self.save()
                self.assertFalse(adapter.available(self.root))


if __name__ == '__main__':
    unittest.main()
