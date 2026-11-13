"""Routing receives bounded evidence; the native worker keeps the full request.

All requests, styles and service objects below are synthetic offline fixtures.
No provider, real transcript or business operation is used.
"""
import hashlib
import json
from pathlib import Path
from types import SimpleNamespace
import unittest

from tests import test_project_agent as fixtures

agent = fixtures.agent


def long_prose():
    return ('HEAD_SENTINEL — revisa el objetivo sintético.\n' + 'alpha detail ' * 1500
            + '\nMIDDLE_SENTINEL — compara evidencia sintética.\n' + 'omega detail ' * 1500
            + '\nTAIL_SENTINEL — conserva todos los requisitos finales.')


def long_css():
    return ('SYNTHETIC HUMAN REQUEST: inspect these sample styles.\n'
            + ''.join('.decoration-' + str(i) + ' { --theme-color: #abcdef; left: 0; background: transparent; }\n'
                      for i in range(1000))
            + '\nTAIL_REQUEST_SENTINEL: identify the final example and explain the result in Spanish.')


class RoutingBriefUnitTests(unittest.TestCase):
    def test_short_request_and_exact_limit_are_unchanged(self):
        for text in ('Una petición corta 😀 con acentos.', 'a' * 2048):
            brief, receipt = agent.routing_brief(text, 2048)
            self.assertEqual(brief, text)
            self.assertIsNone(receipt)

    def test_long_css_filter_preserves_the_human_request_at_the_tail(self):
        text = long_css()
        self.assertGreater(len(text), 30000)
        brief, receipt = agent.routing_brief(text, 4096)
        self.assertIn('SYNTHETIC HUMAN REQUEST', brief)
        self.assertIn('TAIL_REQUEST_SENTINEL', brief)
        self.assertNotIn('.decoration-999', brief)
        self.assertTrue(receipt['css_filtered_for_routing'])
        self.assertTrue(receipt['worker_input_preserved'])
        self.assertLessEqual(len(brief), 4096)

    def test_large_arbitrary_prose_keeps_head_middle_and_tail(self):
        text = long_prose()
        self.assertGreater(len(text), 30000)
        brief, receipt = agent.routing_brief(text, 12000)
        for marker in ('HEAD_SENTINEL', 'MIDDLE_SENTINEL', 'TAIL_SENTINEL'):
            self.assertIn(marker, brief)
        self.assertIn('not the execution request', brief)
        self.assertTrue(receipt['excerpts_only'])
        self.assertFalse(receipt['css_filtered_for_routing'])

    def test_receipt_hashes_are_for_the_exact_full_and_routing_texts(self):
        text = long_prose()
        brief, receipt = agent.routing_brief(text, 3072)
        self.assertEqual(receipt['schema'], 1)
        self.assertEqual(receipt['full_chars'], len(text))
        self.assertEqual(receipt['routing_chars'], len(brief))
        self.assertEqual(receipt['full_sha256'], hashlib.sha256(text.encode('utf-8')).hexdigest())
        self.assertEqual(receipt['routing_sha256'], hashlib.sha256(brief.encode('utf-8')).hexdigest())

    def test_every_supported_small_budget_remains_bounded(self):
        for maximum in (1000, 2048, 4096, 12000):
            for text in (long_prose(), long_css()):
                with self.subTest(maximum=maximum, css=text.startswith('SYNTHETIC')):
                    brief, receipt = agent.routing_brief(text, maximum)
                    self.assertLessEqual(len(brief), maximum)
                    self.assertEqual(receipt['routing_chars'], len(brief))
        with self.assertRaises(ValueError):
            agent.routing_brief(long_prose(), 999)


class RoutingBriefIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.fixture = fixtures.OperationalPolicyTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.f = self.fixture
        self.maximum = 2048
        self.choices = []
        self.creations = []
        self.foreign_text = 'FOREIGN_REQUEST_SENTINEL ' + 'foreign evidence ' * 2500

        def choose(**kwargs):
            self.choices.append(dict(kwargs))
            return {'selected': self.f.selected}

        self.original_choose = choose
        self.jev = self.f.modules['jev_director']
        self.jev.choose = choose
        self.jev.jev_router = SimpleNamespace(load_config=lambda: {'director_max_task_chars': self.maximum})
        original_create = self.f.packet_module.create_task_packet

        def create(project, **kwargs):
            self.creations.append((project, dict(kwargs)))
            # Exercise the actual wrapper installed by ProjectAgent.run, not a
            # mocked summary function or direct call to routing_brief alone.
            self.jev.choose(project=project, task=kwargs['task'], mode=kwargs['mode'])
            self.jev.choose(project='rpminc', task=self.foreign_text, mode='review')
            return original_create(project, **kwargs)

        self.f.packet_module.create_task_packet = create

    def run_agent(self, text, identity):
        return self.f.instance.run(text, identity, emit=lambda *_a, **_k: None)

    def test_actual_run_compacts_only_jev_and_preserves_complete_worker_and_file(self):
        original = long_css()
        identity = 'routing-full-worker-proof'
        result = self.run_agent(original, identity)
        self.assertEqual(result['exit_code'], 0)
        own = [row for row in self.choices if row['project'] == 'tcna']
        foreign = [row for row in self.choices if row['project'] == 'rpminc']
        self.assertEqual(len(own), 1)
        self.assertLessEqual(len(own[0]['task']), self.maximum)
        self.assertNotEqual(own[0]['task'], original)
        self.assertEqual(foreign[0]['task'], self.foreign_text)
        self.assertEqual(self.creations[0][1]['task'], original)
        self.assertEqual(len(self.f.turns), 1)
        worker_text = self.f.turns[0]['input'][0]['text']
        self.assertIn(original, worker_text)
        request = self.f.instance.folder / 'requests' / identity
        self.assertEqual((request / 'task.txt').read_text(encoding='utf-8'), original)
        receipt = json.loads((request / 'routing-input.json').read_text(encoding='utf-8'))
        self.assertEqual(receipt['full_sha256'], hashlib.sha256(original.encode('utf-8')).hexdigest())
        self.assertEqual(receipt['routing_sha256'], hashlib.sha256(own[0]['task'].encode('utf-8')).hexdigest())
        self.assertTrue(receipt['worker_input_preserved'])
        self.assertIs(self.jev.choose, self.original_choose)
        # Reusing a reserved request directory must not route or run it again.
        before = (len(self.choices), len(self.f.turns))
        with self.assertRaises(FileExistsError):
            self.run_agent(original, identity)
        self.assertEqual(before, (len(self.choices), len(self.f.turns)))

    def test_choose_method_is_restored_after_packet_creation_failure(self):
        text = long_prose()

        def failed_create(project, **kwargs):
            self.jev.choose(project=project, task=kwargs['task'], mode=kwargs['mode'])
            raise RuntimeError('Synthetic packet creation failure')

        self.f.packet_module.create_task_packet = failed_create
        with self.assertRaisesRegex(RuntimeError, 'Synthetic packet'):
            self.run_agent(text, 'routing-packet-failure')
        self.assertIs(self.jev.choose, self.original_choose)
        self.assertLessEqual(len(self.choices[0]['task']), self.maximum)
        self.assertEqual(self.f.turns, [])
        self.assertEqual(self.f.acquired, [])
        self.assertEqual(self.f.outcomes, [])
        self.jev.choose(project='tcna', task=text, mode='build')
        self.assertEqual(self.choices[-1]['task'], text)

    def test_short_actual_run_does_not_create_a_compaction_receipt(self):
        original = 'Explain the status of this synthetic example.'
        identity = 'routing-short-proof'
        self.run_agent(original, identity)
        self.assertEqual(self.choices[0]['task'], original)
        self.assertFalse((self.f.instance.folder / 'requests' / identity / 'routing-input.json').exists())
        self.assertIs(self.jev.choose, self.original_choose)


if __name__ == '__main__':
    unittest.main()
