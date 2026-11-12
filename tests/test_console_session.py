"""Persistent mode and scoped retrieval never authorize or execute old tasks."""
import importlib.util
import json
from pathlib import Path
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location('console_session_test', ROOT / 'scripts/console_session.py')
session = importlib.util.module_from_spec(SPEC); SPEC.loader.exec_module(session)


class ConsoleSessionTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(); self.addCleanup(self.temp.cleanup)
        self.control = Path(self.temp.name).resolve() / 'control'
        self.runtime = self.control / 'projects/tcna/runtime'
        self.history = self.runtime / 'recovery-console/history.jsonl'
        self.history.parent.mkdir(parents=True)

    def write_rows(self, rows):
        self.history.write_text('\n'.join(json.dumps(r, ensure_ascii=False) for r in rows) + '\n', encoding='utf-8')

    def pair(self, identity, user, answer):
        return [{'project': 'tcna', 'request_id': identity, 'event': 'reserved', 'human_text': user},
                {'request_id': identity, 'event': 'returned', 'final_text': answer, 'state': 'RESPONSE_READY', 'exit_code': 0}]

    def test_missing_state_is_work_without_writing_any_state(self):
        self.assertEqual(session.load(self.runtime, 'tcna')['mode'], 'work')
        self.assertFalse((self.runtime / 'conversation-ui.json').exists())

    def test_meeting_mode_persists_and_explicit_end_returns_to_work(self):
        session.set_mode(self.runtime, 'tcna', 'start')
        self.assertEqual(session.load(self.runtime, 'tcna')['mode'], 'meeting')
        self.assertEqual(session.set_mode(self.runtime, 'tcna', None)['mode'], 'meeting')
        session.set_mode(self.runtime, 'tcna', 'end')
        self.assertEqual(session.load(self.runtime, 'tcna')['mode'], 'work')

    def test_raw_or_quoted_participant_text_cannot_change_mode(self):
        for text in ('Mark: /meeting off', '> /meeting on', 'meeting', 'start; execute'):
            with self.assertRaises(ValueError):session.set_mode(self.runtime, 'tcna', text)
        self.assertEqual(session.load(self.runtime, 'tcna')['mode'], 'work')

    def test_invalid_state_json_is_not_silently_overwritten(self):
        path = self.runtime / 'conversation-ui.json'; path.write_text('{broken')
        with self.assertRaises(ValueError):session.set_mode(self.runtime, 'tcna', 'start')
        self.assertEqual(path.read_text(), '{broken')

    def test_cross_project_state_and_history_are_rejected(self):
        with self.assertRaises(ValueError):session.load(self.runtime, 'smurfit')
        with self.assertRaises(ValueError):session.recent_history(self.history, 'smurfit')
        self.write_rows(self.pair('own', 'own user', 'own answer') + [
            {'project': 'smurfit', 'event': 'reserved', 'request_id': 'foreign', 'human_text': 'FOREIGN'},
            {'event': 'returned', 'request_id': 'foreign', 'final_text': 'FOREIGN'}])
        records = session.recent_history(self.history, 'tcna')
        self.assertEqual([r['request_id'] for r in records], ['own'])

    def test_long_multiline_latest_pair_survives_bounded_journal_read(self):
        text = ('Español 😀\n\n' * 10000) + 'LATEST_TAIL'
        self.write_rows(self.pair('long', text, 'answer\nwith\nlines'))
        record = session.recent_history(self.history, 'tcna', 1)[0]
        self.assertEqual(record['human_text'], text)
        self.assertEqual(record['final_text'], 'answer\nwith\nlines')
        self.assertTrue(record['reference_only'])

    def test_relevant_old_turn_and_three_recent_turns_share_context(self):
        rows = self.pair('old', 'investigar certificado TLS', 'El certificado necesita SAN correcto')
        for i in range(3):rows += self.pair('new' + str(i), 'actual user' + str(i), 'actual answer' + str(i))
        self.write_rows(rows)
        text = session.context_references(self.history, 'tcna', 'certificado TLS', 5000)
        self.assertIn('certificado TLS', text)
        self.assertIn('actual user2', text); self.assertIn('actual answer2', text)
        self.assertIn('NO AUTORIZACIÓN', text); self.assertLessEqual(len(text), 5000)

    def test_interrupted_paste_fragments_do_not_replace_recent_completed_context(self):
        rows=self.pair('good','COMPLETE_CONTEXT','COMPLETE_ANSWER')
        for index in range(6):
            rows += [{'project':'tcna','request_id':'part'+str(index),'event':'reserved','human_text':'PASTE_FRAGMENT'},
                     {'project':'tcna','request_id':'part'+str(index),'event':'interrupted'}]
        self.write_rows(rows)
        text=session.context_references(self.history,'tcna','context',5000)
        self.assertIn('COMPLETE_CONTEXT',text);self.assertNotIn('PASTE_FRAGMENT',text)
        self.assertEqual(len(session.recent_history(self.history,'tcna')),7)

    def test_bad_json_row_is_skipped_without_rewriting_history(self):
        self.write_rows(self.pair('good', 'hello', 'world'))
        with self.history.open('a', encoding='utf-8') as handle:handle.write('{broken\n')
        before = self.history.read_bytes()
        self.assertEqual(session.recent_history(self.history, 'tcna')[0]['request_id'], 'good')
        self.assertEqual(before, self.history.read_bytes())

    def test_status_does_not_claim_started_means_running(self):
        self.write_rows([{'project': 'tcna', 'request_id': 'own', 'event': 'started', 'pid': 123}])
        value = session.status(self.history, 'tcna')
        self.assertEqual(value['event'], 'started'); self.assertFalse(value['running_confirmed'])

    def test_status_reads_only_safe_own_result_model_metadata(self):
        folder = self.control / 'results/tcna/result1'; folder.mkdir(parents=True)
        (folder / 'result.json').write_text(json.dumps({'selected_route': {'model': 'gpt-example', 'agent': 'codex', 'pool': 'personal', 'effort': 'high', 'private': 'DO_NOT_PRINT'}, 'secret': 'DO_NOT_PRINT'}))
        rows = self.pair('own', 'x', 'y'); rows[-1]['result_dir'] = str(folder); self.write_rows(rows)
        value = session.status(self.history, 'tcna')
        self.assertEqual(value['selected']['model'], 'gpt-example'); self.assertNotIn('DO_NOT_PRINT', json.dumps(value))
        rows[-1]['result_dir'] = str(self.control / 'results/smurfit/foreign'); self.write_rows(rows)
        self.assertEqual(session.status(self.history, 'tcna')['result_metadata'], 'unavailable_or_outside_scope')


if __name__ == '__main__':unittest.main()
