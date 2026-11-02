"""Bridge activity belongs to its project and is never a web allowance."""
from __future__ import annotations

import importlib.util
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch


REPO = Path(__file__).resolve().parents[1]


def load_module(name, relative):
    spec = importlib.util.spec_from_file_location(name, REPO / relative)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


usage = load_module('reporting_web_usage', 'src/bridges/web_chat/web_chat_usage.py')
footer = load_module('reporting_pool_footer',
                     'templates/project-cli-kit/statusline/usage_status.py')


class BridgePoolReportingTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        (self.root / 'runtime').mkdir()
        self.database = self.root / 'runtime/jobs.sqlite'
        with closing(sqlite3.connect(self.database)) as db:
            db.execute('CREATE TABLE jobs (request TEXT, status TEXT, result TEXT)')
            db.commit()

    def register(self, project):
        value = {'allowed_projects': [project], 'advisors': {
            'chatgpt-personal': {'enabled': True}, 'deepseek': {'enabled': True},
            'chatgpt-enterprise-standard': {'enabled': False},
            'chatgpt-enterprise-premium': {'enabled': False}}}
        (self.root / (project + '.json')).write_text(json.dumps(value), encoding='utf-8')

    def job(self, project, advisor, status, *, sent=False, verified=False):
        request = {'project': project, 'advisor': advisor,
                   'provider': 'deepseek' if advisor == 'deepseek' else 'chatgpt',
                   'prompt': 'PRIVATE_PROMPT_MUST_NOT_APPEAR'}
        result = {'evidence': {'send_verified': sent, 'verified': verified},
                  'answer': 'PRIVATE_ANSWER_MUST_NOT_APPEAR'}
        with closing(sqlite3.connect(self.database)) as db:
            db.execute('INSERT INTO jobs VALUES (?,?,?)',
                       (json.dumps(request), status, json.dumps(result)))
            db.commit()

    def render(self, snapshot, project):
        with patch.object(footer, 'disabled_accounts',
                          return_value={'enterprise', 'enterprise_standard'}):
            return footer.render_footer({}, {}, {}, {}, snapshot, project=project,
                                        color=False, jev_usage={}, jev_local_usage={})

    def test_registered_tcna_exposes_real_zero_then_confirmed_counts(self):
        self.assertNotIn('tcna', usage.snapshot(self.root)['projects'])
        self.register('tcna')
        value = usage.snapshot(self.root)
        self.assertEqual(['chatgpt_personal', 'deepseek'],
                         value['projects']['tcna']['allowed_sources'])
        self.assertIn('BRIDGE GPT PERSONAL: consultas enviadas: 0 | respuestas: 0',
                      self.render(value, 'tcna'))
        self.job('tcna', 'chatgpt-personal', 'completed', verified=True)
        self.assertIn('BRIDGE GPT PERSONAL: consultas enviadas: 1 | respuestas: 1',
                      self.render(usage.snapshot(self.root), 'tcna'))

    def test_all_four_counts_are_isolated_and_enterprise_is_hidden(self):
        projects = ('rpminc', 'personal', 'station', 'tcna')
        for index, project in enumerate(projects):
            self.register(project)
            for _ in range(index):
                self.job(project, 'deepseek', 'completed', sent=True, verified=True)
        snapshot = usage.snapshot(self.root)
        for index, project in enumerate(projects):
            with self.subTest(project=project):
                rendered = self.render(snapshot, project)
                self.assertIn(f'BRIDGE DEEPSEEK: consultas enviadas: {index} | respuestas: {index}', rendered)
                self.assertIn('BRIDGE GPT PERSONAL: consultas enviadas: 0 | respuestas: 0', rendered)
                self.assertNotIn('EMPRESA', rendered)

    def test_attempt_unknown_and_pending_do_not_invent_completed_answers(self):
        self.register('tcna')
        self.job('tcna', 'deepseek', 'queued')
        self.job('tcna', 'deepseek', 'unknown_effect')
        self.job('tcna', 'deepseek', 'pending', sent=True)
        self.job('tcna', 'deepseek', 'completed', verified=False)
        count = usage.snapshot(self.root)['projects']['tcna']['sources']['deepseek']
        self.assertEqual(3, count['requests_attempted'])
        self.assertEqual(1, count['requests_submitted'])
        self.assertEqual(0, count['responses_completed'])

    def test_corrupt_database_is_unknown_not_zero(self):
        self.register('tcna')
        self.database.write_bytes(b'not a sqlite database')
        snapshot = usage.snapshot(self.root)
        rendered = self.render(snapshot, 'tcna')
        self.assertEqual('unavailable', snapshot['projects']['tcna']['sources']['deepseek']['counter_status'])
        self.assertIn('BRIDGE DEEPSEEK: consultas enviadas: no informado | respuestas: no informado', rendered)

    def test_missing_project_never_borrows_other_project_counts(self):
        self.register('personal')
        self.job('personal', 'deepseek', 'completed', verified=True)
        rendered = self.render(usage.snapshot(self.root), 'tcna')
        self.assertIn('BRIDGE DEEPSEEK: consultas enviadas: no informado | respuestas: no informado', rendered)
        self.assertNotIn('respuestas: 1', rendered)

    def test_verified_response_never_invents_subscription_quota_or_identity(self):
        self.register('tcna')
        self.job('tcna', 'chatgpt-personal', 'completed', verified=True)
        snapshot = usage.snapshot(self.root)
        source = snapshot['sources']['chatgpt_personal']
        self.assertIsNone(source['quota']['remaining_percent'])
        self.assertEqual('not_exposed', source['quota']['status'])
        self.assertFalse(source['identity_connected'])
        self.assertFalse(snapshot['web_quota_is_codex_quota'])
        output = json.dumps(snapshot)
        self.assertNotIn('PRIVATE_PROMPT', output)
        self.assertNotIn('PRIVATE_ANSWER', output)

    def test_statusline_reads_current_metadata_projection_without_writes(self):
        self.register('tcna')
        self.job('tcna', 'deepseek', 'completed', verified=True)
        source = REPO / 'src/bridges/web_chat/web_chat_usage.py'
        (self.root / 'web_chat_usage.py').write_bytes(source.read_bytes())
        # A stale materialized snapshot must not hide the current job metadata.
        (self.root / 'runtime/usage-status.json').write_text('{"projects":{}}')
        before = (self.database.stat().st_mtime_ns,
                  (self.root / 'runtime/usage-status.json').read_bytes())
        projected = footer.bridge_snapshot(self.root)
        self.assertEqual(1, projected['projects']['tcna']['sources']['deepseek']['responses_completed'])
        self.assertEqual(before, (self.database.stat().st_mtime_ns,
                                  (self.root / 'runtime/usage-status.json').read_bytes()))


if __name__ == '__main__':
    unittest.main()
