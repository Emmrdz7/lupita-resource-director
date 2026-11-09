"""Real footer/dispatcher regressions: periods, identity and Jev evidence."""
from __future__ import annotations
import hashlib
import importlib.util
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

KIT = Path(__file__).resolve().parents[1] / 'templates/project-cli-kit'


def module(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    result = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(result)
    return result


formatter = module('tested_project_usage_status', KIT/'statusline/usage_status.py')
jev = module('tested_private_jev_footer', KIT/'statusline/private_jev_status.py')
dispatcher = module('tested_project_dispatcher', KIT/'statusline_dispatcher.py')


class PoolFooterTests(unittest.TestCase):
    def record(self, minutes=43200):
        return {'account_verified': True, 'account_pool_id': 'personal',
                'account_email': 'emmanuel.rod.ar@gmail.com', 'observed_at': 2000,
                'windows': [{'window_minutes': minutes, 'remaining_percent': 94,
                             'resets_at': 3000}]}

    def test_monthly_personal_quota_is_not_lost_or_relabeled_weekly(self):
        value = formatter.codex_text(self.record(), 'personal', 2000, False, compact=True)
        self.assertIn('CODEX PERSONAL: 30d 94.00%', value)
        self.assertNotIn('sem', value)

    def test_personal_displays_all_actual_periods_and_staleness(self):
        row = self.record(10080)
        row['windows'].append({'window_minutes': 300, 'remaining_percent': 82})
        value = formatter.codex_text(row, 'personal', 5000, False, compact=True)
        self.assertIn('5h 82.00%', value)
        self.assertIn('sem 94.00%', value)
        self.assertIn('CACHE ANTIGUA', value)

    def test_expired_identity_does_not_show_historical_quota_as_available(self):
        value = formatter.codex_text({**self.record(), 'authentication_required': True},
                                     'personal', 2000, False, compact=True)
        self.assertIn('SESION VENCIDA', value)
        self.assertNotIn('94.00%', value)

    def test_scoped_footer_exposes_real_director_learning_and_memory_counters(self):
        config = {'enabled': True, 'authority': 'jev', 'programmatic_mode': 'shadow',
                  'automatic_promotion': False}
        state = {'decisions': 2, 'selected': 1, 'outcomes': 1, 'learning_examples': 1,
                 'learning_feedback': 1, 'learned_shadow_predictions': 0}
        usage = {'schema': 1, 'available': True, 'project': 'tcna', 'calls': 2,
                 'successes': 1, 'calls_without_token_usage': 0, 'reported_total_tokens': 123,
                 'last_call_at': '2026-11-02T00:00:00+00:00'}
        with patch.object(formatter, 'disabled_accounts', return_value={'enterprise', 'enterprise_standard'}):
            text = jev.render_scoped_footer(formatter, 'tcna', usage, {}, {}, {}, {}, {},
                jev='JEV: GUARDED', obsidian='CONECTADO | guardados 7', jev_usage={},
                director_config=config, director_summary=state)
        self.assertIn('CODEX PERSONAL:', text)
        self.assertNotIn('EMPRESA', text)
        self.assertIn('JEV: DIRECTOR AI | decisiones 2', text)
        self.assertIn('local: 1 resp/2 intentos, 123 tok', text)
        self.assertIn('PROGRAMATICO: SHADOW | ejemplos 1', text)
        self.assertIn('predicciones aprendidas 0', text)
        self.assertIn('OBSIDIAN: CONECTADO | guardados 7', text)

    def test_config_without_evidence_does_not_invent_training_or_decisions(self):
        authority, shadow = jev.director_evidence(
            {'enabled': True, 'authority': 'jev', 'programmatic_mode': 'shadow',
             'automatic_promotion': False}, {})
        self.assertIn('decisiones sin lectura', authority)
        self.assertIn('ejemplos sin lectura', shadow)
        self.assertEqual((None, None), jev.director_evidence({}, {}))


class BindingFooterTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.workspace = self.root/'workspace'
        self.workspace.mkdir()

    def write(self, path, value):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(value), encoding='utf-8')
        return hashlib.sha256(path.read_bytes()).hexdigest()

    def bind(self, project):
        scope = self.root/'projects'/project
        release = scope/'releases/v3-test'
        descriptor = {'id': project, 'control_root_ref': str(self.root),
            'config_dir': str(scope/'config'), 'root': str(self.workspace),
            'integration_contract': {'memory_namespace': project,
                'session_registry_root': str(self.root if project == 'rpminc' else scope)}}
        descriptor_hash = self.write(scope/'project-descriptor.json', descriptor)
        files = []
        for relative, content in [('project-descriptor.json', descriptor),
                                   ('statusline/ai_resource_status.py', {})]:
            files.append({'path': relative, 'sha256': self.write(release/relative, content)})
        manifest_hash = self.write(release/'release-manifest.json', {'files': files})
        self.write(scope/'controller-binding.json', {'schema': 1, 'id': project,
            'release_dir': str(release), 'release_id': release.name,
            'manifest_path': str(release/'release-manifest.json'), 'manifest_sha256': manifest_hash})
        self.write(self.root/'project-cli-template/project-registry.json', {'schema': 1,
            'projects': {project: {'root': str(self.workspace), 'descriptor': str(scope/'project-descriptor.json'),
                'descriptor_sha256': descriptor_hash, 'release_dir': str(release),
                'manifest_sha256': manifest_hash}}})
        return release

    def test_existing_and_new_projects_use_sealed_binding_for_native_callbacks(self):
        for project in ('rpminc', 'personal', 'station', 'tcna', 'smurfit', 'next-project'):
            release = self.bind(project)
            for payload in ({'cwd': str(self.workspace)},
                            {'workspace': {'project_dir': str(self.workspace)}}):
                with self.subTest(project=project, payload=payload):
                    result = dispatcher.authoritative_binding_route(payload, self.root)
                    self.assertEqual(release/'statusline/ai_resource_status.py', result[0])

    def test_new_project_requires_own_sealed_identity_and_legacy_trr_is_unchanged(self):
        for project in ('trr', 'therealreal'):
            self.bind(project)
            self.assertIsNone(dispatcher.authoritative_binding_route({'cwd': str(self.workspace)}, self.root))
        release = self.bind('smurfit')
        self.assertIsNone(dispatcher.authoritative_binding_route(
            {'cwd': str(self.root/'another-project'), 'workspace': {'project_dir': str(self.workspace)}}, self.root))
        (release/'statusline/ai_resource_status.py').write_text('modified')
        self.assertIsNone(dispatcher.authoritative_binding_route({'cwd': str(self.workspace)}, self.root))

    def test_cross_project_hint_or_modified_code_rejected(self):
        release = self.bind('tcna')
        self.assertIsNone(dispatcher.authoritative_binding_route(
            {'cwd': str(self.root/'other'), 'workspace': {'project_dir': str(self.workspace)}}, self.root))
        (release/'statusline/ai_resource_status.py').write_text('modified')
        self.assertIsNone(dispatcher.authoritative_binding_route({'cwd': str(self.workspace)}, self.root))

    def test_rpm_registered_identity_uses_original_shared_registry(self):
        release = self.bind('rpminc')
        self.write(self.root/'runtime/remote-control.json', {'sessions': {'rpminc':
            {'conversation_id': 'conversation', 'pid': 100}}})
        self.assertEqual(release/'statusline/ai_resource_status.py',
            dispatcher.authoritative_binding_route({'cwd': str(self.workspace),
                'conversation_id': 'conversation'}, self.root)[0])
        self.assertIsNone(dispatcher.authoritative_binding_route({'cwd': str(self.workspace),
            'conversation_id': 'other'}, self.root))


if __name__ == '__main__':
    unittest.main()
