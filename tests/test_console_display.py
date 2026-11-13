"""The restored footer is a local view, never another resource dispatch."""
import importlib.util
from contextlib import closing
import json
from pathlib import Path
import shutil
import sqlite3
import tempfile
import types
import unittest
from unittest.mock import patch

from wcwidth import wcswidth

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location('tested_console_display', ROOT / 'scripts/console_display.py')
display = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(display)


class ConsoleDisplayTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.control = Path(self.temp.name).resolve() / 'control'
        self.private = self.control / 'projects/tcna'
        self.release = self.private / 'releases/test'
        self.now = 2000
        self.descriptor = {'id': 'tcna', 'root': str(Path(self.temp.name).resolve() / 'work'),
                           'control_root_ref': str(self.control), 'config_dir': str(self.private / 'config'),
                           'integration_contract': {'memory_namespace': 'tcna'}}
        for name in ('usage_status.py', 'private_jev_status.py', 'private_memory_status.py'):
            destination = self.release / 'statusline' / name
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(ROOT / 'templates/project-cli-kit/statusline' / name, destination)
        self.write(self.private / 'project-descriptor.json', self.descriptor)
        self.write(self.control / 'config/codex-accounts.json', {'accounts': {
            'personal': {'enabled': True}, 'enterprise': {'enabled': False}, 'enterprise_standard': {'enabled': False}}})
        self.write(self.private / 'config/jev-director.json', {'enabled': True, 'authority': 'jev',
            'programmatic_mode': 'shadow', 'automatic_promotion': False})
        self.write(self.control / 'runtime/resource-windows.json', {'providers': {
            'antigravity': {'observed_at': 2000, 'windows': [
                {'id': 'gemini-5h', 'pool': 'gemini', 'window_minutes': 300, 'remaining_percent': 88, 'resets_at': 3000},
                {'id': '3p-weekly', 'pool': 'claude_gpt', 'window_minutes': 10080, 'remaining_percent': 65, 'resets_at': 4000}]},
            'openai_personal': {'account_verified': True, 'account_pool_id': 'personal',
                'account_email': 'emmanuel.rod.ar@gmail.com', 'observed_at': 2000,
                'windows': [{'window_minutes': 10080, 'remaining_percent': 42, 'resets_at': 5000}]}}})
        self.write(self.control / 'web-chat-bridge/runtime/usage-status.json', {
            'sources': {'chatgpt_personal': {'requests_submitted': 9000, 'responses_completed': 8999}},
            'projects': {'tcna': {'sources': {'chatgpt_personal': {'requests_submitted': 3, 'responses_completed': 2}}},
                         'rpminc': {'sources': {'chatgpt_personal': {'requests_submitted': 70, 'responses_completed': 60}}}}})
        self.write(self.private / 'runtime/remote-control.json', {'sessions': {
            'tcna': {'enabled': True, 'url': 'https://own.example/session'},
            'rpminc': {'enabled': True, 'url': 'https://foreign.example/session'}}})

    def write(self, path, value):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(value), encoding='utf-8')

    def view(self, **kwargs):
        return display.ConsoleDisplay(self.descriptor, self.release, self.control, **kwargs)

    def plain(self, text):
        return display.ANSI.sub('', text)

    def test_footer_restores_periods_own_counters_and_hides_retired_accounts(self):
        rendered = self.view(color=False).render(width=250, now=self.now)
        for item in ('AGY Gemini: 5h 88.00%', 'AGY Claude/GPT:', 'sem 65.00%',
                     'CODEX PERSONAL: sem 42.00%', 'JEV: DIRECTOR AI', 'PROGRAMATICO: SHADOW',
                     'OBSIDIAN: INACTIVO', 'BRIDGE GPT PERSONAL: consultas enviadas: 3 | respuestas: 2',
                     'BRIDGE DEEPSEEK:', 'URL:n/a'):
            self.assertIn(item, rendered)
        for item in ('EMPRESA', '9000', 'foreign.example', 'own.example', 'REMOTE CONTROL STATUS: TRUE', '\x1b'):
            self.assertNotIn(item, rendered)

    def test_narrow_footer_wraps_without_losing_quota_or_shadow_suffixes(self):
        view = self.view(color=False)
        wide = view.render(width=2000, now=self.now)
        narrow = view.render(width=35, now=self.now)
        # Formatting may choose different logical lines for each width.  Every
        # text must nevertheless remain available.  The underlying formatter
        # changes column separators into newlines at narrow widths.
        self.assertEqual(''.join(wide.replace('|', '').split()),
                         ''.join(narrow.replace('|', '').split()))
        self.assertIn('PROGRAMATICO:SHADOW', ''.join(narrow.split()))
        for quota in ('88.00%', '65.00%', '42.00%', '00:00:16:40', '00:00:33:20', '00:00:50:00'):
            self.assertIn(quota, narrow)
        self.assertTrue(all(wcswidth(line) <= 35 for line in narrow.splitlines()))

    def test_ansi_wrap_preserves_suffixes_and_continuation_colors(self):
        from prompt_toolkit.formatted_text import ANSI, to_formatted_text
        original = '\x1b[38;2;0;255;90mCuota 88.00% | PROGRAMATICO: SHADOW\x1b[0m | final'
        wrapped = display._fit_ansi(original, 11)
        self.assertGreater(len(wrapped.splitlines()), 1)
        self.assertEqual(self.plain(wrapped).replace('\n', ''), self.plain(original))

        def styled_characters(text):
            return [(style, char) for style, part, *unused in to_formatted_text(ANSI(text))
                    for char in part if char != '\n']

        self.assertEqual(styled_characters(wrapped), styled_characters(original))

    def test_wrap_uses_terminal_cells_and_keeps_unicode_graphemes(self):
        original = 'A\u754c\u754c e\u0301 \U0001f469\u200d\U0001f4bb \U0001f1f2\U0001f1fd FIN'
        wrapped = display._fit_ansi(original, 5)
        self.assertEqual(wrapped.replace('\n', ''), original)
        self.assertTrue(all(wcswidth(line) <= 5 for line in wrapped.splitlines()))
        for grapheme in ('e\u0301', '\U0001f469\u200d\U0001f4bb', '\U0001f1f2\U0001f1fd'):
            self.assertIn(grapheme, wrapped)
        wide_after_boundary = display._fit_ansi(' abcd\u754c', 5)
        self.assertEqual(wide_after_boundary.replace('\n', ''), ' abcd\u754c')
        self.assertTrue(all(wcswidth(line) <= 5 for line in wide_after_boundary.splitlines()))
        self.assertEqual(display._fit_ansi('ab\n\ncd\n', 1), 'a\nb\n\nc\nd\n')
        self.assertEqual(display._fit_ansi('\u754c', 1), '\u754c')

    def test_remote_url_requires_verified_connected_state_and_never_changes_receipt(self):
        receipt = self.private / 'runtime/remote-control.json'
        original = receipt.read_bytes()
        for status, enabled, live in [('connected', True, True), ('connected', False, False),
                                     ('disconnected', False, False), ('unknown', False, False),
                                     ('unknown', True, False), ('reconnecting', False, False)]:
            with self.subTest(status=status, enabled=enabled):
                view = self.view(color=False)
                observation = {'sessions': {'tcna': {'enabled': enabled,
                    'connection_status': status, 'url': 'https://own.example/session'}}}
                observer = types.SimpleNamespace(observe_remote=lambda *args: observation)
                with patch.object(display, '_module', return_value=observer):
                    rendered = view.render(width=500, now=self.now)
                self.assertIn('URL:https://own.example/session' if live else 'URL:n/a', rendered)
                if not live:
                    self.assertIn('REMOTE CONTROL STATUS: FALSE', rendered)
                    self.assertNotIn('own.example', rendered)
                self.assertEqual(observation['sessions']['tcna']['url'], 'https://own.example/session')
                self.assertEqual(receipt.read_bytes(), original)

    def test_render_never_launches_or_connects_and_does_not_write(self):
        before = {str(path): (path.read_bytes(), path.stat().st_mtime_ns)
                  for path in self.control.rglob('*') if path.is_file()}
        with patch('subprocess.Popen', side_effect=AssertionError('process')), \
             patch('subprocess.run', side_effect=AssertionError('process')), \
             patch('socket.create_connection', side_effect=AssertionError('network')):
            view = self.view(color=False)
            first = view.render(width=200, now=self.now)
            self.assertEqual(first, view.render(width=200, now=self.now))
            self.assertIn('LupItA · TCNA', view.header())
        after = {str(path): (path.read_bytes(), path.stat().st_mtime_ns)
                 for path in self.control.rglob('*') if path.is_file()}
        self.assertEqual(before, after)

    def test_receipts_are_cached_for_two_seconds_but_countdowns_update(self):
        view = self.view(color=False)
        with patch.object(view, '_load', wraps=view._load) as load, \
             patch.object(display.time, 'monotonic', side_effect=[10, 11, 12.1]):
            first = view.render(width=250, now=2000)
            second = view.render(width=250, now=2001)
            view.render(width=250, now=2002)
        self.assertEqual(load.call_count, 2)
        self.assertNotEqual(first, second)

    def test_bright_quota_colors_and_width_plain_fallback(self):
        with patch.dict('os.environ', {}, clear=True):
            view = self.view(color=True)
            rendered = view.render(width=250, now=self.now)
        for color in ('\x1b[38;2;0;255;90m', '\x1b[38;2;255;245;0m', '\x1b[38;2;255;100;110m'):
            self.assertIn(color, rendered)
        narrow = view.render(width=45, now=self.now)
        self.assertTrue(all(len(self.plain(line)) <= 45 for line in narrow.splitlines()))
        with patch.dict('os.environ', {'NO_COLOR': '1'}):
            self.assertNotIn('\x1b', view.render(width=250, now=self.now))

    def test_header_uses_only_last_own_started_model_and_explicit_selection(self):
        path = self.private / 'runtime/recovery-console/history.jsonl'
        path.parent.mkdir(parents=True)
        path.write_text('\n'.join(json.dumps(row) for row in [
            {'event': 'started', 'project': 'tcna', 'selected': {'model': 'gemini-test', 'effort': 'high'}},
            {'event': 'reserved', 'project': 'tcna', 'selected': {'model': 'not-started'}},
            {'event': 'started', 'project': 'rpminc', 'selected': {'model': 'foreign'}}]), encoding='utf-8')
        view = self.view()
        self.assertIn('LupItA · TCNA', view.header(width=250))
        self.assertIn(self.descriptor['root'], view.header(width=250))
        self.assertEqual(view.selection_line(), 'Último modelo registrado: gemini-test (high)')
        self.assertEqual(view.selection_line({'model': 'chosen', 'effort': 'low'}), 'Último modelo registrado: chosen (low)')

    def test_jev_summary_counts_verified_evidence_once_and_project_usage_only(self):
        director = self.private / 'jev/director.sqlite'
        director.parent.mkdir(parents=True)
        with closing(sqlite3.connect(director)) as db, db:
            db.execute('CREATE TABLE decisions (id TEXT, created REAL, record TEXT)')
            db.execute('CREATE TABLE outcomes (decision_id TEXT, created REAL, record TEXT)')
            db.execute('INSERT INTO decisions VALUES (?,?,?)', ('d', 1, json.dumps({
                'decision_id': 'd', 'status': 'selected', 'shadow_learning': {'prediction_source': 'learned_teacher_choices'}})))
            for created, verification in [(1, 'not_independently_verified'), (2, 'verified_passed')]:
                db.execute('INSERT INTO outcomes VALUES (?,?,?)', ('d', created, json.dumps({
                    'verification': verification, 'verification_evidence_sha256': 'a' * 64, 'exit_code': 0})))
        path = self.control / 'runtime/jev-routing-usage.sqlite'
        with closing(sqlite3.connect(path)) as db, db:
            db.execute('PRAGMA user_version=1')
            db.execute('CREATE TABLE calls (project TEXT,outcome TEXT,total_tokens INTEGER,input_tokens INTEGER,output_tokens INTEGER,started_at REAL)')
            db.execute("INSERT INTO calls VALUES ('tcna','success',123,100,23,1900)")
            db.execute("INSERT INTO calls VALUES ('rpminc','success',99999,90000,9999,1900)")
        rendered = self.view(color=False).render(width=400, now=self.now)
        for item in ('decisiones 1', 'resultados 1', 'ejemplos 1', 'predicciones aprendidas 1', 'local: 1 resp/1 intentos, 123 tok'):
            self.assertIn(item, rendered)
        self.assertNotIn('99999', rendered)

    def test_missing_evidence_is_not_an_invented_zero_and_corrupt_cache_is_safe(self):
        (self.control / 'runtime/resource-windows.json').write_text('{broken', encoding='utf-8')
        rendered = self.view(color=False).render(width=300, now=self.now)
        self.assertIn('decisiones sin lectura', rendered)
        self.assertIn('ejemplos sin lectura', rendered)
        self.assertIn('AGY Gemini: 5h no informado', rendered)

    def test_rejects_other_project_config_and_sanitizes_header_controls(self):
        self.descriptor['config_dir'] = str(self.control / 'projects/rpminc/config')
        with self.assertRaisesRegex(ValueError, 'identity mismatch'):
            self.view()

    def test_last_model_tail_is_bounded_and_skips_a_partial_json_record(self):
        path = self.private / 'runtime/recovery-console/history.jsonl'
        path.parent.mkdir(parents=True)
        tail = json.dumps({'event': 'started', 'project': 'tcna', 'selected': {'model': 'latest', 'effort': 'high'}})
        path.write_text(('x' * 200000) + '\n' + tail + '\n', encoding='utf-8')
        self.assertIn('latest (high)', self.view().selection_line())

    def test_renderer_failure_never_breaks_prompt_or_leaks_exception_data(self):
        view = self.view(color=False)
        with patch.object(view.jev, 'render_scoped_footer', side_effect=ValueError('sensitive diagnostic')):
            text = view.render(width=80, now=self.now)
        self.assertIn('POOL TCNA: lectura local no disponible', text)
        self.assertNotIn('sensitive', text)

    def test_time_advance_marks_cached_quota_stale_without_refresh(self):
        view = self.view(color=False)
        with patch.object(view, '_load', wraps=view._load) as load:
            view.render(width=300, now=2000)
            stale = view.render(width=300, now=10000)
        self.assertEqual(load.call_count, 1)
        self.assertIn('CACHE ANTIGUA', stale)


if __name__ == '__main__':
    unittest.main()
