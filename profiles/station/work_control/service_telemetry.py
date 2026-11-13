"""Private metadata-only timeline shared by every project CLI layer.

The journal deliberately excludes task text, answers, paths, identities and
credentials.  Provider receipts and acceptance evidence remain authoritative;
this database only joins operational events by a bounded correlation token.
"""
from __future__ import annotations

from contextlib import closing
from datetime import datetime, timezone
import hashlib
import json
import math
import os
from pathlib import Path
import re
import sqlite3
import sys
from typing import Any


LAYERS = frozenset({
    "cli", "pool", "bridge", "jev", "programmatic", "worker",
    "obsidian", "frontdoor", "verification",
})
_TEXT_FIELDS = frozenset({
    "request_id", "decision_id", "job_id", "delivery_id", "task_sha256",
    "advisor", "pool", "account_pool", "profile", "shadow_profile", "agent",
    "model", "effort", "status", "phase", "category", "operation",
    "verification", "source", "mode", "reason_code", "authority", "project",
})
_NUMBER_FIELDS = frozenset({
    "exit_code", "duration_ms", "input_tokens", "output_tokens", "cost_usd",
    "remaining_percent", "candidate_count", "response_count", "send_count",
    "attempt_count", "pending_count", "delivered_count", "blocked_count",
})
_BOOL_FIELDS = frozenset({
    "available", "stale", "matches_shadow", "confirmed", "recorded",
    "from_cache", "refresh_scheduled",
})
_TOKEN = re.compile(r"^[A-Za-z0-9_.:@-]{1,128}$")


def safe_token(value: object) -> str:
    text = str(value)
    if _TOKEN.fullmatch(text):
        return text
    return "sha256-" + hashlib.sha256(text.encode("utf-8", errors="replace")).hexdigest()[:20]


def active_correlation(fallback: str | None = None) -> str | None:
    value = (os.environ.get("AI_CONTROL_REQUEST_ID")
             or os.environ.get("AI_CONTROL_QUEUE_JOB_ID") or fallback)
    return safe_token(value) if value else None


def _root(root: Path | None = None) -> Path | None:
    raw = str(root) if root is not None else os.environ.get("AI_CONTROL_PROJECT_AUDIT_ROOT", "")
    if raw:
        candidate = Path(raw).absolute()
    else:
        try:
            from .config import config_dir
            candidate = config_dir().parent / "runtime" / "telemetry"
        except Exception:
            return None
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
            if (type(value) not in (int, float) or not math.isfinite(value)
                    or value < 0 and key != "exit_code"):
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
    connection = sqlite3.connect(path, timeout=5)
    try:
        connection.execute("PRAGMA journal_mode=WAL")
        connection.execute("PRAGMA synchronous=FULL")
        connection.execute("CREATE TABLE IF NOT EXISTS events ("
                           "seq INTEGER PRIMARY KEY AUTOINCREMENT, observed_at TEXT NOT NULL, "
                           "layer TEXT NOT NULL, event TEXT NOT NULL, correlation_id TEXT, "
                           "details TEXT NOT NULL)")
        connection.execute("CREATE INDEX IF NOT EXISTS events_by_correlation "
                           "ON events(correlation_id, seq)")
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
    path = target / "service-events.sqlite"
    with closing(_connect(path)):
        pass
    return path


def write_event(layer: str, event: str, *, correlation_id: str | None = None,
                root: Path | None = None, **fields: Any) -> int | None:
    target = _root(root)
    if target is None:
        return None
    if layer not in LAYERS or not _TOKEN.fullmatch(event):
        raise ValueError("invalid_telemetry_event")
    if correlation_id is not None and not _TOKEN.fullmatch(correlation_id):
        raise ValueError("invalid_telemetry_correlation")
    details = json.dumps(_metadata(fields), ensure_ascii=True, sort_keys=True,
                         separators=(",", ":"))
    stamp = datetime.now(timezone.utc).isoformat(timespec="milliseconds")
    with closing(_connect(target / "service-events.sqlite")) as database, database:
        cursor = database.execute(
            "INSERT INTO events(observed_at,layer,event,correlation_id,details) VALUES(?,?,?,?,?)",
            (stamp, layer, event, correlation_id, details),
        )
        return int(cursor.lastrowid)


def record(layer: str, event: str, *, correlation_id: str | None = None,
           root: Path | None = None, **fields: Any) -> bool:
    """Do not fail the user's task when its secondary journal is unavailable."""
    try:
        return write_event(layer, event, correlation_id=correlation_id,
                           root=root, **fields) is not None
    except (OSError, sqlite3.Error, ValueError):
        print("CLI LOG ERROR: no se guardo un evento operativo.", file=sys.stderr)
        return False


def recent(*, limit: int = 20, layer: str | None = None,
           correlation_id: str | None = None, root: Path | None = None) -> list[dict[str, Any]]:
    target = _root(root)
    if target is None:
        return []
    if layer is not None and layer not in LAYERS:
        raise ValueError("invalid_telemetry_layer")
    if correlation_id is not None and not _TOKEN.fullmatch(correlation_id):
        raise ValueError("invalid_telemetry_correlation")
    path = target / "service-events.sqlite"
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
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True,
                                 timeout=5)) as database:
        rows = database.execute(sql, (*parameters, max(1, min(int(limit), 100)))).fetchall()
    return [{"seq": row[0], "at": row[1], "layer": row[2], "event": row[3],
             "correlation_id": row[4], "details": json.loads(row[5])} for row in rows]
