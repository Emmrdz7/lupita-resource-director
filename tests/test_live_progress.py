import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from work_control.live_runner import Milestones, run_capture
from work_control.master_progress import bar, snapshot


class LiveProgressTests(unittest.TestCase):
    def test_time_and_unknown_events_do_not_invent_progress(self):
        state = Milestones()
        state.accept('not json')
        state.accept('{"type":"some.heartbeat"}')
        self.assertEqual(state.percent, 20)
        self.assertIn('20%', bar(state.percent))

    def test_completion_event_does_not_mean_verified_or_finished_process(self):
        state = Milestones()
        state.accept(json.dumps({"type": "item.started", "item": {"type": "command_execution"}}))
        self.assertEqual(state.percent, 35)
        state.accept(json.dumps({"type": "item.completed", "item": {"type": "file_change", "changes": [{"path": "a"}]}}))
        self.assertEqual(state.percent, 55)
        state.accept('{"type":"turn.completed"}')
        self.assertEqual(state.percent, 85)
        state.accept('{"type":"turn.failed"}')
        self.assertLess(state.percent, 100)

    def test_real_child_stream_is_saved_before_exit_and_returned(self):
        with tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parents[1]) as folder:
            root = Path(folder)
            script = "import json,time; print(json.dumps({'type':'turn.started'}),flush=True); time.sleep(.4); print(json.dumps({'type':'turn.completed'}),flush=True)"
            with patch("builtins.print"):
                result = run_capture([sys.executable, '-u', '-c', script], cwd=root, env=os.environ.copy(),
                                     input='', timeout=8, stdout_path=root/'out', stderr_path=root/'err', progress_path=root/'progress.json')
            self.assertEqual(result.returncode, 0)
            self.assertIn('turn.completed', (root/'out').read_text())
            status = json.loads((root/'progress.json').read_text())
            self.assertEqual(status['percent'], 90)
            self.assertEqual(status['state'], 'returned')

    def test_timeout_preserves_partial_evidence_without_100_percent(self):
        with tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parents[1]) as folder:
            root = Path(folder)
            script = "import time; print('partial evidence',flush=True); time.sleep(20)"
            with patch("builtins.print"):
                result = run_capture([sys.executable, '-u', '-c', script], cwd=root, env=os.environ.copy(),
                                     input='', timeout=.8, stdout_path=root/'out', stderr_path=root/'err', progress_path=root/'progress.json')
            self.assertEqual(result.returncode, 124)
            self.assertIn('partial evidence', result.stdout)
            self.assertLess(json.loads((root/'progress.json').read_text())['percent'], 100)

    def test_final_model_event_does_not_leave_worker_hung_or_claim_success(self):
        with tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parents[1]) as folder:
            root = Path(folder)
            script = "import time; print('{\"type\":\"turn.completed\"}',flush=True); time.sleep(20)"
            with patch('builtins.print'):
                result = run_capture([sys.executable, '-u', '-c', script], cwd=root, env=os.environ.copy(),
                                     input='', timeout=10, close_grace=.4,
                                     stdout_path=root/'out', stderr_path=root/'err', progress_path=root/'progress.json')
            status = json.loads((root/'progress.json').read_text())
            self.assertEqual(result.returncode, 124)
            self.assertEqual(status['state'], 'response_received_close_timeout')
            self.assertEqual(status['percent'], 85)
            self.assertIn('turn.completed', result.stdout)

    def test_empty_queue_waits_instead_of_claiming_complete(self):
        with tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parents[1]) as folder:
            data = snapshot(Path(folder))
            self.assertIsNone(data['percent'])
            self.assertEqual(data['status'], 'EN ESPERA')

    def test_terminal_queue_outcome_remains_visible_without_false_success(self):
        with tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parents[1]) as folder:
            workspace = Path(folder)
            state = workspace / 'lupita' / '.lupita-state'
            state.mkdir(parents=True)
            job = {'id': 'task', 'title': 'Current work', 'started_at': '2026-10-10T12:00:00+00:00',
                   'finished_at': '2026-10-10T12:01:00+00:00'}
            for terminal, code, expected in [('failed', 124, 'TIEMPO LÍMITE'),
                                              ('returned', 0, 'ENTREGA RECIBIDA'),
                                              ('returned', None, 'SIN CONFIRMAR')]:
                with self.subTest(state=terminal, code=code):
                    job.update(state=terminal, exit_code=code)
                    (state / 'master-queue.json').write_text(json.dumps({'jobs': [job]}))
                    data = snapshot(workspace)
                    self.assertIn(expected, data['status'])
                    self.assertEqual(data['elapsed'], 60)
                    self.assertEqual(data['percent'] == 100, code == 0)


if __name__ == '__main__':
    unittest.main()
