import json
import sys
import unittest
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from work_control.resource_balancer import _extract_usage_metadata


class UsageReceiptTests(unittest.TestCase):
    def test_codex_jsonl_counts_terminal_usage_not_tool_payload(self):
        raw = '\n'.join(json.dumps(item) for item in [
            {"type": "item.completed", "usage": {"input_tokens": 999999}},
            {"type": "turn.completed", "usage": {
                "input_tokens": 100, "cached_input_tokens": 80, "output_tokens": 10}},
        ])
        result = _extract_usage_metadata('codex', raw)
        self.assertEqual(result['tokens'], {
            "input_tokens": 100, "cached_input_tokens": 80, "output_tokens": 10})

    def test_partial_run_does_not_invent_token_totals(self):
        self.assertEqual(_extract_usage_metadata('codex', '{"type":"item.completed"}\nbad'), {})

    def test_repeated_terminal_snapshot_is_not_double_counted(self):
        line=json.dumps({"type":"turn.completed","usage":{"input_tokens":100,"output_tokens":10}})
        self.assertEqual(_extract_usage_metadata('codex', line+'\n'+line)['tokens']['input_tokens'],100)
