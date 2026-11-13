from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

from . import task_store
from .config import ConfigError, normalize_project, project_root
from .memory import promote_verified_outbox


_REQUIRED_FIELDS = (
    'packet_id', 'summary', 'next_step', 'blockers', 'evidence',
    'completed', 'result', 'remaining', 'next_action',
)
_MAX_OUTBOX_BYTES = 64 * 1024


def _bounded_string(value: Any, field: str, max_chars: int = 4000) -> str:
    if not isinstance(value, str):
        raise ConfigError(f"Outbox field '{field}' must be a string")
    text = value.replace('\x00', '').strip()
    if len(text) > max_chars:
        raise ConfigError(f"Outbox field '{field}' exceeds {max_chars} characters")
    return text


def _safe_outbox_path(root: Path, value: str | Path) -> Path:
    path = Path(os.path.abspath(Path(value).expanduser()))
    expected_parent = root / '.ai-control' / 'outbox'
    try:
        relative = path.relative_to(root)
        path.relative_to(expected_parent)
        path.resolve().relative_to(expected_parent)
    except (ValueError, OSError, RuntimeError) as exc:
        raise ConfigError(f'Unsafe outbox path rejected: {path}') from exc
    cursor = root
    for part in relative.parts:
        cursor = cursor / part
        if cursor.is_symlink() or (hasattr(cursor, 'is_junction') and cursor.is_junction()):
            raise ConfigError('Outbox and archive paths must not contain filesystem links')
    return path


def consume_outbox(
    project: str,
    *,
    packet_id: str,
    outbox_path: str | Path,
    archive: bool = True,
) -> dict[str, Any]:
    """Promote only bytes tied to an independent persisted verification receipt.

    A worker's JSON, a zero exit code, and claims of successful tests confer no
    authority. Failures stay in the project outbox as quarantined evidence.
    """
    project_id = normalize_project(project)
    root = project_root(project_id)
    path = _safe_outbox_path(root, outbox_path)
    if not path.exists():
        return {'status': 'missing', 'project': project_id, 'packet_id': packet_id,
                'outbox_path': str(path)}
    if not path.is_file() or path.stat().st_size > _MAX_OUTBOX_BYTES:
        raise ConfigError('Outbox must be a JSON file no larger than 64 KiB')

    receipt = task_store.verified_receipt(project_id, packet_id, path)
    verification_id = receipt.get('id')
    if receipt.get('status') != 'passed' or not isinstance(verification_id, str) or not verification_id.strip():
        raise ConfigError('Outbox requires an identified passing verification receipt')
    with path.open('rb') as handle:
        raw = handle.read(_MAX_OUTBOX_BYTES + 1)
    if len(raw) > _MAX_OUTBOX_BYTES:
        raise ConfigError('Outbox JSON exceeds 64 KiB')
    content_hash = task_store.digest(raw)
    if content_hash != receipt.get('artifact_hashes', {}).get(str(path.resolve())):
        raise ConfigError('Outbox bytes changed after verification; promotion rejected')
    try:
        payload = json.loads(raw.decode('utf-8-sig'))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ConfigError(f'Invalid outbox JSON: {exc}') from exc
    if not isinstance(payload, dict):
        raise ConfigError('Outbox must contain one JSON object')
    missing = [field for field in _REQUIRED_FIELDS if field not in payload]
    if missing:
        raise ConfigError(f"Outbox is missing required fields: {', '.join(missing)}")
    cleaned = {field: _bounded_string(payload[field], field, 200 if field == 'packet_id' else 4000)
               for field in _REQUIRED_FIELDS}
    if cleaned['packet_id'] != packet_id:
        raise ConfigError('Outbox packet_id does not match its verified task')
    if not cleaned['summary'] or not cleaned['evidence']:
        raise ConfigError('Verified outbox must include a summary and evidence')

    expected_revision = receipt.get('memory_revision')
    if expected_revision is not None and (isinstance(expected_revision, bool) or not isinstance(expected_revision, int)):
        raise ConfigError('Invalid expected memory revision in verification receipt')
    promotion = promote_verified_outbox(
        project_id, task_id=packet_id, verification_id=verification_id,
        expected_revision=expected_revision,
        checkpoint={
            'summary': cleaned['summary'],
            'next_step': cleaned['next_step'] or cleaned['next_action'] or 'Not recorded.',
            'blockers': cleaned['blockers'] or 'None recorded.',
            'evidence': cleaned['evidence'],
        },
        handoff={
            'completed': cleaned['completed'] or cleaned['summary'],
            'result': cleaned['result'] or 'Not recorded.',
            'evidence': cleaned['evidence'],
            'remaining': cleaned['remaining'] or 'Not recorded.',
            'next_action': cleaned['next_action'] or cleaned['next_step'] or 'Not recorded.',
        },
    )

    archived_path: Path | None = None
    archive_error: str | None = None
    if archive:
        try:
            archive_dir = root / '.ai-control' / 'outbox' / 'processed'
            candidate = _safe_outbox_path(root, archive_dir / f'{path.stem}-{content_hash[:20]}.json')
            archive_dir.mkdir(parents=True, exist_ok=True)
            # Do not archive bytes that were swapped after the accepted snapshot.
            if task_store.digest(path.read_bytes()) != content_hash:
                raise ConfigError('Outbox changed after promotion; replacement left quarantined')
            if candidate.exists() and task_store.digest(candidate.read_bytes()) != content_hash:
                raise ConfigError('Archive collision; existing evidence preserved')
            path.replace(candidate)
            archived_path = candidate
        except (OSError, ConfigError) as exc:
            archive_error = str(exc)

    result = {
        'status': 'imported', 'project': project_id, 'packet_id': packet_id,
        'verification_id': verification_id, 'artifact_hash': content_hash,
        'promotion': promotion,
        'now_path': promotion['paths'][0], 'handoff_path': promotion['paths'][1],
        'archived_path': str(archived_path) if archived_path else None,
        'archive_error': archive_error,
    }
    try:
        task_store.event(packet_id, 'OUTBOX_PROMOTED', verification_id=verification_id,
                         promotion_id=promotion['promotion_id'], revision=promotion['revision'],
                         artifact_hash=content_hash, replayed=promotion['replayed'])
    except Exception as exc:
        # The committed views and their replay receipt already exist. An event
        # logging failure cannot truthfully turn that committed promotion into a failure.
        result['event_warning'] = type(exc).__name__
    return result
