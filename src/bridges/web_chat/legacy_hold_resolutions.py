"""Read-only operational hold dispositions for four historical diagnostics.

This does not alter jobs, transport verification, quotas, replay protection, or
the browser lease. Three old reports were observed terminal in the current
correct account; a fourth own synthetic test is retired without a result.
Deleting/disabling the sidecar restores the conservative account-switch hold.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import stat


EVIDENCE_SHA256 = "189fc29588c74204a9b3bdd39591038d489555af7e7dd6fb6b252973b0c236a9"
SCOPE = "operational_account_switch_hold_only"
EXPECTED = {
    "8d709bed-ab8d-4536-b1d8-2adb62d0c60c": (
        "8175ca3565199aa182f28e3dc7e08b6034eb594c1e73277124a6d25bc181a13c",
        "rpminc", "observed_terminal_ui"),
    "d0a93709-c5d6-4b87-bbbf-5e6931178056": (
        "783833342fb442077dccf7bb4bda1222f22b5d1f890532e805d1d4652b73928f",
        "personal", "observed_terminal_ui"),
    "cc2dc273-b6b5-496f-bdc3-d63d6393ae52": (
        "befd981daec1263ab7337cef092d1ca671ee38b8f9f907c7583704908a856f88",
        "personal", "observed_terminal_ui"),
    "389fd524-5c86-43c9-bc7c-1ab881ddd700": (
        "45559fef26735b9b4fd81937c3ca858cf6a81e4c595a554f36dcd034f9673b2e",
        "personal", "retired_synthetic_diagnostic"),
}
TARGET = {
    "workspace_kind": "enterprise",
    "workspace_name": "Área de trabajo de Emmanuel Rodríguez Arguijo",
    "expected_email": "emmanuel.rod.ar@gmail.com",
    "resource_group": "chatgpt-enterprise",
}


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate_json_key")
        result[key] = value
    return result


def _json(body):
    return json.loads(body, object_pairs_hook=_unique_object)


def _read(path, limit):
    # No arbitrary paths from config or the sidecar, and no symlink/junctions.
    for item in (path, *path.parents):
        info = item.lstat()
        if item.is_symlink() or getattr(info, "st_file_attributes", 0) & 0x400:
            raise ValueError("redirected_resolution_path")
    info = path.stat()
    if not stat.S_ISREG(info.st_mode) or info.st_size > limit:
        raise ValueError("invalid_resolution_file")
    with path.open("rb") as handle:
        body = handle.read(limit + 1)
    if len(body) > limit:
        raise ValueError("oversize_resolution")
    return body


def account_switch_hold_released(runtime_root, row):
    """Fail closed: only an exact unknown diagnostic may release this one hold.

Callers must independently enforce the global browser lease and request replay
rules. No side effects are performed, including for approved diagnostics.
"""
    try:
        identity = row["id"]
        if identity not in EXPECTED or row["status"] != "unknown_effect":
            return False
        expected_hash, project, disposition = EXPECTED[identity]
        if row["payload_hash"] != expected_hash:
            return False
        request = _json(row["request"])
        if (not isinstance(request, dict) or request.get("id") != identity
                or request.get("project") != project or request.get("provider") != "chatgpt"
                or request.get("advisor") != "chatgpt-enterprise-premium"
                or request.get("research_id") is not None
                or any(request.get("target", {}).get(k) != v for k, v in TARGET.items())):
            return False
        actual = hashlib.sha256(json.dumps(request, ensure_ascii=False, sort_keys=True).encode()).hexdigest()
        if actual != expected_hash:
            return False
        root = Path(runtime_root).absolute()
        resolution = _json(_read(root / "legacy-hold-resolutions.json", 16384))
        if (not isinstance(resolution, dict) or set(resolution) != {
                "schema", "enabled", "scope", "evidence_sha256", "entries"}
                or type(resolution["schema"]) is not int or resolution["schema"] != 1
                or resolution["enabled"] is not True or resolution["scope"] != SCOPE
                or resolution["evidence_sha256"] != EVIDENCE_SHA256):
            return False
        entries = resolution["entries"]
        if not isinstance(entries, dict) or set(entries) != set(EXPECTED):
            return False
        entry = entries[identity]
        if (not isinstance(entry, dict) or set(entry) != {"enabled", "payload_hash", "disposition"}
                or entry["enabled"] is not True or entry["payload_hash"] != expected_hash
                or entry["disposition"] != disposition):
            return False
        evidence_body = _read(root / "legacy-hold-evidence.json", 262144)
        if hashlib.sha256(evidence_body).hexdigest() != EVIDENCE_SHA256:
            return False
        evidence = _json(evidence_body)
        proof = evidence["records"][identity]
        return (evidence["schema"] == 1 and evidence["scope"] == SCOPE
                and evidence["original_transport_certified"] is False
                and evidence["business_execution_proven"] is False
                and evidence["changes_job_status"] is False
                and proof["payload_hash"] == expected_hash
                and proof["disposition"] == disposition)
    except (OSError, ValueError, TypeError, KeyError, IndexError, AttributeError, RecursionError):
        return False
