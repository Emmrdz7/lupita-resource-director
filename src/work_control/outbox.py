from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from .config import ConfigError, is_within, normalize_project, project_root
from .memory import checkpoint, update_handoff


_REQUIRED_FIELDS = (
    "packet_id",
    "summary",
    "next_step",
    "blockers",
    "evidence",
    "completed",
    "result",
    "remaining",
    "next_action",
)


def _bounded_string(value: Any, field: str, max_chars: int = 4000) -> str:
    if value is None:
        return ""
    text = str(value).replace("\x00", "").strip()
    if len(text) > max_chars:
        raise ConfigError(f"Outbox field '{field}' exceeds {max_chars} characters")
    return text


def _execution_string(value: Any, field: str, limit: int, *, required: bool = False) -> str:
    if not isinstance(value, str) or "\x00" in value or len(value) > limit:
        raise ConfigError(f"Invalid task_execution {field}")
    cleaned = value.strip()
    if required and not cleaned:
        raise ConfigError(f"task_execution {field} must not be empty")
    return cleaned


def _metadata_evidence(path: Path) -> bool:
    parts = [part.casefold() for part in path.parts]
    return any(parts[index] == ".ai-control" and parts[index + 1] in {"outbox", "packets"}
               for index in range(len(parts) - 1))


def _validate_execution(value: Any, root: Path, outbox_path: Path) -> tuple[dict, dict]:
    if not isinstance(value, dict) or set(value) != {"status", "actions", "blocker"}:
        raise ConfigError("Outbox requires task_execution with status, actions and blocker")
    status = value["status"]
    if not isinstance(status, str) or status not in {"performed", "blocked", "not_performed"}:
        raise ConfigError("Invalid task_execution status")
    blocker = _execution_string(value["blocker"], "blocker", 2000, required=status == "blocked")
    actions = value["actions"]
    if not isinstance(actions, list) or len(actions) > 16 or (status == "performed" and not actions):
        raise ConfigError("Performed work requires bounded task_execution actions with file evidence")
    checked = []
    for action in actions:
        if not isinstance(action, dict) or set(action) != {"description", "evidence_path"}:
            raise ConfigError("Each task_execution action requires description and evidence_path")
        description = _execution_string(action["description"], "description", 1000, required=True)
        evidence = _execution_string(action["evidence_path"], "evidence_path", 2048, required=True)
        candidate = Path(evidence)
        if not candidate.is_absolute():
            candidate = root / candidate
        try:
            resolved = candidate.resolve()
            valid = (resolved.is_file() and is_within(resolved, root) and resolved != outbox_path
                     and not _metadata_evidence(candidate) and not _metadata_evidence(resolved))
        except (OSError, RuntimeError, ValueError):
            valid = False
        if not valid:
            raise ConfigError("Task evidence must be an existing project file outside packet/outbox metadata")
        checked.append({"description": description, "evidence_path": str(resolved)})
    receipt = {"status": status, "actions": checked, "blocker": blocker}
    checks = {"validation": "existing_regular_files_within_project", "independently_verified": False,
              "paths": [action["evidence_path"] for action in checked]}
    return receipt, checks


def consume_outbox(
    project: str,
    *,
    packet_id: str,
    outbox_path: str | Path,
    archive: bool = True,
    require_execution: bool = False,
) -> dict[str, Any]:
    project_id = normalize_project(project)
    root = project_root(project_id)
    expected_parent = (root / ".ai-control" / "outbox").resolve()
    path = Path(outbox_path).expanduser().resolve()

    if not is_within(path, expected_parent):
        raise ConfigError(f"Unsafe outbox path rejected: {path}")
    if not path.exists():
        return {
            "status": "missing",
            "project": project_id,
            "packet_id": packet_id,
            "outbox_path": str(path),
        }
    if path.stat().st_size > 64 * 1024:
        raise ConfigError("Outbox JSON exceeds 64 KiB")

    try:
        payload = json.loads(path.read_text(encoding="utf-8-sig"))
    except json.JSONDecodeError as exc:
        raise ConfigError(f"Invalid outbox JSON: {exc}") from exc
    if not isinstance(payload, dict):
        raise ConfigError("Outbox must contain one JSON object")

    missing = [field for field in _REQUIRED_FIELDS if field not in payload]
    if missing:
        raise ConfigError(f"Outbox is missing required fields: {', '.join(missing)}")

    actual_packet = _bounded_string(payload.get("packet_id"), "packet_id", 200)
    if actual_packet != packet_id:
        raise ConfigError(
            f"Outbox packet_id mismatch. Expected '{packet_id}', found '{actual_packet}'."
        )

    cleaned = {
        field: _bounded_string(payload.get(field), field)
        for field in _REQUIRED_FIELDS
    }

    execution: dict[str, Any] = {}
    if require_execution:
        receipt, checks = _validate_execution(payload.get("task_execution"), root, path)
        execution = {"task_execution": receipt, "evidence_checks": checks}
        if receipt["status"] != "performed":
            return {"status": receipt["status"], "project": project_id, "packet_id": packet_id,
                    "outbox_path": str(path), **execution}

    now_path = checkpoint(
        project_id,
        summary=cleaned["summary"] or "Session completed without a summary.",
        next_step=cleaned["next_step"] or cleaned["next_action"] or "Not recorded.",
        blockers=cleaned["blockers"] or "None recorded.",
        evidence=cleaned["evidence"] or "None recorded.",
    )
    handoff_path = update_handoff(
        project_id,
        completed=cleaned["completed"] or cleaned["summary"],
        result=cleaned["result"] or "Not recorded.",
        evidence=cleaned["evidence"] or "None recorded.",
        remaining=cleaned["remaining"] or "Not recorded.",
        next_action=cleaned["next_action"] or cleaned["next_step"] or "Not recorded.",
    )

    archived_path: Path | None = None
    if archive:
        archive_dir = root / ".ai-control" / "outbox" / "processed"
        archive_dir.mkdir(parents=True, exist_ok=True)
        archived_path = archive_dir / path.name
        if archived_path.exists():
            archived_path.unlink()
        path.replace(archived_path)

    return {
        "status": "imported",
        "project": project_id,
        "packet_id": packet_id,
        "now_path": str(now_path),
        "handoff_path": str(handoff_path),
        "archived_path": str(archived_path) if archived_path else None,
        **execution,
    }
