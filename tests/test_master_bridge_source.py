import copy
import json
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
from work_control.master_bridge_source import CORE_FIELDS, SourceClaimError, normalize_result_source


class SourceAuthorityTests(unittest.TestCase):
    def setUp(self):
        self.binding = {'extension_instance_id': 'bound-extension', 'profile_name': 'Own enrolled profile'}
        self.request = {'provider': 'chatgpt', 'advisor': 'chatgpt-enterprise-premium', 'tab_id': 'actual-tab',
            'target': {'expected_email': 'owner@example.test', 'workspace_name': 'Own Business',
                       'resource_group': 'chatgpt-enterprise'}}
        self.source = {'provider': 'codex-cua-extension', 'browser_family': 'chrome', 'browser_id': 'actual-browser',
            'profile_name': None, 'extension_instance_id': 'bound-extension', 'tab_id': 'actual-tab',
            'url': 'https://chatgpt.com/c/actual-conversation', 'advisor': 'chatgpt-enterprise-premium',
            'workspace_name': 'Own Business', 'resource_group': 'chatgpt-enterprise', 'account_email': 'owner@example.test'}
        self.observed = {'source': self.source, 'failed_calls': 0, 'final_full': True,
            'observations': [(self.source['url'], 'actual body')], 'workspace': {'checkmark': True}}
        self.result = {'source': dict(self.source), 'status': 'completed', 'answer': 'declared answer', 'reason': ''}

    def normalize(self, result=None, observed=None):
        return normalize_result_source(result if result is not None else self.result,
            observed if observed is not None else self.observed, self.request, self.binding)

    def test_observed_source_fills_absences_and_removes_only_declarative_information(self):
        claimed = {'provider': 'codex-cua-extension', 'profile_name': 'Own enrolled profile',
                   'additional_info': 'PRIVATE_METADATA', 'model': 'untrusted-model-name'}
        original = {**self.result, 'source': claimed}
        result, metadata = self.normalize(original)
        self.assertEqual(result['source'], self.source)
        self.assertEqual({key: value for key, value in result.items() if key != 'source'},
                         {key: value for key, value in original.items() if key != 'source'})
        self.assertEqual(original['source'], claimed)
        self.assertEqual(metadata['normalized_fields'], ['profile_name'])
        self.assertEqual(metadata['discarded_extra_field_count'], 2)
        self.assertNotIn('PRIVATE_METADATA', json.dumps(metadata))
        self.assertNotIn('owner@example.test', json.dumps(metadata))
        self.assertNotIn('untrusted-model-name', json.dumps(metadata))

    def test_every_nonempty_core_contradiction_is_rejected_without_leaking_values(self):
        for key in CORE_FIELDS:
            with self.subTest(key=key), self.assertRaises(SourceClaimError) as caught:
                self.normalize({**self.result, 'source': {**self.source, key: 'WRONG_PRIVATE_VALUE'}})
            self.assertEqual(caught.exception.fields, [key])
            self.assertNotIn('WRONG_PRIVATE_VALUE', str(caught.exception))
        with self.assertRaises(SourceClaimError):
            self.normalize({**self.result, 'source': {**self.source, 'profile_name': 'another-profile'}})

    def test_incomplete_failed_or_wrong_actual_trace_is_never_used_as_metadata_authority(self):
        cases = [{'failed_calls': 1}, {'final_full': False}, {'workspace': None},
            {'source': {**self.source, 'extension_instance_id': 'another-extension'}},
            {'source': {**self.source, 'tab_id': 'another-tab'}},
            {'source': {**self.source, 'workspace_name': 'another-workspace'}},
            {'source': {**self.source, 'account_email': 'another@example.test'}},
            {'source': {**self.source, 'url': 'https://another.example.test'}},
            {'observations': [('https://another.example.test', 'body')]}]
        result = {**self.result, 'source': None}
        for change in cases:
            with self.subTest(change=change):
                output, metadata = self.normalize(result, {**self.observed, **change})
                self.assertIs(output, result)
                self.assertFalse(metadata['applied'])

    def test_null_missing_claims_can_only_be_filled_from_complete_trace(self):
        result, metadata = self.normalize({**self.result, 'source': None})
        self.assertEqual(result['source'], self.source)
        self.assertTrue(metadata['applied'])
        self.assertEqual(result['status'], 'completed')
        self.assertEqual(result['answer'], 'declared answer')
        with self.assertRaises(SourceClaimError):
            self.normalize({**self.result, 'source': ['not-a-source']})


if __name__ == '__main__':
    unittest.main()
