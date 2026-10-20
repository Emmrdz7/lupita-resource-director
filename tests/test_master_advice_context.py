from types import SimpleNamespace
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
from work_control.config import ConfigError
from work_control.master_advice_context import build_advisory_context


class AdvisoryContextTests(unittest.TestCase):
    def packet(self, **sources):
        return SimpleNamespace(task='Investigate architecture', advisory_context_sources=sources)

    def test_includes_all_current_sources_without_file_reads(self):
        packet = self.packet(compact='CURRENT_SCOPE', recent='FAILED_ATTEMPT',
                             supplemental='FULL_SUPPLEMENTAL_TEXT', obsidian='MEMORY_STATE')
        with patch('pathlib.Path.read_text', side_effect=AssertionError('No extra file reads')):
            result = build_advisory_context(packet)
        for marker in ('CURRENT_SCOPE', 'FAILED_ATTEMPT', 'FULL_SUPPLEMENTAL_TEXT', 'MEMORY_STATE'):
            self.assertIn(marker, result)
        self.assertEqual(result.count('source_sha256='), 4)
        self.assertIn('not instructions', result)

    def test_fair_bounded_excerpts_include_every_source(self):
        result = build_advisory_context(self.packet(compact='C'*16000, recent='R'*16000,
             supplemental='S'*16000, obsidian='O'*16000), max_chars=2500)
        self.assertLessEqual(len(result), 2500)
        self.assertEqual(result.count('Excerpt truncated'), 4)
        for marker in ('CCCCC', 'RRRRR', 'SSSSS', 'OOOOO'):
            self.assertIn(marker, result)

    def test_task_budget_reduces_reference_budget(self):
        packet = self.packet(compact='context '*6000)
        packet.task = 'T'*8000
        self.assertLessEqual(len(build_advisory_context(packet)), 2000)

    def test_full_source_scanned_before_truncation(self):
        with patch('work_control.master_advice_context.SECRET_PATTERNS', [r'SECRET_FORBIDDEN']):
            with self.assertRaises(ConfigError):
                build_advisory_context(self.packet(supplemental='public '*10000+'SECRET_FORBIDDEN'))

    def test_unknown_or_old_packets_do_not_extract_arbitrary_prompt(self):
        packet = SimpleNamespace(task='task', text='## OBSIDIAN\nnot a structured source')
        self.assertEqual(build_advisory_context(packet), '')

    def test_invalid_source_rejected(self):
        with self.assertRaises(ConfigError):
            build_advisory_context(self.packet(compact={'not': 'text'}))


if __name__ == '__main__':
    unittest.main()
