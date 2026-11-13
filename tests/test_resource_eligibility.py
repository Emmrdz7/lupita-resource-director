from __future__ import annotations

import copy
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from work_control import resource_balancer


class ResourceEligibilityTests(unittest.TestCase):
    def candidate(self, **changes):
        return {
            "profile": "worker", "pool": "openai", "agent": "codex",
            "model": "test-model", "enabled": True, "action_supported": True,
            "status": "unknown", "cost_class": "economical", "order": 0,
            **changes,
        }

    def balance(self, candidates, records, *, config_changes=None):
        config = copy.deepcopy(resource_balancer.DEFAULT_CONFIG)
        config.update(config_changes or {})
        with (
            patch.object(resource_balancer, "load_resource_config", return_value=config),
            patch.object(resource_balancer, "load_resource_ledger", return_value={"events": []}),
        ):
            return resource_balancer.balance_candidates(
                candidates, mode="review", complexity="simple", usage={"pools": records}
            )

    def test_single_blocked_pool_has_no_fallback_winner(self):
        scored, selected = self.balance(
            [self.candidate()], {"openai": {"status": "blocked", "remaining_percent": 80}}
        )
        self.assertIsNone(selected)
        self.assertFalse(scored[0]["eligible"])
        self.assertIn("pool blocked", scored[0]["balance_reason"])

    def test_account_catalog_excludes_unavailable_model(self):
        _, selected = self.balance([self.candidate(pool="openai_enterprise")], {
            "openai_enterprise": {"status": "green", "available_models": ["other-model"]}
        })
        self.assertIsNone(selected)

    def test_account_inherits_family_affinity_without_merging_quota(self):
        _, selected = self.balance([
            self.candidate(pool="openai_enterprise", provider_family="openai")
        ], {"openai_enterprise": {"remaining_percent": 42}},
            config_changes={"affinity": {"review": {"openai": 18}}})
        self.assertEqual(selected["balance_components"]["affinity"], 18)
        self.assertEqual(selected["balance_components"]["headroom"], 42)

    def test_explicit_unavailability_blocks_even_with_green_quota(self):
        for record in (
            {"status": "green", "remaining_percent": 100, "available": False},
            {"status": "green", "remaining_percent": 100, "disabled_by_user": True},
        ):
            with self.subTest(record=record):
                _, selected = self.balance([self.candidate()], {"openai": record})
                self.assertIsNone(selected)

    def test_candidate_blocked_status_remains_a_hard_constraint(self):
        _, selected = self.balance([self.candidate(status="blocked")], {})
        self.assertIsNone(selected)

    def test_unknown_quota_is_not_misclassified_as_unavailable(self):
        for records in ({}, {"openai": {"status": "unknown", "remaining_percent": None}}):
            with self.subTest(records=records):
                original = copy.deepcopy(records)
                scored, selected = self.balance([self.candidate()], records)
                self.assertIsNotNone(selected)
                self.assertTrue(scored[0]["eligible"])
                self.assertEqual(records, original)

    def test_disabled_profiles_actions_and_agents_cannot_win(self):
        for candidate, config in (
            (self.candidate(enabled=False), {}),
            (self.candidate(action_supported=False), {}),
            (self.candidate(), {"disabled_agents": ["codex"]}),
        ):
            with self.subTest(candidate=candidate, config=config):
                scored, selected = self.balance([candidate], {}, config_changes=config)
                self.assertIsNone(selected)
                self.assertFalse(scored[0]["eligible"])

    def test_available_unknown_pool_wins_over_blocked_pool(self):
        candidates = [
            self.candidate(),
            self.candidate(profile="fallback", pool="alternate", order=1),
        ]
        _, selected = self.balance(candidates, {"openai": {"status": "blocked"}})
        self.assertEqual(selected["pool"], "alternate")

    def test_valid_pool_is_not_excluded_by_extremely_low_score(self):
        # A numeric threshold must not double as permission to execute.
        _, selected = self.balance(
            [self.candidate()], {},
            config_changes={"affinity": {"review": {"openai": -20000}}},
        )
        self.assertIsNotNone(selected)
        self.assertLess(selected["balance_score"], -8000)

    def test_existing_quality_and_certification_constraints_stay_enforced(self):
        for candidate in (
            self.candidate(certified=False),
            self.candidate(certified=True, certification_metadata_explicit=True,
                           quality_metadata_explicit=True, quality_tier=1),
        ):
            with self.subTest(candidate=candidate):
                _, selected = self.balance([candidate], {}, config_changes={
                    "quality_policy": {
                        "floors": {"review": {"simple": 2}},
                        "targets": {"review": {"simple": 3}},
                    },
                })
                self.assertIsNone(selected)

    def test_pinned_mode_excludes_other_pools(self):
        _, selected = self.balance([self.candidate()], {}, config_changes={
            "pinned_modes": {"review": "another-pool"},
        })
        self.assertIsNone(selected)


if __name__ == "__main__":
    unittest.main()
