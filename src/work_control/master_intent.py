"""Local Master reference resolution using request-linked saved evidence only."""
from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path

from .conversation_intent import requires_resolution, resolve_followup
from .master_continuity import recent_receipts

_ID = re.compile(r"[a-f0-9]{32}")


def resolve_master_task(task: str, history, *, project_root: Path, runtime_root: Path) -> dict:
    """Do not reclassify 'la A' without its actual proposal and user objective.

    Sources are revalidated against packet metadata and result hashes. Missing,
    oversized, failed or ambiguous evidence yields clarification, never a guess.
    Original request files, worker results and project memory remain untouched.
    """
    if not requires_resolution(task):
        return resolve_followup(task, [], project="lupita")
    requests = list(reversed(history.recent(20)))
    by_request = {}
    for receipt in recent_receipts(project_root=project_root, runtime_root=runtime_root, limit=6):
        by_request.setdefault(receipt["request_id"], []).append(receipt)
    rows, request_lookup = [], {}
    for request in requests:
        identity, original = request.get("id"), request.get("task")
        if (not isinstance(identity, str) or not _ID.fullmatch(identity)
                or not isinstance(original, str)
                or hashlib.sha256(original.encode()).hexdigest() != request.get("task_sha256")):
            # An unreadable latest request must not silently fall back to an
            # unrelated older proposal.
            rows.append({"role": "user", "content": "[Solicitud no verificable]", "project": "lupita"})
            continue
        request_lookup[identity] = request
        rows.append({"id": identity, "role": "user", "content": original, "project": "lupita"})
        receipts = by_request.get(identity, [])
        if len(receipts) != 1:
            continue
        receipt = receipts[0]
        # Failed/uncertain attempts are not executable proposals. Their full
        # evidence remains available through /logs and the continuity packet.
        if receipt["exit_code"] != 0:
            continue
        source = receipt["sources"]["result"]
        try:
            path = Path(source["path"])
            if path.stat().st_size > 2_000_000:
                continue
            data = path.read_bytes()
            if hashlib.sha256(data).hexdigest() != source["sha256"]:
                continue
            saved = json.loads(data.decode("utf-8-sig"))
            text = saved.get("final_text")
            if not isinstance(text, str) or not text.strip():
                continue
        except (OSError, ValueError, TypeError):
            continue
        rows.append({"id": identity, "role": "assistant", "content": text, "project": "lupita"})
    resolved = resolve_followup(task, rows, project="lupita")
    if resolved["status"] == "resolved":
        parent = next((row["message_id"] for row in reversed(resolved["sources"])
                       if row["role"] == "assistant"), None)
        request = request_lookup.get(parent, {})
        workflow_id = request.get("workflow_id") or parent
        if not isinstance(workflow_id, str) or not _ID.fullmatch(workflow_id):
            return {**resolved, "status": "needs_clarification", "resolved_task": None,
                    "question": "No pude vincular la propuesta con su ejecución anterior. Indica la tarea completa; el historial se conserva."}
        resolved["workflow_id"] = workflow_id
        resolved["parent_request_id"] = parent
    return resolved
