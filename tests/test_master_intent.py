import hashlib
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
from work_control.master_intent import resolve_master_task
from work_control.master_requests import RequestHistory
from work_control import master_runtime, execution_guard


class MasterIntentTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.runtime = self.root / 'lupita/.lupita-state/runtime'
        self.history = RequestHistory(self.root)

    def proposal(self, text='Repair the local report', answer='Opciones:\nA. Corregir columnas del reporte.\nB. Rediseñar todo.', code=0):
        request = self.history.accept(text)
        self.history.finish(request, code)
        packet = '20261112-150000-12345678'
        result = self.runtime / 'results/lupita' / packet / 'result.json'
        metadata = self.runtime / 'packets/lupita' / (packet + '-review.json')
        for path, payload in ((result, {'packet_id': packet, 'action': 'launch', 'exit_code': code, 'final_text': answer}),
                              (metadata, {'packet_id': packet, 'action': 'launch', 'project': 'lupita',
                                          'project_root': str(self.root), 'route': {'master_request_id': request['id']}})):
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(payload), encoding='utf-8')
        return request, result, metadata

    def resolve(self, task='la a'):
        return resolve_master_task(task, self.history, project_root=self.root, runtime_root=self.runtime)

    def test_resolves_saved_option_with_full_objective_without_modifying_sources(self):
        previous, result, metadata = self.proposal()
        files = {path: path.read_bytes() for path in self.root.rglob('*') if path.is_file()}
        intent = self.resolve()
        self.assertEqual(intent['status'], 'resolved')
        self.assertIn('Repair the local report', intent['resolved_task'])
        self.assertIn('Corregir columnas', intent['resolved_task'])
        self.assertNotIn('Rediseñar todo', intent['resolved_task'])
        self.assertEqual(intent['workflow_id'], previous['id'])
        self.assertEqual(files, {path: path.read_bytes() for path in files})
        new = self.history.bind_intent(self.history.accept('la a'), intent)
        self.assertEqual(new['task'], 'la a')
        self.assertEqual(new['task_sha256'], hashlib.sha256(b'la a').hexdigest())
        self.assertEqual(new['workflow_id'], previous['id'])

    def test_missing_failed_cross_scope_and_ambiguous_evidence_never_guesses(self):
        self.assertEqual(self.resolve()['status'], 'needs_clarification')
        _, result, metadata = self.proposal(code=2)
        self.assertEqual(self.resolve()['status'], 'needs_clarification')
        data = json.loads(result.read_text()); data['exit_code'] = 0
        result.write_text(json.dumps(data))
        self.assertEqual(self.resolve('hazlo')['status'], 'needs_clarification')
        data = json.loads(metadata.read_text()); data['project'] = 'tcna'
        metadata.write_text(json.dumps(data))
        self.assertEqual(self.resolve()['status'], 'needs_clarification')

    def test_new_unanswered_task_does_not_resolve_to_stale_proposal(self):
        self.proposal()
        current = self.history.accept('Otra tarea sin resultado todavía')
        # Simulate distinct mtimes without sleeping.
        path = self.history.root / (current['id'] + '.json')
        os.utime(path, (path.stat().st_atime + 2, path.stat().st_mtime + 2))
        self.assertEqual(self.resolve()['status'], 'needs_clarification')

    def test_explicit_task_does_not_read_old_provider_results(self):
        with patch('work_control.master_intent.recent_receipts', side_effect=AssertionError('unneeded read')):
            self.assertEqual(self.resolve('Revisa este archivo')['status'], 'unchanged')

    def test_master_guard_database_is_shared_and_continuation_keeps_hold(self):
        shared = self.root / 'shared'
        (shared / 'config').mkdir(parents=True)
        (shared / 'config/launch.json').write_text('{}')
        with patch.dict(os.environ, {}, clear=True):
            runtime = master_runtime.prepare_runtime(self.root, shared)
            self.assertEqual(Path(os.environ['AI_CONTROL_GUARD_ROOT']), shared.resolve())
            self.assertEqual(Path(os.environ['AI_CONTROL_ROOT']), runtime)
            prior, _, _ = self.proposal()
            execution_guard.hold_workflow('lupita', prior['id'], operation_id='failed-test', reason='test_only', root=shared)
            intent = self.resolve()
            with self.assertRaisesRegex(Exception, 'detenid|hold|blocked|fall'):
                execution_guard.require_dispatch('lupita', intent['workflow_id'])
            self.assertFalse((runtime / 'runtime/execution-guard.sqlite').exists())


if __name__ == '__main__':
    unittest.main()
