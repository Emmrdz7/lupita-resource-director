"""Bridge configuration and receipt health, with an optional metadata-only probe.

Neither branch submits advice, reads credentials, opens a browser or starts a
model turn. Transport readiness never means the web account is authenticated.
"""
from __future__ import annotations

import hashlib
import os
from pathlib import Path
from typing import Any

from .config import ConfigError
from .master_bridge import (ADVISORS, _bridge_root, _desktop_cua_overrides,
                            _installed_broker, _json, _paths, _regular,
                            _validate_config, bridge_snapshot)
from .master_bridge_runner import StdioClient, thread_metadata_probe

_REQUIRED = ("legacy_hold_resolutions.py", "web_chat_targets.py", "web_chat_bridge.py",
             "web_chat_worker.py", "worker-response.schema.json",
             'browser_transport.py', 'browser_app_server.py', 'browser_account_menu.py', 'browser_source.py', 'browser_receipts.py', 'browser_diagnostics.py', 'transport_health.py')


def _integrity(shared: Path) -> bool:
    manifest = _json(shared / "manifest.json", 262144)
    entries = manifest.get("files", [])
    hashes = {row.get("path"): row.get("sha256") for row in entries if isinstance(row, dict)}
    for name in _REQUIRED:
        path = _regular(shared / name)
        if (not path.is_file() or path.stat().st_size > 2_000_000
                or hashlib.sha256(path.read_bytes()).hexdigest() != hashes.get(name)):
            return False
    return True


def _probe(workspace: Path, shared: Path) -> dict[str, Any]:
    # Use the installed resolver and already-installed desktop MCP transport.
    # This inspects only MCP metadata; selecting a courier/account happens later.
    _, worker = _installed_broker(shared)
    argv = [worker.resolve_codex(), "app-server", "--listen", "stdio://", *_desktop_cua_overrides()]
    config_path, _ = _paths(workspace, None)
    probe_home = _regular(config_path.parent.parent / "bridge-probe" / "codex-home")
    probe_home.mkdir(parents=True, exist_ok=True)
    _regular(probe_home)
    # A metadata probe does not need a logged-in account. Never copy a login or
    # inherit the desktop home, whose state database may be outside the sandbox.
    if any((probe_home / name).exists() for name in ("auth.json", "config.toml")):
        raise ConfigError("Bridge metadata probe requires an isolated unconfigured home")
    from .codex_accounts import AUTH_OVERRIDES
    environment = {key: value for key, value in os.environ.items()
                   if key not in AUTH_OVERRIDES and key not in {"OPENAI_IDENTITY_TOKEN_FILE", "OPENAI_FEDERATION_RULE_ID"}
                   and not key.startswith(("CODEX_EXTERNAL_AUTH_", "OPENAI_WORKLOAD_IDENTITY_"))}
    environment["CODEX_HOME"] = str(probe_home)
    clients = []

    def client_factory(*args, **kwargs):
        client = StdioClient(*args, **kwargs)
        clients.append(client)
        return client

    result = thread_metadata_probe(argv, cwd=str(workspace), env=environment, timeout=25,
                                   client_factory=client_factory)
    if result.get("error"):
        diagnostic = str(result["error"]) + "\n" + "\n".join(
            line for client in clients for line in getattr(client, "errors", []))
        result["reason_code"] = _reason_code(diagnostic)
    return result


def _reason_code(diagnostic: str) -> str:
    """Classify real local failures without returning raw stderr or paths."""
    text = diagnostic.casefold()
    if any(value in text for value in ("permission denied", "access is denied", "access denied", "os error 5")):
        return "runtime_write_denied" if any(value in text for value in ("sqlite", "state runtime", "state database")) else "permission_denied"
    if "authentication" in text or "not authenticated" in text:
        return "authentication_required"
    if "deadline" in text or "timed out" in text or "timeout" in text:
        return "probe_timeout"
    if "catalog lacks" in text:
        return "cua_tools_missing"
    if "no operational cua_repl" in text:
        return "cua_unavailable"
    if "closed its output" in text:
        return "app_server_closed"
    if "isolated unconfigured home" in text:
        return "probe_home_not_empty"
    return "probe_failed"


def bridge_health(workspace: Path, shared_root: Path, probe_transport: bool = False) -> dict[str, Any]:
    """Return four advisor records without implying a live authenticated session.

    ``probe_transport=True`` starts only an ephemeral app-server metadata probe;
    it does not make a model call or browser tool call. Its app-server state stays
    in a private credential-free home inside the Master workspace.
    """
    result: dict[str, Any] = {
        "schema": 1, "configured": False, "overall_status": "not_configured",
        "installed_integrity": False, "ledger_available": False,
        "transport": {"checked": False, "available": None, "status": "not_probed",
                      "scope": "desktop_cua_metadata", "model_started": False, "browser_called": False},
        "advisors": {advisor: {"configured": False, "readiness": "not_configured",
                                "verification_fresh": False, "last_verified_at": None,
                                "receipt_status": None, "live_connection_checked": False,
                                "counts": {"requests_submitted": None, "responses_completed": None}}
                     for advisor in ADVISORS},
        "errors": [],
    }
    try:
        root = _regular(Path(workspace).absolute()).resolve()
        shared = _regular(_bridge_root(Path(shared_root)))
        config_path, _ = _paths(root, None)
        config = _json(config_path)
        _validate_config(config, root)
        result["configured"] = True
        result["installed_integrity"] = _integrity(shared)
        snapshot = bridge_snapshot(config_path.parent.parent, shared)
        result["ledger_available"] = snapshot.get("ledger_available", False)
        counters = snapshot.get("projects", {}).get("lupita", {}).get("sources", {})
        for advisor, key in ADVISORS.items():
            source = snapshot.get("sources", {}).get(key, {})
            result["advisors"][advisor].update({field: source.get(field) for field in
                ("configured", "readiness", "verification_fresh", "last_verified_at", "receipt_status",
                 "receipt_age_seconds", "verification_method", "live_connection_checked")})
            result["advisors"][advisor]["counts"] = counters.get(key, result["advisors"][advisor]["counts"])
        result["overall_status"] = "configured_unverified"
        if not result["installed_integrity"]:
            result["errors"].append("installed_integrity_failed")
            result["overall_status"] = "blocked"
            return result
        if probe_transport:
            result["transport"]["checked"] = True
            probe = _probe(root, shared)
            available = (probe.get("initialized") is True and probe.get("cua_status") == "connected"
                         and probe.get("model_started") is False and probe.get("browser_called") is False
                         and not probe.get("error"))
            result["transport"].update(available=available, status="available" if available else "unavailable")
            if not available:
                reason = probe.get("reason_code") or _reason_code(str(probe.get("error", "")))
                result["transport"]["reason_code"] = reason
                result["errors"].append(reason)
            # Do not expose paths, subprocess environment, raw tool errors or credentials.
            result["transport"]["tools"] = [name for name in probe.get("cua_tools", [])
                                                if isinstance(name, str) and len(name) <= 100]
            result["overall_status"] = "transport_ready_identity_unverified" if available else "transport_unavailable"
        return result
    except Exception as exc:
        # Health is diagnostic, so preserve the rest of Master on malformed or
        # inaccessible setup. The exception class is sufficient without secrets.
        result["errors"].append(type(exc).__name__)
        result["overall_status"] = "blocked" if result["configured"] else "not_configured"
        if result["transport"]["checked"]:
            reason = _reason_code(str(exc))
            result["transport"].update(available=False, status="unavailable", reason_code=reason)
            if reason not in result["errors"]:
                result["errors"].append(reason)
        return result
