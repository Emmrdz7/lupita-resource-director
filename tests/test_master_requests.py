import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
from work_control.master_requests import RequestHistory
from work_control.master_progress import snapshot


class RequestContinuityTests(unittest.TestCase):
    def test_request_survives_selection_failure_and_new_instance(self):
        with tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parents[1]) as folder:
            workspace = Path(folder)
            history = RequestHistory(workspace)
            text = 'Repara usando el contexto ya existente, sin perder ninguna fuente.'
            accepted = history.accept(text)
            self.assertEqual(RequestHistory(workspace).recent()[0]['task'], text)
            history.finish(accepted, 2)
            recovered = RequestHistory(workspace).recent()[0]
            self.assertEqual(recovered['state'], 'stopped')
            self.assertEqual(recovered['task'], text)
            self.assertEqual(snapshot(workspace)['percent'], 10)
            self.assertIn('DETENIDA', snapshot(workspace)['status'])

    def test_live_request_is_visible_instead_of_old_queue_failure(self):
        with tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parents[1]) as folder:
            workspace = Path(folder)
            history = RequestHistory(workspace)
            current = history.accept('Current request')
            state = workspace / 'lupita' / '.lupita-state'
            (state / 'master-queue.json').write_text(json.dumps({'jobs': [{
                'id': 'old', 'title': 'Old failure', 'state': 'failed', 'exit_code': 124,
                'started_at': '2026-01-01T00:00:00+00:00'}]}))
            self.assertEqual(snapshot(workspace)['title'], current['task'])
