"""Controller-owned at-most-once operations and dependent-workflow holds.

The caller must gate every native tool approval/callback as well as worker starts.
An unrelated explicit request gets a different workflow ID; a continuation keeps it.
This is an execution-state store, not a prompt instruction or provider retry loop.
"""
from __future__ import annotations

import re
import time
from functools import wraps

from .config import ConfigError, normalize_project
from .guard_state import database
from .provider_health import account_key, require_available

_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,199}")
_STATES = {"running", "accepted", "in_progress", "response_received_unverified", "verified", "failed", "uncertain"}
_FINAL = {"response_received_unverified", "verified", "failed", "uncertain"}


def require_controlled_route(selected):
    """Native AGY owns its own tools: a headless/plan flag is not an enforceable gate.

    No boolean configuration escape hatch: a new adapter needs its own controlled
    executor and acceptance tests before it can bypass this generic subprocess path.
    This does not change the standalone AGY executable or user-launched sessions.
    """
    if isinstance(selected, dict) and selected.get("agent") == "agy":
        raise ConfigError("AGY permanece fuera de esta ruta: su ejecución nativa no permite detener cada herramienta desde el controlador. Falta un adaptador con control comprobado; no se envió la tarea.")


def packet_workflow(packet):
    import os
    route = getattr(packet, "route", {})
    return _id(os.environ.get("AI_CONTROL_WORKFLOW_ID") or route.get("workflow_id")
               or route.get("master_request_id") or getattr(packet, "request_id", None) or packet.packet_id)


def guarded_execution(function):
    """Latch any interruption after claim, including parsing/persistence exceptions."""
    @wraps(function)
    def run(packet, *args, **kwargs):
        try:
            return function(packet, *args, **kwargs)
        except BaseException as error:
            try:
                workflow_id = packet_workflow(packet)
                state = workflow_status(packet.project, workflow_id)
                row = next((r for r in state["operations"] if r["operation_id"] == packet.packet_id), None)
                if row and row["state"] not in _FINAL:
                    finish_operation(packet.project, workflow_id, packet.packet_id,
                                     state="uncertain", reason="executor_interrupted")
            except Exception as guard_error:
                if hasattr(error, "add_note"):
                    error.add_note("Execution protection could not persist interruption: " + type(guard_error).__name__)
            raise
    return run


def _id(value):
    if not isinstance(value, str) or not _ID.fullmatch(value):
        raise ConfigError("Invalid execution protection identity")
    return value


def _check(conn, project, workflow_id, selected=None, operation_id=None, dependencies=()):
    if conn is None:
        if dependencies:
            raise ConfigError("Required operation evidence is missing; dependent action stopped")
        return
    hold = conn.execute("SELECT * FROM workflow_holds WHERE project=? AND workflow_id=?",
                        (project, workflow_id)).fetchone()
    if hold:
        raise ConfigError("Esta tarea está detenida tras un fallo o resultado incierto; conserva sus referencias y no se repetirá automáticamente.")
    if selected and selected.get("agent") == "agy":
        key = account_key(selected)
        for row in conn.execute("SELECT account_key FROM suspensions WHERE agent='agy'"):
            if row["account_key"] == key or "unverified-shared" in (key, row["account_key"]):
                raise ConfigError("AGY: cuenta suspendida; ejecución y continuaciones detenidas.")
    if operation_id is not None and conn.execute(
            "SELECT 1 FROM operations WHERE project=? AND operation_id=?", (project, operation_id)).fetchone():
        raise ConfigError("Esta operación ya fue registrada; no se vuelve a enviar, incluso después de reiniciar.")
    for dependency in dependencies:
        row = conn.execute("SELECT state FROM operations WHERE project=? AND operation_id=?",
                           (project, _id(dependency))).fetchone()
        if row is None or row["state"] not in {"verified", "response_received_unverified"}:
            raise ConfigError("Required operation is not complete; dependent action stopped")


def require_dispatch(project, workflow_id, *, selected=None, operation_id=None, dependencies=(), root=None):
    project, workflow_id = normalize_project(project), _id(workflow_id)
    if operation_id is not None:
        operation_id = _id(operation_id)
    if selected is not None:
        require_available(selected, root=root)
    with database(root) as conn:
        _check(conn, project, workflow_id, selected, operation_id, dependencies)


def claim_operation(project, workflow_id, operation_id, *, selected=None, dependencies=(), root=None):
    """Persist BEFORE sending; a crash leaves a record that cannot be auto-replayed."""
    project, workflow_id, operation_id = normalize_project(project), _id(workflow_id), _id(operation_id)
    if selected is not None:
        require_available(selected, root=root)
    stamp = time.time()
    with database(root, write=True) as conn:
        _check(conn, project, workflow_id, selected, operation_id, dependencies)
        conn.execute("INSERT INTO operations VALUES(?,?,?,?,?,?,?,?,?)",
                     (project, workflow_id, operation_id, "running", "", None, stamp, stamp, None))
    return {"project": project, "workflow_id": workflow_id, "operation_id": operation_id, "state": "running"}


def finish_operation(project, workflow_id, operation_id, *, state, reason="", external_operation_id=None,
                     evidence_ref=None, root=None):
    project, workflow_id, operation_id = normalize_project(project), _id(workflow_id), _id(operation_id)
    if state not in _STATES - {"running"}:
        raise ConfigError("Invalid operation result state")
    if state == "verified" and not (isinstance(evidence_ref, str) and evidence_ref.strip() and len(evidence_ref) <= 2048):
        raise ConfigError("Verified completion requires an evidence reference")
    reason = _id(reason) if reason else ""
    if external_operation_id is not None:
        external_operation_id = _id(external_operation_id)
    stamp = time.time()
    with database(root, write=True) as conn:
        row = conn.execute("SELECT * FROM operations WHERE project=? AND operation_id=?",
                           (project, operation_id)).fetchone()
        if row is None or row["workflow_id"] != workflow_id:
            raise ConfigError("Operation identity was not claimed by this workflow")
        existing_external = row["external_operation_id"]
        if existing_external and external_operation_id not in (None, existing_external):
            raise ConfigError("External operation identity cannot be replaced")
        external_operation_id = existing_external or external_operation_id
        if row["state"] in _FINAL:
            if row["state"] == state and row["reason"] == reason and row["external_operation_id"] == external_operation_id:
                return dict(row)
            raise ConfigError("Terminal operation result cannot be overwritten")
        conn.execute("UPDATE operations SET state=?,reason=?,external_operation_id=?,updated_at=?,evidence_ref=? WHERE project=? AND operation_id=?",
                     (state, reason, external_operation_id, stamp, evidence_ref, project, operation_id))
        if state in {"failed", "uncertain"}:
            conn.execute("INSERT OR IGNORE INTO workflow_holds VALUES(?,?,?,?,?,?)",
                         (project, workflow_id, operation_id, state, reason, stamp))
        return dict(conn.execute("SELECT * FROM operations WHERE project=? AND operation_id=?", (project, operation_id)).fetchone())


def hold_workflow(project, workflow_id, *, operation_id, reason, root=None):
    """Latch an observed child/callback failure even when the parent did not own its process."""
    project, workflow_id, operation_id = normalize_project(project), _id(workflow_id), _id(operation_id)
    reason = _id(reason)
    with database(root, write=True) as conn:
        conn.execute("INSERT OR IGNORE INTO workflow_holds VALUES(?,?,?,?,?,?)",
                     (project, workflow_id, operation_id, "uncertain", reason, time.time()))


def workflow_status(project, workflow_id, *, root=None):
    project, workflow_id = normalize_project(project), _id(workflow_id)
    with database(root) as conn:
        if conn is None:
            return {"hold": None, "operations": []}
        hold = conn.execute("SELECT * FROM workflow_holds WHERE project=? AND workflow_id=?", (project, workflow_id)).fetchone()
        rows = conn.execute("SELECT * FROM operations WHERE project=? AND workflow_id=? ORDER BY started_at", (project, workflow_id)).fetchall()
        return {"hold": dict(hold) if hold else None, "operations": [dict(row) for row in rows]}
