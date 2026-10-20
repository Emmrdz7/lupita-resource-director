import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from work_control import jev_evaluation


class JevEvaluationTests(unittest.TestCase):
    def test_offline_corpus_produces_comparable_metrics_without_promotion(self):
        path = Path(__file__).parent / "fixtures" / "jev_offline_corpus.json"
        result = jev_evaluation.evaluate_file(path)
        self.assertFalse(result["production_changed"])
        self.assertFalse(result["examples_are_training"])
        self.assertEqual(result["authorities"]["jev"]["decisions"], 3)
        self.assertEqual(result["authorities"]["jev"]["reported_cost_samples"], 2)
        self.assertEqual(result["authorities"]["programmatic_shadow"]["reported_cost_usd"], None)
        self.assertGreater(result["authorities"]["jev"]["exact_rate"],
                           result["authorities"]["programmatic_shadow"]["exact_rate"])

    def test_unverified_exit_is_not_counted_as_verified(self):
        corpus = {"cases": [{"expected_profile": "a", "acceptable_profiles": ["a"],
                  "decisions": {"jev": {"profile": "a"}}}]}
        result = jev_evaluation.evaluate(corpus)["authorities"]["jev"]
        self.assertEqual(result["verified_passed"], 0)
        self.assertEqual(result["verified_failed"], 0)


if __name__ == "__main__":
    unittest.main()
