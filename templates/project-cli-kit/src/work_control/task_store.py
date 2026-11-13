"""Transactional execution receipts; process success is not task acceptance."""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import time
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

from .config import ConfigError, control_root
from .security import redact_secrets

TERMINAL = {"VERIFIED", "RESPONSE_READY", "NEEDS_REVIEW", "FAILED", "UNKNOWN_EFFECT", "CANCELLED"}


def process_alive(pid: int) -> bool:
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel.OpenProcess.restype = wintypes.HANDLE
        kernel.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
        kernel.CloseHandle.argtypes = [wintypes.HANDLE]
        handle = kernel.OpenProcess(0x1000, False, pid)
        if not handle:
            return ctypes.get_last_error() != 87  # access denied is not proof of death
        try:
            code = wintypes.DWORD()
            return not kernel.GetExitCodeProcess(handle, ctypes.byref(code)) or code.value == 259
        finally:
            kernel.CloseHandle(handle)
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def digest(value: str | bytes) -> str:
    return hashlib.sha256(value.encode("utf-8") if isinstance(value, str) else value).hexdigest()


@contextmanager
def database() -> Iterator[sqlite3.Connection]:
    path = control_root() / "state" / "tasks.sqlite"
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=15)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.executescript("""
    CREATE TABLE IF NOT EXISTS tasks (
        task_id TEXT PRIMARY KEY, project TEXT NOT NULL, contract_hash TEXT NOT NULL,
        state TEXT NOT NULL, mode TEXT NOT NULL, approval_mode TEXT NOT NULL,
        created_at REAL NOT NULL, updated_at REAL NOT NULL, owner_pid INTEGER,
        attempt_id TEXT, exit_code INTEGER, result_hash TEXT, verification_json TEXT,
        result_path TEXT, error TEXT, parent_id TEXT);
    CREATE TABLE IF NOT EXISTS events (
        sequence INTEGER PRIMARY KEY AUTOINCREMENT, task_id TEXT NOT NULL,
        timestamp REAL NOT NULL, kind TEXT NOT NULL, detail_json TEXT NOT NULL,
        FOREIGN KEY(task_id) REFERENCES tasks(task_id));
    CREATE INDEX IF NOT EXISTS events_task ON events(task_id,sequence);
    """)
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def _event(conn: sqlite3.Connection, task_id: str, kind: str, details: dict[str, Any]) -> None:
    conn.execute("INSERT INTO events(task_id,timestamp,kind,detail_json) VALUES(?,?,?,?)",
                 (task_id, time.time(), kind, redact_secrets(json.dumps(details, ensure_ascii=False))[0]))


def _passing_verification(receipt: Any) -> bool:
    if not isinstance(receipt, dict) or receipt.get("status") != "passed":
        return False
    if not isinstance(receipt.get("id"), str) or not receipt["id"].strip():
        return False
    checks = receipt.get("checks")
    return isinstance(checks, list) and bool(checks) and all(
        isinstance(check, dict) and check.get("passed") is True and
        isinstance(check.get("id"), str) and bool(check["id"].strip()) for check in checks)


def begin(packet: Any) -> str:
    fingerprint = digest(json.dumps({"project": packet.project, "task": packet.task,
        "mode": packet.mode, "root": packet.root,
        "approval_mode": packet.route.get("approval_mode", "normal"),
        "verification": getattr(packet, "verification", None)}, sort_keys=True, ensure_ascii=False))
    attempt = uuid.uuid4().hex
    with database() as conn:
        conn.execute("BEGIN IMMEDIATE")
        existing = conn.execute("SELECT * FROM tasks WHERE task_id=?", (packet.packet_id,)).fetchone()
        if existing:
            if existing["contract_hash"] != fingerprint:
                raise ConfigError("Task identifier reused with a different immutable contract")
            raise ConfigError(f"Task already recorded ({existing['state']}); inspect its receipt instead of repeating side effects.")
        now = time.time()
        conn.execute("""INSERT INTO tasks(task_id,project,contract_hash,state,mode,approval_mode,
                     created_at,updated_at,owner_pid,attempt_id,parent_id) VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
            (packet.packet_id, packet.project, fingerprint, "RUNNING", packet.mode,
             packet.route.get("approval_mode", "normal"), now, now, os.getpid(), attempt,
             packet.route.get("parent_task_id")))
        _event(conn, packet.packet_id, "STARTED", {"attempt_id":attempt,
            "worker":packet.route.get("selected", {}).get("profile"), "contract_hash":fingerprint})
    return attempt


def finish(task_id: str, *, state: str, exit_code: int | None, final_text: str = "",
           verification: dict[str, Any] | None = None, result_path: str | None = None,
           error: str | None = None) -> None:
    if state not in TERMINAL:
        raise ConfigError("Invalid terminal task state")
    receipt = dict(verification or {})
    if state == "VERIFIED":
        if exit_code != 0 or not final_text.strip() or not _passing_verification(receipt):
            raise ConfigError("Verified state requires exit zero, a nonempty response, and identified passing checks")
        receipt.update(receipt_validation_version=2, result_nonempty=True)
    with database() as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT state FROM tasks WHERE task_id=?", (task_id,)).fetchone()
        if not row or row["state"] != "RUNNING":
            raise ConfigError("Task is not running; refusing conflicting completion")
        conn.execute("""UPDATE tasks SET state=?,updated_at=?,exit_code=?,result_hash=?,
            verification_json=?,result_path=?,error=? WHERE task_id=?""",
            (state,time.time(),exit_code,digest(final_text),redact_secrets(json.dumps(receipt))[0],
             result_path,redact_secrets(error or "")[0][:1500],task_id))
        _event(conn,task_id,state,{"exit_code":exit_code,"verification_id":(verification or {}).get("id")})


def event(task_id: str, kind: str, **details: Any) -> None:
    with database() as conn:
        _event(conn, task_id, kind, details)


def read(task_id: str) -> dict[str, Any] | None:
    with database() as conn:
        row = conn.execute("SELECT * FROM tasks WHERE task_id=?", (task_id,)).fetchone()
        return dict(row) if row else None


def verified_receipt(project: str, task_id: str, outbox_path: Path) -> dict[str, Any]:
    row = read(task_id)
    if not row or row["project"] != project or row["state"] != "VERIFIED" or row["exit_code"] != 0:
        raise ConfigError("Outbox is quarantined: no independent passing verification receipt for this task")
    try:
        receipt = json.loads(row["verification_json"])
    except (ValueError, TypeError) as exc:
        raise ConfigError("Outbox has an invalid verification receipt") from exc
    if (not _passing_verification(receipt) or receipt.get("receipt_validation_version") != 2
            or receipt.get("result_nonempty") is not True or row["result_hash"] == digest("")):
        raise ConfigError("Outbox receipt lacks current independent verification invariants")
    hashes = receipt.get("artifact_hashes", {})
    expected = hashes.get(str(outbox_path.resolve()))
    if not expected or digest(outbox_path.read_bytes()) != expected:
        raise ConfigError("Outbox changed after verification or was not included in verified evidence")
    return receipt


def recent(project: str | None = None, limit: int = 20) -> list[dict[str, Any]]:
    with database() as conn:
        sql = "SELECT task_id,project,state,mode,created_at,updated_at,exit_code,result_path FROM tasks"
        args: list[Any] = []
        if project:
            sql += " WHERE project=?"
            args.append(project)
        sql += " ORDER BY created_at DESC LIMIT ?"
        args.append(max(1, min(limit, 100)))
        return [dict(row) for row in conn.execute(sql,args)]


def recover_abandoned() -> list[str]:
    """Never retry an uncertain external effect. Only reconcile a dead owner."""
    recovered = []
    with database() as conn:
        conn.execute("BEGIN IMMEDIATE")
        for row in conn.execute("SELECT task_id,owner_pid FROM tasks WHERE state='RUNNING'").fetchall():
            if process_alive(int(row["owner_pid"])):
                continue
            conn.execute("UPDATE tasks SET state='UNKNOWN_EFFECT',updated_at=?,error=? WHERE task_id=?",
                         (time.time(),"Controller exited before recording a final result; inspect state before retry.",row["task_id"]))
            _event(conn,row["task_id"],"RECOVERED_UNKNOWN_EFFECT",{})
            recovered.append(row["task_id"])
    return recovered
