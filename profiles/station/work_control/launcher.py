from __future__ import annotations

import json
import os
import shlex
import shutil
import subprocess
import sys
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from .browser_control import load_browser
from .config import (
    ConfigError,
    control_root,
    is_within,
    load_launch,
    project_root,
)
from .memory import meeting_ingest, meeting_state_merge, memory_revision
from .outbox import consume_outbox
from .packet import TaskPacket
from .resource_balancer import record_execution
from .security import redact_secrets
from .process_runner import run_supervised
from .broker import task_broker
from . import task_store
from .verification import verify_result, preflight_codex_sandbox, bind_sandbox_runtime


@dataclass
class CommandSpec:
    agent: str
    action: str
    command: list[str]
    cwd: str
    env: dict[str, str]
    stdin_text: str | None
    interactive: bool
    result_dir: str
    stdout_path: str
    stderr_path: str
    final_output_path: str | None
    display_command: str

    def to_dict(self) -> dict[str, Any]:
        payload = asdict(self)
        if payload.get("stdin_text"):
            payload["stdin_text"] = "<task packet supplied through stdin>"
        safe_env: dict[str, str] = {}
        for key, value in payload.get("env", {}).items():
            if key in {"DUO_WORKFLOW_GOAL"}:
                safe_env[key] = "<task packet reference>"
            elif any(token in key.upper() for token in ("TOKEN", "SECRET", "KEY", "PASSWORD")):
                safe_env[key] = "<redacted>"
            else:
                safe_env[key] = value
        payload["env"] = safe_env
        return payload


@dataclass
class LaunchResult:
    packet_id: str
    agent: str
    action: str
    exit_code: int
    result_dir: str
    stdout_path: str
    stderr_path: str
    final_output_path: str | None
    final_text: str
    structured_response: dict[str, Any] | None
    meeting_state_path: str | None
    meeting_raw_path: str | None
    outbox: dict[str, Any] | None
    state: str = "NEEDS_REVIEW"
    verification: dict[str, Any] | None = None
    error: str | None = None
    metrics: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _timestamp() -> str:
    return datetime.now().strftime("%Y%m%d-%H%M%S")


def _quote_display(value: str) -> str:
    if not value:
        return '""'
    if any(character.isspace() for character in value) or '"' in value:
        return '"' + value.replace('"', '\\"') + '"'
    return value


def _display_command(command: list[str], *, packet_path: str | None = None) -> str:
    rendered = " ".join(_quote_display(value) for value in command)
    if packet_path:
        rendered += f"  # packet: {packet_path}"
    return rendered


def _result_directory(packet: TaskPacket) -> Path:
    directory = control_root() / "results" / packet.project / packet.packet_id
    directory.mkdir(parents=True, exist_ok=True)
    return directory


def _schema_path(name: str) -> Path:
    path = control_root() / "config" / "schemas" / name
    if not path.exists():
        raise ConfigError(f"Required response schema was not found: {path}")
    return path


def _local_packet_prompt(packet: TaskPacket) -> str:
    local_path = packet.local_packet_path or packet.packet_path
    return (
        f'Read and follow the task packet at "{local_path}". '
        "Use only the bounded context in that packet as your starting context. "
        "Do not recursively scan the entire project."
    )


def _recheck_vendor(packet: TaskPacket, action: str) -> None:
    from .resource_balancer import (DEFAULT_CONFIG, _quality_requirement,
        load_resource_config, vendor_candidate_reasons)
    candidate = dict(packet.route["selected"])
    complexity = str(packet.route.get("complexity") or "critical")
    floor, _ = _quality_requirement(load_resource_config() or DEFAULT_CONFIG,
        mode=packet.mode, complexity=complexity)
    floor = max(floor, int(candidate.get("minimum_quality_floor", 1)))
    candidate.update(project=packet.project, complexity=complexity, requested_action=action)
    reasons = vendor_candidate_reasons(candidate, mode=packet.mode, floor=floor)
    if reasons:
        raise ConfigError("External provider unavailable: " + "; ".join(reasons))


def _windows_sandbox_backend() -> str:
    """Retain the controller's explicit bounded Windows sandbox backend.

    Isolated authentication homes intentionally exclude unrelated user settings.
    Read only the controller launch policy; never inherit another account's
    permissions, arbitrary user settings or credentials.
    """
    backend = load_launch().get("codex_windows_sandbox")
    if not isinstance(backend, str) or backend not in {"elevated", "unelevated"}:
        raise ConfigError("A bounded Codex Windows sandbox implementation must be configured before execution")
    return backend


def _codex_native_runtime() -> str:
    """Resolve the native executable from the same trusted installed CLI.

    Windows npm shims launch the optional @openai native package. Pin both the
    worker and verifier to that binary rather than mixing it with the desktop
    application's independently updated runtime.
    """
    import platform

    entry = shutil.which("codex") or shutil.which("codex.cmd") or shutil.which("codex.exe")
    if not entry:
        raise ConfigError("Configured Codex CLI was not found")
    entry_path = Path(entry).absolute()
    candidates: list[Path] = []
    if entry_path.suffix.lower() == ".exe":
        candidates.append(entry_path)
    elif entry_path.suffix.lower() in {".cmd", ".ps1", ""}:
        package = entry_path.parent / "node_modules" / "@openai" / "codex"
        try:
            metadata_path = package / "package.json"
            if not metadata_path.is_file() or metadata_path.stat().st_size > 65536:
                raise ValueError("missing package")
            metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
            if metadata.get("name") != "@openai/codex" or not (package / "bin" / "codex.js").is_file():
                raise ValueError("unsupported package")
        except (OSError, ValueError, TypeError):
            raise ConfigError("Configured Codex shim is not a supported native installation") from None
        machine = platform.machine().lower()
        if machine in {"amd64", "x86_64"}:
            dependency, target = "codex-win32-x64", "x86_64-pc-windows-msvc"
        elif machine in {"arm64", "aarch64"}:
            dependency, target = "codex-win32-arm64", "aarch64-pc-windows-msvc"
        else:
            raise ConfigError("Unsupported native Codex Windows architecture")
        relative = Path("vendor") / target / "bin" / "codex.exe"
        candidates += [package / "node_modules" / "@openai" / dependency / relative,
                       package.parent / dependency / relative, package / relative]
    for candidate in candidates:
        if (candidate.name.lower() == "codex.exe" and candidate.is_file()
                and not candidate.is_symlink() and not getattr(candidate, "is_junction", lambda: False)()):
            return str(candidate.resolve())
    raise ConfigError("Configured Codex native executable is unavailable")


def _needs_codex_native_sandbox(packet: TaskPacket, action: str) -> bool:
    if os.name != "nt" or packet.route.get("selected", {}).get("agent") != "codex":
        return False
    checks = (getattr(packet, "verification", None) or {}).get("checks", [])
    commands_required = any(isinstance(check, dict) and check.get("kind") == "command" for check in checks)
    return commands_required or (action.strip().lower() == "launch" and packet.mode in {"build", "critical"})


def _native_sandbox_preflight_spec(packet: TaskPacket, action: str, *, managed: bool) -> CommandSpec | None:
    if not _needs_codex_native_sandbox(packet, action):
        return None
    # Honour the kill switch and enable policy before even the fixed sentinel.
    policy = load_launch()
    if bool(policy.get("emergency_stop", False)):
        raise ConfigError("AI execution is stopped by the controller kill switch")
    enabled = policy.get("managed_execution_enabled", False) if managed else policy.get("execution_enabled", False)
    if not bool(enabled):
        raise ConfigError("AI execution is disabled; native sandbox was not probed")
    spec = build_command_spec(packet, action=action)
    backend = _windows_sandbox_backend()
    runtime = spec.command[0]
    receipt = preflight_codex_sandbox(Path(spec.cwd), runtime=runtime, native_backend=backend)
    (Path(spec.result_dir) / "native-sandbox-preflight.json").write_text(
        json.dumps(receipt, indent=2) + "\n", encoding="utf-8")
    if not isinstance(receipt, dict) or receipt.get("available") is not True:
        reason = receipt.get("reason", "native_sandbox_preflight_unavailable") if isinstance(receipt, dict) else "native_sandbox_preflight_unavailable"
        raise ConfigError("Native Windows sandbox unavailable before worker execution: " + str(reason)[:100])
    packet.verification = bind_sandbox_runtime(getattr(packet, "verification", None) or {}, runtime, backend)
    return spec


def build_command_spec(packet: TaskPacket, *, action: str) -> CommandSpec:
    action_name = action.strip().lower()
    if action_name not in {"ask", "launch"}:
        raise ConfigError(f"Unsupported execution action: {action}")

    selected = packet.route["selected"]
    agent = str(selected["agent"])
    model = str(selected["model"])
    effort = str(selected.get("effort") or "medium")
    root = Path(packet.root).resolve()
    if root != project_root(packet.project).resolve():
        raise ConfigError("Packet root does not match the registered project")
    result_dir = _result_directory(packet)
    stdout_path = result_dir / "stdout.txt"
    stderr_path = result_dir / "stderr.txt"
    final_output_path: Path | None = None
    env: dict[str, str] = {}
    env["AI_CONTROL_AGENT_ACTIVE"] = "1"
    env["AI_CONTROL_PACKET_ID"] = packet.packet_id
    env["AI_CONTROL_APPROVAL_MODE"] = str(
        packet.route.get("approval_mode", "normal")
    )
    env["AI_CONTROL_COMMUNICATION_POLICY"] = str(
        packet.route.get("communication_policy", "preview-only")
    )
    stdin_text: str | None = None
    interactive = False
    # Managed execution always captures a bounded final response and receipt.
    headless_worker = True

    if agent == "codex":
        from .codex_accounts import accounts_configured, get_account, read_identity
        if accounts_configured():
            account = get_account(str(selected.get("account_pool_id") or ""))
            identity = read_identity(account)
            if (selected.get("pool") != account["pool"]
                    or selected.get("account_binding_id") != identity["account_id"]
                    or selected.get("account_binding_email") != identity.get("account_email", identity.get("email"))):
                raise ConfigError("Task packet does not match its bound Codex account pool")
            env["CODEX_HOME"] = account["home"]
        reasoning_override = f'model_reasoning_effort="{effort}"'
        if action_name == "ask" or headless_worker:
            final_output_path = result_dir / "final.txt"
            sandbox_mode = "read-only" if action_name == "ask" else "workspace-write"
            command = [
                "codex",
                "exec",
                "--ignore-user-config",
                "--ignore-rules",
                "-C",
                str(root),
                "-m",
                model,
                "-c",
                reasoning_override,
                "-c",
                'approval_policy="never"',
                "-s",
                sandbox_mode,
                "--skip-git-repo-check",
                "--ephemeral",
                "--json",
                "--color",
                "never",
                "-o",
                str(final_output_path),
            ]
            if os.name == "nt":
                backend = _windows_sandbox_backend()
                command[0] = _codex_native_runtime()
                command += ["-c", f'windows.sandbox="{backend}"']
            for feature in ("apps", "plugins", "browser_use", "browser_use_external", "computer_use", "in_app_browser", "hooks", "multi_agent", "multi_agent_v2", "skill_mcp_dependency_install"):
                command += ["--disable", feature]
            command += ["-c", 'web_search="disabled"']
            if packet.mode == "meeting":
                command += ["--output-schema", str(_schema_path("meeting-response.json"))]
            command += ["-"]
            stdin_text = packet.text
        else:
            command = [
                "codex",
                "-C",
                str(root),
                "-m",
                model,
                "-c",
                reasoning_override,
                "-s",
                "workspace-write",
                "-a",
                "on-request",
                "--no-alt-screen",
                _local_packet_prompt(packet),
            ]
            interactive = True

    elif agent == "agy":
        execution_mode = str(selected.get("execution_mode") or "plan")
        agy_agent = str(selected.get("agy_agent") or "").strip()
        if action_name == "ask" or headless_worker:
            worker_mode = "plan" if action_name == "ask" else execution_mode
            command = [
                "agy",
                "-p",
                _local_packet_prompt(packet),
                "--model",
                model,
                "--effort",
                effort,
                "--mode",
                worker_mode,
                "--output-format",
                "json",
            ]
            if agy_agent:
                command += ["--agent", agy_agent]
            command += ["--sandbox"]
            timeout_seconds = int(load_launch().get("headless_timeout_seconds", 1200))
            command += ["--print-timeout", f"{timeout_seconds}s"]
            if packet.mode == "meeting":
                command += ["--json-schema", str(_schema_path("meeting-response.json"))]
        else:
            command = [
                "agy",
                "-i",
                _local_packet_prompt(packet),
                "--model",
                model,
                "--effort",
                effort,
                "--mode",
                execution_mode,
                "--sandbox",
            ]
            if agy_agent:
                command += ["--agent", agy_agent]
            interactive = True

    elif agent == "vendor-api":
        # This backend only produces bounded answers from the supplied packet.
        # It has no tools, browser capability, filesystem reads or shell execution.
        if action_name != "ask" or packet.mode not in {"meeting", "review", "plan"}:
            raise ConfigError("External model backend supports read-only answers only")
        _recheck_vendor(packet, action_name)
        final_output_path = result_dir / "final.txt"
        # Private project entries modify sys.path, not the inherited PYTHONPATH.
        # Pin the child import to this verified immutable source version.
        env["PYTHONPATH"] = str(Path(__file__).resolve().parents[1])
        env["AI_CONTROL_ROOT"] = str(control_root())
        command = [sys.executable, "-B", "-m", "work_control.vendor_worker",
                   "--final-output", str(final_output_path)]
        stdin_text = json.dumps({"provider_id": selected.get("provider_id"),
            "model": model, "project": packet.project, "action": "ask",
            "mode": packet.mode, "packet": {"text": packet.text}}, ensure_ascii=False)

    elif agent == "glab-duo":
        workflow_type = str(
            selected.get("workflow_type")
            or ("software_development" if packet.mode in {"build", "critical"} else "chat")
        )
        command = [
            "glab",
            "duo",
            "cli",
            "run",
            "--model",
            model,
            "--output-format",
            "json",
            "--workflow-type",
            workflow_type,
        ]
        # Duo has no working-directory flag in the installed version. The
        # subprocess CWD is set to the project root and the bounded packet is
        # supplied through the documented environment variable.
        env["DUO_WORKFLOW_GOAL"] = _local_packet_prompt(packet)
        env["DUO_WORKFLOW_OUTPUT_FORMAT"] = "json"
        env["GITLAB_DUO_MODEL"] = model
        env["DUO_WORKFLOW_DEFINITION"] = workflow_type
        interactive = False
    else:
        raise ConfigError(f"Unsupported route agent: {agent}")

    if agent == "codex" and accounts_configured():
        command += ["-c", 'cli_auth_credentials_store="file"', "-c", 'forced_login_method="chatgpt"']
    display = _display_command(command, packet_path=packet.local_packet_path)
    spec = CommandSpec(
        agent=agent,
        action=action_name,
        command=command,
        cwd=str(root),
        env=env,
        stdin_text=stdin_text,
        interactive=interactive,
        result_dir=str(result_dir),
        stdout_path=str(stdout_path),
        stderr_path=str(stderr_path),
        final_output_path=str(final_output_path) if final_output_path else None,
        display_command=display,
    )
    (result_dir / "command.json").write_text(
        json.dumps(spec.to_dict(), indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    return spec


def _resolve_program(command: list[str]) -> list[str]:
    if not command:
        raise ConfigError("Cannot execute an empty command")

    executable = command[0]
    resolved = shutil.which(executable)
    if not resolved:
        raise ConfigError(f"Required CLI was not found in PATH: {executable}")

    if os.name == "nt" and Path(resolved).suffix.lower() == ".ps1":
        powershell = shutil.which("powershell.exe") or shutil.which("pwsh.exe")
        if not powershell:
            raise ConfigError("PowerShell is required to run the installed CLI wrapper")
        return [
            powershell,
            "-NoProfile",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            resolved,
        ] + command[1:]

    return [resolved] + command[1:]


def _check_execution_authorization(
    packet: TaskPacket,
    *,
    allow_yellow: bool,
    allow_unknown: bool,
    allow_red: bool,
    allow_expensive: bool,
    managed: bool = False,
) -> None:
    launch = load_launch()
    if bool(launch.get("emergency_stop", False)):
        raise ConfigError("AI execution is stopped by the controller kill switch")
    enabled = launch.get("managed_execution_enabled", False) if managed else launch.get("execution_enabled", False)
    if not bool(enabled):
        raise ConfigError(
            "AI execution is disabled. Run 'work.ps1 launch-enable "
            "-Confirm ENABLE-AI-LAUNCH' after reviewing a dry-run."
        )
    if packet.mode == "browser" or bool(packet.route.get("browser_required", False)):
        browser = load_browser()
        if not bool(launch.get("browser_enabled", False)):
            raise ConfigError("Browser execution remains disabled in launch.json")
        if not bool(browser.get("execution_enabled", False)):
            raise ConfigError("Browser evidence capture remains disabled in browser.json")
        browser_record = browser.get("projects", {}).get(packet.project, {})
        if not isinstance(browser_record, dict) or not bool(browser_record.get("allowed", False)):
            raise ConfigError(
                f"Browser is not allowed for project '{packet.project}'"
            )
        if not managed and packet.action == "launch" and not bool(
            browser_record.get("interactive_enabled", False)
        ):
            raise ConfigError(
                "Interactive browser execution is disabled for this project. "
                "Run browser-interactive-enable after reviewing the task."
            )

    selected = packet.route["selected"]
    if selected.get("agent") == "vendor-api":
        _recheck_vendor(packet, packet.action)
    if selected.get("agent") == "codex":
        from .codex_accounts import accounts_configured, get_account, validate_snapshot
        if accounts_configured():
            account = get_account(str(selected.get("account_pool_id") or ""))
            from .resource_balancer import _codex_app_server_snapshot
            snapshot = _codex_app_server_snapshot(timeout=8.0, account=account, identity_only=True)
            if not isinstance(snapshot, dict):
                raise ConfigError("Selected Codex service account unavailable before execution")
            identity = validate_snapshot(account, snapshot)
            limits = snapshot.get("rate_limits") or {}
            if limits.get("ordinaryUsageAllowed") is False or limits.get("spendControlReached") is True:
                raise ConfigError("Selected Codex subscription does not permit further work")
            from .resource_balancer import _codex_rate_limit_candidates
            for bucket in _codex_rate_limit_candidates(limits):
                for window_name in ("primary", "secondary"):
                    window = bucket.get(window_name)
                    used = window.get("usedPercent") if isinstance(window, dict) else None
                    if type(used) in (int, float) and used >= 100:
                        raise ConfigError("Selected Codex subscription allowance is exhausted")
            if (selected.get("pool") != account["pool"]
                    or selected.get("account_binding_id") != identity["account_id"]
                    or selected.get("account_binding_email") != identity.get("account_email", identity.get("email"))):
                raise ConfigError("Selected Codex account binding changed before execution")
    status = str(selected.get("status", "unknown")).lower()
    if status == "blocked" or selected.get("availability_confirmed") is False or selected.get("remaining_percent") == 0:
        raise ConfigError("Selected worker is unavailable, blocked, or exhausted")
    if status == "yellow" and not allow_yellow:
        raise ConfigError(
            f"Pool '{selected['pool']}' is yellow. Re-run with -AllowYellow to use it."
        )
    if status == "unknown" and not allow_unknown:
        raise ConfigError(
            f"Pool '{selected['pool']}' has unknown quota. Re-run with -AllowUnknown to use it."
        )
    if status in {"red", "blocked"} and not allow_red:
        raise ConfigError(
            f"Pool '{selected['pool']}' is {status}. Re-run with -AllowRed only for an explicit emergency."
        )
    if str(selected.get("cost_class", "standard")) == "expensive" and not allow_expensive:
        raise ConfigError(
            f"Profile '{selected['profile']}' is marked expensive. "
            "Re-run with -AllowExpensive to authorize it."
        )


def _read_final_text(spec: CommandSpec, stdout: str) -> str:
    if spec.final_output_path:
        path = Path(spec.final_output_path)
        if path.exists():
            text = path.read_text(encoding="utf-8-sig", errors="replace").strip()
            if text:
                return text
        return ""
    return stdout.strip()


def _walk_for_structured(value: Any) -> dict[str, Any] | None:
    if isinstance(value, dict):
        expected = {
            "answer",
            "confirmed_facts",
            "decisions",
            "questions",
            "actions",
            "unconfirmed",
        }
        if expected.issubset(value.keys()):
            return value
        for key in ("result", "response", "final", "final_response", "output", "content", "message", "data"):
            if key in value:
                found = _walk_for_structured(value[key])
                if found is not None:
                    return found
        for nested in value.values():
            found = _walk_for_structured(nested)
            if found is not None:
                return found
    elif isinstance(value, list):
        for nested in value:
            found = _walk_for_structured(nested)
            if found is not None:
                return found
    elif isinstance(value, str):
        return _parse_structured(value)
    return None


def _json_candidates(text: str) -> list[str]:
    stripped = text.strip()
    candidates = [stripped] if stripped else []
    fence = "```"
    if fence in stripped:
        parts = stripped.split(fence)
        for index in range(1, len(parts), 2):
            candidate = parts[index].strip()
            if candidate.lower().startswith("json"):
                candidate = candidate[4:].lstrip()
            if candidate:
                candidates.append(candidate)
    first = stripped.find("{")
    last = stripped.rfind("}")
    if first >= 0 and last > first:
        candidates.append(stripped[first : last + 1])
    return candidates


def _parse_structured(text: str) -> dict[str, Any] | None:
    for candidate in _json_candidates(text):
        try:
            value = json.loads(candidate)
        except (json.JSONDecodeError, TypeError):
            continue
        found = _walk_for_structured(value)
        if found is not None:
            return found
    return None


def _extract_general_text(text: str) -> str:
    stripped = text.strip()
    if not stripped:
        return ""
    try:
        value = json.loads(stripped)
    except json.JSONDecodeError:
        return stripped

    def find(value: Any) -> str | None:
        if isinstance(value, str) and value.strip():
            return value.strip()
        if isinstance(value, dict):
            for key in ("answer", "result", "response", "final", "final_response", "output", "content", "message", "text"):
                if key in value:
                    found = find(value[key])
                    if found:
                        return found
            for nested in value.values():
                found = find(nested)
                if found:
                    return found
        if isinstance(value, list):
            for nested in value:
                found = find(nested)
                if found:
                    return found
        return None

    return find(value) or stripped


def _normalize_string_list(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        values = [value]
    elif isinstance(value, list):
        values = value
    else:
        values = [str(value)]
    output: list[str] = []
    for item in values:
        cleaned = str(item).replace("\x00", "").strip()
        if cleaned and cleaned.lower() not in {existing.lower() for existing in output}:
            output.append(cleaned[:700])
    return output[:12]


def _normalize_meeting_response(payload: dict[str, Any]) -> dict[str, Any]:
    answer = str(payload.get("answer", "")).replace("\x00", "").strip()
    lines = [line.strip() for line in answer.splitlines() if line.strip()]
    answer = "\n".join(lines[:4])
    if not answer:
        answer = "Not confirmed."
    return {
        "answer": answer,
        "confirmed_facts": _normalize_string_list(payload.get("confirmed_facts")),
        "decisions": _normalize_string_list(payload.get("decisions")),
        "questions": _normalize_string_list(payload.get("questions")),
        "actions": _normalize_string_list(payload.get("actions")),
        "unconfirmed": _normalize_string_list(payload.get("unconfirmed")),
    }


def execute_packet(
    packet: TaskPacket, *, action: str, allow_yellow: bool = False,
    allow_unknown: bool = False, allow_red: bool = False,
    allow_expensive: bool = False, remember_meeting: bool = False,
    meeting_transcript: str | None = None, meeting_id: str = "active",
    meeting_source: str = "pasted transcript", managed: bool = False,
    execution_budget=None,
) -> LaunchResult:
    preflight_started = time.monotonic()
    preflight_spec = _native_sandbox_preflight_spec(packet, action, managed=managed)
    packet.phase_times["sandbox_seconds"] = round(time.monotonic()-preflight_started, 3)
    _check_execution_authorization(packet, allow_yellow=allow_yellow,
        allow_unknown=allow_unknown, allow_red=allow_red,
        allow_expensive=allow_expensive, managed=managed)
    started_at = time.monotonic()
    spec = preflight_spec if preflight_spec is not None else build_command_spec(packet, action=action)
    from .service_telemetry import active_correlation, record as audit, safe_token
    audit("worker", "run_started", correlation_id=active_correlation(packet.packet_id),
          request_id=safe_token(getattr(packet, "request_id", packet.packet_id)),
          agent=safe_token(spec.agent), operation=safe_token(action),
          mode=safe_token(packet.mode), project=safe_token(packet.project))
    command = _resolve_program(spec.command)
    environment = os.environ.copy()
    # Duo treats these as enabled by presence, including the string "false".
    environment.pop("GITLAB_DANGEROUSLY_SKIP_PERMISSIONS", None)
    environment.pop("GITLAB_ENABLE_PROJECT_HOOKS", None)
    # Parent-task capabilities must never leak to a nested worker.
    for key in list(environment):
        if key.startswith("AI_CONTROL_BROKER_"):
            environment.pop(key)
    if spec.agent == "codex":
        from .codex_accounts import accounts_configured, get_account, account_environment
        if accounts_configured():
            account = get_account(str(packet.route["selected"].get("account_pool_id") or ""))
            environment = account_environment(account, environment)
    if spec.agent == "vendor-api":
        # No inherited browser, broker or other provider secrets. The worker
        # retrieves its own encrypted credential if it has no explicit key env.
        from .vendor_runtime import load_registry
        record = load_registry().get("providers", {}).get(
            str(packet.route["selected"].get("provider_id")), {})
        credential_env = str(record.get("api_key_env") or "")
        safe_names = {"PATH", "SystemRoot", "WINDIR", "TEMP", "TMP", "APPDATA",
            "LOCALAPPDATA", "USERPROFILE", "HOME", "LANG", "LC_ALL", "PYTHONPATH",
            "AI_CONTROL_ROOT", "AI_CONTROL_SOURCE_ROOT", "PYTHONDONTWRITEBYTECODE"}
        environment = {name: value for name, value in environment.items()
            if name in safe_names or (credential_env and name == credential_env)}
    environment.update(spec.env)
    timeout = int(load_launch().get("headless_timeout_seconds", 1200))
    initial_memory_revision = memory_revision(packet.project)
    from .global_resources import acquire_reservation, release_reservation
    from .resource_balancer import load_resource_config
    reservation = acquire_reservation(packet_id=packet.packet_id, project=packet.project,
        selected=dict(packet.route.get("selected", {})), timeout_seconds=timeout, config=load_resource_config())
    packet.route["selected"]["resource_reservation_id"] = reservation["reservation_id"]
    try:
        task_store.begin(packet)
    except BaseException:
        release_reservation(packet_id=packet.packet_id, project=packet.project,
            reservation_id=reservation["reservation_id"], reason="begin_failed")
        raise
    stdout = stderr = final_text = ""
    exit_code = -1
    state = "FAILED"
    receipt: dict[str, Any] = {}
    structured = None
    error = None
    worker_started = verification_started = None
    worker_seconds = verification_seconds = 0.0
    transient_packet = packet.mode == "meeting" and not load_launch().get("retain_raw_meeting_transcripts", False)
    stream_evidence = {}
    stream_paths = {} if transient_packet else {"stdout_path": spec.stdout_path, "stderr_path": spec.stderr_path}
    try:
        if execution_budget is not None:
            timeout = execution_budget.worker_timeout(timeout)
        worker_started = time.monotonic()
        if transient_packet and spec.agent != "codex":
            Path(packet.local_packet_path).write_text(packet.text, encoding="utf-8")
        if spec.agent == "vendor-api":
            # External answer workers never receive a local capability token.
            completed = run_supervised(command, cwd=spec.cwd, env=environment,
                stdin_text=spec.stdin_text, timeout=min(timeout, 90), **stream_paths)
        else:
            with task_broker(packet, timeout) as broker_environment:
                environment.update(broker_environment)
                completed = run_supervised(command, cwd=spec.cwd, env=environment,
                    stdin_text=spec.stdin_text, timeout=timeout, **stream_paths)
        stream_evidence = getattr(completed, "evidence", {})
        worker_seconds = time.monotonic()-worker_started
        exit_code = int(completed.returncode)
        stdout, stderr = completed.stdout or "", completed.stderr or ""
        final_text = _read_final_text(spec, stdout)
        if not spec.final_output_path:
            final_text = _final_assistant_text(spec.agent, stdout)
        if packet.mode == "meeting" and exit_code == 0:
            structured_raw = _parse_structured(final_text)
            if structured_raw is None:
                raise ConfigError("Meeting response did not match the required JSON schema")
            structured = _normalize_meeting_response(structured_raw)
            structured = json.loads(redact_secrets(json.dumps(structured, ensure_ascii=False))[0])
            final_text = structured["answer"]
        final_text = redact_secrets(final_text)[0]
        verification_started = time.monotonic()
        receipt = verify_result(packet, exit_code=exit_code, final_text=final_text)
        verification_seconds = time.monotonic()-verification_started
        receipt["elapsed_seconds"] = round(verification_seconds,3)
        receipt["contract_hash"] = packet.verification.get("contract_sha256",packet.verification.get("policy_hash"))
        receipt["memory_revision"] = initial_memory_revision
        state = {"passed":"VERIFIED", "response_ready":"RESPONSE_READY",
                 "failed":"FAILED"}.get(receipt["status"], "NEEDS_REVIEW")
    except subprocess.TimeoutExpired as exc:
        stream_evidence = getattr(exc, "evidence", {})
        stdout = exc.stdout or ""
        stderr = exc.stderr or ""
        state, exit_code = "UNKNOWN_EFFECT", 124
        error = f"Worker exceeded {timeout} seconds; inspect effects before retrying"
    except KeyboardInterrupt as exc:
        stream_evidence = getattr(exc, "evidence", {})
        stdout, stderr = getattr(exc, "stdout", "") or "", getattr(exc, "stderr", "") or ""
        state, exit_code = "UNKNOWN_EFFECT", 130
        error = "Interrupted; inspect effects before retrying"
    except Exception as exc:
        # An execution/parse failure does not prove that external effects did not occur.
        state = "UNKNOWN_EFFECT" if action == "launch" else "FAILED"
        exit_code = exit_code if exit_code else 2
        error = redact_secrets(str(exc))[0][:1500]
    finally:
        def clean(value: Any) -> str:
            if isinstance(value, bytes): value = value.decode("utf-8", "replace")
            return redact_secrets(str(value))[0]
        # Durable stream logs survive a supervising wrapper cancellation.
        # They were redacted before each write; never replace them with blanks.
        if not transient_packet:
            for name, path in (("stdout", spec.stdout_path), ("stderr", spec.stderr_path)):
                if not (stdout if name == "stdout" else stderr) and Path(path).is_file():
                    value = Path(path).read_text(encoding="utf-8", errors="replace")[:8*1024*1024]
                    if name == "stdout": stdout = value
                    else: stderr = value
        stdout, stderr = clean(stdout), clean(stderr)
        if stream_evidence:
            packet.phase_times["worker_stream_evidence"] = stream_evidence
        if execution_budget is not None:
            packet.phase_times["execution_deadline"] = execution_budget.metadata()
        if worker_started and not worker_seconds:
            worker_seconds = (verification_started or time.monotonic())-worker_started
        from .task_metrics import task_metrics
        try:
            metrics = task_metrics(packet, agent=spec.agent, stdout=stdout,
                state=state, exit_code=exit_code, final_text=final_text, receipt=receipt,
                worker_seconds=worker_seconds, verification_seconds=verification_seconds,
                execution_seconds=time.monotonic()-started_at)
        except Exception as metrics_error:
            # Optional measurement parsing must never prevent lease release or
            # completion of the independently checked execution receipt.
            metrics = {"schema":1,"project":packet.project,"packet_id":packet.packet_id,
                "request_id":getattr(packet,"request_id",packet.packet_id),
                "state":state,"exit_code":exit_code,"worker_tokens":None,
                "worker_tokens_status":"not_reported","metrics_error":type(metrics_error).__name__,
                "savings_proven":False}
        if transient_packet:
            try:
                Path(packet.local_packet_path).write_text("Transient meeting packet removed after execution.\n",encoding="utf-8")
            except OSError as exc:
                error = "Transient meeting packet cleanup failed: " + clean(exc)[:500]
                state, exit_code = "FAILED", exit_code or 2
        try:
            persisted_stdout = final_text if transient_packet else stdout
            persisted_stderr = "Meeting transport diagnostics withheld by retention policy.\n" if transient_packet else stderr
            if transient_packet or not Path(spec.stdout_path).exists():
                Path(spec.stdout_path).write_text(persisted_stdout, encoding="utf-8")
            if transient_packet or not Path(spec.stderr_path).exists():
                Path(spec.stderr_path).write_text(persisted_stderr, encoding="utf-8")
            if spec.final_output_path and (transient_packet or final_text or not Path(spec.final_output_path).exists()):
                Path(spec.final_output_path).write_text(final_text, encoding="utf-8")
        except OSError as persistence_error:
            state = "UNKNOWN_EFFECT" if action == "launch" else "FAILED"
            error = "Evidence persistence failed: " + clean(persistence_error)[:1000]
            exit_code = exit_code or 2
        try:
            record_execution(project=packet.project, mode=packet.mode,
                complexity=str(packet.route.get("complexity","normal")), action=action,
                selected=dict(packet.route.get("selected",{})), exit_code=exit_code,
                duration_seconds=time.monotonic()-started_at, stdout=stdout, packet_id=packet.packet_id,
                verification_status=(state.lower() if state in {"VERIFIED", "RESPONSE_READY", "FAILED", "UNKNOWN_EFFECT"} else "unknown"))
        except Exception as accounting_error:
            task_store.event(packet.packet_id, "ACCOUNTING_FAILED", error=clean(accounting_error)[:500])
        try:
            release_reservation(packet_id=packet.packet_id, project=packet.project,
                reservation_id=reservation["reservation_id"], reason=state.lower())
        except Exception as accounting_error:
            task_store.event(packet.packet_id, "RESERVATION_RELEASE_FAILED", error=type(accounting_error).__name__)
        task_store.finish(packet.packet_id, state=state, exit_code=exit_code,
            final_text=final_text, verification=receipt, result_path=spec.result_dir,error=error)
    outbox_result = None
    if action == "launch" and packet.outbox_path:
        if state == "VERIFIED":
            try:
                outbox_result = consume_outbox(packet.project, packet_id=packet.packet_id,
                    outbox_path=packet.outbox_path)
            except Exception as exc:
                outbox_result = {"status":"quarantined", "reason":redact_secrets(str(exc))[0]}
                task_store.event(packet.packet_id, "OUTBOX_QUARANTINED", **outbox_result)
        else:
            outbox_result = {"status":"quarantined", "reason":"No passing independent acceptance receipt"}
    # A model's classification of 'confirmed facts' is not independent proof.
    # Explicit meeting retention stores an unconfirmed summary; raw input requires
    # its own opt-in controller setting.
    meeting_state_path = meeting_raw_path = None
    if structured is not None and exit_code == 0 and remember_meeting:
        if load_launch().get("retain_raw_meeting_transcripts", False) and meeting_transcript:
            meeting_raw_path = str(meeting_ingest(packet.project,text=meeting_transcript,
                meeting_id=meeting_id,source=meeting_source))
        meeting_state_path = str(meeting_state_merge(packet.project,
            confirmed_facts=[],decisions=[],questions=structured["questions"],actions=[],
            unconfirmed=structured["confirmed_facts"]+structured["decisions"]+
                structured["actions"]+structured["unconfirmed"],source=f"unverified packet {packet.packet_id}"))
    result = LaunchResult(packet_id=packet.packet_id,agent=spec.agent,action=action,
        exit_code=exit_code,result_dir=spec.result_dir,stdout_path=spec.stdout_path,
        stderr_path=spec.stderr_path,final_output_path=spec.final_output_path,
        final_text=final_text,structured_response=structured,
        meeting_state_path=meeting_state_path,meeting_raw_path=meeting_raw_path,
        outbox=outbox_result,state=state,verification=receipt,error=error,metrics=metrics)
    data = result.to_dict()
    if error: data["error"] = error
    try:
        metrics["state"] = state
        metrics["exit_code"] = exit_code
        (Path(spec.result_dir)/"task-metrics.json").write_text(
            json.dumps(metrics,indent=2,ensure_ascii=False)+"\n",encoding="utf-8")
        (Path(spec.result_dir)/"result.json").write_text(
            json.dumps(data,indent=2,ensure_ascii=False)+"\n",encoding="utf-8")
    except OSError as exc:
        task_store.event(packet.packet_id,"RESULT_FILE_FAILED",error=redact_secrets(str(exc))[0][:500])
    try:
        from .jev_director import record_execution_result
        record_execution_result(packet.route, exit_code=exit_code,
            duration_seconds=max(0.0, time.monotonic()-started_at), metrics=metrics,
            state=state, result_dir=spec.result_dir,
            request_id=getattr(packet, "request_id", packet.packet_id))
    except Exception as exc:
        task_store.event(packet.packet_id, "JEV_OUTCOME_FAILED", error=type(exc).__name__)
    if action == "launch" or packet.mode in {"review", "plan"}:
        try:
            from .memory import record_execution_memory
            record_execution_memory(packet.project, packet_id=packet.packet_id,
                state=state, exit_code=exit_code, result_dir=spec.result_dir,
                verification_status=str(receipt.get("status") or "not_verified"),
                outbox_promoted=bool(outbox_result and outbox_result.get("status") in {"accepted", "promoted", "consumed", "imported"}))
        except Exception as exc:
            task_store.event(packet.packet_id, "MEMORY_EXECUTION_RECEIPT_FAILED", error=type(exc).__name__)
    audit("worker", "run_finished", correlation_id=active_correlation(packet.packet_id),
          request_id=safe_token(getattr(packet, "request_id", packet.packet_id)),
          agent=safe_token(spec.agent), operation=safe_token(action),
          status=safe_token(state.lower()), exit_code=exit_code,
          duration_ms=round(max(0.0, time.monotonic() - started_at) * 1000),
          verification=safe_token(str(receipt.get("status") or "not_verified")))
    audit("verification", "check_finished",
          correlation_id=active_correlation(packet.packet_id),
          request_id=safe_token(getattr(packet, "request_id", packet.packet_id)),
          status=safe_token(str(receipt.get("status") or "not_verified")),
          duration_ms=round(max(0.0, verification_seconds) * 1000),
          exit_code=exit_code)
    return result


def _final_assistant_text(agent: str, text: str) -> str:
    """Only explicit final fields. Logs, tool inputs and goal echoes are not answers."""
    try:
        payload = json.loads(text)
        events = payload if isinstance(payload,list) else [payload]
    except ValueError:
        events=[]
        for line in text.splitlines():
            try: events.append(json.loads(line))
            except ValueError: pass
    final = ""
    for event in events:
        if not isinstance(event,dict): continue
        if event.get("is_error") or event.get("error") or str(event.get("status", "")).lower() in {"error", "failed", "cancelled"}:
            return ""
        if agent == "agy" and event.get("status") == "SUCCESS" and isinstance(event.get("response"), str):
            # AGY installed JSON protocol, observed with a real text-only canary.
            final = event["response"]
        elif agent == "agy" and isinstance(event.get("result"),(str,dict)):
            value=event["result"]
            final=value if isinstance(value,str) else json.dumps(value,ensure_ascii=False)
        elif agent == "glab-duo":
            if "schemaVersion" in event or "elements" in event:
                # Duo CLI 9.21: accept the final response only when the successful
                # envelope agrees with a completed assistant message. A goal echo
                # in response, a partial element, or an internal failure is invalid.
                if event.get("schemaVersion") != "1.0" or event.get("status") != "success" or type(event.get("exitCode")) is not int or event["exitCode"] != 0:
                    return ""
                elements = event.get("elements")
                if not isinstance(elements, list): return ""
                completed = [element["content"] for element in elements if isinstance(element, dict)
                             and element.get("type") == "message" and element.get("role") == "assistant"
                             and element.get("isComplete") is True and isinstance(element.get("content"), str)]
                if not completed or not isinstance(event.get("response"), str) or event["response"].strip() != completed[-1].strip():
                    return ""
                final = completed[-1]
                continue
            message=event.get("message",event)
            complete=event.get("type") in {"message","message.completed","assistant_message","final"} or event.get("status") in {"completed","success","SUCCESS"}
            if isinstance(message,dict) and message.get("role")=="assistant" and (complete or message.get("final") is True):
                if isinstance(message.get("content"),str): final=message["content"]
    return final.strip()


def launch_config_set(enabled: bool, confirmation: str | None = None) -> dict[str, Any]:
    from .config import save_launch

    data = load_launch()
    if enabled and confirmation != "ENABLE-AI-LAUNCH":
        raise ConfigError(
            "Enabling execution requires -Confirm ENABLE-AI-LAUNCH"
        )
    data["execution_enabled"] = bool(enabled)
    data["updated_at"] = datetime.now().astimezone().isoformat(timespec="seconds")
    save_launch(data)
    return data
