"""One bounded usage contract for recorded executor feedback, never estimates."""
from __future__ import annotations

import math


TOKEN_FIELDS = ("input_tokens", "output_tokens", "total_tokens", "cached_input_tokens")
COST_FIELDS = ("reported_cost_usd", "cost_usd", "charged_usd")


def normalize_usage(value: object) -> dict:
    if not isinstance(value, dict):
        return {}
    tokens = value.get("tokens") if isinstance(value.get("tokens"), dict) else value
    result = {}
    for name in TOKEN_FIELDS:
        number = tokens.get(name)
        if type(number) in (int, float) and math.isfinite(number) and 0 <= number <= 10**12 and float(number).is_integer():
            result[name] = int(number)
    amounts = [obj[name] for obj in (value, tokens) for name in COST_FIELDS if name in obj
               and type(obj[name]) in (int, float) and math.isfinite(obj[name]) and 0 <= obj[name] <= 10**6]
    if amounts:
        if len({float(amount) for amount in amounts}) != 1:
            raise ValueError("conflicting reported costs")
        result["cost_usd"] = float(amounts[0])
    # An explicit zero is measured; an omitted value is not a zero.
    if "total_tokens" not in result and {"input_tokens", "output_tokens"} <= result.keys():
        result["total_tokens"] = result["input_tokens"] + result["output_tokens"]
    return result


def usage_from_metrics(metrics: dict) -> dict:
    """Accept current worker_tokens and reconcile legacy aliases without loss."""
    if not isinstance(metrics, dict):
        return {}
    result = {}
    for field in ("worker_tokens", "worker_usage", "usage"):
        for key, value in normalize_usage(metrics.get(field)).items():
            if key in result and result[key] != value:
                raise ValueError("conflicting executor usage fields")
            result[key] = value
    # cost_usd on task metrics historically means unknown/estimated. Only a
    # value inside an explicit provider usage object is accepted as a charge.
    return result


def usage_status(usage: dict) -> str:
    return "reported" if any(key in normalize_usage(usage) for key in TOKEN_FIELDS) else "not_reported"
