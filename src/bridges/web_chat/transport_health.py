"""Metadata-only browser access evidence; not provider identity or remaining quota."""
from __future__ import annotations

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import uuid


TTL_SECONDS = 900
STATUSES = {'browser_access_disabled', 'ready'}


def _path(runtime_root):
    root = Path(runtime_root).absolute()
    path = root / 'transport-health.json'
    for item in (path, *path.parents):
        if item.exists() and (item.is_symlink() or getattr(item.lstat(), 'st_file_attributes', 0) & 0x400):
            raise ValueError('Redirected transport health path')
    return path


def validate_transport_health(value, *, now=None):
    if (not isinstance(value, dict) or type(value.get('schema')) is not int or value['schema'] != 1
            or value.get('status') not in STATUSES or value.get('evidence_source') != 'cua_get_state'
            or not isinstance(value.get('proof_sha256'), str)
            or not re.fullmatch('[a-f0-9]{64}', value['proof_sha256'])):
        return {}
    try:
        observed = datetime.fromisoformat(value['observed_at'].replace('Z', '+00:00'))
        if observed.tzinfo is None:
            return {}
        current = datetime.now(timezone.utc).timestamp() if now is None else float(now)
        age = current - observed.timestamp()
    except (KeyError, ValueError, TypeError, AttributeError, OverflowError):
        return {}
    return {key: value[key] for key in ('schema', 'status', 'observed_at', 'evidence_source', 'proof_sha256')} | {
        'fresh': 0 <= age <= TTL_SECONDS, 'ttl_seconds': TTL_SECONDS}


def read_transport_health(runtime_root, *, now=None):
    try:
        path = _path(runtime_root)
        if not path.is_file() or path.stat().st_size > 4096:
            return {}
        return validate_transport_health(json.loads(path.read_text(encoding='utf-8-sig')), now=now)
    except (OSError, ValueError):
        return {}


def record_transport_health(runtime_root, *, status, proof_sha256, observed_at=None):
    """Caller supplies a hash of observed inventory; this never grants permissions."""
    row = {'schema': 1, 'status': status, 'proof_sha256': proof_sha256,
           'observed_at': observed_at or datetime.now(timezone.utc).isoformat(),
           'evidence_source': 'cua_get_state'}
    if not validate_transport_health(row):
        raise ValueError('Invalid browser inventory evidence metadata')
    path = _path(runtime_root)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + '.' + uuid.uuid4().hex + '.tmp')
    try:
        with temporary.open('x', encoding='utf-8', newline='\n') as stream:
            json.dump(row, stream, ensure_ascii=True, indent=2)
            stream.write('\n')
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)
    return row
