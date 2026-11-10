"""Scoped Bridge setup preserves context, uncertain jobs and prior config bytes."""
from __future__ import annotations

import importlib.util
import json
from pathlib import Path
import tempfile
import unittest
import uuid


REPO = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location('tested_configure_bridges',
    REPO / 'scripts/configure_project_bridges.py')
setup = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(setup)


class ConfigureProjectBridgesTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.control = self.root / 'control'
        self.bridge = self.control / 'web-chat-bridge'
        self.bridge.mkdir(parents=True)
        self.base = {'schema': 1, 'allowed_projects': ['personal'],
            'binding': {'browser_family': 'chrome', 'profile_name': 'Personal Test',
                        'extension_instance_id': 'existing-extension'},
            'courier_model': 'old-enterprise-default',
            'advisors': {
                'chatgpt-personal': {'provider': 'chatgpt', 'workspace_kind': 'personal',
                    'workspace_name': 'Cuenta personal', 'resource_group': 'chatgpt-personal',
                    'enabled': True, 'expected_email': 'example@example.com',
                    'account_menus': ['Personal Test'], 'identity_controls': []},
                'deepseek': {'provider': 'deepseek', 'workspace_kind': 'provider-account',
                    'workspace_name': None, 'resource_group': 'deepseek',
                    'enabled': True, 'identity_controls': []}},
            'research': {'project_bindings': {'foreign-project': {'project_root': 'old',
                                                                    'memory_namespace': 'wrong'}}}}
        self.write(self.bridge / 'personal.json', self.base, bom=True)
        for project in setup.PROJECTS:
            scope = self.control / 'projects' / project
            workspace = self.root / 'workspaces' / project
            workspace.mkdir(parents=True)
            (workspace / 'context.md').write_text('PRESERVE_CONTEXT_' + project)
            namespace = 'ultron-station' if project == 'station' else 'cli-tcna-test' if project == 'tcna' else project
            self.write(scope / 'project-descriptor.json', {'id': project, 'root': str(workspace),
                'control_root_ref': str(self.control), 'config_dir': str(scope / 'config'),
                'integration_contract': {'memory_namespace': namespace}})
        runtime = self.bridge / 'runtime'
        runtime.mkdir()
        for name in ('jobs.sqlite', 'usage-status.json', 'legacy-holds.json'):
            (runtime / name).write_bytes(b'EXISTING_UNCERTAIN_STATE')

    def write(self, path, data, *, bom=False):
        path.parent.mkdir(parents=True, exist_ok=True)
        value = setup.json_bytes(data).replace(b'\n', b'\r\n')
        path.write_bytes((b'\xef\xbb\xbf' if bom else b'') + value)

    def provision_extra(self, project='smurfit'):
        scope = self.control / 'projects' / project
        workspace = self.root / 'workspaces' / project
        workspace.mkdir(parents=True)
        release = scope / 'releases/v1-fixture'
        descriptor = {'schema': 1, 'id': project, 'root': str(workspace),
            'control_root_ref': str(self.control), 'config_dir': str(scope / 'config'),
            'private_release_id': release.name,
            'integration_contract': {'memory_namespace': 'cli-' + project + '-fixture'}}
        self.write(scope / 'project-descriptor.json', descriptor)
        self.write(release / 'project-descriptor.json', descriptor)
        manifest = release / 'release-manifest.json'
        self.write(manifest, {'schema': 1, 'project': project, 'release_id': release.name,
            'files': [{'path': 'project-descriptor.json',
                       'sha256': setup.digest((release / 'project-descriptor.json').read_bytes())}]})
        self.write(scope / 'controller-binding.json', {'schema': 1, 'id': project,
            'release_id': release.name, 'release_dir': str(release), 'manifest_path': str(manifest),
            'manifest_sha256': setup.digest(manifest.read_bytes())})
        return scope, release

    def test_dryrun_changes_nothing_and_uses_actual_descriptor_namespaces(self):
        before = {str(p): p.read_bytes() for p in self.root.rglob('*') if p.is_file()}
        plan = setup.build_plan(self.control)
        self.assertEqual(8, len(plan['changes']))
        self.assertEqual(before, {str(p): p.read_bytes() for p in self.root.rglob('*') if p.is_file()})
        for row in plan['changes']:
            value = json.loads(row['data'])
            project = Path(row['path']).stem
            if Path(row['path']).parent == self.bridge:
                self.assertEqual([project], value['allowed_projects'])
                self.assertEqual({project}, set(value['research']['project_bindings']))
                self.assertEqual(self.base['binding'], value['binding'])
                self.assertEqual(str(self.control / 'accounts/codex-personal'), value['courier_account_home'])
                self.assertEqual(value['courier_model'], 'gpt-6-luna')
            else:
                project = Path(row['path']).parents[1].name
                self.assertEqual([project], value['authorized_projects'])
                self.assertFalse(value['require_explicit_brief_authorization'])
                self.assertIn('research', value['automatic_task_kinds'])
        tcna = next(row for row in plan['changes'] if Path(row['path']).name == 'tcna.json')
        self.assertEqual('cli-tcna-test', json.loads(tcna['data'])['research']['project_bindings']['tcna']['memory_namespace'])

    def test_apply_verifies_backups_and_preserves_context_jobs_holds(self):
        old = (self.bridge / 'personal.json').read_bytes()
        protected = {str(p): p.read_bytes() for p in self.root.rglob('*') if p.is_file()
                     and (p.parent.name == 'runtime' or p.name == 'context.md')}
        plan = setup.build_plan(self.control, timeout_seconds=300)
        result = setup.apply_plan(plan, self.root / 'backup')
        self.assertEqual('applied', result['status'])
        self.assertEqual('not_run', result['transport_acceptance'])
        manifest = setup.load_json(self.root / 'backup/manifest.json')
        entry = next(x for x in manifest['files'] if x['path'] == str(self.bridge / 'personal.json'))
        self.assertEqual(old, (self.root / 'backup' / entry['backup']).read_bytes())
        self.assertEqual(protected, {name: Path(name).read_bytes() for name in protected})
        self.assertEqual(300, setup.load_json(self.bridge / 'tcna.json')['timeout_seconds'])

    def test_partial_failure_restores_exact_bytes_and_removes_only_new_config(self):
        plan = setup.build_plan(self.control)
        before = {row['path']: Path(row['path']).read_bytes() if Path(row['path']).is_file() else None
                  for row in plan['changes']}
        calls = []

        def fail_fourth(path, data):
            calls.append(path)
            setup.atomic_bytes(path, data)
            if len(calls) == 4:
                raise OSError('injected interrupted publication')

        with self.assertRaisesRegex(OSError, 'interrupted'):
            setup.apply_plan(plan, self.root / 'backup', writer=fail_fourth)
        self.assertEqual(before, {name: Path(name).read_bytes() if Path(name).is_file() else None for name in before})
        self.assertEqual('rolled_back', setup.load_json(self.root / 'backup/result.json')['status'])

    def test_concurrent_change_rejected_before_backup(self):
        plan = setup.build_plan(self.control)
        path = self.control / 'projects/tcna/project-descriptor.json'
        path.write_bytes(path.read_bytes() + b' ')
        with self.assertRaisesRegex(ValueError, 'changed since planning'):
            setup.apply_plan(plan, self.root / 'backup')
        self.assertFalse((self.root / 'backup').exists())

    def test_scope_redirection_and_trr_are_rejected(self):
        with self.assertRaises(ValueError):
            setup.build_plan(self.control, ['therealreal'])
        path = self.control / 'projects/tcna/project-descriptor.json'
        value = setup.load_json(path)
        value['config_dir'] = str(self.control / 'projects/personal/config')
        self.write(path, value)
        with self.assertRaisesRegex(ValueError, 'private configuration'):
            setup.build_plan(self.control)

    def test_apply_never_reenables_enterprise(self):
        value = self.base.copy()
        value['advisors'] = dict(self.base['advisors'])
        value['advisors']['chatgpt-enterprise-standard'] = {
            'enabled': False, 'provider': 'chatgpt', 'workspace_kind': 'enterprise',
            'resource_group': 'chatgpt-enterprise', 'seat_type': 'standard',
            'seat_status': 'unverified', 'identity_controls': [], 'account_menus': []}
        self.write(self.bridge / 'personal.json', value)
        plan = setup.build_plan(self.control)
        for row in plan['changes']:
            if Path(row['path']).parent == self.bridge:
                self.assertFalse(json.loads(row['data'])['advisors']['chatgpt-enterprise-standard']['enabled'])

    def test_unbound_template_explanatory_fields_are_migrated_not_published(self):
        path = self.control / 'projects/tcna/config/bridge-director.json'
        self.write(path, {'schema': 1, 'enabled': False, 'state': 'UNASSIGNED',
                          'rule': 'Bind own project before enabling'})
        plan = setup.build_plan(self.control)
        row = next(x for x in plan['changes'] if x['path'] == str(path))
        value = json.loads(row['data'])
        self.assertTrue(value['enabled'])
        self.assertNotIn('state', value)
        self.assertNotIn('rule', value)
        self.assertEqual(["tcna"], value['authorized_projects'])

    def test_explicit_sealed_new_project_uses_own_context_and_shared_advisor_identity(self):
        scope, release = self.provision_extra()
        plan = setup.build_plan(self.control, ['smurfit'])
        self.assertEqual(2, len(plan['changes']))
        client = json.loads(next(r['data'] for r in plan['changes']
                                 if Path(r['path']).name == 'smurfit.json'))
        self.assertEqual(['smurfit'], client['allowed_projects'])
        self.assertEqual(self.base['binding'], client['binding'])
        self.assertEqual({'smurfit': {'project_root': str(self.root / 'workspaces/smurfit'),
            'memory_namespace': 'cli-smurfit-fixture'}}, client['research']['project_bindings'])
        self.assertIn(str(scope / 'controller-binding.json'), plan['inputs'])
        self.assertIn(str(release / 'release-manifest.json'), plan['inputs'])
        self.assertFalse((self.bridge / 'smurfit.json').exists())
        self.assertEqual(8, len(setup.build_plan(self.control)['changes']))

    def test_future_project_names_do_not_require_source_changes(self):
        self.provision_extra('future-work-2')
        self.assertEqual('future-work-2', setup.build_plan(self.control, ['future-work-2'])['projects'][0]['project'])

    def test_new_project_rejects_unsealed_or_mismatched_release(self):
        scope, release = self.provision_extra()
        sealed = release / 'project-descriptor.json'
        sealed.write_bytes(sealed.read_bytes() + b' ')
        with self.assertRaisesRegex(ValueError, 'descriptor seal'):
            setup.build_plan(self.control, ['smurfit'])
        (scope / 'controller-binding.json').unlink()
        with self.assertRaises(OSError):
            setup.build_plan(self.control, ['smurfit'])

    def test_new_project_release_changes_after_plan_are_rejected(self):
        _, release = self.provision_extra()
        plan = setup.build_plan(self.control, ['smurfit'])
        manifest = release / 'release-manifest.json'
        manifest.write_bytes(manifest.read_bytes() + b' ')
        with self.assertRaisesRegex(ValueError, 'changed since planning'):
            setup.apply_plan(plan, self.root / 'backup')
        self.assertFalse((self.root / 'backup').exists())

    def test_unsafe_reserved_and_duplicate_project_names_rejected(self):
        for projects in (['../personal'], ['smurfit/x'], ['manifest'], ['config'], ['trr'],
                         ['web-reasoning-advisors'], ['smurfit', 'smurfit'], [None]):
            with self.subTest(projects=projects), self.assertRaises(ValueError):
                setup.build_plan(self.control, projects)

    def native_config(self):
        native = json.loads(json.dumps(self.base))
        native.update(transport='chrome-devtools-mcp', devtools={
            'state_file':str(self.bridge/'runtime/devtools-service.json'),
            'session_id':str(uuid.uuid4()), 'profile_evidence_sha256':'a'*64,
            'anchors':{'chatgpt':{'page_id':7,'enrolled_url':'https://chatgpt.com/?synthetic=one'},
                       'deepseek':{'page_id':8,'enrolled_url':'https://chat.deepseek.com/?synthetic=two'}},
            'blocked_request_ids':['241e351a-1cb3-4473-82c1-7786e8b70f86']})
        path = self.root/'native-enrollment.json';self.write(path,native)
        return path,native

    def test_native_rollout_keeps_five_contexts_separate_and_requires_explicit_enrollment(self):
        self.provision_extra()
        path,native = self.native_config()
        plan=setup.build_plan(self.control,[*setup.PROJECTS,'smurfit'],transport_config=path)
        self.assertEqual(10,len(plan['changes']))
        for row in plan['changes']:
            if Path(row['path']).parent != self.bridge:
                continue
            value=json.loads(row['data']);project=Path(row['path']).stem
            self.assertEqual('chrome-devtools-mcp',value['transport'])
            self.assertEqual(native['devtools'],value['devtools'])
            self.assertEqual([project],value['allowed_projects'])
            self.assertEqual({project},set(value['research']['project_bindings']))
            self.assertEqual(str(self.root/'workspaces'/project),value['workspace_root'])
        self.assertIn(str(path),plan['inputs'])
        path.write_bytes(path.read_bytes()+b' ')
        with self.assertRaisesRegex(ValueError,'changed since planning'):
            setup.apply_plan(plan,self.root/'backup')

    def test_native_enrollment_cannot_change_owner_or_reference_other_runtime(self):
        path,native=self.native_config()
        native['advisors']['chatgpt-personal']['expected_email']='other@example.com'
        self.write(path,native)
        with self.assertRaisesRegex(ValueError,'Personal account'):
            setup.build_plan(self.control,transport_config=path)
        path,native=self.native_config()
        native['devtools']['state_file']=str(self.root/'outside.json');self.write(path,native)
        with self.assertRaisesRegex(ValueError,'outside this broker'):
            setup.build_plan(self.control,transport_config=path)


if __name__ == '__main__':
    unittest.main()
