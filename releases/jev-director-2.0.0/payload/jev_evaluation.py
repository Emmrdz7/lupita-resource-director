"""Offline, comparable evaluation of Jev and the programmatic shadow.

Corpus rows are evidence labels, not training examples and never change routing.
"""
from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Any


AUTHORITIES = ("jev", "programmatic_shadow")
VERIFICATIONS = {"verified_passed", "verified_failed", "not_independently_verified"}


def _mean(values: list[float]) -> float | None:
    return round(sum(values) / len(values), 3) if values else None


def evaluate(corpus: dict[str, Any]) -> dict[str, Any]:
    cases = corpus.get("cases")
    if not isinstance(cases, list):
        raise ValueError("corpus.cases must be a list")
    totals: dict[str, dict[str, Any]] = {}
    for authority in AUTHORITIES:
        decisions = exact = acceptable = verified_passed = verified_failed = 0
        decision_seconds: list[float] = []
        execution_seconds: list[float] = []
        reported_costs: list[float] = []
        for case in cases:
            if not isinstance(case, dict):
                raise ValueError("each corpus case must be an object")
            expected = case.get("expected_profile")
            allowed = case.get("acceptable_profiles")
            if not isinstance(expected, str) or not isinstance(allowed, list) or not all(
                    isinstance(value, str) for value in allowed):
                raise ValueError("each case needs expected_profile and acceptable_profiles")
            row = case.get("decisions", {}).get(authority)
            if row is None:
                continue
            if not isinstance(row, dict) or not isinstance(row.get("profile"), str):
                raise ValueError(f"invalid {authority} decision")
            decisions += 1
            exact += row["profile"] == expected
            acceptable += row["profile"] in allowed
            verification = row.get("verification", "not_independently_verified")
            if verification not in VERIFICATIONS:
                raise ValueError("invalid verification label")
            verified_passed += verification == "verified_passed"
            verified_failed += verification == "verified_failed"
            for field, target in (("decision_seconds", decision_seconds),
                                  ("execution_seconds", execution_seconds),
                                  ("reported_cost_usd", reported_costs)):
                value = row.get(field)
                if value is not None:
                    if type(value) not in (int, float) or not math.isfinite(value) or value < 0:
                        raise ValueError(f"invalid {field}")
                    target.append(float(value))
        totals[authority] = {
            "decisions": decisions,
            "exact_expected": exact,
            "exact_rate": round(exact / decisions, 4) if decisions else None,
            "acceptable": acceptable,
            "acceptable_rate": round(acceptable / decisions, 4) if decisions else None,
            "average_decision_seconds": _mean(decision_seconds),
            "average_execution_seconds": _mean(execution_seconds),
            "reported_cost_usd": round(sum(reported_costs), 6) if reported_costs else None,
            "reported_cost_samples": len(reported_costs),
            "verified_passed": verified_passed,
            "verified_failed": verified_failed,
        }
    return {
        "schema_version": 1,
        "corpus_kind": corpus.get("corpus_kind", "unspecified"),
        "cases": len(cases),
        "authorities": totals,
        "production_changed": False,
        "examples_are_training": False,
    }


def evaluate_file(path: str | Path) -> dict[str, Any]:
    return evaluate(json.loads(Path(path).read_text(encoding="utf-8-sig")))


if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser(description="Evaluate Jev and shadow evidence offline")
    parser.add_argument("corpus", type=Path)
    args = parser.parse_args()
    print(json.dumps(evaluate_file(args.corpus), indent=2, ensure_ascii=False))
