"""Read-only service quota projection; never a model catalog or quality claim."""
from __future__ import annotations

import copy
from datetime import datetime, timezone
import math
from pathlib import Path
from typing import Any

from .config import ConfigError, control_root, load_json
from .codex_accounts import LOGICAL_ACCOUNTS, load_accounts, normalized_email
from .global_resources import _assert_plain
from .policy import parse_timestamp

SERVICE_SOURCES = {
    "Codex account/read + account/rateLimits/read (0 model turns)",
    "Codex app-server account/rateLimits/read + model/list (no model turn)",
}
MAX_PROJECTION_AGE_SECONDS = 1800
CATALOG_FIELDS = ("available_models", "available_model_efforts", "models_observed_at")


def _fresh(stamp: Any, now: datetime, ttl: float) -> bool:
    observed = parse_timestamp(stamp)
    return observed is not None and 0 <= (now - observed).total_seconds() <= ttl


def _validated_windows(value: Any) -> list[dict[str, Any]] | None:
    if not isinstance(value, list) or len(value) > 100:
        return None
    windows = []
    for row in value:
        if not isinstance(row, dict):
            return None
        remaining = row.get("remaining_percent")
        minutes = row.get("window_minutes")
        reset = row.get("resets_at")
        if type(remaining) not in (int, float) or not math.isfinite(remaining) or not 0 <= remaining <= 100:
            return None
        if minutes is not None and (type(minutes) is not int or not 0 < minutes <= 525600):
            return None
        if reset is not None:
            if type(reset) in (int, float) and math.isfinite(reset) and reset >= 0:
                try:
                    datetime.fromtimestamp(reset, timezone.utc)
                except (ValueError, OverflowError, OSError):
                    return None
            elif not isinstance(reset, str) or parse_timestamp(reset) is None:
                return None
        windows.append({"remaining_percent": float(remaining), "window_minutes": minutes,
                        "resets_at": reset, "kind": row.get("kind") if row.get("kind") in
                        ("primary", "secondary", "individual") else "observed"})
    return windows


def overlay_service_quotas(data: dict[str, Any], *, config: dict[str, Any] | None = None,
                          cache: dict[str, Any] | None = None,
                          accounts: list[dict[str, Any]] | None = None,
                          now: datetime | None = None) -> dict[str, Any]:
    """Project exact fresh service identities into route usage without IO writes.

    Account/limits snapshots and model/list snapshots are independent proofs.
    A stale catalog stays stale even when this projection has newer quotas.
    Invalid projections never enable a previously unavailable account.
    """
    result = copy.deepcopy(data)
    current = now or datetime.now(timezone.utc)
    raw_ttl = (config or {}).get("quota_ttl_hours", 24)
    if type(raw_ttl) not in (int, float) or not math.isfinite(raw_ttl) or raw_ttl <= 0:
        return result
    ttl = min(MAX_PROJECTION_AGE_SECONDS, float(raw_ttl) * 3600)
    try:
        if cache is None:
            path = control_root() / "runtime" / "resource-windows.json"
            _assert_plain(path)
            if not path.is_file() or path.stat().st_size > 2 * 1024 * 1024:
                return result
            cache = load_json(path)
        accounts = load_accounts() if accounts is None else accounts
    except (ConfigError, OSError, ValueError):
        return result
    providers = cache.get("providers", {}) if isinstance(cache, dict) else {}
    if not isinstance(providers, dict):
        return result
    pools = result.setdefault("pools", {})
    if not isinstance(pools, dict):
        return result
    for account in accounts:
        if account.get("enabled") is not True:
            continue
        logical_id = account.get("id")
        pool = account.get("pool")
        expected_email = normalized_email(account.get("expected_email"))
        expected_workspace = account.get("expected_account_id")
        source = providers.get(pool, {})
        if (logical_id not in LOGICAL_ACCOUNTS or pool != "openai_" + str(logical_id) or expected_email is None
                or not isinstance(expected_workspace, str) or not expected_workspace
                or not isinstance(source, dict) or source.get("account_verified") is not True
                or source.get("account_pool_id") != logical_id
                or source.get("account_id") != expected_workspace
                or normalized_email(source.get("account_email")) != expected_email
                or source.get("source") not in SERVICE_SOURCES
                or source.get("refresh_error") or source.get("binding_pending") is True
                or not _fresh(source.get("observed_at"), current, ttl)
                or type(source.get("ordinary_usage_allowed")) is not bool):
            continue
        windows = _validated_windows(source.get("windows"))
        if windows is None:
            continue
        previous = pools.get(pool, {})
        record = dict(previous) if isinstance(previous, dict) else {}
        # Do not attach another member's catalog to a newly verified quota.
        if (record.get("account_id") != expected_workspace
                or normalized_email(record.get("account_email")) != expected_email
                or record.get("account_pool_id") != logical_id):
            for field in CATALOG_FIELDS:
                record.pop(field, None)
        allowed = source["ordinary_usage_allowed"]
        selected = min(windows, key=lambda item: item["remaining_percent"]) if windows else None
        remaining = selected["remaining_percent"] if selected else None
        status = ("blocked" if not allowed else "unknown" if remaining is None
                  else "green" if remaining >= 60 else "yellow" if remaining >= 30 else "red")
        record.update(account_verified=True, account_pool_id=logical_id,
                      account_id=expected_workspace, account_email=expected_email,
                      account_observed_at=source["observed_at"], available=allowed,
                      ordinary_usage_allowed=allowed, availability_observed_at=source["observed_at"],
                      remaining_percent=remaining, quota_windows=windows, status=status,
                      reset_at=selected.get("resets_at") if selected else None,
                      reset_window_minutes=selected.get("window_minutes") if selected else None,
                      quota_observed_at=source["observed_at"], updated_at=source["observed_at"],
                      source="Codex service-verified local quota projection; model catalog independent",
                      quota_projection_source=source["source"])
        record.pop("refresh_error", None)
        pools[pool] = record
    return result
