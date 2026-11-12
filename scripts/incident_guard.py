"""Offline, fail-closed lifecycle guard for a local incident marker.

The trusted hook configuration supplies one absolute marker path. This module
does not inspect prompts, launch processes, contact providers or change files.
Only an absent marker or an explicit valid ``emergency_stop: false`` permits
normal handling. Malformed or unreadable control state blocks execution.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path

MAX_MARKER_BYTES = 16 * 1024
EVENTS = frozenset({"pre-invocation", "pre-tool"})
STOP_REASON = "Ejecución detenida por el control local de incidente. Requiere revisión."
INVALID_REASON = "Control local de incidente no verificable. La ejecución queda bloqueada."


def _blocked(event: str, reason: str) -> dict:
    if event == "pre-tool":
        return {"decision": "deny", "reason": reason}
    return {
        "terminationBehavior": "terminate",
        "injectSteps": [{"errorMessage": {"userMessage": reason}}],
    }


def _plain_absolute(path: Path) -> bool:
    if not path.is_absolute():
        return False
    cursor = path
    while True:
        if cursor.is_symlink() or getattr(cursor, "is_junction", lambda: False)():
            return False
        if cursor.parent == cursor:
            return True
        cursor = cursor.parent


def evaluate(marker: Path | str, event: str) -> dict:
    """Return the documented hook decision; never expose marker contents."""
    if event not in EVENTS:
        raise ValueError("Unsupported incident guard event")
    try:
        path = Path(marker)
        if not _plain_absolute(path):
            return _blocked(event, INVALID_REASON)
        try:
            with path.open("rb") as handle:
                raw = handle.read(MAX_MARKER_BYTES + 1)
        except FileNotFoundError:
            return {"decision": "allow"} if event == "pre-tool" else {}
        if len(raw) > MAX_MARKER_BYTES:
            return _blocked(event, INVALID_REASON)
        data = json.loads(raw.decode("utf-8-sig"))
        if (not isinstance(data, dict) or type(data.get("schema")) is not int
                or data["schema"] != 1 or type(data.get("emergency_stop")) is not bool):
            return _blocked(event, INVALID_REASON)
        if data["emergency_stop"]:
            return _blocked(event, STOP_REASON)
        return {"decision": "allow"} if event == "pre-tool" else {}
    except (OSError, ValueError, TypeError):
        return _blocked(event, INVALID_REASON)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Offline incident lifecycle guard")
    parser.add_argument("--marker", type=Path, required=True)
    parser.add_argument("--event", choices=sorted(EVENTS), required=True)
    args = parser.parse_args(argv)
    print(json.dumps(evaluate(args.marker, args.event), ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
