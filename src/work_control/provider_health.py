"""Temporary operational exclusions from confirmed provider errors; never retries."""
from __future__ import annotations

import copy
import json
import math
import os
import re
import tempfile
import time
from pathlib import Path

from .config import ConfigError, control_root
from .locks import ProjectLockError, project_writer_lock

COOLDOWN_SECONDS = 900
_MAX_STATE_BYTES = 128 * 1024
_FIELDS = {"agent", "pool", "model", "packet_id", "observed_at", "expires_at", "reason", "execution_uncertain"}
_IDENTIFIER = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,159}")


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


def _path():
    return control_root() / "runtime" / "provider-health.json"


def _read(now):
    path = _path()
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


def _write(state):
    path = _path()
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


def observe_agy_failure(selected, exit_code, stdout, stderr, packet_id, now=None) -> dict | None:
    """Record only corroborated model capacity errors; execution stays uncertain."""
    if not _capacity_error(selected, exit_code, stdout, stderr):
        return None
    stamp = _clock(now)
    row = {"agent": "agy", "pool": _identifier(selected.get("pool")),
           "model": _identifier(selected.get("model")), "packet_id": _identifier(packet_id),
           "observed_at": stamp, "expires_at": _clock(stamp + COOLDOWN_SECONDS),
           "reason": "capacity_unavailable", "execution_uncertain": True}
    try:
        with project_writer_lock("provider-health"):
            state = _read(stamp)
            for existing in state["cooldowns"]:
                if existing["packet_id"] == row["packet_id"]:
                    if _key(existing) != _key(row):
                        raise ConfigError("Provider-health packet identity conflicts with its model")
                    return dict(existing)
            state["cooldowns"] = [entry for entry in state["cooldowns"] if _key(entry) != _key(row)]
            if len(state["cooldowns"]) >= 128:
                raise ConfigError("Provider-health state has too many model entries")
            state["cooldowns"].append(row)
            _write(state)
    except (ProjectLockError, OSError):
        raise ConfigError("Provider-health cooldown could not be persisted") from None
    return row


def active_cooldown(selected, now=None) -> dict | None:
    stamp = _clock(now)
    for row in _read(stamp)["cooldowns"]:
        if _key(row) == _key(selected) and row["expires_at"] > stamp:
            return dict(row)
    return None


def apply_cooldowns(routing, now=None) -> dict:
    stamp = _clock(now)
    active = {_key(row) for row in _read(stamp)["cooldowns"] if row["expires_at"] > stamp}
    result = copy.deepcopy(routing)
    for profile in result.get("profiles", {}).values():
        if isinstance(profile, dict) and _key(profile) in active:
            profile["enabled"] = False
    return result
