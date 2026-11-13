"""The work footer owns output, never task execution or the user's keyboard."""
import importlib.util
from pathlib import Path
import threading
import time
import unittest

from prompt_toolkit.output import DummyOutput

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('console_live_test', ROOT / 'scripts/console_live.py')
live = importlib.util.module_from_spec(spec)
spec.loader.exec_module(live)


class RecordingOutput(DummyOutput):
    def __init__(self): self.fragments = []
    def write(self, text): self.fragments.append(text)


class LiveFooterTests(unittest.TestCase):
    def test_stream_drains_once_and_restores_output_ownership(self):
        output = RecordingOutput()
        with live.WorkView(output, lambda: 'POOL FIXTURE') as view:
            self.assertIsNot(view.thread, threading.current_thread())
            for i in range(40): view.emit('STREAM-' + str(i), end='|')
        rendered = ''.join(output.fragments)
        for i in range(40): self.assertEqual(rendered.count('STREAM-' + str(i) + '|'), 1)
        self.assertIsNone(view.thread)
        self.assertEqual(view.errors, [])

    def test_approval_temporarily_releases_display_and_resumes_without_replay(self):
        output = RecordingOutput()
        with live.WorkView(output, lambda: 'POOL FIXTURE') as view:
            view.emit('BEFORE-APPROVAL')
            with view.suspended():
                self.assertIsNone(view.thread)
                output.write('USER-APPROVAL')
            view.emit('AFTER-APPROVAL')
        rendered = ''.join(output.fragments)
        self.assertEqual(rendered.count('BEFORE-APPROVAL'), 1)
        self.assertEqual(rendered.count('AFTER-APPROVAL'), 1)
        self.assertLess(rendered.index('BEFORE-APPROVAL'), rendered.index('USER-APPROVAL'))
        self.assertLess(rendered.index('USER-APPROVAL'), rendered.index('AFTER-APPROVAL'))

    def test_worker_interrupt_closes_renderer_and_does_not_swallow_interrupt(self):
        view = live.WorkView(RecordingOutput(), lambda: 'POOL FIXTURE')
        with self.assertRaises(KeyboardInterrupt):
            with view: raise KeyboardInterrupt
        self.assertIsNone(view.thread)

    def test_failed_output_recovers_inflight_text_and_never_waits_for_enter(self):
        class FailOnce(RecordingOutput):
            failed = False
            def write(self, text):
                if 'IMPORTANT-ANSWER' in text and not self.failed:
                    self.failed = True
                    raise OSError('synthetic output failure')
                super().write(text)
        output = FailOnce()
        with live.WorkView(output, lambda: 'POOL') as view:
            view.emit('IMPORTANT-ANSWER')
            deadline = time.monotonic() + 2
            while not view.errors and time.monotonic() < deadline: time.sleep(.02)
            self.assertTrue(view.errors)
        self.assertIsNone(view.thread)
        self.assertEqual(''.join(output.fragments).count('IMPORTANT-ANSWER'), 1)
        self.assertEqual(view.pending_output, '')

    def test_initial_render_failure_prevents_worker_start_and_cleans_thread(self):
        def broken(): raise ValueError('synthetic initial render failure')
        view = live.WorkView(RecordingOutput(), broken)
        with self.assertRaisesRegex(RuntimeError, 'dibujar'):
            with view: self.fail('worker must not start')
        self.assertIsNone(view.thread)


if __name__ == '__main__': unittest.main()
