"""Local Jev call receipts, separate from delayed provider balances and quotas."""
from contextlib import closing
from datetime import datetime, timezone
import math
from pathlib import Path
import re
import sqlite3

from .config import project_descriptor
PROJECTS = {project_descriptor()["id"], "healthcheck"}
FIELDS = ("input_tokens", "output_tokens", "total_tokens", "cost_usd")
CATEGORIES = {"deadline_exceeded", "credential_missing", "authentication_failed", "rate_limited", "service_http_error",
              "connection_failed", "invalid_response", "unsupported_endpoint", "budget_exhausted", "circuit_open",
              "request_inflight", "controls_unavailable", "verification_failed"}


def safe_usage(value):
    result = {}
    if not isinstance(value, dict):
        return result
    for key in FIELDS:
        number = value.get(key)
        if type(number) not in (int, float) or not math.isfinite(number) or number < 0:
            continue
        if key == "cost_usd":
            if number <= 1e6:
                result[key] = float(number)
        elif number <= 1e9 and float(number).is_integer():
            result[key] = int(number)
    if "total_tokens" not in result and {"input_tokens", "output_tokens"} <= result.keys():
        result["total_tokens"] = result["input_tokens"] + result["output_tokens"]
    return result


def path_for(root):
    return Path(root) / "runtime" / "jev-routing-usage.sqlite"


def _checked_path(root):
    path = path_for(root)
    cursor = Path(root)
    for part in path.relative_to(cursor).parts:
        cursor /= part
        if cursor.is_symlink() or getattr(cursor, "is_junction", lambda: False)():
            raise ValueError("unsafe_usage_path")
    return path


def record_call(root, *, request_id, project, started_at, elapsed_ms, category, payload):
    """An already-admitted call may record once; no task text or credentials."""
    try:
        if not re.fullmatch(r"[0-9a-f]{32}", request_id) or project not in PROJECTS:
            return False
        if type(started_at) not in (int, float) or not math.isfinite(started_at):
            return False
        if type(elapsed_ms) not in (int, float) or not math.isfinite(elapsed_ms):
            return False
        usage = safe_usage(payload.get("usage", {})) if isinstance(payload, dict) else {}
        model = payload.get("model") if isinstance(payload, dict) else None
        if not isinstance(model, str) or not re.fullmatch(r"jev-[a-z0-9-]{1,40}", model):
            model = None
        # Category is supplied by the router's fixed allowlist, never an error message.
        if category is not None and category not in CATEGORIES:
            category = "verification_failed"
        path = _checked_path(root)
        path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(path, timeout=0.05)) as connection, connection:
            if connection.execute("PRAGMA user_version").fetchone()[0] not in {0, 1}:
                return False
            connection.execute("PRAGMA user_version=1")
            connection.execute("CREATE TABLE IF NOT EXISTS calls (request_id TEXT PRIMARY KEY, project TEXT, started_at REAL, elapsed_ms REAL, outcome TEXT, category TEXT, model TEXT, input_tokens INTEGER, output_tokens INTEGER, total_tokens INTEGER, cost_usd REAL)")
            cursor = connection.execute("INSERT OR IGNORE INTO calls VALUES(?,?,?,?,?,?,?,?,?,?,?)", (request_id, project, started_at, round(max(0, elapsed_ms), 3), "success" if category is None else "failure", category, model, *(usage.get(k) for k in FIELDS)))
            connection.execute("DELETE FROM calls WHERE request_id NOT IN (SELECT request_id FROM calls ORDER BY started_at DESC LIMIT 5000)")
            return cursor.rowcount == 1
    except Exception:
        return False


def summary(root, project=None):
    result = {"schema": 1, "available": False, "scope": "retained local admitted request attempts, not provider balance",
              "tokens_scope": "only token counts explicitly reported by provider responses", "cache_is_billable": False,
              "cost_scope": "only explicit provider costs; missing costs remain unknown",
              "provider_balance_available": False, "project": project, "max_retained_receipts": 5000}
    if project is not None and project not in PROJECTS:
        return result
    try:
        path = _checked_path(root)
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=0.05)) as c:
            if c.execute("PRAGMA user_version").fetchone()[0] != 1:
                return result
            where, args = (" WHERE project=?", (project,)) if project else ("", ())
            row = c.execute("SELECT count(*),min(started_at),max(started_at),sum(outcome='success'),sum(outcome='failure'),sum(input_tokens),sum(output_tokens),sum(total_tokens),sum(cost_usd),sum(input_tokens IS NULL OR output_tokens IS NULL),sum(cost_usd IS NULL) FROM calls" + where, args).fetchone()
            latest = c.execute("SELECT elapsed_ms,outcome,category,model FROM calls" + where + " ORDER BY started_at DESC LIMIT 1", args).fetchone()
        result.update(available=True, calls=row[0], request_attempts=row[0], observed_since=datetime.fromtimestamp(row[1], timezone.utc).isoformat() if row[1] else None,
                      last_call_at=datetime.fromtimestamp(row[2], timezone.utc).isoformat() if row[2] else None,
                      successes=row[3] or 0, successful_provider_responses=row[3] or 0, failures=row[4] or 0, reported_input_tokens=row[5], reported_output_tokens=row[6],
                      reported_total_tokens=row[7], reported_cost_usd=row[8], calls_without_token_usage=row[9] or 0,
                      calls_without_cost=row[10] or 0, last_call=dict(zip(("elapsed_ms", "outcome", "category", "model"), latest)) if latest else None)
    except Exception:
        pass
    return result
