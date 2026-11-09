import json
from pathlib import Path
import tempfile
import unittest

import context_history as history


class HistoryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.source = self.root / "source.jsonl"
        self.archive = self.root / "archive.jsonl"
        self.db = self.root / "history.sqlite"

    def run_import(self, records):
        self.source.write_bytes(b"\n".join(json.dumps(r).encode() if isinstance(r, dict)
                                          else r for r in records) + b"\n")
        before = self.source.read_bytes()
        meta = history.archive_copy(self.source, self.archive)
        result = history.build_index(self.archive, self.db, meta)
        self.assertEqual(before, self.archive.read_bytes())
        self.assertEqual(before, self.source.read_bytes())
        return result

    def message(self, text):
        return {"type": "response_item", "payload": {"type": "message", "role": "user",
                                                       "content": [{"type": "input_text", "text": text}]}}

    def test_all_records_preserved_and_long_tool_output_not_truncated(self):
        longtext = "begin " + "project evidence " * 1800 + " ENDPROOF"
        data = [self.message("Smurfit context"),
                {"type": "response_item", "payload": {"type": "function_call_output", "output": longtext}},
                {"type": "event_msg", "payload": {"type": "token_count", "info": {"tokens": 1}}},
                b"invalid-json"]
        result = self.run_import(data)
        self.assertEqual(result["counts"]["records"], 4)
        self.assertEqual(result["counts"]["invalid_json_records"], 1)
        self.assertGreater(result["counts"]["indexed_chunks"], 5)
        self.assertEqual(history.search(self.db, "ENDPROOF")["results"][0]["source_line"], 2)
        self.assertEqual(history.show_record(self.db, 4)["disposition"], "invalid_json_preserved_in_archive")

    def test_secrets_quarantined_and_never_stored_in_index(self):
        secret = "SyntheticPrivateValue-NOT-REAL123"
        data = [self.message("Here is the password: " + secret),
                self.message("Bearer abcdefghijklmnopqrstuvwxyz123456"),
                self.message("Smurfit plain project evidence")]
        result = self.run_import(data)
        self.assertEqual(result["counts"]["credential_context_records_withheld"], 2)
        self.assertNotIn(secret.encode(), self.db.read_bytes())
        self.assertEqual(history.search(self.db, secret)["results"], [])
        self.assertEqual(history.show_record(self.db, 1)["text"], "")

    def test_binary_and_internal_reasoning_not_exposed(self):
        data = [self.message("Smurfit image data:image/png;base64," + "a" * 2000),
                {"type": "response_item", "payload": {"type": "reasoning", "content": [{"text": "privateanalysis"}]}}]
        result = self.run_import(data)
        self.assertEqual(history.search(self.db, "privateanalysis")["results"], [])
        self.assertEqual(result["counts"]["binary_data_urls_omitted"], 1)
        self.assertNotIn(b"a" * 2000, self.db.read_bytes())

    def test_compaction_and_json_argument_text_search(self):
        self.run_import([{"type": "compacted", "payload": {"message": "Final project handoff summary"}},
                         {"type": "response_item", "payload": {"type": "function_call", "arguments": '{"cmd":"list project artifacts"}'}}])
        self.assertEqual(history.search(self.db, "handoff")["results"][0]["source_line"], 1)
        self.assertEqual(history.search(self.db, "artifacts")["results"][0]["source_line"], 2)

    def test_original_archive_cannot_be_overwritten(self):
        self.run_import([self.message("test")])
        with self.assertRaises(ValueError):
            history.archive_copy(self.source, self.archive)
        with self.assertRaises(ValueError):
            history.build_index(self.archive, self.db)

    def test_unlabelled_repetition_of_known_credential_is_removed(self):
        value = "SyntheT!c123"
        self.run_import([self.message("Password: " + value),
                         self.message("Prior input was " + value + "; continue with project review.")])
        self.assertNotIn(value.encode(), self.db.read_bytes())
        self.assertNotIn(value, history.show_record(self.db, 2)["text"])
        self.assertIn("KNOWN_SENSITIVE_VALUE_REDACTED", history.show_record(self.db, 2)["text"])


if __name__ == "__main__":
    unittest.main()
