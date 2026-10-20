from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import time
from contextlib import contextmanager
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
    r"transfer|invite|disable|enable|reset|archive|trash|terminate|sign)\b",
    re.IGNORECASE,
)

_SAFE_NAV_ROLE_PATTERN = re.compile(
    r"\b(link|tab|treeitem|menuitem|navigation|breadcrumb)\b",
    re.IGNORECASE,
)

_SENSITIVE_FIELD_PATTERN = re.compile(
    r"\b(password|passcode|mfa|otp|one[- ]time|token|secret|api[- ]?key|"
    r"private[- ]?key|credential)\b",
    re.IGNORECASE,
)

_SAFE_KEY_PATTERN = re.compile(
    r"^(escape|tab|arrow(up|down|left|right)|page(up|down)|home|end)$",
    re.IGNORECASE,
)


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
    return project_id, config, record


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
            f"{details[:800]}"
        )
    return completed


def _browser_lock_path(project_id: str) -> Path:
    locks = control_root() / "locks"
    locks.mkdir(parents=True, exist_ok=True)
    return locks / f"browser-{project_id}.lock"


@contextmanager
def _browser_lock(project_id: str, stale_seconds: int = 900) -> Iterator[None]:
    path = _browser_lock_path(project_id)
    now = time.time()
    if path.exists():
        try:
            age = now - path.stat().st_mtime
        except OSError:
            age = 0
        if age > stale_seconds:
            try:
                path.unlink()
            except OSError:
                pass

    try:
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    except FileExistsError as exc:
        raise ConfigError(
            f"Browser session for '{project_id}' is already in use. "
            f"Lock: {path}"
        ) from exc

    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(
                json.dumps(
                    {
                        "project": project_id,
                        "pid": os.getpid(),
                        "created_at": time.time(),
                    }
                )
            )
        yield
    finally:
        try:
            path.unlink()
        except FileNotFoundError:
            pass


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
    clean = text.replace("\x00", "").strip()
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


def browser_status(project: str) -> dict[str, Any]:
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
        "playwright_list": _bounded(listing, 2500),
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
        if is_within(candidate, control_root()) and candidate.exists():
            return candidate
    return None


def browser_snapshot(project: str, max_chars: int | None = None) -> dict[str, Any]:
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
        "query": query,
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
        "query": query[:500],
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


def _task_approval_mode() -> str:
    value = os.environ.get("AI_CONTROL_APPROVAL_MODE", "normal").strip().lower()
    return "full" if value == "full" else "normal"


def _agent_active() -> bool:
    return os.environ.get("AI_CONTROL_AGENT_ACTIVE", "").strip() == "1"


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
) -> bool:
    descriptor = _current_tab_descriptor(session)
    if not is_communication_host(descriptor.get("hostname")):
        return False

    action_name = action.strip().lower()
    if action_name == "click":
        return communication_commit_text(target_context)
    if action_name == "press":
        key = value.strip().lower().replace(" ", "")
        return key in {
            "enter",
            "control+enter",
            "ctrl+enter",
            "meta+enter",
            "command+enter",
            "cmd+enter",
        }
    return False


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
    ):
        raise ConfigError(
            "Communication Send/Post/Publish is always manual. "
            "Leave the drafted message visible and ask the user to send it."
        )

    if _task_approval_mode() == "full":
        return "full-task"

    _consume_approval(project_id, action, target)
    return "one-time"


def browser_approve(
    project: str,
    *,
    action: str,
    target: str,
    confirmation: str,
    minutes: int = 10,
) -> dict[str, Any]:
    project_id = normalize_project(project)
    action_name = action.strip().lower()
    target_value = target.replace("\x00", "").strip()
    if _agent_active() and _task_approval_mode() != "full":
        raise ConfigError(
            "Agents cannot self-approve protected actions in NORMAL mode. "
            "The user must run browser-approve from their own shell."
        )
    if confirmation != "APPROVE-BROWSER-HIGH-IMPACT":
        raise ConfigError(
            "High-impact browser approval requires "
            "--confirm APPROVE-BROWSER-HIGH-IMPACT"
        )
    if action_name not in {"click", "press", "type"}:
        raise ConfigError("This action does not use high-impact approval")
    if not target_value or len(target_value) > 200:
        raise ConfigError("Approval target is missing or too large")
    minutes = max(1, min(int(minutes), 30))
    expires = datetime.now(timezone.utc) + timedelta(minutes=minutes)
    payload = {
        "project": project_id,
        "action": action_name,
        "target": target_value,
        "expires_at": expires.isoformat(),
        "one_time": True,
    }
    save_json(_approval_path(project_id), payload)
    return payload


def browser_approval_status(project: str) -> dict[str, Any]:
    project_id = normalize_project(project)
    path = _approval_path(project_id)
    if not path.exists():
        return {"project": project_id, "active": False}
    try:
        data = load_json(path)
        expires = datetime.fromisoformat(str(data.get("expires_at")))
        if expires.tzinfo is None:
            expires = expires.replace(tzinfo=timezone.utc)
        active = expires > datetime.now(timezone.utc)
    except (ConfigError, ValueError, TypeError):
        active = False
        data = {}
    if not active:
        try:
            path.unlink()
        except OSError:
            pass
        return {"project": project_id, "active": False}
    return {
        "project": project_id,
        "active": True,
        "action": data.get("action"),
        "target": data.get("target"),
        "expires_at": data.get("expires_at"),
    }


def _consume_approval(project_id: str, action: str, target: str) -> None:
    status = browser_approval_status(project_id)
    if (
        not status.get("active")
        or status.get("action") != action
        or status.get("target") != target
    ):
        raise ConfigError(
            "High-impact browser action requires one-time approval. Run: "
            f"work.ps1 browser-approve --project {project_id} "
            f"--action {action} --target {target!r} "
            "--confirm APPROVE-BROWSER-HIGH-IMPACT"
        )
    try:
        _approval_path(project_id).unlink()
    except OSError:
        pass


def _require_browser_action_ready(
    project: str,
    *,
    write: bool = False,
) -> tuple[str, dict[str, Any], dict[str, Any], str]:
    project_id, config, record = _project_record(project)
    if not bool(config.get("execution_enabled", False)):
        raise ConfigError("Browser execution is disabled")
    if not project_enabled(project_id):
        raise ConfigError(f"Project '{project_id}' is disabled")
    if not bool(record.get("allowed", False)):
        raise ConfigError(f"Browser is not allowed for project '{project_id}'")
    if not bool(record.get("interactive_enabled", False)):
        raise ConfigError(
            f"Interactive browser actions are disabled for '{project_id}'"
        )
    if write and not bool(record.get("write_enabled", False)):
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


def _validate_navigation_url(session: str, url: str) -> str:
    cleaned = url.replace("\x00", "").strip()
    parsed = urlparse(cleaned)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise ConfigError("Browser navigation requires an http(s) URL")
    allowed_hosts = _open_hosts(session)
    if parsed.hostname.lower() not in allowed_hosts:
        raise ConfigError(
            f"Cross-origin navigation blocked for host '{parsed.hostname}'. "
            "Open the destination manually once so it becomes an approved session origin."
        )
    return cleaned


def _snapshot_ref_context(project: str, target: str) -> str:
    if not re.fullmatch(r"(?:f\d+)?e\d+", target):
        raise ConfigError("Browser target must be a Playwright ref such as e123 or f3e29")
    snapshot = browser_snapshot(project, max_chars=7000)
    path_value = snapshot.get("snapshot_path")
    if path_value:
        path = Path(str(path_value))
        if path.exists():
            text = path.read_text(encoding="utf-8-sig", errors="replace")
        else:
            text = str(snapshot.get("snapshot") or "")
    else:
        text = str(snapshot.get("snapshot") or "")

    lines = text.splitlines()
    matches = [index for index, line in enumerate(lines) if f"ref={target}" in line]
    if not matches:
        raise ConfigError(f"Target ref '{target}' is not present in the current snapshot")
    index = matches[0]
    start = max(0, index - 2)
    end = min(len(lines), index + 3)
    return "\n".join(lines[start:end]).strip()


def _click_requires_approval(context: str) -> bool:
    if _HIGH_IMPACT_PATTERN.search(context):
        return True
    if not _SAFE_NAV_ROLE_PATTERN.search(context):
        return True
    return False


def _ensure_not_sensitive_field(context: str) -> None:
    if _SENSITIVE_FIELD_PATTERN.search(context):
        raise ConfigError(
            "Entering credentials, MFA, tokens, secrets, or keys through an AI browser action is prohibited."
        )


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
    action_name = action.strip().lower()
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
        safe_url = _validate_navigation_url(session, url)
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
        _ensure_not_sensitive_field(target_context)
        arguments += ["fill", target, value]

    elif action_name == "select":
        if not target or value is None:
            raise ConfigError("--target and --value are required for select")
        target_context = _snapshot_ref_context(project_id, target)
        _ensure_not_sensitive_field(target_context)
        arguments += ["select", target, value]

    elif action_name in {"check", "uncheck"}:
        if not target:
            raise ConfigError(f"--target is required for {action_name}")
        target_context = _snapshot_ref_context(project_id, target)
        _ensure_not_sensitive_field(target_context)
        arguments += [action_name, target]

    elif action_name == "press":
        key = (value or "").strip()
        if not key:
            raise ConfigError("--value is required for press")
        if not _SAFE_KEY_PATTERN.fullmatch(key):
            authorization = _authorize_high_impact(
                project_id,
                action="press",
                target=key,
                session=session,
                value=key,
            )
            approval_used = authorization == "one-time"
        arguments += ["press", key]

    elif action_name == "type":
        text = value or ""
        if not text:
            raise ConfigError("--value is required for type")
        if len(text) > 4000:
            raise ConfigError("Browser type value is too large")
        # Typing stages data but does not commit it. Final Send/Post/Submit
        # remains protected by click/press controls.
        arguments += ["type", text]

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
        "approval_mode": _task_approval_mode(),
        "target_context": _bounded(target_context, 700) if target_context else None,
        "result": output,
        "actual_chars": len(output),
        "max_chars": maximum,
    }
