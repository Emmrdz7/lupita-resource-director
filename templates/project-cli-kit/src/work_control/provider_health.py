"""Temporary operational exclusions from confirmed provider errors; never retries."""
from __future__ import annotations

import copy
import hashlib
import json
import math
import os
import re
import tempfile
import time
from pathlib import Path

from .config import ConfigError, control_root
from .locks import ProjectLockError, project_writer_lock
from .guard_state import database, shared_root

COOLDOWN_SECONDS = 900
_MAX_STATE_BYTES = 128 * 1024
_FIELDS = {"agent", "pool", "model", "packet_id", "observed_at", "expires_at", "reason", "execution_uncertain"}
_IDENTIFIER = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,159}")
_SUSPENDED_MESSAGE = "This service has been disabled in this account for violation of Terms of Service. Please submit an appeal to continue using this product."


def _clock(now):
    value = time.time() if now is None else now
    if type(value) not in (int, float) or not 0 <= value <= 4102444800 or not math.isfinite(value):
        raise ConfigError("Invalid provider-health timestamp")
    return float(value)


def _identifier(value):
    if not isinstance(value, str) or not _IDENTIFIER.fullmatch(value):
        raise ConfigError("Invalid provider-health identifier")
    return value


def _key(row):
    return row.get("agent"), row.get("pool"), row.get("model")


def _path(root=None):
    return shared_root(root) / "runtime" / "provider-health.json"


def _read(now, root=None):
    path = _path(root)
    try:
        with path.open("rb") as handle:
            raw = handle.read(_MAX_STATE_BYTES + 1)
        if len(raw) > _MAX_STATE_BYTES:
            raise ConfigError("Provider-health state exceeds its size limit")
        state = json.loads(raw.decode("utf-8"))
    except FileNotFoundError:
        return {"schema": 1, "cooldowns": []}
    except (OSError, UnicodeError, ValueError, RecursionError):
        raise ConfigError("Provider-health state cannot be read safely") from None
    if (not isinstance(state, dict) or set(state) != {"schema", "cooldowns"}
            or type(state["schema"]) is not int or state["schema"] != 1
            or not isinstance(state["cooldowns"], list) or len(state["cooldowns"]) > 128):
        raise ConfigError("Invalid provider-health state")
    seen, packets = set(), set()
    for row in state["cooldowns"]:
        if not isinstance(row, dict) or set(row) != _FIELDS:
            raise ConfigError("Invalid provider-health cooldown")
        for field in ("pool", "model", "packet_id"):
            _identifier(row[field])
        observed, expires = _clock(row["observed_at"]), _clock(row["expires_at"])
        if (row["agent"] != "agy" or row["reason"] != "capacity_unavailable"
                or row["execution_uncertain"] is not True or observed > now
                or expires != observed + COOLDOWN_SECONDS
                or _key(row) in seen or row["packet_id"] in packets):
            raise ConfigError("Invalid or future-dated provider-health cooldown")
        seen.add(_key(row))
        packets.add(row["packet_id"])
    return state


def _write(state, root=None):
    path = _path(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent,
                                         prefix=path.name + ".", suffix=".tmp", delete=False) as handle:
            temporary = Path(handle.name)
            json.dump(state, handle, ensure_ascii=False)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def _capacity_error(selected, exit_code, stdout, stderr):
    if (type(exit_code) is not int or exit_code == 0 or not isinstance(selected, dict)
            or selected.get("agent") != "agy" or not isinstance(stdout, str)
            or not isinstance(stderr, str) or len(stdout) > 128 * 1024 or len(stderr) > 16 * 1024):
        return False
    try:
        response = json.loads(stdout)
        lines = [line[len("AGY_ERROR: "):] for line in stderr.splitlines() if line.startswith("AGY_ERROR: ")]
        if len(lines) != 1:
            return False
        error = json.loads(lines[0])
    except (ValueError, RecursionError):
        return False
    phrase = f"No capacity available for model {selected.get('model')} on the server"
    return (isinstance(response, dict) and response.get("status") == "ERROR"
            and isinstance(error, dict) and error.get("status") == "UNAVAILABLE"
            and type(error.get("error_code")) is int and error["error_code"] == 503
            and error.get("short_error") in (phrase, "UNAVAILABLE (code 503): " + phrase))


def account_key(selected):
    """Do not persist email/identity; unknown AGY bindings share a conservative scope."""
    identity = selected.get("provider_account_id") or selected.get("account_binding_id")
    if not isinstance(identity, str) or not identity.strip():
        return "unverified-shared"
    return hashlib.sha256(identity.strip().encode("utf-8")).hexdigest()


def _suspension_error(selected, exit_code, stdout, stderr):
    # This parser is only for raw process stdout/stderr, never tool results or chat text.
    if (type(exit_code) is not int or exit_code == 0 or not isinstance(selected, dict)
            or selected.get("agent") != "agy" or not isinstance(stdout, str)
            or not isinstance(stderr, str) or len(stdout) > 128 * 1024 or len(stderr) > 16 * 1024):
        return False
    try:
        response = json.loads(stdout)
        lines = [line[len("AGY_ERROR: "):] for line in stderr.splitlines() if line.startswith("AGY_ERROR: ")]
        if len(lines) != 1:
            return False
        error = json.loads(lines[0])
    except (ValueError, RecursionError):
        return False
    return (isinstance(response, dict) and response.get("status") == "ERROR"
            and response.get("error") == _SUSPENDED_MESSAGE
            and isinstance(error, dict) and error.get("status") == "PERMISSION_DENIED"
            and type(error.get("error_code")) is int and error["error_code"] == 403
            and error.get("retryable") is False
            and error.get("short_error") in (_SUSPENDED_MESSAGE, "PERMISSION_DENIED (code 403): " + _SUSPENDED_MESSAGE))


def active_suspension(selected, *, root=None):
    if not isinstance(selected, dict) or selected.get("agent") != "agy":
        return None
    key = account_key(selected)
    with database(root) as conn:
        if conn is None:
            return None
        rows = conn.execute("SELECT * FROM suspensions WHERE agent=?", ("agy",)).fetchall()
        for row in rows:
            if row["account_key"] == key or "unverified-shared" in (key, row["account_key"]):
                return {**dict(row), "execution_uncertain": True, "expires_at": None}
    return None


def require_available(selected, *, root=None, now=None):
    suspension = active_suspension(selected, root=root)
    if suspension:
        raise ConfigError("AGY: cuenta suspendida por el proveedor; llamadas detenidas en todas las CLI. Sin reintento ni cambio automático de cuenta.")
    if active_incident(selected, root=root):
        raise ConfigError("AGY: un rechazo del conector requiere revisión; llamadas detenidas en todas las CLI. Evidencia conservada, sin reintento ni cambio de cuenta.")
    if isinstance(selected, dict) and selected.get("agent") == "agy" and active_cooldown(selected, now=now, root=root):
        raise ConfigError("AGY: modelo temporalmente excluido por falta de capacidad; Jev debe elegir otro recurso")


def observe_agy_failure(selected, exit_code, stdout, stderr, packet_id, now=None, *, root=None) -> dict | None:
    """Record only corroborated native process errors; never parse arbitrary tool output."""
    if _suspension_error(selected, exit_code, stdout, stderr):
        stamp = _clock(now)
        key = account_key(selected)
        row = {"agent": "agy", "account_key": key, "packet_id": _identifier(packet_id),
               "observed_at": stamp, "reason": "account_suspended",
               "evidence_sha256": hashlib.sha256((stdout + "\n" + stderr).encode("utf-8")).hexdigest()}
        with database(root, write=True) as conn:
            conn.execute("INSERT OR IGNORE INTO suspensions VALUES(?,?,?,?,?,?)",
                         tuple(row[k] for k in ("agent", "account_key", "packet_id", "observed_at", "reason", "evidence_sha256")))
        return active_suspension(selected, root=root)
    if not _capacity_error(selected, exit_code, stdout, stderr):
        return None
    stamp = _clock(now)
    row = {"agent": "agy", "pool": _identifier(selected.get("pool")),
           "model": _identifier(selected.get("model")), "packet_id": _identifier(packet_id),
           "observed_at": stamp, "expires_at": _clock(stamp + COOLDOWN_SECONDS),
           "reason": "capacity_unavailable", "execution_uncertain": True}
    try:
        with project_writer_lock("provider-health"):
            state = _read(stamp, root)
            for existing in state["cooldowns"]:
                if existing["packet_id"] == row["packet_id"]:
                    if _key(existing) != _key(row):
                        raise ConfigError("Provider-health packet identity conflicts with its model")
                    return dict(existing)
            state["cooldowns"] = [entry for entry in state["cooldowns"] if _key(entry) != _key(row)]
            if len(state["cooldowns"]) >= 128:
                raise ConfigError("Provider-health state has too many model entries")
            state["cooldowns"].append(row)
            _write(state, root)
    except (ProjectLockError, OSError):
        raise ConfigError("Provider-health cooldown could not be persisted") from None
    return row


def active_cooldown(selected, now=None, *, root=None) -> dict | None:
    stamp = _clock(now)
    for row in _read(stamp, root)["cooldowns"]:
        if _key(row) == _key(selected) and row["expires_at"] > stamp:
            return dict(row)
    return None


def observe_acp_failure(selected, error, packet_id, now=None, *, root=None):
    """Classify only structured errors on the owned AGY RPC response channel.

    Tool results, model messages, arbitrary exception strings and unknown RPC
    envelopes never become provider suspensions. Unknown failures still retain
    the caller's durable workflow hold and are never automatically retried.
    """
    if (getattr(error, 'provider', None) != 'agy'
            or getattr(error, 'source', None) != 'authenticated-acp-jsonrpc-error'
            or getattr(error, 'method', None) not in {'session/prompt', 'session/new', 'session/load', 'session/set_model'}):
        return None
    envelope = getattr(error, 'error', None)
    if (not isinstance(envelope, dict) or type(envelope.get('code')) is not int
            or not isinstance(selected, dict) or selected.get('agent') != 'agy'):
        return None
    data = envelope.get('data')
    native = data.get('providerError') if isinstance(data, dict) else None
    # This deliberately reuses the corroborated native schema, not free-form
    # substring matching of an unverified ACP message or tool response.
    if isinstance(native, dict):
        stdout = json.dumps({'status': 'ERROR', 'error': native.get('message')})
        stderr = 'AGY_ERROR: ' + json.dumps({
            'status': native.get('status'), 'error_code': native.get('code'),
            'retryable': native.get('retryable'), 'short_error': native.get('message')})
        classified = observe_agy_failure(selected, 3, stdout, stderr, packet_id, now, root=root)
        if classified:
            return classified
    # The provider's actual rejection format can change. Preserve an opaque
    # connector hold rather than infer "ToS", silently retry or rotate accounts.
    row = {'agent': 'agy', 'account_key': account_key(selected), 'packet_id': _identifier(packet_id),
           'observed_at': _clock(now), 'reason': 'provider_rpc_requires_review',
           'evidence_sha256': hashlib.sha256(json.dumps(envelope, sort_keys=True).encode()).hexdigest()}
    with database(root, write=True) as conn:
        conn.execute('INSERT OR IGNORE INTO provider_incidents VALUES(?,?,?,?,?,?)',
                     tuple(row[key] for key in ('agent', 'account_key', 'packet_id', 'observed_at', 'reason', 'evidence_sha256')))
    return active_incident(selected, root=root)


def active_incident(selected, *, root=None):
    if not isinstance(selected, dict) or selected.get('agent') != 'agy':
        return None
    key = account_key(selected)
    with database(root) as conn:
        if conn is None or not conn.execute("SELECT 1 FROM sqlite_master WHERE name='provider_incidents' AND type='table'").fetchone():
            return None
        for row in conn.execute("SELECT * FROM provider_incidents WHERE agent='agy'"):
            if row['account_key'] == key or 'unverified-shared' in (key, row['account_key']):
                return {**dict(row), 'execution_uncertain': True, 'expires_at': None}
    return None


def apply_cooldowns(routing, now=None, *, root=None) -> dict:
    stamp = _clock(now)
    active = {_key(row) for row in _read(stamp, root)["cooldowns"] if row["expires_at"] > stamp}
    result = copy.deepcopy(routing)
    for profile in result.get("profiles", {}).values():
        if isinstance(profile, dict):
            if active_suspension(profile, root=root):
                profile.update(enabled=False, provider_status="account_suspended")
            elif active_incident(profile, root=root):
                profile.update(enabled=False, provider_status="provider_rpc_requires_review")
            elif _key(profile) in active:
                profile["enabled"] = False
    return result
