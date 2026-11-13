"""Small shared, durable store for execution gates; no business data or retries."""
from __future__ import annotations

import os
import sqlite3
from contextlib import contextmanager
from pathlib import Path

from .config import ConfigError, control_root


def shared_root(root=None) -> Path:
    value = root or os.environ.get("AI_CONTROL_GUARD_ROOT") or control_root()
    return Path(value).expanduser().resolve()


def database_path(root=None) -> Path:
    return shared_root(root) / "runtime" / "execution-guard.sqlite"


@contextmanager
def database(root=None, *, write=False):
    path = database_path(root)
    connection = None
    if not write and not path.exists():
        yield None
        return
    try:
        if write:
            path.parent.mkdir(parents=True, exist_ok=True)
            connection = sqlite3.connect(path, timeout=5)
            connection.execute("PRAGMA synchronous=FULL")
            connection.execute("BEGIN IMMEDIATE")
            connection.execute("""CREATE TABLE IF NOT EXISTS suspensions (
                agent TEXT NOT NULL, account_key TEXT NOT NULL, packet_id TEXT NOT NULL,
                observed_at REAL NOT NULL, reason TEXT NOT NULL, evidence_sha256 TEXT NOT NULL,
                PRIMARY KEY(agent, account_key))""")
            connection.execute("""CREATE TABLE IF NOT EXISTS operations (
                project TEXT NOT NULL, workflow_id TEXT NOT NULL, operation_id TEXT NOT NULL,
                state TEXT NOT NULL, reason TEXT NOT NULL, external_operation_id TEXT,
                started_at REAL NOT NULL, updated_at REAL NOT NULL, evidence_ref TEXT,
                PRIMARY KEY(project, operation_id))""")
            if "evidence_ref" not in {row[1] for row in connection.execute("PRAGMA table_info(operations)")}:
                connection.execute("ALTER TABLE operations ADD COLUMN evidence_ref TEXT")
            connection.execute("""CREATE TABLE IF NOT EXISTS workflow_holds (
                project TEXT NOT NULL, workflow_id TEXT NOT NULL, operation_id TEXT NOT NULL,
                state TEXT NOT NULL, reason TEXT NOT NULL, observed_at REAL NOT NULL,
                PRIMARY KEY(project, workflow_id))""")
            connection.execute("""CREATE TABLE IF NOT EXISTS provider_incidents (
                agent TEXT NOT NULL, account_key TEXT NOT NULL, packet_id TEXT NOT NULL,
                observed_at REAL NOT NULL, reason TEXT NOT NULL, evidence_sha256 TEXT NOT NULL,
                PRIMARY KEY(agent, account_key))""")
        else:
            connection = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=5)
        connection.row_factory = sqlite3.Row
        yield connection
        if write:
            connection.commit()
    except (sqlite3.Error, OSError) as exc:
        if connection is not None:
            connection.rollback()
        raise ConfigError("Execution protection state is unavailable; dispatch remains stopped") from exc
    finally:
        if connection is not None:
            connection.close()
