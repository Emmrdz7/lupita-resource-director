"""Durable user requests before resource selection; no automatic replay."""
from __future__ import annotations

import hashlib
import json
import uuid
from datetime import datetime, timezone
from pathlib import Path

from .config import save_json


class RequestHistory:
    def __init__(self, workspace: Path):
        self.root = workspace / 'lupita' / '.lupita-state' / 'master-requests'

    def accept(self, task: str) -> dict:
        now = datetime.now(timezone.utc).isoformat(timespec='seconds')
        request = {'id': uuid.uuid4().hex, 'task': task, 'created_at': now,
                   'task_sha256': hashlib.sha256(task.encode()).hexdigest(),
                   'state': 'accepted', 'exit_code': None}
        save_json(self.root / (request['id'] + '.json'), request)
        return request

    def finish(self, request: dict, code: int) -> dict:
        request = {**request, 'exit_code': code,
                   'state': 'returned_not_verified' if code == 0 else 'stopped',
                   'finished_at': datetime.now(timezone.utc).isoformat(timespec='seconds')}
        save_json(self.root / (request['id'] + '.json'), request)
        return request

    def bind_intent(self, request: dict, resolution: dict) -> dict:
        """Attach derived intent without changing the original user request."""
        request = {**request, 'intent': resolution,
                   'workflow_id': resolution.get('workflow_id') or request['id']}
        if resolution.get('status') == 'needs_clarification':
            request['state'] = 'needs_clarification'
        save_json(self.root / (request['id'] + '.json'), request)
        return request

    def recent(self, limit=6) -> list[dict]:
        paths = sorted(self.root.glob('*.json'), key=lambda p: p.stat().st_mtime, reverse=True)
        result = []
        for path in paths[:limit]:
            try:
                value = json.loads(path.read_text(encoding='utf-8'))
                if isinstance(value, dict):
                    result.append(value)
            except (ValueError, OSError):
                continue
        return result
