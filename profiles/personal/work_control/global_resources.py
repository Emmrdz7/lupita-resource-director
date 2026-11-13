"""Shared scheduling estimates, never a replacement for observed provider quotas.

The four project controllers use this small metadata store. No task, prompt,
business context, output, path, email, or credential is accepted into it.
"""
from __future__ import annotations

import hashlib
import math
import os
import re
import stat
import time
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from .config import ConfigError, control_root, load_json, save_json
from .locks import _file_writer_lock
from .policy import parse_timestamp


SCHEMA_VERSION = 1
ESTIMATION_BASIS = "configured relative work weights; not tokens, credits, money or measured quota"
_TAG = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:/@+-]{0,159}\Z")
_HASH = re.compile(r"[0-9a-f]{64}\Z")
_LEASE = re.compile(r"[0-9a-f]{32}\Z")
_ACCOUNT = re.compile(r"[a-z0-9][a-z0-9_-]{0,79}:[0-9a-f]{64}\Z")
_OUTCOMES = {"verified", "response_ready", "failed", "unknown_effect", "unknown"}
_TOKEN_KEYS = {
    "input_tokens": "input_tokens", "inputTokens": "input_tokens",
    "prompt_tokens": "input_tokens", "promptTokens": "input_tokens",
    "output_tokens": "output_tokens", "outputTokens": "output_tokens",
    "completion_tokens": "output_tokens", "completionTokens": "output_tokens",
    "total_tokens": "total_tokens", "totalTokens": "total_tokens",
}


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _hash(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _tag(value: Any, label: str, *, optional: bool = False) -> str:
    if optional and value in (None, ""):
        return ""
    if not isinstance(value, str) or not _TAG.fullmatch(value):
        raise ConfigError(f"Invalid resource {label}")
    return value


def _positive(value: Any, label: str, *, zero: bool = False) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ConfigError(f"Invalid resource {label}")
    number = float(value)
    if number < 0 or (number == 0 and not zero) or number > 1e12:
        raise ConfigError(f"Invalid resource {label}")
    return number


def _assert_plain(path: Path) -> None:
    # resolve() alone would silently follow a junction/symlink. Check every
    # existing component, including configured root, before creating a store
    # or acquiring the persistent OS lock.
    absolute = Path(os.path.abspath(path))
    for part in [*reversed(absolute.parents), absolute]:
        try:
            metadata = part.lstat()
        except FileNotFoundError:
            continue
        except OSError as exc:
            raise ConfigError("Cannot validate shared resource store path") from exc
        if stat.S_ISLNK(metadata.st_mode) or getattr(metadata, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400):
            raise ConfigError("Shared resource store rejects redirected filesystem paths")


def accounting_path() -> Path:
    raw_root = os.environ.get("AI_CONTROL_ROOT")
    if raw_root:
        configured = Path(raw_root).expanduser()
        if not configured.is_absolute():
            raise ConfigError("Shared resource root must be absolute")
        _assert_plain(configured)
    root = Path(control_root())
    if not root.is_absolute():
        raise ConfigError("Shared resource root must be absolute")
    path = root / "runtime" / "resource-accounting.json"
    _assert_plain(path)
    _assert_plain(root / "locks" / "global-resource-accounts.lock")
    return path


@contextmanager
def _shared_lock():
    path = Path(control_root()) / "locks" / "global-resource-accounts.lock"
    _assert_plain(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    _assert_plain(path)
    # Station's named locks are deliberately project-local. Reuse only the
    # OS-lock primitive, with this explicitly controller-global path.
    with _file_writer_lock(path, "resource-accounts", 15):
        yield path


def _settings(config: dict[str, Any] | None) -> dict[str, int]:
    policy = (config or {}).get("global_accounting", {})
    if not isinstance(policy, dict):
        raise ConfigError("Invalid global resource accounting policy")
    defaults = {"max_inflight_per_account": 2, "reservation_grace_seconds": 90,
                "max_events": 6000, "receipt_retention_days": 30, "max_receipts": 10000}
    ranges = {"max_inflight_per_account": (1, 64), "reservation_grace_seconds": (0, 600),
              "max_events": (100, 100000), "receipt_retention_days": (1, 365),
              "max_receipts": (100, 100000)}
    result = {}
    for key, default in defaults.items():
        value = policy.get(key, default)
        lo, hi = ranges[key]
        if type(value) is not int or not lo <= value <= hi:
            raise ConfigError(f"Invalid global resource policy {key}")
        result[key] = value
    return result


def account_key(selected: dict[str, Any]) -> str:
    pool = _tag(selected.get("pool"), "pool").lower()
    if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,79}", pool):
        raise ConfigError("Invalid resource pool identifier")
    family = str(selected.get("provider_family") or pool).lower()
    if pool.startswith("openai_") or family == "openai" or selected.get("agent") == "codex":
        logical = _tag(selected.get("account_pool_id"), "account pool")
        binding = _tag(selected.get("account_binding_id"), "account binding")
        if logical not in {"personal", "enterprise", "enterprise_standard"} or pool != f"openai_{logical}":
            raise ConfigError("Codex resource requires its exact configured account pool")
        # The binding is part of the bucket, but its raw ID is not persisted.
        return pool + ":" + _hash("codex-workspace:" + binding)
    return pool + ":" + _hash("configured-provider-pool:" + pool)


def _packet_key(packet_id: str, project: str) -> tuple[str, str]:
    if not isinstance(packet_id, str) or not packet_id.strip() or len(packet_id) > 256:
        raise ConfigError("Resource reservation needs a packet identifier")
    if not isinstance(project, str) or not project.strip() or len(project) > 128:
        raise ConfigError("Resource reservation needs a project identifier")
    owner = _hash("project:" + project.strip().casefold())
    return _hash(owner + ":packet:" + packet_id), owner


def _empty() -> dict[str, Any]:
    return {"version": SCHEMA_VERSION, "estimation_basis": ESTIMATION_BASIS,
            "events": [], "reservations": {}, "receipts": {}}


def _load(path: Path) -> dict[str, Any]:
    if not path.exists():
        return _empty()
    if path.stat().st_size > 64 * 1024 * 1024:
        raise ConfigError("Shared resource store exceeds its bounded size")
    try:
        data = load_json(path)
    except (OSError, ValueError, ConfigError) as exc:
        raise ConfigError("Shared resource accounting is unreadable; refusing to reset it") from exc
    if data.get("version") != SCHEMA_VERSION or not isinstance(data.get("events"), list) or not isinstance(data.get("reservations"), dict) or not isinstance(data.get("receipts"), dict) or set(data) - {"version", "estimation_basis", "events", "reservations", "receipts"}:
        raise ConfigError("Shared resource accounting has an invalid schema; refusing to reset it")
    if any(len(data[field]) > 100000 for field in ("events", "reservations", "receipts")):
        raise ConfigError("Shared resource accounting exceeds bounded metadata counts")
    for key, reservation in data["reservations"].items():
        if not _HASH.fullmatch(key) or not isinstance(reservation, dict) or not _LEASE.fullmatch(str(reservation.get("reservation_id", ""))) or not _HASH.fullmatch(str(reservation.get("owner_project", ""))) or type(reservation.get("owner_pid")) is not int or parse_timestamp(reservation.get("expires_at")) is None or parse_timestamp(reservation.get("created_at")) is None:
            raise ConfigError("Shared resource reservation metadata is invalid")
        if not _ACCOUNT.fullmatch(str(reservation.get("account_key", ""))):
            raise ConfigError("Shared resource account key is invalid")
        for field in ("pool", "profile", "model", "agent"):
            _tag(reservation.get(field), field, optional=field != "pool")
        _positive(reservation.get("estimated_work_units"), "estimated work units")
    for event in data["events"]:
        if not isinstance(event, dict) or parse_timestamp(event.get("timestamp")) is None:
            raise ConfigError("Shared resource execution metadata is invalid")
        if not _ACCOUNT.fullmatch(str(event.get("account_key", ""))) or not _HASH.fullmatch(str(event.get("packet_key", ""))) or not _HASH.fullmatch(str(event.get("owner_project", ""))) or event.get("verification_status") not in _OUTCOMES or type(event.get("exit_code")) is not int:
            raise ConfigError("Shared resource execution identity or outcome is invalid")
        for field in ("pool", "profile", "model", "agent"):
            _tag(event.get(field), field, optional=field != "pool")
        _positive(event.get("estimated_work_units"), "estimated work units")
        _positive(event.get("duration_seconds"), "duration", zero=True)
        if not isinstance(event.get("observed_tokens"), dict) or observed_tokens(event["observed_tokens"]) != event["observed_tokens"]:
            raise ConfigError("Shared observed token metadata is invalid")
    for key, receipt in data["receipts"].items():
        if not _HASH.fullmatch(key) or not isinstance(receipt, dict) or parse_timestamp(receipt.get("timestamp")) is None or not _ACCOUNT.fullmatch(str(receipt.get("account_key", ""))):
            raise ConfigError("Shared resource receipt metadata is invalid")
    return data


def _active(data: dict[str, Any], now: datetime) -> dict[str, dict[str, Any]]:
    return {key: item for key, item in data["reservations"].items()
            if parse_timestamp(item["expires_at"]) > now}


def _weights(selected: dict[str, Any], config: dict[str, Any] | None) -> float:
    weights = (config or {}).get("cost_units", {"economical": 1, "standard": 2, "heavy": 4, "expensive": 8})
    if not isinstance(weights, dict):
        raise ConfigError("Invalid relative resource work weights")
    return _positive(weights.get(str(selected.get("cost_class") or "standard"), 2), "estimated work units")


def load_global_snapshot(*, config: dict[str, Any] | None = None) -> dict[str, Any]:
    """Read-only snapshot: absent store is empty; malformed store fails closed."""
    settings = _settings(config)
    path = accounting_path()
    if path.exists():
        # Windows replace() may be denied while a reader holds the destination
        # open. Readers and writers therefore share the same OS lock.
        with _shared_lock():
            data = _load(path)
    else:
        data = _empty()  # No accounting or lock file is created by an empty read.
    active = _active(data, _now())
    inflight: dict[str, dict[str, float]] = {}
    for item in active.values():
        bucket = inflight.setdefault(item["account_key"], {"count": 0, "estimated_work_units": 0.0})
        bucket["count"] += 1
        bucket["estimated_work_units"] += float(item["estimated_work_units"])
    outcomes: dict[str, dict[str, int]] = {}
    durations: dict[str, dict[str, float]] = {}
    for event in data["events"]:
        resource = event["account_key"]
        status = event.get("verification_status", "unknown")
        counts = outcomes.setdefault(resource, {name: 0 for name in ("verified", "response_ready", "failed", "unknown_effect", "unknown")})
        counts[status if status in counts else "unknown"] += 1
        measured = durations.setdefault(resource, {"executions": 0, "total_seconds": 0.0})
        measured["executions"] += 1
        measured["total_seconds"] += float(event.get("duration_seconds", 0))
    return {"version": SCHEMA_VERSION, "events": data["events"],
            "in_flight": inflight, "active_reservations": len(active),
            "max_inflight_per_account": settings["max_inflight_per_account"],
            "estimation_basis": ESTIMATION_BASIS, "source": "shared-provider-account-ledger",
            "verification_outcome_counts": outcomes, "measured_durations": durations,
            "quality_benchmark": "pending; execution receipts do not certify model quality"}


def _save(path: Path, data: dict[str, Any]) -> None:
    # A short antivirus/indexer handle can also deny replace on Windows. Retry
    # only this OS error, within the still-held transaction lock; never reset.
    deadline = time.monotonic() + 0.3
    while True:
        try:
            save_json(path, data)
            return
        except PermissionError:
            if time.monotonic() >= deadline:
                raise
            time.sleep(min(0.02, max(0, deadline - time.monotonic())))


def acquire_reservation(*, packet_id: str, project: str, selected: dict[str, Any],
                        timeout_seconds: int | float = 1200,
                        config: dict[str, Any] | None = None) -> dict[str, Any]:
    settings = _settings(config)
    disabled = {str(value).lower() for value in (config or {}).get("disabled_agents", [])}
    if str(selected.get("agent") or "").lower() in disabled or selected.get("eligible") is False:
        raise ConfigError("Selected resource is disabled or ineligible")
    key, owner = _packet_key(packet_id, project)
    resource = account_key(selected)
    timeout = _positive(timeout_seconds, "reservation timeout")
    if timeout > 86400:
        raise ConfigError("Resource reservation timeout exceeds one day")
    path = accounting_path()
    with _shared_lock():
        _assert_plain(path)
        data = _load(path)
        now = _now()
        data["reservations"] = _active(data, now)
        if key in data["receipts"]:
            raise ConfigError("This packet already has recorded resource execution; refusing replay")
        existing = data["reservations"].get(key)
        if existing:
            if existing["owner_pid"] != os.getpid() or existing["owner_project"] != owner or existing["account_key"] != resource or existing.get("model") != str(selected.get("model") or "") or existing.get("profile") != str(selected.get("profile") or ""):
                raise ConfigError("Resource packet reservation already belongs to another execution")
            return {"reservation_id": existing["reservation_id"], "account_key": resource, "expires_at": existing["expires_at"], "idempotent": True}
        count = sum(item["account_key"] == resource for item in data["reservations"].values())
        if count >= settings["max_inflight_per_account"]:
            raise ConfigError("Selected provider/account has reached its local in-flight limit; nothing was executed")
        lease = uuid.uuid4().hex
        expires = now + timedelta(seconds=timeout + settings["reservation_grace_seconds"])
        data["reservations"][key] = {
            "reservation_id": lease, "owner_project": owner, "owner_pid": os.getpid(),
            "account_key": resource, "pool": _tag(selected.get("pool"), "pool"),
            "profile": _tag(selected.get("profile"), "profile", optional=True),
            "model": _tag(selected.get("model"), "model", optional=True),
            "agent": _tag(selected.get("agent"), "agent", optional=True),
            "estimated_work_units": _weights(selected, config),
            "created_at": now.isoformat(), "expires_at": expires.isoformat(),
        }
        _save(path, data)
        return {"reservation_id": lease, "account_key": resource, "expires_at": expires.isoformat(), "idempotent": False}


def release_reservation(*, packet_id: str, project: str, reservation_id: str,
                        reason: str = "finished") -> bool:
    del reason  # Reasons might contain context; none is retained globally.
    key, owner = _packet_key(packet_id, project)
    if not isinstance(reservation_id, str) or not _LEASE.fullmatch(reservation_id):
        raise ConfigError("Invalid resource reservation identifier")
    path = accounting_path()
    with _shared_lock():
        _assert_plain(path)
        data = _load(path)
        item = data["reservations"].get(key)
        if item is None:
            return False
        if item["reservation_id"] != reservation_id or item["owner_project"] != owner or item["owner_pid"] != os.getpid():
            raise ConfigError("Resource release does not own this reservation")
        del data["reservations"][key]
        _save(path, data)
        return True


def observed_tokens(metadata: Any) -> dict[str, int | float]:
    """Only explicit token fields from a provider usage envelope are retained."""
    if not isinstance(metadata, dict):
        return {}
    envelope = metadata.get("tokens", metadata)
    if not isinstance(envelope, dict):
        return {}
    result = {}
    for key, canonical in _TOKEN_KEYS.items():
        value = envelope.get(key)
        if type(value) in (int, float) and math.isfinite(value) and 0 <= value <= 1e12:
            # Conflicting synonymous counters are uncertain, not summed.
            if canonical in result and result[canonical] != value:
                return {}
            result[canonical] = value
    return result


def record_global_execution(*, packet_id: str, project: str, selected: dict[str, Any],
                            event: dict[str, Any], config: dict[str, Any] | None = None) -> bool:
    """Commit one metadata receipt and close its lease in one locked transaction."""
    key, owner = _packet_key(packet_id, project)
    settings = _settings(config)
    resource = account_key(selected)
    lease = selected.get("resource_reservation_id")
    path = accounting_path()
    with _shared_lock():
        _assert_plain(path)
        data = _load(path)
        receipt = data["receipts"].get(key)
        if receipt:
            if receipt.get("account_key") != resource:
                raise ConfigError("Resource accounting packet was already recorded for another account")
            return False
        reservation = data["reservations"].get(key)
        if reservation and not lease:
            raise ConfigError("Resource accounting is missing its active reservation identifier")
        if lease:
            if not reservation or reservation["reservation_id"] != lease or reservation["owner_project"] != owner or reservation["owner_pid"] != os.getpid() or reservation["account_key"] != resource:
                raise ConfigError("Resource accounting does not own the selected reservation")
        now = _now()
        cutoff = now - timedelta(days=settings["receipt_retention_days"])
        data["receipts"] = {k: item for k, item in data["receipts"].items() if parse_timestamp(item["timestamp"]) >= cutoff}
        if len(data["receipts"]) >= settings["max_receipts"]:
            raise ConfigError("Shared execution receipts are full; refusing to discard unexpired deduplication evidence")
        exit_code = event.get("exit_code")
        if type(exit_code) is not int:
            raise ConfigError("Invalid resource execution result")
        status = event.get("verification_status", "unknown")
        if status not in _OUTCOMES:
            raise ConfigError("Invalid independent resource verification status")
        recorded = {
            "timestamp": now.isoformat(), "packet_key": key, "owner_project": owner,
            "account_key": resource, "pool": _tag(selected.get("pool"), "pool"),
            "profile": _tag(selected.get("profile"), "profile", optional=True),
            "model": _tag(selected.get("model"), "model", optional=True),
            "agent": _tag(selected.get("agent"), "agent", optional=True),
            "estimated_work_units": _weights(selected, config),
            "estimation_basis": ESTIMATION_BASIS, "exit_code": exit_code,
            "verification_status": status,
            "duration_seconds": round(_positive(event.get("duration_seconds", 0), "duration", zero=True), 3),
            "observed_tokens": observed_tokens(event.get("usage_metadata")),
        }
        data["events"].append(recorded)
        data["events"] = data["events"][-settings["max_events"]:]
        data["receipts"][key] = {"timestamp": now.isoformat(), "account_key": resource}
        if reservation:
            del data["reservations"][key]
        _save(path, data)
        return True
