from __future__ import annotations

import json
import hashlib
import os
import re
import shutil
import subprocess
import uuid
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator
from urllib.parse import urlparse

from .config import (
    ConfigError,
    control_root,
    is_within,
    load_json,
    load_launch,
    normalize_project,
    project_enabled,
    save_json,
    save_launch,
)
from .policy import communication_commit_text, is_communication_host
from .security import redact_secrets
from .locks import named_writer_lock, ProjectLockError

_HELD_BROWSER_LOCKS: ContextVar[frozenset[str]] = ContextVar("browser_locks", default=frozenset())

_READ_ONLY_ACTIONS = {
    "list",
    "tab-list",
    "snapshot",
    "find",
    "requests",
    "console",
}

_INTERACTIVE_ACTIONS = {
    "tab-select",
    "go-back",
    "go-forward",
    "reload",
    "hover",
    "click",
    "goto",
}

_WRITE_STAGING_ACTIONS = {
    "fill",
    "select",
    "check",
    "uncheck",
    "press",
    "type",
}

_PLAYWRIGHT_ALLOWED_ACTIONS = (
    _READ_ONLY_ACTIONS
    | _INTERACTIVE_ACTIONS
    | _WRITE_STAGING_ACTIONS
    | {"open", "close"}
)

_HIGH_IMPACT_PATTERN = re.compile(
    r"\b(send|save|submit|update|delete|remove|approve|reject|deploy|execute|"
    r"merge|publish|post|create|close|resolve|confirm|checkout|purchase|pay|"
    r"transfer|invite|disable|enable|reset|archive|trash|terminate|sign|"
    r"enviar|publicar|guardar|actualizar|eliminar|borrar|aprobar|rechazar|"
    r"crear|cerrar|resolver|confirmar|pagar|comprar|archivar)\b",
    re.IGNORECASE,
)

_SAFE_NAV_ROLE_PATTERN = re.compile(
    r'^\s*-?\s*(link|tab|treeitem|navigation|breadcrumb)(?:\s|$)',
    re.IGNORECASE,
)

_SENSITIVE_FIELD_PATTERN = re.compile(
    r"\b(password|passcode|mfa|otp|one[- ]time|token|secret|api[- ]?key|"
    r"private[- ]?key|credential|contrase[nñ]a|clave|c[oó]digo|verification|"
    r"verificaci[oó]n|autenticaci[oó]n|authenticator|pin|cvv|cvc|card|tarjeta)\b",
    re.IGNORECASE,
)

_SAFE_KEY_PATTERN = re.compile(
    r"^(escape|tab|arrow(up|down|left|right)|page(up|down)|home|end)$",
    re.IGNORECASE,
)

_BUSINESS_CONTROL_NAMES = {
    "save", "save changes", "update", "delete", "remove", "create", "submit",
    "approve", "reject", "resolve", "archive", "run", "run query", "execute",
    "guardar", "guardar cambios", "actualizar", "eliminar", "borrar", "crear",
    "aprobar", "rechazar", "resolver", "archivar", "ejecutar", "ejecutar consulta",
}


def browser_path() -> Path:
    return control_root() / "config" / "browser.json"


def load_browser() -> dict[str, Any]:
    return load_json(browser_path())


def save_browser(data: dict[str, Any]) -> None:
    save_json(browser_path(), data)


def _project_record(project: str) -> tuple[str, dict[str, Any], dict[str, Any]]:
    project_id = normalize_project(project)
    config = load_browser()
    projects = config.get("projects", {})
    record = projects.get(project_id)
    if not isinstance(record, dict):
        raise ConfigError(f"Browser project '{project_id}' is not configured")
    _task_scope(project_id, _session_name(record))
    # A shared session/profile defeats project routing even for correct callers.
    for other_id, other in projects.items():
        if other_id == project_id or not isinstance(other, dict):
            continue
        if other.get("session") == record.get("session"):
            raise ConfigError("Browser sessions must be unique per project")
        if record.get("profile") and other.get("profile"):
            if Path(record["profile"]).resolve() == Path(other["profile"]).resolve():
                raise ConfigError("Browser profiles must be unique per project")
    return project_id, config, record


def _task_scope(project: str, session: str | None = None) -> dict[str, Any] | None:
    from .authority import resolve_task_authority
    return resolve_task_authority(project, session=session)


def _playwright_program(arguments: list[str]) -> list[str]:
    executable = shutil.which("playwright-cli")
    if not executable:
        raise ConfigError("playwright-cli is not installed or not available in PATH")

    if os.name == "nt" and Path(executable).suffix.lower() == ".ps1":
        powershell = shutil.which("powershell.exe") or shutil.which("pwsh.exe")
        if not powershell:
            raise ConfigError("PowerShell is required to run playwright-cli")
        return [
            powershell,
            "-NoProfile",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            executable,
        ] + arguments
    return [executable] + arguments


def _run_playwright(
    arguments: list[str],
    *,
    timeout: int = 45,
) -> subprocess.CompletedProcess[str]:
    if not arguments:
        raise ConfigError("A Playwright command is required")

    command_name = next(
        (value for value in arguments if value in _PLAYWRIGHT_ALLOWED_ACTIONS),
        None,
    )
    if command_name is None:
        raise ConfigError("Unsupported Playwright command")
    if command_name not in _PLAYWRIGHT_ALLOWED_ACTIONS:
        raise ConfigError(f"Unsafe Playwright action rejected: {command_name}")

    completed = subprocess.run(
        _playwright_program(arguments),
        cwd=str(control_root()),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        check=False,
    )
    if completed.returncode != 0:
        details = (completed.stderr or completed.stdout or "").strip()
        raise ConfigError(
            f"playwright-cli failed with exit code {completed.returncode}: "
            f"{_bounded(details, 800)}"
        )
    return completed


def _browser_lock_path(project_id: str) -> Path:
    locks = control_root() / "locks"
    locks.mkdir(parents=True, exist_ok=True)
    return locks / f"browser-{project_id}.lock"


@contextmanager
def _browser_lock(project_id: str, stale_seconds: int = 900) -> Iterator[None]:
    held = _HELD_BROWSER_LOCKS.get()
    if project_id in held:
        yield
        return
    del stale_seconds
    try:
        with named_writer_lock(f"browser-{project_id}", wait_seconds=0):
            token = _HELD_BROWSER_LOCKS.set(held | {project_id})
            try:
                yield
            finally:
                _HELD_BROWSER_LOCKS.reset(token)
    except ProjectLockError as exc:
        raise ConfigError(f"Browser session for '{project_id}' is already in use") from exc


def _session_name(record: dict[str, Any]) -> str:
    value = str(record.get("session") or "").strip()
    if not value or not re.fullmatch(r"[A-Za-z0-9_.-]+", value):
        raise ConfigError("Browser session name is missing or unsafe")
    return value


def _profile_path(record: dict[str, Any]) -> Path:
    raw = str(record.get("profile") or "").strip()
    if not raw:
        raise ConfigError("Browser profile path is missing")
    path = Path(raw).expanduser().resolve()
    allowed = (control_root() / "browser" / "profiles").resolve()
    if not is_within(path, allowed):
        raise ConfigError(f"Unsafe browser profile path: {path}")
    return path


def _bounded(text: str, maximum: int) -> str:
    clean, _ = redact_secrets(text.replace("\x00", "").strip())
    if len(clean) <= maximum:
        return clean
    if maximum <= 1:
        return "…"[:maximum]
    return clean[: maximum - 1].rstrip() + "…"


def _list_output() -> str:
    completed = _run_playwright(["list"])
    return (completed.stdout or completed.stderr or "").strip()


def _session_is_open(session: str, listing: str) -> bool:
    pattern = rf"(?m)^\s*-\s+{re.escape(session)}:\s*$"
    return re.search(pattern, listing) is not None


def _session_listing(session: str, listing: str) -> str:
    lines = []
    keep = False
    for line in listing.splitlines():
        header = re.match(r"^\s*-\s+([A-Za-z0-9_.-]+):\s*$", line)
        if header:
            keep = header[1] == session
        if keep:
            lines.append(line)
    return "\n".join(lines)


def _native_profile_result(project: str, action: str, **options) -> dict[str, Any] | None:
    """Use the explicitly enrolled existing-profile transport when configured."""
    project_id = normalize_project(project)
    path = control_root() / "projects" / project_id / "config" / "project-browser.json"
    if not path.is_file():
        return None
    _task_scope(project_id)
    cfg = load_json(path)
    if cfg.get("project") != project_id or cfg.get("transport") != "chrome-devtools-project" or cfg.get("enabled") is not True:
        raise ConfigError("Existing-profile browser binding is invalid or disabled")
    if not project_enabled(project_id):
        raise ConfigError("Project is disabled")
    module = control_root() / "web-chat-bridge" / "project_browser.py"
    if not module.is_file():
        raise ConfigError("Installed existing-profile browser transport is missing")
    import sys
    command = [sys.executable, "-B", str(module), "--config", str(path), "--action", action]
    for name in ("target", "value", "url", "max_chars"):
        if options.get(name) is not None:
            command += ["--" + name.replace("_", "-"), str(options[name])]
    completed = subprocess.run(command, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=85,
                               creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    try:
        result = json.loads(completed.stdout)
    except (ValueError, TypeError) as exc:
        raise ConfigError("Existing-profile browser returned an invalid response") from exc
    if completed.returncode:
        raise ConfigError(result.get("error", "Existing-profile browser action failed"))
    if "result" in result:
        result["snapshot"] = redact_secrets(result["result"])[0]
        result["result"] = result["snapshot"]
    return result


def browser_status(project: str) -> dict[str, Any]:
    native = _native_profile_result(project, "status")
    if native is not None:
        return native
    project_id, config, record = _project_record(project)
    listing = ""
    error = None
    try:
        listing = _list_output()
    except ConfigError as exc:
        error = str(exc)

    session = _session_name(record)
    return {
        "project": project_id,
        "project_enabled": project_enabled(project_id),
        "allowed": bool(record.get("allowed", False)),
        "execution_enabled": bool(config.get("execution_enabled", False)),
        "write_actions_enabled": bool(record.get("write_enabled", False)),
        "interactive_enabled": bool(record.get("interactive_enabled", False)),
        "session": session,
        "browser": str(record.get("browser") or ""),
        "profile": str(_profile_path(record)),
        "session_open": bool(listing and _session_is_open(session, listing)),
        "playwright_list": _bounded(_session_listing(session, listing), 2500),
        "error": error,
    }


def browser_set_enabled(enabled: bool, confirmation: str | None = None) -> dict[str, Any]:
    config = load_browser()
    launch = load_launch()

    if enabled and confirmation != "ENABLE-BROWSER-READONLY":
        raise ConfigError(
            "Enabling browser evidence capture requires "
            "-Confirm ENABLE-BROWSER-READONLY"
        )

    config["execution_enabled"] = bool(enabled)
    if not enabled:
        for project_record in config.get("projects", {}).values():
            if isinstance(project_record, dict):
                project_record["interactive_enabled"] = False
                project_record["write_enabled"] = False
    config.setdefault("write_actions", {})["enabled"] = any(
        bool(record.get("write_enabled", False))
        for record in config.get("projects", {}).values()
        if isinstance(record, dict)
    )
    save_browser(config)

    # Keep the existing launcher guard in sync.
    launch["browser_enabled"] = bool(enabled)
    save_launch(launch)

    return {
        "execution_enabled": bool(config["execution_enabled"]),
        "write_actions_enabled": False,
        "launch_browser_enabled": bool(launch["browser_enabled"]),
    }


def browser_open(project: str) -> dict[str, Any]:
    native = _native_profile_result(project, "open")
    if native is not None:
        return native
    project_id, config, record = _project_record(project)
    if not project_enabled(project_id):
        raise ConfigError(f"Project '{project_id}' is disabled")
    if not bool(record.get("allowed", False)):
        raise ConfigError(f"Browser is not allowed for project '{project_id}'")

    session = _session_name(record)
    listing = _list_output()
    if _session_is_open(session, listing):
        return browser_status(project_id)

    profile = _profile_path(record)
    profile.mkdir(parents=True, exist_ok=True)
    browser = str(record.get("browser") or "").strip()
    if browser not in {"chrome", "msedge", "firefox", "webkit"}:
        raise ConfigError(f"Unsupported browser channel: {browser}")

    arguments = [
        f"-s={session}",
        "open",
        "about:blank",
        "--browser",
        browser,
        "--headed",
        "--persistent",
        "--profile",
        str(profile),
        "--idle-timeout",
        str(int(record.get("idle_timeout_ms", 0))),
    ]

    with _browser_lock(project_id):
        _run_playwright(arguments, timeout=60)
    return browser_status(project_id)


def browser_close(project: str) -> dict[str, Any]:
    project_id, _, record = _project_record(project)
    session = _session_name(record)
    listing = _list_output()
    if _session_is_open(session, listing):
        with _browser_lock(project_id):
            _run_playwright([f"-s={session}", "close"], timeout=30)
    return browser_status(project_id)


def browser_tabs(project: str, max_chars: int | None = None) -> dict[str, Any]:
    native = _native_profile_result(project, "tabs", max_chars=max_chars)
    if native is not None:
        return native
    project_id, config, record = _project_record(project)
    if not bool(config.get("execution_enabled", False)):
        raise ConfigError("Browser evidence capture is disabled")
    if not project_enabled(project_id):
        raise ConfigError(f"Project '{project_id}' is disabled")
    if not bool(record.get("allowed", False)):
        raise ConfigError(f"Browser is not allowed for project '{project_id}'")

    session = _session_name(record)
    listing = _list_output()
    if not _session_is_open(session, listing):
        raise ConfigError(
            f"Browser session '{session}' is not open. "
            f"Run 'work.ps1 browser-open -Project {project_id}' first."
        )

    maximum = int(max_chars or config.get("tabs_max_chars", 1600))
    with _browser_lock(project_id):
        completed = _run_playwright([f"-s={session}", "tab-list"])
    output = _bounded((completed.stdout or completed.stderr or ""), maximum)
    return {
        "project": project_id,
        "session": session,
        "browser": str(record.get("browser") or ""),
        "tabs": output,
        "actual_chars": len(output),
        "max_chars": maximum,
    }


def _snapshot_path_from_output(text: str) -> Path | None:
    patterns = (
        r"\[Snapshot\]\(([^)]+)\)",
        r"(?im)^\s*(?:snapshot|file)\s*:\s*(.+\.ya?ml)\s*$",
        r"(?i)(\.playwright-cli[\\/][^\s\])]+\.ya?ml)",
    )
    for pattern in patterns:
        match = re.search(pattern, text)
        if not match:
            continue
        raw = match.group(1).strip().strip("'\"")
        normalized = raw.replace("\\", os.sep).replace("/", os.sep)
        candidate = Path(normalized)
        if not candidate.is_absolute():
            candidate = (control_root() / candidate).resolve()
        else:
            candidate = candidate.resolve()
        if is_within(candidate, (control_root() / ".playwright-cli").resolve()) and candidate.is_file():
            return candidate
    return None


def browser_snapshot(project: str, max_chars: int | None = None) -> dict[str, Any]:
    native = _native_profile_result(project, "snapshot", max_chars=max_chars)
    if native is not None:
        return native
    project_id, config, record = _project_record(project)
    if not bool(config.get("execution_enabled", False)):
        raise ConfigError("Browser evidence capture is disabled")
    if not project_enabled(project_id):
        raise ConfigError(f"Project '{project_id}' is disabled")
    if not bool(record.get("allowed", False)):
        raise ConfigError(f"Browser is not allowed for project '{project_id}'")

    session = _session_name(record)
    listing = _list_output()
    if not _session_is_open(session, listing):
        raise ConfigError(
            f"Browser session '{session}' is not open. "
            f"Run 'work.ps1 browser-open -Project {project_id}' first."
        )

    maximum = int(max_chars or config.get("snapshot_max_chars", 5000))
    with _browser_lock(project_id):
        completed = _run_playwright([f"-s={session}", "snapshot"])

    output = (completed.stdout or completed.stderr or "").strip()
    snapshot_path = _snapshot_path_from_output(output)
    snapshot_text = ""
    if snapshot_path is not None:
        snapshot_text = snapshot_path.read_text(
            encoding="utf-8-sig",
            errors="replace",
        )
        sanitized, count = redact_secrets(snapshot_text)
        if count:
            # The CLI briefly owns the raw capture; sanitize before exposing or
            # retaining it. Do not return evidence if persistence fails.
            try:
                snapshot_path.write_text(sanitized, encoding="utf-8")
            except OSError as exc:
                raise ConfigError("Could not sanitize captured browser evidence") from exc
            snapshot_text = sanitized
    if not snapshot_text:
        snapshot_text = output

    bounded_snapshot = _bounded(snapshot_text, maximum)
    return {
        "project": project_id,
        "session": session,
        "browser": str(record.get("browser") or ""),
        "snapshot_path": str(snapshot_path) if snapshot_path else None,
        "snapshot": bounded_snapshot,
        "actual_chars": len(bounded_snapshot),
        "max_chars": maximum,
    }


def browser_find(
    project: str,
    text: str,
    max_chars: int = 2500,
) -> dict[str, Any]:
    native = _native_profile_result(project, "find", value=text, max_chars=max_chars)
    if native is not None:
        return native
    project_id, config, record = _project_record(project)
    query = text.replace("\x00", "").strip()
    if not query:
        raise ConfigError("Browser find text cannot be empty")
    if len(query) > 500:
        raise ConfigError("Browser find text is too large")
    if not bool(config.get("execution_enabled", False)):
        raise ConfigError("Browser evidence capture is disabled")
    if not project_enabled(project_id):
        raise ConfigError(f"Project '{project_id}' is disabled")
    if not bool(record.get("allowed", False)):
        raise ConfigError(f"Browser is not allowed for project '{project_id}'")

    session = _session_name(record)
    listing = _list_output()
    if not _session_is_open(session, listing):
        raise ConfigError(
            f"Browser session '{session}' is not open. "
            f"Run 'work.ps1 browser-open -Project {project_id}' first."
        )

    with _browser_lock(project_id):
        completed = _run_playwright([f"-s={session}", "find", query])
    output = _bounded((completed.stdout or completed.stderr or ""), int(max_chars))
    return {
        "project": project_id,
        "session": session,
        "query": _bounded(query, 500),
        "result": output,
        "actual_chars": len(output),
        "max_chars": int(max_chars),
    }


def capture_browser_evidence(
    project: str,
    *,
    query: str = "",
    max_chars: int | None = None,
) -> dict[str, Any]:
    project_id, config, record = _project_record(project)
    maximum = int(max_chars or config.get("snapshot_max_chars", 5000))
    maximum = max(800, min(maximum, 7000))

    tabs_budget = min(
        int(config.get("tabs_max_chars", 1600)),
        max(500, int(maximum * 0.26)),
    )
    snapshot_budget = max(500, maximum - tabs_budget - 120)

    tabs = browser_tabs(project_id, max_chars=tabs_budget)
    snapshot = browser_snapshot(project_id, max_chars=snapshot_budget)

    rendered = (
        "## BROWSER TABS\n"
        + (tabs.get("tabs") or "<no tabs>")
        + "\n\n## ACTIVE PAGE SNAPSHOT\n"
        + (snapshot.get("snapshot") or "<snapshot unavailable>")
    )
    rendered = _bounded(rendered, maximum)

    return {
        "project": project_id,
        "session": _session_name(record),
        "browser": str(record.get("browser") or ""),
        "profile": str(_profile_path(record)),
        "evidence": rendered,
        "actual_chars": len(rendered),
        "max_chars": maximum,
        "read_only": True,
        "query": _bounded(query, 500),
    }


def _save_project_runtime(
    project_id: str,
    config: dict[str, Any],
    *,
    interactive_enabled: bool | None = None,
    write_enabled: bool | None = None,
) -> dict[str, Any]:
    record = config.get("projects", {}).get(project_id)
    if not isinstance(record, dict):
        raise ConfigError(f"Browser project '{project_id}' is not configured")

    if interactive_enabled is not None:
        record["interactive_enabled"] = bool(interactive_enabled)
        if not interactive_enabled:
            record["write_enabled"] = False
    if write_enabled is not None:
        record["write_enabled"] = bool(write_enabled)
        if write_enabled:
            record["interactive_enabled"] = True

    config.setdefault("write_actions", {})["enabled"] = any(
        bool(item.get("write_enabled", False))
        for item in config.get("projects", {}).values()
        if isinstance(item, dict)
    )
    save_browser(config)
    return browser_status(project_id)


def browser_set_interactive(
    project: str,
    enabled: bool,
    confirmation: str | None = None,
) -> dict[str, Any]:
    project_id, config, record = _project_record(project)
    if enabled:
        if not bool(config.get("execution_enabled", False)):
            raise ConfigError(
                "Browser read-only execution is disabled. Run browser-enable first."
            )
        if not project_enabled(project_id) or not bool(record.get("allowed", False)):
            raise ConfigError(f"Browser is not available for project '{project_id}'")
        if confirmation != "ENABLE-BROWSER-INTERACTIVE":
            raise ConfigError(
                "Enabling interactive browser navigation requires "
                "--confirm ENABLE-BROWSER-INTERACTIVE"
            )
    return _save_project_runtime(
        project_id,
        config,
        interactive_enabled=bool(enabled),
    )


def browser_set_write(
    project: str,
    enabled: bool,
    confirmation: str | None = None,
) -> dict[str, Any]:
    project_id, config, record = _project_record(project)
    if enabled:
        if not bool(config.get("execution_enabled", False)):
            raise ConfigError("Browser read-only execution is disabled")
        if not bool(record.get("interactive_enabled", False)):
            raise ConfigError(
                "Interactive browser navigation must be enabled before write staging."
            )
        if confirmation != "ENABLE-BROWSER-WRITE-STAGING":
            raise ConfigError(
                "Enabling browser data-entry staging requires "
                "--confirm ENABLE-BROWSER-WRITE-STAGING"
            )
    return _save_project_runtime(
        project_id,
        config,
        write_enabled=bool(enabled),
    )


def _approval_dir() -> Path:
    path = control_root() / "browser" / "approvals"
    path.mkdir(parents=True, exist_ok=True)
    return path


def _approval_path(project_id: str) -> Path:
    return _approval_dir() / f"{project_id}.json"


def _task_approval_mode(project: str | None = None, session: str | None = None) -> str:
    scope = _task_scope(project, session) if project else None
    return "full" if scope and scope.get("approval_mode") == "full" else "normal"


def _agent_active() -> bool:
    from .authority import worker_context
    return worker_context()


def _origin(url: str | None) -> str | None:
    try:
        parsed = urlparse(url or "")
        if parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username or parsed.password:
            return None
        port = parsed.port
        suffix = f":{port}" if port and port != (443 if parsed.scheme == "https" else 80) else ""
        return f"{parsed.scheme}://{parsed.hostname.lower()}{suffix}"
    except ValueError:
        return None


def _effective_contract(project: str, session: str) -> dict[str, Any]:
    scope = _task_scope(project, session)
    if scope is not None:
        return scope
    _, _, record = _project_record(project)
    return record


def _allowed_origins(project: str, session: str, field: str) -> set[str]:
    values = _effective_contract(project, session).get(field, [])
    if not isinstance(values, list):
        raise ConfigError(f"Browser {field} must be a list of explicit origins")
    origins = set()
    for value in values:
        origin = _origin(str(value))
        if origin is None or str(value).rstrip("/") != origin:
            raise ConfigError(f"Browser {field} requires canonical scheme/host/port origins")
        origins.add(origin)
    return origins


def _current_tab_descriptor(session: str) -> dict[str, str | None]:
    completed = _run_playwright([f"-s={session}", "tab-list"])
    output = completed.stdout or completed.stderr or ""
    current_line = ""
    for line in output.splitlines():
        if "(current)" in line:
            current_line = line.strip()
            break

    url_match = re.search(r"\((https?://[^)]+)\)", current_line)
    url = url_match.group(1).strip() if url_match else None
    hostname = urlparse(url).hostname.lower() if url and urlparse(url).hostname else None

    title_match = re.search(r"\[([^\]]*)\]", current_line)
    title = title_match.group(1).strip() if title_match else None
    return {
        "line": current_line or None,
        "url": url,
        "hostname": hostname,
        "title": title,
    }


def _communication_commit_blocked(
    session: str,
    *,
    action: str,
    target_context: str = "",
    value: str = "",
    project: str | None = None,
) -> bool:
    action_name = action.strip().lower()
    # A localized send control is forbidden on every domain, before FULL.
    if action_name == "click" and communication_commit_text(target_context):
        return True
    descriptor = _current_tab_descriptor(session)
    origin = _origin(descriptor.get("url"))
    known_business = bool(project and origin in _allowed_origins(project, session, "noncommunication_origins"))
    # No generic button or shortcut can commit on a communication/unknown site.
    # There is deliberately no icon-only or unrecognized-language escape hatch.
    opaque_surface = is_communication_host(descriptor.get("hostname")) or not known_business
    if action_name == "press" and not _SAFE_KEY_PATTERN.fullmatch(value.strip()):
        return True
    return opaque_surface and action_name == "click"


def _authorize_high_impact(
    project_id: str,
    *,
    action: str,
    target: str,
    session: str,
    target_context: str = "",
    value: str = "",
) -> str:
    if _communication_commit_blocked(
        session,
        action=action,
        target_context=target_context,
        value=value,
        project=project_id,
    ):
        raise ConfigError(
            "Communication Send/Post/Publish is always manual. An unknown origin or "
            "unidentified control cannot commit; bind a verified noncommunication origin "
            "in the task contract before using business mutations."
        )
    origin = _origin(_current_tab_descriptor(session).get("url"))
    if origin not in _allowed_origins(project_id, session, "noncommunication_origins"):
        raise ConfigError("Mutation requires a verified noncommunication origin bound to this task")
    if action == "click":
        match = re.match(r'^\s*-?\s*(button|link|menuitem)\s+"([^"\n]+)"', target_context)
        named_business = bool(match and match[2].strip().casefold() in _BUSINESS_CONTROL_NAMES)
        contracts = _effective_contract(project_id, session).get("business_controls", [])
        if not isinstance(contracts, list):
            raise ConfigError("business_controls must be a list of reviewed controls")
        explicit_business = bool(match and any(isinstance(item, dict) and
            item.get("origin") == origin and item.get("role") == match[1] and
            item.get("name") == match[2] and item.get("kind") == "business-mutation"
            for item in contracts))
        if not named_business and not explicit_business:
            raise ConfigError("Unidentified business control: add a reviewed origin/role/name contract; communication remains manual")
    if _task_approval_mode(project_id, session) == "full":
        return "full-task"
    binding = _action_binding(project_id, action, target, session, target_context, value)
    _consume_approval(project_id, action, target, binding=binding)
    return "one-time"


def _digest(value: Any) -> str:
    encoded = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _snapshot_text(project: str) -> str:
    snapshot = browser_snapshot(project, max_chars=7000)
    path_value = snapshot.get("snapshot_path")
    if path_value:
        path = Path(str(path_value)).resolve()
        if not is_within(path, (control_root() / ".playwright-cli").resolve()):
            raise ConfigError("Snapshot path is outside the controlled snapshot directory")
        if path.is_file():
            return path.read_text(encoding="utf-8-sig", errors="replace")
    return str(snapshot.get("snapshot") or "")


def _action_binding(project: str, action: str, target: str, session: str,
                    context: str, value: str = "") -> dict[str, str]:
    descriptor = _current_tab_descriptor(session)
    if not descriptor.get("url") or not descriptor.get("line"):
        raise ConfigError("Approval requires an identified current tab and URL")
    scope = _task_scope(project, session) or {}
    return {
        "project": project,
        "task_id": str(scope.get("task_id") or scope.get("packet_id") or "host"),
        "session": session,
        "action": action,
        "target": target,
        "tab_sha256": _digest(descriptor),
        "url_sha256": _digest(descriptor["url"]),
        "context_sha256": _digest(context),
        "snapshot_sha256": _digest(_snapshot_text(project)),
        "value_sha256": _digest(value),
    }


def browser_approve(
    project: str,
    *,
    action: str,
    target: str,
    confirmation: str,
    minutes: int = 10,
    value: str | None = None,
    task_id: str | None = None,
) -> dict[str, Any]:
    project_id = normalize_project(project)
    action_name = action.strip().lower()
    target_value = target.replace("\x00", "").strip()
    if _agent_active() or _task_scope(project_id) is not None:
        raise ConfigError(
            "Workers cannot issue human approvals. "
            "The user must run browser-approve from their own shell."
        )
    if confirmation != "APPROVE-BROWSER-HIGH-IMPACT":
        raise ConfigError(
            "High-impact browser approval requires "
            "--confirm APPROVE-BROWSER-HIGH-IMPACT"
        )
    if action_name not in {"click", "fill", "select", "check", "uncheck"}:
        raise ConfigError("This action does not use high-impact approval")
    if not target_value or len(target_value) > 200:
        raise ConfigError("Approval target is missing or too large")
    if task_id is not None and not re.fullmatch(r"[A-Za-z0-9_.-]{1,160}", task_id):
        raise ConfigError("Approval task ID is invalid")
    minutes = max(1, min(int(minutes), 30))
    expires = datetime.now(timezone.utc) + timedelta(minutes=minutes)
    project_id, _, _, session = _require_browser_action_ready(project_id, write=action_name != "click")
    with _browser_lock(project_id):
        context = _snapshot_ref_context(project_id, target_value)
        if target_value.startswith("f"):
            raise ConfigError("Frame origin cannot be verified by this adapter; cross-frame commits are disabled")
        if _communication_commit_blocked(session, action=action_name, target_context=context, project=project_id):
            raise ConfigError("Communication commits and unknown origins cannot be approved")
        if _origin(_current_tab_descriptor(session).get("url")) not in _allowed_origins(project_id, session, "noncommunication_origins"):
            raise ConfigError("Approval requires a bound noncommunication origin")
        binding = _action_binding(project_id, action_name, target_value, session, context, value or "")
        if task_id is not None:
            binding["task_id"] = task_id
        payload = {
            "version": 2,
            "nonce": uuid.uuid4().hex,
            "project": project_id,
            "action": action_name,
            "target": target_value,
            "expires_at": expires.isoformat(),
            "one_time": True,
            "binding": binding,
        }
        save_json(_approval_path(project_id), payload)
    return payload


def browser_approval_status(project: str) -> dict[str, Any]:
    project_id = normalize_project(project)
    _task_scope(project_id)
    path = _approval_path(project_id)
    if not path.exists():
        return {"project": project_id, "active": False}
    try:
        data = load_json(path)
        expires = datetime.fromisoformat(str(data.get("expires_at")))
        if expires.tzinfo is None:
            expires = expires.replace(tzinfo=timezone.utc)
        active = expires > datetime.now(timezone.utc) and data.get("version") == 2 and bool(data.get("binding"))
    except (ConfigError, ValueError, TypeError):
        active = False
        data = {}
    if not active:
        # Status is read-only. Removing an expired record here could race a
        # newly issued approval and delete the replacement after the read.
        return {"project": project_id, "active": False}
    return {
        "project": project_id,
        "active": True,
        "action": data.get("action"),
        "target": data.get("target"),
        "expires_at": data.get("expires_at"),
        "binding": data.get("binding"),
        "nonce": data.get("nonce"),
    }


def _consume_approval(project_id: str, action: str, target: str, *, binding: dict[str, str] | None = None) -> None:
    status = browser_approval_status(project_id)
    if (
        not status.get("active")
        or status.get("action") != action
        or status.get("target") != target
        or not binding
        or status.get("binding") != binding
    ):
        raise ConfigError(
            "High-impact browser action requires one-time approval. Run: "
            f"work.ps1 browser-approve --project {project_id} "
            f"--action {action} --target {target!r} "
            "--confirm APPROVE-BROWSER-HIGH-IMPACT"
        )
    # Reserve once by atomic rename before the side effect. A crash consumes the
    # approval; it never silently retries an action with an uncertain outcome.
    consumed = _approval_dir() / f"consumed-{uuid.uuid4().hex}.json"
    try:
        os.replace(_approval_path(project_id), consumed)
        reserved = load_json(consumed)
        if reserved.get("nonce") != status.get("nonce") or reserved.get("binding") != binding:
            raise ConfigError("Approval changed while being consumed")
    except OSError as exc:
        raise ConfigError("Could not atomically consume approval; no action executed") from exc
    finally:
        if consumed.exists():
            try:
                consumed.unlink()
            except OSError:
                pass  # Already consumed; this file cannot authorize an action.


def _require_browser_action_ready(
    project: str,
    *,
    write: bool = False,
) -> tuple[str, dict[str, Any], dict[str, Any], str]:
    project_id, config, record = _project_record(project)
    scope = _task_scope(project_id, _session_name(record))
    broker_interaction = bool(scope and scope.get("state") == "RUNNING" and scope.get("mode") == "browser")
    if scope is not None and not broker_interaction:
        raise ConfigError("Task scope does not grant browser interaction")
    if not bool(config.get("execution_enabled", False)):
        raise ConfigError("Browser execution is disabled")
    if not project_enabled(project_id):
        raise ConfigError(f"Project '{project_id}' is disabled")
    if not bool(record.get("allowed", False)):
        raise ConfigError(f"Browser is not allowed for project '{project_id}'")
    if not broker_interaction and not bool(record.get("interactive_enabled", False)):
        raise ConfigError(
            f"Interactive browser actions are disabled for '{project_id}'"
        )
    if write and not broker_interaction and not bool(record.get("write_enabled", False)):
        raise ConfigError(
            f"Browser write staging is disabled for '{project_id}'"
        )
    session = _session_name(record)
    listing = _list_output()
    if not _session_is_open(session, listing):
        raise ConfigError(
            f"Browser session '{session}' is not open. Run browser-open first."
        )
    return project_id, config, record, session


def _open_hosts(session: str) -> set[str]:
    completed = _run_playwright([f"-s={session}", "tab-list"])
    output = completed.stdout or completed.stderr or ""
    hosts: set[str] = set()
    for raw_url in re.findall(r"https?://[^)\s]+", output):
        parsed = urlparse(raw_url.rstrip(".,]"))
        if parsed.hostname:
            hosts.add(parsed.hostname.lower())
    return hosts


def _validate_navigation_url(session: str, url: str, project: str | None = None) -> str:
    cleaned = url.replace("\x00", "").strip()
    parsed = urlparse(cleaned)
    origin = _origin(cleaned)
    if origin is None:
        raise ConfigError("Browser navigation requires an http(s) URL")
    allowed = _allowed_origins(project, session, "allowed_origins") if project else set()
    if origin not in allowed:
        raise ConfigError(
            "Navigation requires a scheme/host/port origin bound to this project/task. "
            "Open tabs do not grant permission to new origins."
        )
    if _HIGH_IMPACT_PATTERN.search(parsed.path + " " + parsed.query) or communication_commit_text(parsed.path):
        raise ConfigError("Navigation URL may perform a mutation; use a reviewed application adapter")
    return cleaned


def _snapshot_ref_context(project: str, target: str) -> str:
    if not re.fullmatch(r"(?:f\d+)?e\d+", target):
        raise ConfigError("Browser target must be a Playwright ref such as e123 or f3e29")
    text = _snapshot_text(project)
    pattern = re.compile(rf"\[ref={re.escape(target)}\]")
    matches = [line.strip() for line in text.splitlines() if pattern.search(line)]
    if len(matches) != 1:
        raise ConfigError(f"Target ref '{target}' must occur exactly once in the current snapshot")
    return matches[0]


def _click_requires_approval(context: str) -> bool:
    if "\n" in context or _HIGH_IMPACT_PATTERN.search(context) or communication_commit_text(context):
        return True
    if not _SAFE_NAV_ROLE_PATTERN.search(context):
        return True
    return False


def _ensure_not_sensitive_field(context: str) -> None:
    if _SENSITIVE_FIELD_PATTERN.search(context):
        raise ConfigError(
            "Entering credentials, MFA, tokens, secrets, or keys through an AI browser action is prohibited."
        )


def _field_contract(project: str, session: str, context: str, action: str) -> dict[str, Any]:
    _ensure_not_sensitive_field(context)
    match = re.match(r'^\s*-?\s*(textbox|combobox|checkbox)\s+"([^"\n]+)"', context)
    if not match:
        raise ConfigError("Input requires an explicitly identified, named field; blind input is disabled")
    origin = _origin(_current_tab_descriptor(session).get("url"))
    fields = _effective_contract(project, session).get("staging_fields", [])
    if not isinstance(fields, list):
        raise ConfigError("staging_fields must be a list of reviewed field contracts")
    for field in fields:
        if not isinstance(field, dict):
            continue
        if field.get("origin") == origin and field.get("role") == match[1] and field.get("name") == match[2]:
            if field.get("kind") not in {"draft", "plain-text"}:
                continue
            if field.get("kind") == "draft" and (action != "fill" or match[1] != "textbox" or field.get("allow_autosave") is not False):
                raise ConfigError("Draft staging requires a reviewed textbox without autosave")
            return field
    raise ConfigError("Input field has no reviewed origin/role/name contract; authentication remains manual")


def browser_action(
    project: str,
    *,
    action: str,
    target: str | None = None,
    value: str | None = None,
    url: str | None = None,
    tab: int | None = None,
    max_chars: int = 2500,
) -> dict[str, Any]:
    native = _native_profile_result(project, action, target=target, value=value, url=url, max_chars=max_chars)
    if native is not None:
        return native
    # Lock inspection, authorization, consumption and execution together. The
    # page/user may still change state outside this lock: this is not a DOM CAS.
    project_id = normalize_project(project)
    with _browser_lock(project_id):
        return _browser_action_locked(project_id, action=action, target=target, value=value,
                                      url=url, tab=tab, max_chars=max_chars)


def _browser_action_locked(
    project: str,
    *,
    action: str,
    target: str | None = None,
    value: str | None = None,
    url: str | None = None,
    tab: int | None = None,
    max_chars: int = 2500,
) -> dict[str, Any]:
    action_name = action.strip().lower()
    if target and target.startswith("f") and action_name in {"click", "fill", "select", "check", "uncheck"}:
        raise ConfigError("Frame origin cannot be verified by this adapter; cross-frame input is disabled")
    maximum = max(200, min(int(max_chars), 5000))

    if action_name in {"tab-select", "go-back", "go-forward", "reload", "goto", "hover", "click"}:
        project_id, _, record, session = _require_browser_action_ready(project)
    elif action_name in {"fill", "select", "check", "uncheck", "press", "type"}:
        project_id, _, record, session = _require_browser_action_ready(project, write=True)
    else:
        raise ConfigError(f"Unsupported controlled browser action: {action_name}")

    arguments: list[str] = [f"-s={session}"]
    approval_used = False
    authorization = "none"
    target_context = ""

    if action_name == "tab-select":
        if tab is None or int(tab) < 0:
            raise ConfigError("--tab is required for tab-select")
        arguments += ["tab-select", str(int(tab))]

    elif action_name in {"go-back", "go-forward", "reload"}:
        arguments += [action_name]

    elif action_name == "goto":
        if not url:
            raise ConfigError("--url is required for goto")
        safe_url = _validate_navigation_url(session, url, project_id)
        arguments += ["goto", safe_url]

    elif action_name == "hover":
        if not target:
            raise ConfigError("--target is required for hover")
        target_context = _snapshot_ref_context(project_id, target)
        arguments += ["hover", target]

    elif action_name == "click":
        if not target:
            raise ConfigError("--target is required for click")
        target_context = _snapshot_ref_context(project_id, target)
        if _communication_commit_blocked(session, action="click", target_context=target_context, project=project_id):
            raise ConfigError("Communication commits are manual; unknown or communication controls cannot be committed")
        if _click_requires_approval(target_context):
            authorization = _authorize_high_impact(
                project_id,
                action="click",
                target=target,
                session=session,
                target_context=target_context,
            )
            approval_used = authorization == "one-time"
        arguments += ["click", target]

    elif action_name == "fill":
        if not target or value is None:
            raise ConfigError("--target and --value are required for fill")
        if len(value) > 4000:
            raise ConfigError("Browser fill value is too large")
        target_context = _snapshot_ref_context(project_id, target)
        contract = _field_contract(project_id, session, target_context, action_name)
        if redact_secrets(value)[1]:
            raise ConfigError("Potential secret values cannot be entered by an AI browser action")
        if contract.get("kind") != "draft":
            authorization = _authorize_high_impact(project_id, action=action_name, target=target,
                session=session, target_context=target_context, value=value)
            approval_used = authorization == "one-time"
        arguments += ["fill", target, value]

    elif action_name == "select":
        if not target or value is None:
            raise ConfigError("--target and --value are required for select")
        target_context = _snapshot_ref_context(project_id, target)
        _field_contract(project_id, session, target_context, action_name)
        if len(value) > 4000 or redact_secrets(value)[1]:
            raise ConfigError("Browser select value is unsafe or too large")
        authorization = _authorize_high_impact(project_id, action=action_name, target=target,
            session=session, target_context=target_context, value=value)
        approval_used = authorization == "one-time"
        arguments += ["select", target, value]

    elif action_name in {"check", "uncheck"}:
        if not target:
            raise ConfigError(f"--target is required for {action_name}")
        target_context = _snapshot_ref_context(project_id, target)
        _field_contract(project_id, session, target_context, action_name)
        authorization = _authorize_high_impact(project_id, action=action_name, target=target,
            session=session, target_context=target_context)
        approval_used = authorization == "one-time"
        arguments += [action_name, target]

    elif action_name == "press":
        key = (value or "").strip()
        if not key:
            raise ConfigError("--value is required for press")
        if not _SAFE_KEY_PATTERN.fullmatch(key):
            raise ConfigError("Blind non-navigation key presses are disabled; final communication is always manual")
        arguments += ["press", key]

    elif action_name == "type":
        raise ConfigError("Blind type is disabled; use fill with an explicit reviewed field target")

    with _browser_lock(project_id):
        completed = _run_playwright(arguments, timeout=60)

    output = _bounded((completed.stdout or completed.stderr or ""), maximum)
    return {
        "project": project_id,
        "session": session,
        "browser": str(record.get("browser") or ""),
        "action": action_name,
        "target": target,
        "approval_used": approval_used,
        "authorization": authorization,
        "approval_mode": _task_approval_mode(project_id, session),
        "target_context": _bounded(target_context, 700) if target_context else None,
        "result": output,
        "actual_chars": len(output),
        "max_chars": maximum,
    }
