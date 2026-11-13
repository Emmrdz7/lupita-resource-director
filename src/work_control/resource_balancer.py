from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import queue
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from .config import ConfigError, control_root, load_json, load_usage, save_json, save_usage
from .policy import parse_timestamp


DEFAULT_CONFIG: dict[str, Any] = {
    "version": 1,
    "enabled": True,
    "disabled_agents": [],
    "refresh_interval_minutes": 15,
    "gitlab_capacity_hint_percent": 65.0,
    "recent_window_hours": 6,
    "ledger_window_hours": 24,
    "max_ledger_entries": 600,
    "cost_units": {
        "economical": 1.0,
        "standard": 2.0,
        "heavy": 4.0,
        "expensive": 8.0,
    },
    "pinned_modes": {
        "browser": "antigravity_gemini",
    },
    "quality_policy": {
        "strict_floor": True,
        "targets": {
            "meeting": {"simple": 1, "normal": 2, "complex": 3, "critical": 4},
            "review": {"simple": 2, "normal": 3, "complex": 4, "critical": 5},
            "build": {"simple": 2, "normal": 4, "complex": 5, "critical": 5},
            "plan": {"simple": 3, "normal": 4, "complex": 5, "critical": 5},
            "critical": {"simple": 5, "normal": 5, "complex": 5, "critical": 5},
            "browser": {"simple": 2, "normal": 3, "complex": 4, "critical": 5}
        },
        "floors": {
            "meeting": {"simple": 1, "normal": 1, "complex": 2, "critical": 3},
            "review": {"simple": 1, "normal": 2, "complex": 3, "critical": 5},
            "build": {"simple": 2, "normal": 3, "complex": 5, "critical": 5},
            "plan": {"simple": 2, "normal": 3, "complex": 5, "critical": 5},
            "critical": {"simple": 5, "normal": 5, "complex": 5, "critical": 5},
            "browser": {"simple": 1, "normal": 2, "complex": 3, "critical": 4}
        }
    },
    "affinity": {
        "meeting": {
            "antigravity_gemini": 18.0,
            "openai": 12.0,
            "gitlab": 10.0,
            "antigravity_claude_gpt": -5.0,
        },
        "review": {
            "gitlab": 25.0,
            "openai": 14.0,
            "antigravity_gemini": 8.0,
            "antigravity_claude_gpt": 4.0,
        },
        "build": {
            "openai": 18.0,
            "antigravity_gemini": 12.0,
            "gitlab": 9.0,
            "antigravity_claude_gpt": 5.0,
        },
        "plan": {
            "openai": 17.0,
            "antigravity_gemini": 15.0,
            "gitlab": 11.0,
            "antigravity_claude_gpt": 12.0,
        },
        "critical": {
            "openai": 17.0,
            "antigravity_gemini": 11.0,
            "gitlab": 10.0,
            "antigravity_claude_gpt": 14.0,
        },
        "browser": {
            "antigravity_gemini": 50.0,
            "openai": -100.0,
            "gitlab": -100.0,
            "antigravity_claude_gpt": -100.0,
        },
    },
}


def resource_config_path() -> Path:
    from .runtime_paths import read_config_path
    return read_config_path("resource-balancer.json")


def resource_ledger_path() -> Path:
    return control_root() / "config" / "resource-ledger.json"


def load_resource_config() -> dict[str, Any] | None:
    path = resource_config_path()
    if not path.exists():
        return None
    data = load_json(path)
    merged = json.loads(json.dumps(DEFAULT_CONFIG))
    for key, value in data.items():
        if isinstance(value, dict) and isinstance(merged.get(key), dict):
            merged[key].update(value)
        else:
            merged[key] = value
    return merged


def _empty_ledger() -> dict[str, Any]:
    return {"version": 1, "events": [], "last_refresh_at": None}


def load_resource_ledger() -> dict[str, Any]:
    path = resource_ledger_path()
    if not path.exists():
        return _empty_ledger()
    try:
        data = load_json(path)
    except ConfigError:
        return _empty_ledger()
    if not isinstance(data.get("events"), list):
        data["events"] = []
    return data


def save_resource_ledger(data: dict[str, Any]) -> None:
    save_json(resource_ledger_path(), data)


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso_now() -> str:
    return _now().astimezone().isoformat(timespec="seconds")


def _run(command: list[str], *, timeout: int = 30) -> subprocess.CompletedProcess[str] | None:
    program = shutil.which(command[0])
    if not program:
        return None
    resolved = [program] + command[1:]
    try:
        return subprocess.run(
            resolved,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None


def _group_from_label(text: str) -> str | None:
    lowered = text.lower()
    if "claude" in lowered or "gpt" in lowered or "third party" in lowered or "3p" in lowered:
        return "antigravity_claude_gpt"
    if "gemini" in lowered:
        return "antigravity_gemini"
    return None


def _percent_value(key: str, value: Any) -> float | None:
    if not isinstance(value, (int, float)):
        return None
    lowered = key.lower().replace("-", "_")
    number = float(value)
    if "remaining" in lowered and "fraction" in lowered:
        number *= 100.0
    elif "remaining" in lowered and ("percent" in lowered or "percentage" in lowered):
        pass
    elif lowered in {"percentage", "remaining", "remaining_percent", "remainingpercentage"}:
        if 0.0 <= number <= 1.0 and lowered == "remaining":
            number *= 100.0
    else:
        return None
    if 0.0 <= number <= 100.0:
        return number
    return None


def _walk_quota_values(value: Any, inherited_group: str | None = None) -> dict[str, list[float]]:
    found: dict[str, list[float]] = {
        "antigravity_gemini": [],
        "antigravity_claude_gpt": [],
    }

    def walk(node: Any, group: str | None) -> None:
        if isinstance(node, dict):
            local_group = group
            labels: list[str] = []
            for key in ("display_name", "displayName", "name", "title", "group", "description", "label"):
                if key in node and isinstance(node[key], str):
                    labels.append(node[key])
            label_group = _group_from_label(" ".join(labels))
            if label_group:
                local_group = label_group
            for key, child in node.items():
                if local_group:
                    percent = _percent_value(str(key), child)
                    if percent is not None:
                        found[local_group].append(percent)
                walk(child, local_group)
        elif isinstance(node, list):
            for child in node:
                walk(child, group)

    walk(value, inherited_group)
    return found


def _collect_strings(value: Any) -> list[str]:
    output: list[str] = []
    if isinstance(value, str):
        output.append(value)
    elif isinstance(value, dict):
        for item in value.values():
            output.extend(_collect_strings(item))
    elif isinstance(value, list):
        for item in value:
            output.extend(_collect_strings(item))
    return output


def _text_group_percentages(text: str) -> dict[str, list[float]]:
    result = {
        "antigravity_gemini": [],
        "antigravity_claude_gpt": [],
    }
    normalized = text.replace("\r", "\n")
    lowered = normalized.lower()

    anchors = [
        ("antigravity_gemini", ["gemini models", "gemini"]),
        ("antigravity_claude_gpt", ["claude and gpt models", "claude and gpt", "claude/gpt"]),
    ]

    for group, labels in anchors:
        positions = [lowered.find(label) for label in labels if lowered.find(label) >= 0]
        if not positions:
            continue
        start = min(positions)
        end = len(normalized)
        for other_group, other_labels in anchors:
            if other_group == group:
                continue
            other_positions = [lowered.find(label, start + 1) for label in other_labels]
            other_positions = [p for p in other_positions if p >= 0]
            if other_positions:
                end = min(end, min(other_positions))
        segment = normalized[start:end]
        for match in re.finditer(r"(?<!\d)(\d{1,3}(?:\.\d+)?)\s*%", segment):
            number = float(match.group(1))
            if 0 <= number <= 100:
                result[group].append(number)

    return result


def _parse_antigravity_usage(stdout: str) -> dict[str, float]:
    values = {
        "antigravity_gemini": [],
        "antigravity_claude_gpt": [],
    }
    payload: Any = None
    try:
        payload = json.loads(stdout.strip())
    except (json.JSONDecodeError, TypeError):
        payload = None

    if payload is not None:
        structured = _walk_quota_values(payload)
        for group, numbers in structured.items():
            values[group].extend(numbers)
        text_blob = "\n".join(_collect_strings(payload))
    else:
        text_blob = stdout

    textual = _text_group_percentages(text_blob)
    for group, numbers in textual.items():
        values[group].extend(numbers)

    result: dict[str, float] = {}
    for group, numbers in values.items():
        clean = [number for number in numbers if 0.0 <= number <= 100.0]
        if clean:
            # A model pool is constrained by the tightest active window.
            result[group] = round(min(clean), 2)
    return result


def _status_from_remaining(value: float | None) -> str:
    if value is None:
        return "unknown"
    if value >= 60:
        return "green"
    if value >= 30:
        return "yellow"
    return "red"


def _refresh_antigravity(data: dict[str, Any]) -> dict[str, Any]:
    pools = data.setdefault("pools", {})
    completed = _run(
        ["agy", "-p", "/usage", "--output-format", "json", "--print-timeout", "20s"],
        timeout=30,
    )
    result = {"attempted": completed is not None, "updated": []}
    if completed is None or completed.returncode != 0:
        return result

    parsed = _parse_antigravity_usage(completed.stdout)
    for pool in ("antigravity_gemini", "antigravity_claude_gpt"):
        if pool not in parsed:
            continue
        remaining = parsed[pool]
        record = pools.setdefault(pool, {})
        record["remaining_percent"] = remaining
        record["status"] = _status_from_remaining(remaining)
        record["updated_at"] = _iso_now()
        record["source"] = "Antigravity headless /usage refresh (no agent turn)"
        record["auto_refreshed"] = True
        result["updated"].append(pool)
    return result


def _completed_json(completed: subprocess.CompletedProcess[str] | None) -> Any:
    if completed is None or completed.returncode != 0 or not completed.stdout.strip():
        return None
    try:
        return json.loads(completed.stdout)
    except json.JSONDecodeError:
        return None


def _gitlab_reset_at(date_text: str | None, *, end_of_day: bool = False) -> str | None:
    if not date_text:
        return None
    try:
        parsed = datetime.strptime(date_text, "%Y-%m-%d").replace(tzinfo=timezone.utc)
    except ValueError:
        return None
    if end_of_day:
        parsed = parsed + timedelta(days=1) - timedelta(seconds=1)
    else:
        parsed = parsed + timedelta(days=1)
    return parsed.isoformat(timespec="seconds")


def _refresh_gitlab(data: dict[str, Any]) -> dict[str, Any]:
    pools = data.setdefault("pools", {})
    auth = _run(["glab", "auth", "status", "--hostname", "gitlab.com"], timeout=20)
    duo = _run(["glab", "duo", "cli", "--version"], timeout=20)
    available = bool(auth and duo and auth.returncode == 0 and duo.returncode == 0)
    record = pools.setdefault("gitlab", {})
    record["available"] = available
    record["updated_at"] = _iso_now()
    record["auto_refreshed"] = True

    if not available:
        record["remaining_percent"] = None
        record["status"] = "blocked"
        record["source"] = "GitLab Duo CLI availability check failed"
        record["telemetry_detail"] = "GitLab authentication or Duo CLI availability failed."
        return {"attempted": auth is not None or duo is not None, "available": False, "exact": False}

    user_payload = _completed_json(
        _run(["glab", "api", "user", "--hostname", "gitlab.com"], timeout=20)
    )
    groups_payload = _completed_json(
        _run(
            [
                "glab",
                "api",
                "groups?owned=true&top_level_only=true&per_page=100",
                "--hostname",
                "gitlab.com",
            ],
            timeout=25,
        )
    )

    username = user_payload.get("username") if isinstance(user_payload, dict) else None
    groups = groups_payload if isinstance(groups_payload, list) else []
    snapshots: list[dict[str, Any]] = []
    diagnostics: list[str] = []

    if isinstance(username, str) and username and groups:
        for group in groups:
            if not isinstance(group, dict):
                continue

            full_path = group.get("full_path") or group.get("path")
            group_id = group.get("id")
            if not isinstance(full_path, str) or not full_path:
                continue

            group_detail = None
            if group_id is not None:
                group_detail = _completed_json(
                    _run(
                        ["glab", "api", f"groups/{group_id}", "--hostname", "gitlab.com"],
                        timeout=20,
                    )
                )

            trial_ends_on = (
                group_detail.get("trial_ends_on")
                if isinstance(group_detail, dict)
                else group.get("trial_ends_on")
            )
            trial_end_dt = None
            if isinstance(trial_ends_on, str) and trial_ends_on:
                try:
                    trial_end_dt = datetime.strptime(trial_ends_on, "%Y-%m-%d").replace(
                        tzinfo=timezone.utc
                    )
                except ValueError:
                    trial_end_dt = None

            # Stable user-level credit usage fields. For an active Ultimate trial
            # GitLab allocates 24 credits per user, so paidTierTrialCreditsUsed
            # gives an exact remaining percentage without inventing a balance.
            query = f"""
query {{
  subscriptionUsage(namespacePath: {json.dumps(full_path)}) {{
    startDate
    endDate
    creditsUsed
    usersUsage {{
      users(username: {json.dumps(username)}) {{
        nodes {{
          username
          usage {{
            creditsUsed
            paidTierTrialCreditsUsed
          }}
        }}
      }}
    }}
  }}
}}
""".strip()

            gql = _completed_json(
                _run(
                    [
                        "glab",
                        "api",
                        "graphql",
                        "--hostname",
                        "gitlab.com",
                        "-f",
                        f"query={query}",
                    ],
                    timeout=30,
                )
            )
            if not isinstance(gql, dict):
                diagnostics.append(f"{full_path}: GraphQL response unavailable")
                continue
            if gql.get("errors"):
                messages = [
                    str(item.get("message"))
                    for item in gql.get("errors", [])
                    if isinstance(item, dict) and item.get("message")
                ]
                diagnostics.append(f"{full_path}: {'; '.join(messages) or 'GraphQL error'}")
                continue

            subscription = (gql.get("data") or {}).get("subscriptionUsage")
            if not isinstance(subscription, dict):
                diagnostics.append(f"{full_path}: subscriptionUsage unavailable")
                continue

            users_usage = subscription.get("usersUsage") or {}
            users = users_usage.get("users") or {}
            nodes = users.get("nodes") or []
            node = next(
                (
                    item
                    for item in nodes
                    if isinstance(item, dict) and item.get("username") == username
                ),
                None,
            )
            usage = node.get("usage") if isinstance(node, dict) else None

            # Ultimate trial credits are 24 credits/user and valid for the
            # 30-day trial. Detect the active trial from the namespace end date.
            active_trial = bool(
                trial_end_dt is not None
                and trial_end_dt.date() >= _now().date()
            )
            trial_used = (
                usage.get("paidTierTrialCreditsUsed")
                if isinstance(usage, dict)
                else None
            )

            if active_trial and isinstance(trial_used, (int, float)):
                total = 24.0
                used = max(0.0, float(trial_used))
                remaining = max(0.0, min(100.0, ((total - used) / total) * 100.0))
                reset_at = _gitlab_reset_at(str(trial_ends_on), end_of_day=True)
                snapshots.append(
                    {
                        "namespace": full_path,
                        "remaining_percent": round(remaining, 2),
                        "credits_total": total,
                        "credits_used": round(used, 4),
                        "reset_at": reset_at,
                        "reset_kind": "trial-expiry",
                        "trial_active": True,
                        "telemetry_mode": "ultimate-trial-exact",
                    }
                )
                continue

            # We can still expose exact usage if GitLab gives it, but without a
            # documented allocation/cap there is no honest percentage to compute.
            credits_used = usage.get("creditsUsed") if isinstance(usage, dict) else None
            if isinstance(credits_used, (int, float)):
                diagnostics.append(
                    f"{full_path}: usage={float(credits_used):.4f} credits; "
                    "allocation not exposed for an exact remaining percentage"
                )

    if snapshots:
        # Select the tightest exact namespace balance because it is the first
        # one that can block Duo usage.
        snapshots.sort(
            key=lambda item: (
                float(item.get("remaining_percent", 100.0)),
                str(item.get("reset_at") or ""),
            )
        )
        selected = snapshots[0]
        record.update(selected)
        record["status"] = _status_from_remaining(record["remaining_percent"])
        record["source"] = (
            "GitLab GraphQL paidTierTrialCreditsUsed + documented "
            "Ultimate-trial allocation (24 credits/user)"
        )
        record["telemetry_detail"] = "Exact GitLab Ultimate trial balance."
        return {
            "attempted": True,
            "available": True,
            "exact": True,
            "namespace": selected["namespace"],
            "remaining_percent": selected["remaining_percent"],
            "reset_at": selected["reset_at"],
        }

    record["remaining_percent"] = None
    record.pop("credits_total", None)
    record.pop("credits_used", None)
    record.pop("reset_at", None)
    record.pop("reset_kind", None)
    record.pop("namespace", None)
    record["status"] = "unknown"
    record["source"] = (
        "GitLab Duo authenticated/available; exact credit allocation was not "
        "exposed for an owned top-level namespace"
    )
    record["telemetry_detail"] = " | ".join(diagnostics[-4:]) if diagnostics else (
        "Owner-level subscriptionUsage telemetry was not available."
    )
    return {"attempted": True, "available": True, "exact": False}



def _codex_app_server_command() -> list[str] | None:
    """Resolve Codex app-server without relying on fragile Windows npm shims."""
    if os.name == "nt":
        node = shutil.which("node.exe") or shutil.which("node")
        roots: list[Path] = []

        appdata = os.environ.get("APPDATA")
        if appdata:
            roots.append(Path(appdata) / "npm")

        for shim_name in ("codex.cmd", "codex.ps1", "codex.exe"):
            shim = shutil.which(shim_name)
            if shim:
                roots.append(Path(shim).resolve().parent)

        seen: set[str] = set()
        for root in roots:
            key = str(root).lower()
            if key in seen:
                continue
            seen.add(key)
            js = root / "node_modules" / "@openai" / "codex" / "bin" / "codex.js"
            if node and js.exists():
                return [node, str(js), "app-server", "--listen", "stdio://"]

        exe = shutil.which("codex.exe")
        if exe:
            return [exe, "app-server", "--listen", "stdio://"]

        ps1_candidates: list[Path] = []
        if appdata:
            ps1_candidates.append(Path(appdata) / "npm" / "codex.ps1")
        ps1 = shutil.which("codex.ps1")
        if ps1:
            ps1_candidates.append(Path(ps1))

        powershell = shutil.which("powershell.exe")
        if powershell:
            for script in ps1_candidates:
                if script.exists():
                    return [
                        powershell,
                        "-NoProfile",
                        "-ExecutionPolicy",
                        "Bypass",
                        "-File",
                        str(script),
                        "app-server",
                        "--listen",
                        "stdio://",
                    ]

        cmd_path = shutil.which("codex.cmd")
        comspec = os.environ.get("COMSPEC") or shutil.which("cmd.exe")
        if cmd_path and comspec:
            command_text = f'""{cmd_path}" app-server --listen stdio://"'
            return [comspec, "/d", "/s", "/c", command_text]

        return None

    codex = shutil.which("codex")
    if not codex:
        return None
    return [codex, "app-server", "--listen", "stdio://"]


def _codex_command_prefix() -> list[str] | None:
    # Kept for compatibility with older callers/tests: existence means the
    # app-server control plane is launchable.
    command = _codex_app_server_command()
    return command[:] if command else None


def _codex_app_server_snapshot(
    timeout: float = 25.0, *, account: dict[str, Any] | None = None,
    identity_only: bool = False,
) -> dict[str, Any] | None:
    protocol_deadline = time.monotonic() + max(0.05, float(timeout))
    command = _codex_app_server_command()
    if not command:
        return None

    environment = None
    if account is not None:
        from .codex_accounts import account_environment, read_identity
        read_identity(account)
        environment = account_environment(account)
        command = command + ["-c", 'cli_auth_credentials_store="file"',
                             "-c", 'forced_login_method="chatgpt"']

    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        process = subprocess.Popen(
            command,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
            creationflags=creationflags,
            env=environment,
        )
    except OSError as exc:
        return {
            "rate_limits": {},
            "models": {},
            "error": f"Codex app-server launch failed: {exc}",
            "command": command,
        }

    messages: queue.Queue[dict[str, Any] | None] = queue.Queue()
    stderr_lines: list[str] = []

    def stdout_reader() -> None:
        assert process.stdout is not None
        try:
            for line in process.stdout:
                stripped = line.strip()
                if not stripped:
                    continue
                try:
                    payload = json.loads(stripped)
                except json.JSONDecodeError:
                    continue
                if isinstance(payload, dict):
                    messages.put(payload)
        finally:
            messages.put(None)

    def stderr_drain() -> None:
        if process.stderr is None:
            return
        try:
            for line in process.stderr:
                stripped = line.strip()
                if stripped:
                    stderr_lines.append(stripped)
                    if len(stderr_lines) > 40:
                        del stderr_lines[:-40]
        except Exception:
            pass

    threading.Thread(target=stdout_reader, daemon=True).start()
    threading.Thread(target=stderr_drain, daemon=True).start()

    def send(payload: dict[str, Any]) -> bool:
        if process.stdin is None:
            return False
        message = {"jsonrpc": "2.0", **payload}
        try:
            process.stdin.write(json.dumps(message, separators=(",", ":")) + "\n")
            process.stdin.flush()
            return True
        except (BrokenPipeError, OSError):
            return False

    def wait_for(request_id: int, wait_seconds: float) -> dict[str, Any] | None:
        deadline = min(protocol_deadline, time.monotonic() + wait_seconds)
        while time.monotonic() < deadline:
            remaining = max(0.001, deadline - time.monotonic())
            try:
                item = messages.get(timeout=min(0.5, remaining))
            except queue.Empty:
                if process.poll() is not None:
                    return None
                continue
            if item is None:
                return None
            if item.get("id") == request_id:
                return item
        return None

    try:
        if not send(
            {
                "method": "initialize",
                "id": 1,
                "params": {
                    "clientInfo": {
                        "name": "ai-control-resource-balancer",
                        "title": "AI-Control Resource Balancer",
                        "version": "2.0.0",
                    },
                    "capabilities": {"experimentalApi": True},
                },
            }
        ):
            return {
                "rate_limits": {},
                "models": {},
                "error": "Could not write initialize request to Codex app-server.",
                "command": command,
            }

        initialized = wait_for(1, min(timeout, 12.0))
        if not initialized:
            return {
                "rate_limits": {},
                "models": {},
                "error": "Codex app-server initialize timed out.",
                "stderr": stderr_lines[-12:],
                "command": command,
            }
        if "error" in initialized:
            return {
                "rate_limits": {},
                "models": {},
                "error": f"Codex initialize error: {initialized.get('error')}",
                "stderr": stderr_lines[-12:],
                "command": command,
            }

        if not send({"method": "initialized"}):
            return {
                "rate_limits": {},
                "models": {},
                "error": "Could not send initialized notification.",
                "stderr": stderr_lines[-12:],
                "command": command,
            }

        account_result: dict[str, Any] = {}
        if account is not None:
            if not send({"method": "account/read", "id": 4,
                         "params": {"refreshToken": False}}):
                raise ConfigError("Could not verify selected Codex service account")
            account_response = wait_for(4, timeout)
            if (not account_response or "error" in account_response
                    or not isinstance(account_response.get("result"), dict)):
                raise ConfigError("Selected Codex service account could not be verified")
            account_result = account_response["result"]

        if not send({"method": "account/rateLimits/read", "id": 2}):
            return {
                "rate_limits": {},
                "models": {},
                "error": "Could not request Codex rate limits.",
                "stderr": stderr_lines[-12:],
                "command": command,
            }

        rate_response = wait_for(2, timeout)
        rate_error = None
        rate_result: dict[str, Any] = {}
        if not rate_response:
            rate_error = "Codex account/rateLimits/read timed out."
        elif "error" in rate_response:
            rate_error = f"Codex account/rateLimits/read error: {rate_response.get('error')}"
        elif isinstance(rate_response.get("result"), dict):
            rate_result = rate_response["result"]

        if identity_only:
            return {"account": account_result, "rate_limits": rate_result,
                    "models": {}, "error": rate_error}

        model_result: dict[str, Any] = {}
        model_error = None
        if send(
            {
                "method": "model/list",
                "id": 3,
                "params": {"limit": 100, "includeHidden": False},
            }
        ):
            model_response = wait_for(3, timeout)
            if not model_response:
                model_error = "Codex model/list timed out."
            elif "error" in model_response:
                model_error = f"Codex model/list error: {model_response.get('error')}"
            elif isinstance(model_response.get("result"), dict):
                model_result = model_response["result"]
        else:
            model_error = "Could not request Codex model catalog."

        errors = [item for item in (rate_error, model_error) if item]
        return {
            "account": account_result,
            "rate_limits": rate_result,
            "models": model_result,
            "error": " | ".join(errors) if errors else None,
            "stderr": stderr_lines[-12:],
            "command": command,
        }
    finally:
        try:
            if process.stdin:
                process.stdin.close()
        except Exception:
            pass
        try:
            process.terminate()
            process.wait(timeout=3)
        except Exception:
            try:
                process.kill()
            except Exception:
                pass



def _codex_rate_limit_candidates(result: dict[str, Any]) -> list[dict[str, Any]]:
    snapshots: list[dict[str, Any]] = []

    by_id = result.get("rateLimitsByLimitId")
    if isinstance(by_id, dict):
        # Prefer the shared Codex bucket when present. If a backend does not
        # return that conventional key, retain every structured bucket so the
        # telemetry does not silently become empty.
        shared = by_id.get("codex")
        if isinstance(shared, dict):
            snapshots.append(shared)
        else:
            for snapshot in by_id.values():
                if isinstance(snapshot, dict):
                    snapshots.append(snapshot)

    legacy = result.get("rateLimits")
    if isinstance(legacy, dict):
        snapshots.append(legacy)

    unique: list[dict[str, Any]] = []
    seen: set[str] = set()
    for snapshot in snapshots:
        key = json.dumps(snapshot, sort_keys=True, default=str)
        if key not in seen:
            seen.add(key)
            unique.append(snapshot)
    return unique


def _codex_models(result: dict[str, Any]) -> list[str]:
    raw = result.get("data")
    if not isinstance(raw, list):
        return []
    models: list[str] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        value = item.get("id") or item.get("model")
        if isinstance(value, str) and value and value not in models:
            models.append(value)
    return models


def _refresh_codex_account(data: dict[str, Any], account: dict[str, Any] | None = None) -> dict[str, Any]:
    pools = data.setdefault("pools", {})
    pool = account["pool"] if account is not None else "openai"
    record = pools.setdefault(pool, {})
    now_text = _iso_now()
    if account is not None:
        record["account_pool_id"] = account["id"]
        if account.get("enabled") is not True:
            record.update(available=False, status="blocked", account_verified=False,
                          last_refresh_attempt_at=now_text,
                          telemetry_detail=account.get("binding_error") or "Account pool disabled pending login")
            return {"attempted": False, "updated": False, "available": False, "pool": pool}
        try:
            from .codex_accounts import validate_snapshot
            snapshot = _codex_app_server_snapshot(account=account)
            if not isinstance(snapshot, dict):
                raise ConfigError("Selected Codex control plane unavailable")
            identity = validate_snapshot(account, snapshot)
            if (record.get("account_id") != identity["account_id"]
                    or record.get("account_email") != identity["account_email"]):
                record.clear()
            record.update(identity, account_observed_at=now_text)
        except (ConfigError, OSError, ValueError, TypeError):
            record.update(available=False, status="blocked", account_verified=False,
                          last_refresh_attempt_at=now_text,
                          telemetry_detail="Codex account binding or service identity could not be verified")
            return {"attempted": True, "updated": False, "available": False, "pool": pool}
    else:
        snapshot = _codex_app_server_snapshot()

    if snapshot is None:
        record["available"] = bool(_codex_command_prefix())
        record["last_refresh_attempt_at"] = now_text
        record["source"] = "Codex app-server control plane unavailable; cached value preserved"
        record["telemetry_detail"] = "Codex app-server command could not be resolved."
        record["disabled_by_user"] = False
        return {"attempted": True, "updated": False, "available": record["available"]}

    telemetry_error = snapshot.get("error")
    stderr_tail = snapshot.get("stderr")
    if telemetry_error:
        record["telemetry_detail"] = str(telemetry_error)
    elif stderr_tail:
        record["telemetry_detail"] = " | ".join(str(item) for item in stderr_tail[-4:])
    else:
        record.pop("telemetry_detail", None)

    result = snapshot.get("rate_limits")
    if not isinstance(result, dict):
        result = {}

    candidates: list[dict[str, Any]] = []
    for limits in _codex_rate_limit_candidates(result):
        for label in ("primary", "secondary"):
            window = limits.get(label)
            if not isinstance(window, dict):
                continue
            used = window.get("usedPercent")
            if not isinstance(used, (int, float)):
                continue
            remaining = max(0.0, min(100.0, 100.0 - float(used)))
            candidates.append(
                {
                    "remaining_percent": remaining,
                    "resets_at": window.get("resetsAt"),
                    "window_minutes": window.get("windowDurationMins"),
                    "kind": label,
                }
            )

        individual = limits.get("individualLimit")
        if isinstance(individual, dict):
            remaining = individual.get("remainingPercent")
            if isinstance(remaining, (int, float)):
                candidates.append(
                    {
                        "remaining_percent": max(0.0, min(100.0, float(remaining))),
                        "resets_at": individual.get("resetsAt"),
                        "window_minutes": None,
                        "kind": "individual",
                    }
                )

    # Lower remaining quota is the binding resource. On equal percentages,
    # prefer the earlier known reset because it provides the useful countdown.
    def sort_key(item: dict[str, Any]) -> tuple[float, float]:
        reset = item.get("resets_at")
        reset_value = float(reset) if isinstance(reset, (int, float)) else float("inf")
        return float(item["remaining_percent"]), reset_value

    selected = min(candidates, key=sort_key) if candidates else None
    allowed = result.get("ordinaryUsageAllowed")
    available = allowed is not False

    if selected is not None:
        remaining = round(float(selected["remaining_percent"]), 2)
        record["remaining_percent"] = remaining
        record["status"] = "blocked" if not available else _status_from_remaining(remaining)
        reset = selected.get("resets_at")
        record["reset_at"] = int(reset) if isinstance(reset, (int, float)) else None
        record["reset_window_minutes"] = selected.get("window_minutes")
        record["binding_window"] = selected.get("kind")
        record["quota_windows"] = candidates
    else:
        if not isinstance(record.get("remaining_percent"), (int, float)):
            record["remaining_percent"] = None
            record["status"] = "blocked" if not available else "unknown"
            record["reset_at"] = None
        record["quota_windows"] = []

    models_result = snapshot.get("models")
    models = _codex_models(models_result if isinstance(models_result, dict) else {})
    record["available_models"] = models
    if isinstance(models_result,dict) and isinstance(models_result.get('data'),list):
        record['available_model_efforts'] = {str(item.get('id') or item.get('model')):[e.get('reasoningEffort') for e in item.get('supportedReasoningEfforts',[]) if isinstance(e,dict)] for item in models_result['data'] if isinstance(item,dict)}
        record['models_observed_at'] = now_text
    record["available"] = available
    record["disabled_by_user"] = False
    record["updated_at"] = now_text
    record["last_refresh_attempt_at"] = now_text
    record["source"] = (
        "Codex app-server account/rateLimits/read + model/list (no model turn)"
        if not telemetry_error
        else "Codex app-server partial telemetry; see telemetry_detail"
    )
    record["auto_refreshed"] = True

    return {
        "attempted": True,
        "updated": True,
        "available": available,
        "remaining_percent": record.get("remaining_percent"),
        "reset_at": record.get("reset_at"),
        "models": models,
    }


def _refresh_codex(data: dict[str, Any]) -> dict[str, Any]:
    from .codex_accounts import accounts_configured, load_accounts
    if not accounts_configured():
        return _refresh_codex_account(data)
    try:
        accounts = load_accounts()
    except (ConfigError, OSError):
        for pool in ("openai", "openai_personal", "openai_enterprise", "openai_enterprise_standard"):
            data.setdefault("pools", {}).setdefault(pool, {}).update(
                available=False, status="blocked", account_verified=False)
        return {"attempted": False, "updated": False, "available": False,
                "reason": "Invalid Codex account bindings"}
    data.setdefault("pools", {}).setdefault("openai", {}).update(
        available=False, status="blocked",
        source="Replaced by independently bound Codex account pools")
    return {"accounts": {account["id"]: _refresh_codex_account(data, account)
                         for account in accounts}}



def _refresh_due(config: dict[str, Any], ledger: dict[str, Any], *, force: bool) -> bool:
    if force:
        return True
    raw = ledger.get("last_refresh_at")
    parsed = parse_timestamp(raw)
    if parsed is None:
        return True
    interval = max(2.0, float(config.get("refresh_interval_minutes", 15)))
    return _now() - parsed >= timedelta(minutes=interval)


def refresh_usage(*, force: bool = False) -> dict[str, Any]:
    config = load_resource_config()
    data = load_usage()
    if os.environ.get("AI_CONTROL_DISABLE_RESOURCE_REFRESH", "").strip() == "1":
        return {"refreshed": False, "reason": "automatic refresh disabled by environment", "usage": data}
    if not config or not bool(config.get("enabled", True)):
        return {"refreshed": False, "reason": "resource balancer disabled", "usage": data}

    ledger = load_resource_ledger()
    if not _refresh_due(config, ledger, force=force):
        return {"refreshed": False, "reason": "refresh interval not reached", "usage": data}

    antigravity = _refresh_antigravity(data)
    codex = _refresh_codex(data)
    excluded_pools = {
        item.strip().lower()
        for item in os.environ.get("AI_CONTROL_EXCLUDED_POOLS", "").split(",")
        if item.strip()
    }
    if "gitlab" in excluded_pools:
        gitlab = {
            "attempted": False,
            "updated": False,
            "available": None,
            "reason": "excluded by runtime policy",
        }
    else:
        gitlab = _refresh_gitlab(data)

    data["last_auto_refresh_at"] = _iso_now()
    save_usage(data)
    ledger["last_refresh_at"] = data["last_auto_refresh_at"]
    save_resource_ledger(ledger)
    return {
        "refreshed": True,
        "antigravity": antigravity,
        "codex": codex,
        "gitlab": gitlab,
        "usage": data,
    }


def _event_time(event: dict[str, Any]) -> datetime | None:
    return parse_timestamp(event.get("timestamp"))


def _recent_units(ledger: dict[str, Any], config: dict[str, Any]) -> dict[str, dict[str, float]]:
    now = _now()
    recent_hours = max(1.0, float(config.get("recent_window_hours", 6)))
    day_hours = max(recent_hours, float(config.get("ledger_window_hours", 24)))
    result: dict[str, dict[str, float]] = {}
    for event in ledger.get("events", []):
        if not isinstance(event, dict):
            continue
        timestamp = _event_time(event)
        if timestamp is None:
            continue
        age_hours = (now - timestamp).total_seconds() / 3600.0
        if age_hours < 0 or age_hours > day_hours:
            continue
        pool = str(event.get("pool") or "unknown")
        units = float(event.get("units") or 1.0)
        record = result.setdefault(pool, {"recent": 0.0, "day": 0.0, "calls": 0.0})
        record["day"] += units
        record["calls"] += 1.0
        if age_hours <= recent_hours:
            record["recent"] += units
    return result


def _ideal_cost_rank(mode: str, complexity: str) -> int:
    if mode in {"meeting", "review"} and complexity in {"simple", "normal"}:
        return 0
    if mode == "build":
        return 1
    if mode in {"plan", "critical"} or complexity in {"complex", "critical"}:
        return 2
    return 1


def _cost_rank(value: str) -> int:
    return {"economical": 0, "standard": 1, "heavy": 2, "expensive": 3}.get(value, 1)


def _pool_headroom(pool: str, usage: dict[str, Any], config: dict[str, Any]) -> float:
    record = usage.get("pools", {}).get(pool, {})
    if not isinstance(record, dict):
        return 20.0
    status = str(record.get("status") or "unknown").lower()
    if status == "blocked":
        return -1000.0
    if status == "red":
        return 5.0
    remaining = record.get("remaining_percent")
    if isinstance(remaining, (int, float)):
        return max(0.0, min(float(remaining), 100.0))
    if pool == "gitlab" and bool(record.get("available", False)):
        return float(config.get("gitlab_capacity_hint_percent", 65.0))
    if status == "yellow":
        return 40.0
    if status == "green":
        return 70.0
    return 35.0



def _profile_recent_units(
    ledger: dict[str, Any],
    config: dict[str, Any],
) -> tuple[dict[str, dict[str, float]], dict[str, dict[str, float]]]:
    now = _now()
    recent_hours = max(1.0, float(config.get("recent_window_hours", 6)))
    day_hours = max(recent_hours, float(config.get("ledger_window_hours", 24)))
    by_profile: dict[str, dict[str, float]] = {}
    by_model: dict[str, dict[str, float]] = {}

    for event in ledger.get("events", []):
        if not isinstance(event, dict):
            continue
        timestamp = _event_time(event)
        if timestamp is None:
            continue
        age_hours = (now - timestamp).total_seconds() / 3600.0
        if age_hours < 0 or age_hours > day_hours:
            continue
        units = float(event.get("units") or 1.0)

        for key, bucket in (
            (str(event.get("profile") or ""), by_profile),
            (str(event.get("model") or ""), by_model),
        ):
            if not key:
                continue
            record = bucket.setdefault(key, {"recent": 0.0, "day": 0.0})
            record["day"] += units
            if age_hours <= recent_hours:
                record["recent"] += units

    return by_profile, by_model


def _quality_requirement(
    config: dict[str, Any],
    *,
    mode: str,
    complexity: str,
) -> tuple[int, int]:
    policy = config.get("quality_policy", {})
    if not isinstance(policy, dict):
        return 1, 3

    targets = policy.get("targets", {})
    floors = policy.get("floors", {})
    target = 3
    floor = 1

    if isinstance(targets, dict):
        mode_targets = targets.get(mode, {})
        if isinstance(mode_targets, dict):
            target = int(mode_targets.get(complexity, mode_targets.get("normal", target)))

    if isinstance(floors, dict):
        mode_floors = floors.get(mode, {})
        if isinstance(mode_floors, dict):
            floor = int(mode_floors.get(complexity, mode_floors.get("normal", floor)))

    target = max(1, min(target, 5))
    floor = max(1, min(floor, target))
    return floor, target


def balance_candidates(
    evaluated: list[dict[str, Any]],
    *,
    mode: str,
    complexity: str,
    usage: dict[str, Any],
) -> tuple[list[dict[str, Any]], dict[str, Any] | None]:
    config = load_resource_config()
    if not config or not bool(config.get("enabled", True)):
        return evaluated, None

    disabled_agents = {str(value).lower() for value in config.get("disabled_agents", [])}
    ledger = load_resource_ledger()
    recent = _recent_units(ledger, config)
    profile_recent, model_recent = _profile_recent_units(ledger, config)

    active_pools = {
        str(item.get("pool"))
        for item in evaluated
        if item.get("enabled")
        and item.get("action_supported")
        and str(item.get("agent", "")).lower() not in disabled_agents
    }
    day_values = [recent.get(pool, {}).get("day", 0.0) for pool in active_pools]
    average_day = (sum(day_values) / len(day_values)) if day_values else 0.0

    pinned_pool = str(config.get("pinned_modes", {}).get(mode) or "").strip()
    affinity = config.get("affinity", {}).get(mode, {})
    ideal_rank = _ideal_cost_rank(mode, complexity)
    quality_floor, quality_target = _quality_requirement(
        config, mode=mode, complexity=complexity
    )
    accuracy_policy_active = any(
        bool(item.get("quality_metadata_explicit"))
        and bool(item.get("certification_metadata_explicit"))
        for item in evaluated
    )
    if not accuracy_policy_active:
        # Backward compatibility for pre-certification routing and legacy
        # regression fixtures. The strict accuracy policy activates only after
        # live-certified profiles with explicit quality metadata are applied.
        quality_floor, quality_target = 1, 3

    scored: list[dict[str, Any]] = []
    for original in evaluated:
        item = dict(original)
        agent = str(item.get("agent") or "").lower()
        pool = str(item.get("pool") or "unknown")
        profile_name = str(item.get("profile") or "")
        model_name = str(item.get("model") or "")

        # Eligibility is a hard constraint, not a score penalty. In particular,
        # a blocked pool must never win merely because all alternatives scored
        # lower. Missing availability/quota observations remain unknown.
        item["eligible"] = False
        record = usage.get("pools", {}).get(pool, {})
        record = record if isinstance(record, dict) else {}
        rejection_reasons: list[str] = []
        from .conversation_intent import specialization_matches
        if not specialization_matches(item, str(item.get("task_text") or "")):
            rejection_reasons.append("specialized persona does not match task domain")
        if not item.get("enabled"):
            rejection_reasons.append("profile disabled")
        if not item.get("action_supported"):
            rejection_reasons.append("action unsupported")
        if agent in disabled_agents:
            rejection_reasons.append("agent disabled by user")
        if (
            str(record.get("status") or "").lower() == "blocked"
            or str(item.get("status") or "").lower() == "blocked"
            or record.get("available") is False
            or record.get("disabled_by_user") is True
        ):
            rejection_reasons.append("pool blocked or unavailable")
        catalog = record.get("available_models")
        if agent == "codex" and isinstance(catalog, list) and catalog and model_name not in catalog:
            rejection_reasons.append("model absent from this account's reported catalog")
        if rejection_reasons:
            item["balance_score"] = -10000.0
            item["balance_reason"] = "; ".join(rejection_reasons)
            scored.append(item)
            continue

        if not bool(item.get("certified", True)):
            item["enabled"] = False
            item["balance_score"] = -10000.0
            item["balance_reason"] = "profile is not live-certified"
            scored.append(item)
            continue

        if pinned_pool and pool != pinned_pool:
            item["balance_score"] = -9000.0
            item["balance_reason"] = f"mode pinned to {pinned_pool}"
            scored.append(item)
            continue

        quality_tier = int(item.get("quality_tier") or 3)
        if accuracy_policy_active and quality_tier < quality_floor:
            item["balance_score"] = -8500.0
            item["balance_reason"] = (
                f"accuracy floor: tier {quality_tier} < required {quality_floor}"
            )
            item["quality_floor"] = quality_floor
            item["quality_target"] = quality_target
            scored.append(item)
            continue

        headroom = _pool_headroom(pool, usage, config)
        if headroom <= -999:
            item["balance_score"] = headroom
            item["balance_reason"] = "pool unavailable"
            scored.append(item)
            continue

        recent_record = recent.get(pool, {})
        recent_units = float(recent_record.get("recent", 0.0))
        day_units = float(recent_record.get("day", 0.0))
        recent_penalty = recent_units * 3.0 + day_units * 0.75
        underuse_bonus = max(0.0, average_day - day_units) * 2.0
        overuse_penalty = max(0.0, day_units - average_day) * 1.5
        family = str(item.get("provider_family") or pool)
        pool_affinity = float(affinity.get(pool, affinity.get(family, 0.0))) if isinstance(affinity, dict) else 0.0

        rank = _cost_rank(str(item.get("cost_class") or "standard"))
        distance = abs(rank - ideal_rank)
        cost_fit = -(distance * 7.0)
        if complexity == "simple" and rank >= 2:
            cost_fit -= 24.0
        if mode in {"meeting", "review"} and rank >= 2 and complexity != "critical":
            cost_fit -= 12.0

        # Jev may mark a task as focused/bounded only after the normal
        # deterministic quality floor has been established. This hint never
        # bypasses the floor: it merely helps economical models such as Luna
        # compete when their certified quality tier is already sufficient.
        jev_economy_hint = bool(item.get("jev_economy_hint", False))
        jev_economy_bonus = 0.0
        if jev_economy_hint and complexity in {"simple", "normal"}:
            if rank == 0:
                jev_economy_bonus = 62.0
            elif rank >= 2:
                jev_economy_bonus = -18.0

        # Accuracy dominates quota and cost. Economy is only a tie-breaker
        # after a model meets the task's quality floor/target.
        if accuracy_policy_active:
            quality_distance = abs(quality_tier - quality_target)
            quality_fit = 500.0 - (quality_distance * 115.0)
            if quality_tier > quality_target:
                quality_fit -= (quality_tier - quality_target) * 25.0
        else:
            quality_fit = 0.0

        p_recent = profile_recent.get(profile_name, {})
        m_recent = model_recent.get(model_name, {})
        model_rotation_penalty = (
            float(p_recent.get("recent", 0.0)) * 4.0
            + float(p_recent.get("day", 0.0)) * 1.5
            + float(m_recent.get("recent", 0.0)) * 2.0
            + float(m_recent.get("day", 0.0)) * 0.5
        )

        capabilities = {str(value).lower() for value in item.get("capabilities", [])}
        task_fit = 0.0
        task_text = str(item.get("task_text") or "").casefold()
        agy_agent = str(item.get("agy_agent") or "").strip()
        task_keywords = [
            str(value).casefold().strip()
            for value in item.get("task_keywords", [])
            if str(value).strip()
        ]
        if accuracy_policy_active and agy_agent:
            matches = [keyword for keyword in task_keywords if keyword in task_text]
            if matches:
                # A certified custom agent should win when the user's task
                # explicitly matches its domain. Accuracy still dominates:
                # this bonus is applied only after the profile meets the
                # deterministic quality floor.
                task_fit += 95.0 + min(60.0, 15.0 * len(set(matches)))
            else:
                # Keep specialized personas out of unrelated work when an
                # equivalent default model profile is available.
                task_fit -= 10.0
        if accuracy_policy_active:
            if mode in {"build", "review"} and "coding" in capabilities:
                task_fit += 28.0
            if mode == "critical" and "security" in capabilities:
                task_fit += 32.0
            if mode == "meeting" and "fast" in capabilities:
                task_fit += 12.0
            if mode == "plan" and "long-context" in capabilities:
                task_fit += 10.0

        score = (
            quality_fit
            + task_fit
            + headroom
            + pool_affinity
            + underuse_bonus
            + cost_fit
            + jev_economy_bonus
            - recent_penalty
            - overuse_penalty
            - model_rotation_penalty
        )
        item["eligible"] = True
        item["balance_score"] = round(score, 3)
        item["quality_floor"] = quality_floor
        item["quality_target"] = quality_target
        item["balance_components"] = {
            "quality_fit": round(quality_fit, 3),
            "quality_tier": quality_tier,
            "quality_floor": quality_floor,
            "quality_target": quality_target,
            "task_fit": round(task_fit, 3),
            "headroom": round(headroom, 3),
            "affinity": round(pool_affinity, 3),
            "underuse_bonus": round(underuse_bonus, 3),
            "cost_fit": round(cost_fit, 3),
            "jev_economy_hint": jev_economy_hint,
            "jev_economy_bonus": round(jev_economy_bonus, 3),
            "recent_penalty": round(recent_penalty, 3),
            "overuse_penalty": round(overuse_penalty, 3),
            "model_rotation_penalty": round(model_rotation_penalty, 3),
            "recent_units": round(recent_units, 3),
            "day_units": round(day_units, 3),
        }
        item["balance_reason"] = (
            "accuracy-first task tier + Jev bounded-work hint + quota headroom + "
            "cost + recent-use rotation"
        )
        scored.append(item)

    eligible = [
        item
        for item in scored
        if item.get("eligible") is True
    ]
    if not eligible:
        return scored, None

    eligible.sort(
        key=lambda item: (
            -float(item.get("balance_score", -10000)),
            int(item.get("order", 0)),
        )
    )
    return scored, eligible[0]


def _extract_usage_metadata(agent: str, stdout: str) -> dict[str, Any]:
    if not stdout.strip():
        return {}
    if agent == "agy":
        from .execution_feedback import normalize_usage
        events = []
        for line in stdout.splitlines():
            try:
                event = json.loads(line)
            except (ValueError, RecursionError):
                continue
            if isinstance(event, dict) and event.get('type') == 'turn.completed':
                events.append(event)
        if events:
            ids = [event.get('turn_id') for event in events]
            if len(events) > 1 and (not all(isinstance(value, str) and value for value in ids)
                                    or len(set(ids)) != len(ids)):
                return {}
            try:
                counters = [normalize_usage(event.get('usage')) for event in events]
            except ValueError:
                return {}
            if not all(counters) or any(set(row) != set(counters[0]) for row in counters):
                return {}
            return {'tokens': {key: sum(row[key] for row in counters) for key in counters[0]},
                    'source': 'agy.turn.completed'}
    if agent == "codex":
        # codex exec --json emits JSONL, not one JSON object. Only the
        # terminal usage event is authoritative; tool text is not accounting.
        usage = None
        for line in stdout.splitlines():
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                continue
            if (isinstance(event, dict) and event.get("type") == "turn.completed"
                    and isinstance(event.get("usage"), dict)):
                usage = {key: value for key, value in event["usage"].items()
                         if key in {"input_tokens", "cached_input_tokens", "cache_write_input_tokens",
                                    "output_tokens", "reasoning_output_tokens"}
                         and type(value) in (int, float) and value >= 0}
        return {"tokens": usage, "source": "codex.turn.completed"} if usage is not None else {}
    try:
        payload = json.loads(stdout.strip())
    except json.JSONDecodeError:
        return {}

    if agent == "agy" and isinstance(payload, dict):
        usage = payload.get("usage")
        if isinstance(usage, dict):
            from .execution_feedback import normalize_usage
            try:
                measured = normalize_usage(usage)
            except ValueError:
                return {}
            return {"tokens": measured} if measured else {}

    found: dict[str, Any] = {}

    def walk(node: Any) -> None:
        if isinstance(node, dict):
            for key, value in node.items():
                lowered = str(key).lower()
                if isinstance(value, (int, float)) and any(term in lowered for term in ("token", "credit", "usage")):
                    found[str(key)] = value
                else:
                    walk(value)
        elif isinstance(node, list):
            for value in node:
                walk(value)

    walk(payload)
    return found


def record_execution(
    *,
    project: str,
    mode: str,
    complexity: str,
    action: str,
    selected: dict[str, Any],
    exit_code: int,
    duration_seconds: float,
    stdout: str,
    packet_id: str | None = None,
    request_id: str | None = None,
    completion_status: str | None = None,
) -> None:
    import math
    agent = str(selected.get("agent") or "")
    usage = _extract_usage_metadata(agent, stdout)
    # Preserve only explicit provider accounting amounts. Never infer a dollar
    # charge from model class, estimated units or arbitrary worker/tool prose.
    reported = None
    if agent == "codex":
        for line in stdout.splitlines():
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(event, dict) and event.get("type") == "turn.completed" and isinstance(event.get("usage"), dict):
                reported = event["usage"]
    elif agent == "agy" and isinstance(usage.get("tokens"), dict):
        reported = usage["tokens"]
    if isinstance(reported, dict):
        for key in ("reported_cost_usd", "cost_usd", "charged_usd"):
            amount = reported.get(key)
            if type(amount) in (int, float) and math.isfinite(amount) and amount >= 0:
                usage["reported_cost_usd"] = round(float(amount), 6)
                break
    if selected.get("jev_decision_id"):
        from .jev_director import record_outcome
        record_outcome(str(selected["jev_decision_id"]), exit_code=int(exit_code),
                       duration_seconds=round(max(0.0, float(duration_seconds)), 3),
                       usage=usage, packet_id=packet_id, request_id=request_id,
                       completion_status=completion_status)
    config = load_resource_config()
    if not config or not bool(config.get("enabled", True)):
        return
    cost_class = str(selected.get("cost_class") or "standard")
    units = float(config.get("cost_units", {}).get(cost_class, 2.0))
    event = {
        "timestamp": _iso_now(),
        "project": project,
        "mode": mode,
        "complexity": complexity,
        "action": action,
        "pool": selected.get("pool"),
        "profile": selected.get("profile"),
        "agent": selected.get("agent"),
        "model": selected.get("model"),
        "cost_class": cost_class,
        "units": units,
        "exit_code": int(exit_code),
        "duration_seconds": round(max(0.0, float(duration_seconds)), 3),
        "usage_metadata": usage,
        "packet_id": packet_id, "request_id": request_id, "completion_status": completion_status,
        "jev_decision_id": selected.get("jev_decision_id"),
    }
    ledger = load_resource_ledger()
    events = [item for item in ledger.get("events", []) if isinstance(item, dict)]
    if event["jev_decision_id"] and any(item.get("jev_decision_id") == event["jev_decision_id"] for item in events):
        # Delivery/verification revisions are not fresh pool consumption and
        # must not bias the programmatic shadow's recent-use penalties.
        return
    events.append(event)
    maximum = max(50, int(config.get("max_ledger_entries", 600)))
    ledger["events"] = events[-maximum:]
    save_resource_ledger(ledger)


def resource_status(*, refresh: bool = False) -> dict[str, Any]:
    if refresh:
        refresh_result = refresh_usage(force=True)
    else:
        refresh_result = refresh_usage(force=False)
    usage = load_usage()
    config = load_resource_config() or DEFAULT_CONFIG
    ledger = load_resource_ledger()
    recent = _recent_units(ledger, config)
    return {
        "resource_balancer": bool(config.get("enabled", True)),
        "codex_disabled": "codex" in {str(v).lower() for v in config.get("disabled_agents", [])},
        "refresh": refresh_result,
        "pools": usage.get("pools", {}),
        "recent_usage_units": recent,
        "ledger_events": len(ledger.get("events", [])),
    }
