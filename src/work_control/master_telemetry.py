"""Private, metadata-only event journal for LupItA Master.

One SQLite database provides an ordered unified timeline and layer-specific
queries. Existing provider receipts remain the source of truth for delivery,
quota and verification; this journal never stores prompts, answers or secrets.
"""
from __future__ import annotations

import json
import hashlib
import math
import os
import re
import sqlite3
import sys
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


LAYERS = frozenset({"master", "pool", "bridge", "jev", "obsidian", "programmatic", "worker", "queue", "remote"})
_TEXT_FIELDS = frozenset({
    "request_id", "decision_id", "job_id", "delivery_id", "task_sha256", "advisor", "pool",
    "account_pool", "profile", "shadow_profile", "agent", "model", "effort",
    "status", "phase", "category", "operation", "document", "verification",
    "source", "mode", "reason_code", "window_kind", "authority",
})
_NUMBER_FIELDS = frozenset({
    "exit_code", "duration_ms", "input_tokens", "output_tokens", "cost_usd",
    "remaining_percent", "window_minutes", "reset_at_epoch", "candidate_count",
    "response_count", "send_count", "attempt_count", "courier_calls",
})
_BOOL_FIELDS = frozenset({"available", "stale", "matches_shadow", "confirmed", "recorded"})
_TOKEN = re.compile(r"^[A-Za-z0-9_.:@-]{1,128}$")


def _root(root: Path | None = None) -> Path | None:
    raw = str(root) if root is not None else os.environ.get("AI_CONTROL_MASTER_AUDIT_ROOT", "")
    if not raw:
        return None
    candidate = Path(raw).absolute()
    for part in (candidate, *candidate.parents):
        if part.exists() and (part.is_symlink() or getattr(part, "is_junction", lambda: False)()):
            raise ValueError("unsafe_telemetry_root")
    return candidate


def _metadata(fields: dict[str, Any]) -> dict[str, Any]:
    safe: dict[str, Any] = {}
    for key, value in fields.items():
        if value is None:
            continue
        if key in _TEXT_FIELDS:
            if not isinstance(value, str) or not _TOKEN.fullmatch(value):
                raise ValueError("invalid_telemetry_text")
        elif key in _NUMBER_FIELDS:
            if type(value) not in (int, float) or not math.isfinite(value) or value < 0 and key != "exit_code":
                raise ValueError("invalid_telemetry_number")
        elif key in _BOOL_FIELDS:
            if type(value) is not bool:
                raise ValueError("invalid_telemetry_bool")
        else:
            raise ValueError("unapproved_telemetry_field")
        safe[key] = value
    return safe


def _connect(path: Path) -> sqlite3.Connection:
    if path.exists() and (path.is_symlink() or getattr(path, "is_junction", lambda: False)()):
        raise ValueError("unsafe_telemetry_database")
    path.parent.mkdir(parents=True, exist_ok=True)
    fresh = not path.exists()
    connection = sqlite3.connect(path, timeout=5)
    try:
        if fresh:
            connection.execute("PRAGMA journal_mode=WAL")
        connection.execute("PRAGMA synchronous=FULL")
        if fresh:
            connection.execute("CREATE TABLE IF NOT EXISTS events ("
                               "seq INTEGER PRIMARY KEY AUTOINCREMENT, observed_at TEXT NOT NULL, "
                               "layer TEXT NOT NULL, event TEXT NOT NULL, correlation_id TEXT, "
                               "details TEXT NOT NULL)")
            connection.execute("CREATE INDEX IF NOT EXISTS events_by_correlation ON events(correlation_id, seq)")
            connection.execute("CREATE INDEX IF NOT EXISTS events_by_layer ON events(layer, seq)")
        connection.commit()
        return connection
    except Exception:
        connection.close()
        raise


def initialize(root: Path | None = None) -> Path | None:
    target = _root(root)
    if target is None:
        return None
    path = target / "master-events.sqlite"
    with closing(_connect(path)):
        pass
    return path


def write_event(layer: str, event: str, *, correlation_id: str | None = None,
                root: Path | None = None, **fields: Any) -> int | None:
    """Commit one event, or return None when Master telemetry is not enabled."""
    target = _root(root)
    if target is None:
        return None
    if layer not in LAYERS or not _TOKEN.fullmatch(event):
        raise ValueError("invalid_telemetry_event")
    if correlation_id is not None and not _TOKEN.fullmatch(correlation_id):
        raise ValueError("invalid_telemetry_correlation")
    details = json.dumps(_metadata(fields), ensure_ascii=True, sort_keys=True, separators=(",", ":"))
    stamp = datetime.now(timezone.utc).isoformat(timespec="milliseconds")
    with closing(_connect(target / "master-events.sqlite")) as db, db:
        cursor = db.execute("INSERT INTO events(observed_at,layer,event,correlation_id,details) "
                            "VALUES(?,?,?,?,?)", (stamp, layer, event, correlation_id, details))
        return int(cursor.lastrowid)


def record(layer: str, event: str, *, correlation_id: str | None = None,
           root: Path | None = None, **fields: Any) -> bool:
    """Keep the user's task running if logging fails, with an explicit warning."""
    try:
        return write_event(layer, event, correlation_id=correlation_id, root=root, **fields) is not None
    except (OSError, sqlite3.Error, ValueError):
        print("MASTER LOG ERROR: no se guardó un evento operativo.", file=sys.stderr)
        return False


def _safe_token(value: str) -> str:
    if _TOKEN.fullmatch(value):
        return value
    return "sha256-" + hashlib.sha256(value.encode("utf-8", errors="replace")).hexdigest()[:20]


def active_correlation(fallback: str | None = None) -> str | None:
    value = (os.environ.get("AI_CONTROL_MASTER_REQUEST_ID")
             or os.environ.get("AI_CONTROL_QUEUE_JOB_ID") or fallback)
    return _safe_token(value) if value else None


def _write_many(layer: str, entries: list[tuple[str, dict[str, Any]]], *,
                correlation_id: str | None = None) -> int:
    target = _root()
    if target is None or not entries:
        return 0
    if layer not in LAYERS or correlation_id is not None and not _TOKEN.fullmatch(correlation_id):
        raise ValueError("invalid_telemetry_batch")
    stamp = datetime.now(timezone.utc).isoformat(timespec="milliseconds")
    rows = [(stamp, layer, event, correlation_id,
             json.dumps(_metadata(fields), ensure_ascii=True, sort_keys=True, separators=(",", ":")))
            for event, fields in entries]
    with closing(_connect(target / "master-events.sqlite")) as db, db:
        db.executemany("INSERT INTO events(observed_at,layer,event,correlation_id,details) "
                       "VALUES(?,?,?,?,?)", rows)
    return len(rows)


def recent(*, limit: int = 20, layer: str | None = None,
           correlation_id: str | None = None, root: Path | None = None) -> list[dict[str, Any]]:
    target = _root(root)
    if target is None:
        return []
    if layer is not None and layer not in LAYERS:
        raise ValueError("invalid_telemetry_layer")
    if correlation_id is not None and not _TOKEN.fullmatch(correlation_id):
        raise ValueError("invalid_telemetry_correlation")
    path = target / "master-events.sqlite"
    if not path.is_file():
        return []
    sql = "SELECT seq,observed_at,layer,event,correlation_id,details FROM events"
    conditions: list[str] = []
    parameters: list[Any] = []
    if layer:
        conditions.append("layer=?")
        parameters.append(layer)
    if correlation_id:
        conditions.append("correlation_id=?")
        parameters.append(correlation_id)
    if conditions:
        sql += " WHERE " + " AND ".join(conditions)
    sql += " ORDER BY seq DESC LIMIT ?"
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=5)) as db:
        rows = db.execute(sql, (*parameters, max(1, min(int(limit), 100)))).fetchall()
    return [{"seq": row[0], "at": row[1], "layer": row[2], "event": row[3],
             "correlation_id": row[4], "details": json.loads(row[5])} for row in rows]


def pool_snapshot(usage: dict[str, Any], *, source: str,
                  correlation_id: str | None = None) -> int:
    """Log each observed pool and quota window; do not infer missing quotas."""
    from .policy import usage_effective_status

    entries: list[tuple[str, dict[str, Any]]] = []
    for name, item in usage.get("pools", {}).items():
        if not isinstance(name, str) or not isinstance(item, dict):
            continue
        effective, stale, _ = usage_effective_status(item)
        remaining = item.get("remaining_percent")
        if (type(remaining) not in (int, float) or not math.isfinite(remaining)
                or not 0 <= remaining <= 100):
            remaining = None
        entries.append(("observed", {"pool": _safe_token(name), "status": effective,
                                     "remaining_percent": remaining, "stale": bool(stale),
                                     "source": source}))
        for window in item.get("quota_windows", []):
            if not isinstance(window, dict):
                continue
            minutes, percent = window.get("window_minutes"), window.get("remaining_percent")
            if (type(minutes) not in (int, float) or type(percent) not in (int, float)
                    or not math.isfinite(minutes) or not math.isfinite(percent)
                    or minutes <= 0 or not 0 <= percent <= 100):
                continue
            entries.append(("window_observed", {"pool": _safe_token(name), "window_minutes": minutes,
                                                "remaining_percent": percent,
                                                "window_kind": _safe_token(str(window.get("kind", "unknown"))),
                                                "source": source}))
    try:
        _write_many("pool", entries, correlation_id=correlation_id)
        return sum(event == "observed" for event, _ in entries)
    except (OSError, sqlite3.Error, ValueError):
        print("MASTER LOG ERROR: no se guardó la observación de bolsas.", file=sys.stderr)
        return 0
