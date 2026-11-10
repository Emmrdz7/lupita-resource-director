"""Explicit per-project user constraints; no permissions or provider calls.

Jev remains the selector. Overrides only narrow its already operational catalog.
Unknown, retired, exhausted or unavailable choices never trigger a fallback.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import uuid
from datetime import datetime, timezone

from .config import ConfigError, config_dir, save_json

ADVISORS = {"auto", "none", "chatgpt-personal", "deepseek"}
ADVISOR_MODES = {'auto', 'chat', 'pro', 'deep-research'}


def retired(value):
    text = str(value).casefold()
    return any(word in text for word in ("enterprise", "gitlab", "openai_team"))


def state_path(project):
    if not isinstance(project, str) or not re.fullmatch(r"[a-z][a-z0-9_-]{0,47}", project):
        raise ConfigError("Invalid override project")
    path = config_dir().parent / "runtime" / "resource-overrides" / (project + ".json")
    for item in (path, *path.parents):
        if item.is_symlink() or getattr(item, "is_junction", lambda: False)():
            raise ConfigError("Redirected override state refused")
    return path


def automatic(project):
    return {"schema": 1, "project": project, "worker": {"kind": "auto"}, "advisor": "auto", 'advisor_mode': 'auto'}


def validate(value, project):
    if not isinstance(value, dict) or value.get("schema") != 1 or value.get("project") != project:
        raise ConfigError("Override identity is invalid; use the local menu to restore Auto")
    worker = value.get("worker")
    if not isinstance(worker, dict) or worker.get("kind") not in {"auto", "pool", "profile"}:
        raise ConfigError("Invalid worker override")
    if worker["kind"] != "auto":
        key = worker.get("value")
        if (not isinstance(key, str) or not re.fullmatch(r"[A-Za-z0-9_.:/-]{1,160}", key)
                or retired(key)):
            raise ConfigError("Retired or invalid resource override")
    if value.get("advisor") not in ADVISORS:
        raise ConfigError("Retired or invalid advisor override")
    mode = value.get('advisor_mode', 'auto')
    if (mode not in ADVISOR_MODES or mode != 'auto' and value['advisor'] in {'auto', 'none'}
            or value['advisor'] == 'deepseek' and mode not in {'auto', 'chat'}):
        raise ConfigError('Select an exact available advisor before specifying its mode')
    value = {**value, 'advisor_mode': mode}
    return value


def read(project):
    path = state_path(project)
    if not path.exists():
        return automatic(project)
    try:
        if path.stat().st_size > 16384:
            raise ValueError("oversize")
        return validate(json.loads(path.read_text(encoding="utf-8-sig")), project)
    except (OSError, ValueError) as exc:
        raise ConfigError("Cannot verify resource override; restore Auto in /command") from exc


def constrain_workers(choices, override):
    worker = override["worker"]
    if worker["kind"] == "auto":
        return choices
    field = "pool" if worker["kind"] == "pool" else "profile"
    allowed = [row for row in choices if row.get(field) == worker["value"]
               and not retired(row.get("pool")) and not retired(row.get("profile"))]
    if not allowed:
        raise ConfigError("El recurso elegido en /command no está disponible para esta tarea; "
                          "no se sustituyó. Revisa cuotas/estado o vuelve a Auto.")
    return allowed


def require_director_for_override(project, jev_is_director):
    if jev_is_director:
        return
    value = read(project)
    if value['worker']['kind'] != 'auto' or value['advisor'] != 'auto':
        raise ConfigError('La selección de /command requiere a Jev como director; '
                          'no se ignoró ni se sustituyó por el director programático. '
                          'Activa Jev o vuelve a /command auto.')


def constrain_advisors(advisors, override):
    choice = override["advisor"]
    if choice == "auto":
        return advisors
    if choice == "none":
        return {}
    if choice not in advisors:
        raise ConfigError("El Bridge elegido en /command no está disponible para esta tarea; "
                          "no se enviará ni sustituirá automáticamente.")
    return {choice: advisors[choice]}


def annotate_request(body, override, *, advisor_question=None):
    """Constrain the schema too; a prompt alone cannot enforce a user choice."""
    if override["worker"]["kind"] == "auto" and override["advisor"] == "auto":
        return
    body["state"]["explicit_user_override"] = {
        "worker": override["worker"], "advisor": override["advisor"],
        'advisor_mode': override.get('advisor_mode', 'auto'),
        "revision": override.get("revision"),
        "scope": "Selection constraint only. Permissions, identity, quota, task scope and hold remain enforced."}
    if advisor_question and override["advisor"] not in {"auto", "none"}:
        question = body["questions"].get(advisor_question)
        if not isinstance(question, dict) or override["advisor"] not in question.get("criteria", {}):
            raise ConfigError("Requested advisor has no admissible decision option")
        question["criteria"] = {override["advisor"]: question["criteria"][override["advisor"]]}
        question["instructions"] += " The user explicitly selected this advisor; only that listed advisor is admissible. This does not override the dispatch/hold or any operational gate."
    mode = override.get('advisor_mode', 'auto')
    if advisor_question and mode != 'auto':
        question = body['questions'].get('advisor_mode')
        if not isinstance(question, dict) or mode not in question.get('criteria', {}):
            raise ConfigError('Requested Bridge mode has no admissible verified-adapter option')
        question['criteria'] = {mode: question['criteria'][mode]}
        question['instructions'] += ' The explicit user mode is required; never silently substitute a different mode.'


def write(project, worker, advisor, *, eligible_workers, eligible_advisors,
          advisor_mode='auto', eligible_advisor_modes=None):
    try:
        from .authority import worker_context
        delegated = worker_context()
    except ModuleNotFoundError as exc:
        if exc.name != __package__ + '.authority':
            raise
        # Master has its own broker implementation, not the private-kit module.
        delegated = any(os.environ.get(key) for key in (
            'AI_CONTROL_AGENT_ACTIVE', 'AI_CONTROL_PACKET_ID', 'AI_CONTROL_BROKER_TOKEN',
            'AI_CONTROL_HEADLESS_WORKER'))
    if delegated:
        raise ConfigError("A delegated worker cannot change the user's resource override")
    value = validate({**automatic(project), "worker": worker, "advisor": advisor, 'advisor_mode': advisor_mode}, project)
    constrain_workers(eligible_workers, value)
    constrain_advisors(eligible_advisors, value)
    if advisor_mode != 'auto' and advisor_mode not in (eligible_advisor_modes or {}).get(advisor, ['chat']):
        raise ConfigError('The requested Bridge mode is not currently offered by its configured adapter')
    value.update(revision=uuid.uuid4().hex, updated_at=datetime.now(timezone.utc).isoformat(),
                 origin="local_interactive_user_selection")
    path = state_path(project)
    # Independent, context-free audit records; no task text or credentials.
    audit = path.parent / "events" / (value["revision"] + ".json")
    for item in (audit, audit.parent):
        if item.is_symlink() or getattr(item, 'is_junction', lambda: False)():
            raise ConfigError('Redirected override journal refused')
    save_json(audit, {**value, "event": "resource_override_change_prepared",
                      "selection_sha256": hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest(),
                      "applied_when_current_state_revision_matches": value['revision']})
    save_json(path, value)
    return value


def describe(value):
    worker = value["worker"]
    return ("RECURSO: " + ("AUTO · Jev" if worker["kind"] == "auto" else worker["value"])
            + " | BRIDGE: " + value["advisor"]
            + ' | MODO: ' + value.get('advisor_mode', 'auto')
            + " | válido para este proyecto hasta volver a Auto")
