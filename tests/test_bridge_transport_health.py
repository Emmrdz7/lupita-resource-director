"""Confirmed Work browser denial suppresses paid couriers without inventing usage."""
from __future__ import annotations

from datetime import datetime, timezone
import importlib
import importlib.util
import json
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import Mock, patch
import uuid


REPO = Path(__file__).resolve().parents[1]
KIT = REPO / 'templates/project-cli-kit/src/work_control'


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


health = load('tested_transport_health', REPO / 'src/bridges/web_chat/transport_health.py')
footer = load('health_footer', REPO / 'templates/project-cli-kit/statusline/usage_status.py')


class TransportHealthTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.bridge_root = self.root / 'web-chat-bridge'
        self.bridge_root.mkdir()
        self.policy_path = self.root / 'bridge-director.json'
        name = 'health_project_' + uuid.uuid4().hex
        spec = importlib.util.spec_from_file_location(name, KIT / '__init__.py',
                                                    submodule_search_locations=[str(KIT)])
        package = importlib.util.module_from_spec(spec)
        sys.modules[name] = package
        spec.loader.exec_module(package)
        self.bridge = importlib.import_module(name + '.bridge_director')
        self.research = importlib.import_module(name + '.bridge_research')
        self.policy = {**self.bridge.DEFAULT_POLICY, 'enabled': True,
                       'authorized_projects': ['tcna'], 'require_explicit_brief_authorization': False}
        self.policy_path.write_text(json.dumps(self.policy))
        config = {'allowed_projects': ['tcna'], 'workspace_root': str(self.root),
                  'binding': {'browser_family': 'chrome', 'profile_name': 'Owner', 'extension_instance_id': 'ext'},
                  'advisors': {'chatgpt-personal': {'enabled': True, 'provider': 'chatgpt',
                      'expected_email': 'fixture@example.invalid', 'account_menus': ['Owner']},
                      'deepseek': {'enabled': True, 'provider': 'deepseek'}},
                  'research': {'enabled': True, 'project_bindings': {
                      'tcna': {'project_root': str(self.root), 'memory_namespace': 'tcna'}}}}
        (self.bridge_root / 'tcna.json').write_text(json.dumps(config))

    def record(self, status='browser_access_disabled', age=0):
        observed = datetime.fromtimestamp(time.time() - age, timezone.utc).isoformat()
        return health.record_transport_health(self.bridge_root / 'runtime', status=status,
                                              proof_sha256='a' * 64, observed_at=observed)

    def catalog(self):
        return self.bridge.advisory_catalog('tcna', 'plan', root=self.bridge_root,
                                            policy_path=self.policy_path)

    def test_fresh_denial_removes_both_advisors_from_jev_and_skips_courier(self):
        self.record()
        self.assertEqual({}, self.catalog()['advisors'])
        self.assertEqual('browser_access_disabled', self.catalog()['reason'])
        transport = Mock(side_effect=AssertionError('No paid courier'))
        result = self.bridge.run_advice(project='tcna', task_id='fresh-task', brief='bounded context',
            workspace=self.root, policy=self.policy, selected_advisor='deepseek',
            bridge_root=self.bridge_root, transport=transport)
        self.assertEqual('browser_access_disabled', result['reason'])
        self.assertEqual('not_sent', result['effect'])
        transport.assert_not_called()

    def test_research_honors_same_denial_without_any_broker_phase(self):
        self.record()
        transport = Mock()
        result = self.research.run_research_advice(project='tcna', task_id='new-research',
            brief='Research alternatives', workspace=self.root, selected_advisor='chatgpt-personal',
            policy=self.policy, bridge_root=self.bridge_root, transport=transport)
        self.assertEqual('browser_access_disabled', result['reason'])
        transport.call.assert_not_called()

    def test_old_denial_requires_revalidation_and_verified_inventory_clears_it(self):
        self.record(age=901)
        self.assertFalse(self.catalog()['enabled'])
        self.assertEqual('browser_access_revalidation_required', self.catalog()['reason'])
        self.assertFalse(health.read_transport_health(self.bridge_root / 'runtime')['fresh'])
        self.record()
        self.assertFalse(self.catalog()['enabled'])
        self.record(status='ready')
        self.assertTrue(self.catalog()['enabled'])

    def test_malformed_or_future_metadata_does_not_permanently_disable_pool(self):
        self.record(age=-120)
        self.assertTrue(self.catalog()['enabled'])
        path = self.bridge_root / 'runtime/transport-health.json'
        row = self.record()
        row['proof_sha256'] = 'not-evidence'
        path.write_text(json.dumps(row))
        self.assertTrue(self.catalog()['enabled'])
        self.assertEqual({}, health.read_transport_health(self.bridge_root / 'runtime'))

    def test_metadata_contains_only_proof_hash_and_no_credentials_or_counters(self):
        row = self.record()
        self.assertEqual({'schema', 'status', 'observed_at', 'evidence_source', 'proof_sha256'}, set(row))
        with self.assertRaises(ValueError):
            health.record_transport_health(self.bridge_root / 'runtime', status='connected-provider',
                                           proof_sha256='a' * 64)

    def test_footer_reports_permission_block_preserving_actual_project_counts(self):
        row = self.record()
        source = {'_transport_health': row}
        project = {'sources': {'deepseek': {'requests_submitted': 3, 'responses_completed': 2}}}
        result = footer.bridge_text('deepseek', 'BRIDGE DEEPSEEK', source, project,
                                     time.time(), False, compact=True)
        self.assertIn('consultas enviadas: 3 | respuestas: 2', result)
        self.assertIn('navegador bloqueado (permiso Work)', result)
        result = footer.bridge_text('deepseek', 'BRIDGE DEEPSEEK', source, project,
                                     time.time() + 901, False, compact=True)
        self.assertNotIn('bloqueado', result)
        self.assertIn('permiso Work pendiente de revalidar', result)
        self.assertNotIn('CONECTADO', result)


if __name__ == '__main__':
    unittest.main()
