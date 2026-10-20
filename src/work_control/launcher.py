from __future__ import annotations

import json
import logging
import os
import re
import shlex
import shutil
import subprocess
import time
import uuid
from dataclasses import asdict, dataclass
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
from .memory import meeting_ingest, meeting_state_merge
from .outbox import consume_outbox
from .packet import TaskPacket
from .resource_balancer import record_execution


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
    capabilities: dict[str, Any] | None = None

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
    selected_route: dict[str, Any] | None = None
    duration_seconds: float = 0.0
    completion_status: str = "unverified"
    accounting_recorded: bool = False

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
    execution_role = (
        "You are Master's executing worker selected by Jev. Execute the TASK now with your tools; "
        "do not merely prepare a handoff for another Master. The outbox is an outcome report, not the task. "
        "Finish the scoped work and checks or report an observed blocker with evidence. "
        if packet.project == "lupita" and packet.action == "launch" and packet.mode in {"build", "critical"}
        else ""
    )
    return (
        execution_role +
        f'Read and follow the task packet at "{local_path}". '
        "Use only the bounded context in that packet as your starting context. "
        "Do not recursively scan the entire project."
    )


def _master_codex_capabilities(
    packet: TaskPacket, *, sandbox_mode: str, interactive: bool, launch: dict[str, Any],
) -> tuple[dict[str, Any], dict[str, str]]:
    """Describe configured permissions, without claiming worker reachability.

    `master_codex_network_access` is an explicit launch.json opt-in to Codex's
    documented sandbox_workspace_write.network_access setting. FULL alone does
    not grant it. Inherited policy, managed restrictions and proxies still apply.
    """
    configured = launch.get("master_codex_network_access", False)
    if type(configured) is not bool:
        raise ConfigError("master_codex_network_access must be a boolean in launch.json")
    writable = sandbox_mode == "workspace-write"
    environment: dict[str, str] = {}
    temporary: dict[str, Any] = {
        "path": None, "supervisor_probe": "not_run", "worker_probe": "not_verified",
        "scope": "default temporary directory only; explicit test paths retain their own permissions",
    }
    if writable:
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", packet.packet_id):
            raise ConfigError("Invalid packet id for the Master worker temporary directory")
        root = Path(packet.root).resolve()
        base = root / ".ai-control" / "worker-temp"
        directory = base / packet.packet_id
        probe: Path | None = None
        try:
            # Reject links/junctions even if they lead elsewhere inside the root.
            if base.resolve() != base or directory.resolve() != directory:
                raise ConfigError("Master worker temporary directory must not be redirected")
            directory.mkdir(parents=True, exist_ok=True)
            if not is_within(directory, root) or directory.resolve() != directory:
                raise ConfigError("Master worker temporary directory is outside its workspace")
            probe = directory / ("readiness-" + uuid.uuid4().hex + ".tmp")
            with probe.open("x", encoding="utf-8") as handle:
                handle.write("master-temporary-readiness")
            if probe.read_text(encoding="utf-8") != "master-temporary-readiness":
                raise OSError("Temporary directory readback failed")
            probe.unlink()
        except ConfigError:
            raise
        except (OSError, RuntimeError) as exc:
            raise ConfigError(
                "Master temporary directory is not readable/writable by its supervisor. "
                "Review Windows permissions for .ai-control/worker-temp; sandbox access remains unverified."
            ) from exc
        finally:
            if probe is not None:
                try:
                    probe.unlink(missing_ok=True)
                except OSError:
                    pass  # Keep the original actionable readiness failure.
        environment.update({name: str(directory) for name in ("TMP", "TEMP", "TMPDIR")})
        temporary.update(path=str(directory), supervisor_probe="passed")
    capabilities = {
        "sandbox_mode": sandbox_mode,
        "windows_sandbox": launch.get("codex_windows_sandbox") if os.name == "nt" else None,
        "allow_login_shell": False,
        "approval": {
            "policy": "on-request" if interactive else "never",
            "channel": "interactive_cli" if interactive else "none",
            "blocked_action": "Report the blocker; obtain permission through the supervising app or approved launch configuration. Do not bypass sandbox controls.",
        },
        "network": {
            "configured": configured, "enabled": configured and writable,
            "readiness": "configured" if configured and writable else "read_only" if not writable else "disabled_by_configuration",
            "verification": "not_verified", "inherited_controls_preserved": True,
        },
        "temporary_directory": temporary,
    }
    if configured and writable and os.name == "nt" and launch.get("codex_windows_sandbox") == "unelevated":
        hint = _master_https_transport_hint(Path(packet.root).resolve(), launch)
        if hint is not None:
            capabilities["https_transport_hint"] = hint
    return capabilities, environment


def _master_https_transport_hint(root: Path, launch: dict[str, Any]) -> dict[str, Any] | None:
    hint = launch.get("master_codex_https_transport_hint")
    if hint is None:
        return None
    if (not isinstance(hint, dict) or hint.get("kind") != "python_stdlib"
            or hint.get("trigger") != "schannel_no_credentials"
            or not isinstance(hint.get("evidence_paths"), dict)):
        raise ConfigError("Invalid Master HTTPS transport hint")
    evidence: dict[str, dict[str, Any]] = {}
    paths: dict[str, str] = {}
    try:
        for name in ("tls_failure", "verified_https"):
            value = hint["evidence_paths"].get(name)
            if not isinstance(value, str) or not value or len(value) > 2048:
                raise ValueError("Invalid evidence path")
            path = Path(value)
            path = (path if path.is_absolute() else root / path).resolve()
            if (not is_within(path, root)
                    or not is_within(path, root / "lupita" / ".lupita-state" / "repairs")):
                raise ValueError("Evidence is outside private Master repairs")
            if not path.is_file() or path.stat().st_size > 65536:
                raise ValueError("Invalid evidence file")
            payload = json.loads(path.read_text(encoding="utf-8-sig"))
            if not isinstance(payload, dict):
                raise ValueError("Invalid evidence object")
            evidence[name], paths[name] = payload, str(path)
        failure = evidence["tls_failure"].get("network", {})
        success = evidence["verified_https"]
        if (not isinstance(failure, dict) or failure.get("tls_validation_bypassed") is not False
                or not any(isinstance(row, dict)
                           and row.get("type") == "System.ComponentModel.Win32Exception"
                           and row.get("message") == "No credentials are available in the security package"
                           for row in failure.get("exception_chain", []))
                or success.get("http_status") != 200
                or success.get("check_hostname") is not True
                or success.get("verify_mode") != "CERT_REQUIRED"
                or success.get("tls_validation_bypassed") is not False):
            raise ValueError("Evidence does not establish this specific compatibility observation")
    except (OSError, ValueError, TypeError, RuntimeError) as exc:
        raise ConfigError("Master HTTPS transport hint requires valid local diagnostic evidence") from exc
    return {
        "kind": "python_stdlib", "trigger": "schannel_no_credentials",
        "observed_at": str(success.get("observed_utc", "unknown"))[:80],
        "evidence_paths": paths,
        "scope": "Observed unauthenticated HTTPS GET to api.github.com/zen under the unelevated sandbox; other clients, Git and authenticated operations remain unverified.",
        "guidance": "Only for authorized HTTPS reads after the exact Schannel error 'No credentials are available in the security package', Python urllib.request with ssl.create_default_context() is an observed compatible client. Keep check_hostname=True, verify_mode=ssl.CERT_REQUIRED and inherited proxies. Do not disable certificate validation, change Git configuration or automatically replay a failed write. Inspect the evidence before relying on this observation.",
    }


def _capability_context(capabilities: dict[str, Any]) -> str:
    return (
        "\n\n## Master worker capabilities\n"
        + json.dumps(capabilities, ensure_ascii=False, indent=2)
        + "\nConfigured access is not proof of network or sandbox access. Verify the capability needed by the task. "
        "A supervisor temporary-file probe does not verify worker access or paths explicitly chosen by tests. "
        "Keep inherited proxy controls. If permissions block the task, report evidence and request the official approval path; do not retry or bypass controls.\n"
    )


def build_command_spec(packet: TaskPacket, *, action: str) -> CommandSpec:
    action_name = action.strip().lower()
    if action_name not in {"ask", "launch"}:
        raise ConfigError(f"Unsupported execution action: {action}")

    selected = packet.route["selected"]
    agent = str(selected["agent"])
    model = str(selected["model"])
    effort = str(selected.get("effort") or "medium")
    root = Path(packet.root).resolve()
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
    capabilities: dict[str, Any] | None = None
    headless_worker = os.environ.get("AI_CONTROL_HEADLESS_WORKER", "").strip() == "1"

    if agent == "codex":
        from .codex_accounts import accounts_configured, get_account, read_identity
        if accounts_configured():
            account = get_account(str(selected.get("account_pool_id") or ""))
            identity = read_identity(account)
            if (selected.get("pool") != account["pool"]
                    or selected.get("account_binding_id") != identity["account_id"]
                    or selected.get("account_binding_email") != identity["email"]):
                raise ConfigError("Task does not match its bound Codex account")
            env["CODEX_HOME"] = account["home"]
        reasoning_override = f'model_reasoning_effort="{effort}"'
        if packet.project == "lupita":
            capabilities, temporary_env = _master_codex_capabilities(
                packet, sandbox_mode="read-only" if action_name == "ask" else "workspace-write",
                interactive=action_name == "launch" and not headless_worker, launch=load_launch(),
            )
            env.update(temporary_env)
        if action_name == "ask" or headless_worker:
            final_output_path = result_dir / "final.txt"
            sandbox_mode = "read-only" if action_name == "ask" else "workspace-write"
            command = [
                "codex",
                "exec",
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
            if os.name == "nt" and load_launch().get("codex_windows_sandbox"):
                command += ["-c", "windows.sandbox=" + json.dumps(load_launch()["codex_windows_sandbox"])]
            if accounts_configured():
                command += ["-c", 'cli_auth_credentials_store="file"', "-c", 'forced_login_method="chatgpt"']
            if os.environ.get("AI_CONTROL_REQUIRE_SANDBOX") == "1":
                # Auth stays in the selected home; unrelated personal plugins
                # and user config are not loaded into engineering workers.
                command += ["--ignore-user-config"]
            if packet.mode == "meeting":
                command += ["--output-schema", str(_schema_path("meeting-response.json"))]
            if capabilities is not None:
                command += ["-c", "allow_login_shell=false", "-c",
                            "sandbox_workspace_write.network_access=" + str(capabilities["network"]["enabled"]).lower()]
            command += ["-"]
            stdin_text = packet.text
            if capabilities is not None:
                stdin_text += _capability_context(capabilities)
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
            if capabilities is not None:
                command[-1:-1] = ["-c", "allow_login_shell=false", "-c",
                                   "sandbox_workspace_write.network_access=" + str(capabilities["network"]["enabled"]).lower()]
                command[-1] += _capability_context(capabilities)
            interactive = True

    elif agent == "agy":
        from .agy_models import model_arguments
        model_args = model_arguments(model, selected.get("effort"))
        execution_mode = str(selected.get("execution_mode") or "plan")
        agy_agent = str(selected.get("agy_agent") or "").strip()
        if action_name == "ask" or headless_worker:
            worker_mode = "plan" if action_name == "ask" else execution_mode
            command = [
                "agy",
                "-p",
                _local_packet_prompt(packet),
                *model_args,
                "--mode",
                worker_mode,
                "--output-format",
                "json",
                "--disable-slash-commands",
            ]
            if agy_agent:
                command += ["--agent", agy_agent]
            if action_name == "ask":
                command += ["--sandbox"]
            elif os.environ.get("AI_CONTROL_REQUIRE_SANDBOX") == "1":
                command += ["--sandbox"]
            else:
                # Gateway workers are non-interactive. Business-impacting
                # operations remain constrained by work.ps1 task policy and
                # browser guardrails, while local execution does not pause.
                command += ["--dangerously-skip-permissions"]
            timeout_seconds = int(load_launch().get("headless_timeout_seconds", 1200))
            command += ["--print-timeout", f"{timeout_seconds}s"]
            if packet.mode == "meeting":
                command += ["--json-schema", str(_schema_path("meeting-response.json"))]
        else:
            command = [
                "agy",
                "-i",
                _local_packet_prompt(packet),
                *model_args,
                "--mode",
                execution_mode,
                "--sandbox",
            ]
            if agy_agent:
                command += ["--agent", agy_agent]
            interactive = True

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
        capabilities=capabilities,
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
) -> None:
    launch = load_launch()
    if not bool(launch.get("execution_enabled", False)):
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
        if packet.action == "launch" and not bool(
            browser_record.get("interactive_enabled", False)
        ):
            raise ConfigError(
                "Interactive browser execution is disabled for this project. "
                "Run browser-interactive-enable after reviewing the task."
            )

    selected = packet.route["selected"]
    if packet.project == "lupita" and selected.get("agent") == "agy":
        from .provider_health import active_cooldown
        if active_cooldown(selected):
            raise ConfigError("AGY: modelo temporalmente excluido por falta de capacidad; Jev debe elegir otro recurso")
        from .agy_models import load_catalog
        if selected.get("model") not in {row["id"] for row in load_catalog()}:
            raise ConfigError("El modelo AGY seleccionado ya no está disponible; solicita una nueva selección de Jev")
    if selected.get("agent") == "codex":
        from .codex_accounts import accounts_configured, get_account, validate_snapshot
        if accounts_configured():
            from .resource_balancer import _codex_app_server_snapshot, _codex_rate_limit_candidates
            account = get_account(str(selected.get("account_pool_id") or ""))
            snapshot = _codex_app_server_snapshot(timeout=8.0, account=account, identity_only=True)
            if not isinstance(snapshot, dict) or snapshot.get("error"):
                raise ConfigError("No se pudo verificar la cuenta Codex antes de ejecutar")
            identity = validate_snapshot(account, snapshot)
            if (selected.get("pool") != account["pool"]
                    or selected.get("account_binding_id") != identity["account_id"]
                    or selected.get("account_binding_email") != identity["account_email"]):
                raise ConfigError("La cuenta seleccionada cambió antes de ejecutar")
            limits = snapshot.get("rate_limits") or {}
            if limits.get("ordinaryUsageAllowed") is False or limits.get("spendControlReached") is True:
                raise ConfigError("La cuenta Codex no permite más uso")
            for bucket in _codex_rate_limit_candidates(limits):
                for name in ("primary", "secondary"):
                    window = bucket.get(name)
                    used = window.get("usedPercent") if isinstance(window, dict) else None
                    if type(used) in (int, float) and used >= 100:
                        raise ConfigError("La bolsa Codex seleccionada está agotada")
    status = str(selected.get("status", "unknown")).lower()
    if status == "blocked":
        raise ConfigError(f"Pool '{selected['pool']}' is blocked; choose an available resource")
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

    # AGY startup failures have an empty response and a structured error. The
    # generic walker otherwise finds only the string "ERROR" and hides why.
    if isinstance(value, dict) and value.get("status") == "ERROR" and isinstance(value.get("error"), str):
        from .security import redact_secrets
        error, _ = redact_secrets(value["error"])
        return "ERROR: " + error[:1200]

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


def _attach_execution_advice(packet: TaskPacket, owner: TaskPacket) -> bool:
    """Attach one logical request's reference only after execution is authorized."""
    if packet.project != 'lupita':
        return False
    if owner.project != packet.project or Path(owner.root).resolve() != Path(packet.root).resolve():
        raise ConfigError('Advice must belong to the same Master workspace')
    selected = owner.route.get('selected', {})
    if selected.get('advisory', 'none') == 'none' or packet.route.get('advisory_reference'):
        return False
    heading = '\n## JEV-SELECTED WEB ADVICE (REFERENCE ONLY)\n'
    budget = int(load_launch().get('max_packet_chars', 24000)) - len(packet.text) - len(heading) - 1
    if budget < 512:
        raise ConfigError('Task packet has no room for its bounded advice reference')
    from .master_advice_context import build_advisory_context
    from .master_orchestration import collect_advice
    parent_id = owner.route.get('master_request_id') or owner.packet_id
    advice = collect_advice(Path(owner.root), selected, owner.task, request_id=parent_id,
                            context=build_advisory_context(owner))
    if len(advice) > budget:
        note = '\n[Reference excerpt; complete answer retained in the local advisory receipt.]'
        advice = advice[:budget - len(note)] + note
    packet.text += heading + advice + '\n'
    packet.packet_chars = len(packet.text)
    packet.route['advisory_reference'] = {'parent_request_id': parent_id,
                                         'advisor': selected['advisory'], 'owner_packet_id': owner.packet_id}
    # Both stdin workers and workers reading the saved packet see the same data.
    for path in {packet.packet_path, packet.local_packet_path}:
        Path(path).write_text(packet.text, encoding='utf-8')
    metadata_path = Path(packet.metadata_path)
    if metadata_path.is_file():
        metadata = json.loads(metadata_path.read_text(encoding='utf-8-sig'))
        metadata.update(packet_chars=packet.packet_chars, route=packet.route)
        metadata_path.write_text(json.dumps(metadata, indent=2, ensure_ascii=False) + '\n', encoding='utf-8')
    return True


def execute_packet(
    packet: TaskPacket,
    *,
    action: str,
    allow_yellow: bool = False,
    allow_unknown: bool = False,
    allow_red: bool = False,
    allow_expensive: bool = False,
    remember_meeting: bool = False,
    meeting_transcript: str | None = None,
    meeting_id: str = "active",
    meeting_source: str = "pasted transcript",
    advisory_packet: TaskPacket | None = None,
) -> LaunchResult:
    _check_execution_authorization(
        packet,
        allow_yellow=allow_yellow,
        allow_unknown=allow_unknown,
        allow_red=allow_red,
        allow_expensive=allow_expensive,
    )
    spec = build_command_spec(packet, action=action)
    resolved_command = _resolve_program(spec.command)
    environment = os.environ.copy()
    if spec.agent == "codex":
        from .codex_accounts import accounts_configured, get_account, account_environment
        if accounts_configured():
            environment = account_environment(
                get_account(str(packet.route["selected"].get("account_pool_id") or "")),
                environment,
            )
    environment.update(spec.env)
    # Pure packet/dry-run creation never reaches this point. Account identity,
    # local execution flags, pool restrictions and executable resolution have
    # all passed before a courier can make an external consultation.
    previous_text = packet.text
    if _attach_execution_advice(packet, advisory_packet or packet) and spec.stdin_text is not None:
        suffix = spec.stdin_text[len(previous_text):] if spec.stdin_text.startswith(previous_text) else ''
        spec.stdin_text = packet.text + suffix
    started_at = time.monotonic()
    timeout = int(load_launch().get("headless_timeout_seconds", 1200))
    if packet.project == "lupita" and os.environ.get("AI_CONTROL_MASTER_AUDIT_ROOT"):
        from .master_telemetry import active_correlation, record as audit
        chosen = packet.route.get("selected", {})
        audit("worker", "run_started", correlation_id=active_correlation(packet.packet_id),
              agent=spec.agent, pool=str(chosen.get("pool") or "unknown"),
              profile=str(chosen.get("profile") or "unknown"),
              model=str(chosen.get("model") or "unknown"),
              effort=str(chosen.get("effort") or "unknown"), mode=packet.mode)

    stdout_path = Path(spec.stdout_path)
    stderr_path = Path(spec.stderr_path)
    stdout = ""
    stderr = ""

    if spec.interactive:
        completed = subprocess.run(
            resolved_command,
            cwd=spec.cwd,
            env=environment,
            check=False,
        )
        exit_code = int(completed.returncode)
        stdout_path.write_text("Interactive session used inherited stdout.\n", encoding="utf-8")
        stderr_path.write_text("Interactive session used inherited stderr.\n", encoding="utf-8")
    else:
        try:
            from .config import load_json
            ui_path = control_root() / "config" / "master-ui.json"
            ui_settings = load_json(ui_path) if packet.project == "lupita" and ui_path.is_file() else {}
            if packet.project == "lupita" and (load_launch().get("stream_progress") is True or ui_settings.get("stream_progress") is True):
                from .live_runner import run_capture
                completed = run_capture(resolved_command, cwd=spec.cwd, env=environment,
                                        input=spec.stdin_text, timeout=timeout,
                                        stdout_path=stdout_path, stderr_path=stderr_path,
                                        progress_path=Path(spec.result_dir) / "progress.json")
            else:
                completed = subprocess.run(
                resolved_command,
                cwd=spec.cwd,
                env=environment,
                input=spec.stdin_text,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout,
                check=False,
                )
        except subprocess.TimeoutExpired as exc:
            def decode(value: str | bytes | None) -> str:
                return value.decode("utf-8", errors="replace") if isinstance(value, bytes) else (value or "")
            stdout = decode(exc.stdout)
            stderr = decode(exc.stderr) + f"\nTimeout after {timeout}s; result may be partial."
            exit_code = 124
        except OSError as exc:
            stderr = f"Could not start {spec.agent}: {type(exc).__name__}: {exc}"
            exit_code = 127
        else:
            exit_code = int(completed.returncode)
            stdout = completed.stdout or ""
            stderr = completed.stderr or ""
        stdout_path.write_text(stdout, encoding="utf-8")
        stderr_path.write_text(stderr, encoding="utf-8")

    final_text = _read_final_text(spec, stdout)
    structured: dict[str, Any] | None = None
    meeting_state_path: str | None = None
    meeting_raw_path: str | None = None

    if packet.mode == "meeting" and exit_code == 0:
        structured_raw = _parse_structured(final_text)
        if structured_raw is None:
            raise ConfigError(
                f"Meeting response did not match the required JSON schema. Raw output: {spec.result_dir}"
            )
        structured = _normalize_meeting_response(structured_raw)
        final_text = structured["answer"]
        (Path(spec.result_dir) / "meeting-response.json").write_text(
            json.dumps(structured, indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
        if remember_meeting:
            if meeting_transcript:
                raw_path = meeting_ingest(
                    packet.project,
                    text=meeting_transcript,
                    meeting_id=meeting_id,
                    source=meeting_source,
                )
                meeting_raw_path = str(raw_path)
            state_path = meeting_state_merge(
                packet.project,
                confirmed_facts=structured["confirmed_facts"],
                decisions=structured["decisions"],
                questions=structured["questions"],
                actions=structured["actions"],
                unconfirmed=structured["unconfirmed"],
                source=f"packet {packet.packet_id}",
            )
            meeting_state_path = str(state_path)
    elif not spec.interactive:
        final_text = _extract_general_text(final_text)

    if packet.project == "lupita" and spec.agent == "agy" and exit_code:
        # Capacity and quota are different. Record exact model availability,
        # never resubmit: an error after a model turn may have partial effects.
        try:
            from .provider_health import observe_agy_failure
            capacity = observe_agy_failure(packet.route["selected"], exit_code, stdout, stderr, packet.packet_id)
            if capacity:
                from .master_telemetry import record
                record("pool", "capacity_cooldown", correlation_id=packet.packet_id,
                       agent=capacity["agent"], pool=capacity["pool"], model=capacity["model"],
                       reason_code="capacity_unavailable", available=False, recorded=True)
                final_text += "\n\nCAPACIDAD: modelo excluido temporalmente durante 15 minutos; Jev elegira entre los demas en la siguiente solicitud. No se reenvio la tarea; su ejecucion previa es incierta."
        except (OSError, ConfigError, ValueError):
            final_text += "\n\nCAPACIDAD: no se pudo guardar el estado del modelo. Fallo original conservado, sin reenvio."

    outbox_result: dict[str, Any] | None = None
    incomplete_execution = False
    if exit_code == 0 and action == "launch" and packet.outbox_path:
        try:
            outbox_result = consume_outbox(
                packet.project,
                packet_id=packet.packet_id,
                outbox_path=packet.outbox_path,
                require_execution=packet.project == "lupita" and packet.mode in {"build", "critical"},
            )
            if packet.project == "lupita" and packet.mode in {"build", "critical"} and outbox_result.get("status") in {"missing", "blocked", "not_performed"}:
                incomplete_execution = True
                exit_code = 66
                final_text += "\n\nMASTER: tarea sin ejecucion acreditada o bloqueada; contexto previo conservado. No se reenvia automaticamente."
        except ConfigError as exc:
            outbox_result = {"status": "invalid", "error": str(exc)}
            exit_code = 65
            stderr_path.write_text(stderr + f"\nInvalid handoff: {exc}", encoding="utf-8")
            if packet.project == "lupita" and packet.mode in {"build", "critical"}:
                final_text += "\n\nMASTER: handoff rechazado; no acredita la ejecucion requerida. Contexto previo conservado; consulta el recibo para la causa. Sin reenvio automatico."

    result = LaunchResult(
        packet_id=packet.packet_id,
        agent=spec.agent,
        action=action,
        exit_code=exit_code,
        result_dir=spec.result_dir,
        stdout_path=spec.stdout_path,
        stderr_path=spec.stderr_path,
        final_output_path=spec.final_output_path,
        final_text=final_text,
        structured_response=structured,
        meeting_state_path=meeting_state_path,
        meeting_raw_path=meeting_raw_path,
        outbox=outbox_result,
        selected_route={key: packet.route.get("selected", {}).get(key) for key in (
            "agent", "pool", "profile", "model", "effort", "account_pool_id",
        )},
        duration_seconds=round(time.monotonic() - started_at, 3),
        completion_status=("task_not_completed" if incomplete_execution else "process_failed" if exit_code else
                           "response_received_unverified" if final_text else "no_response"),
    )

    try:
        record_execution(
            project=packet.project,
            mode=packet.mode,
            complexity=str(packet.route.get("complexity", "normal")),
            action=action,
            selected=dict(packet.route.get("selected", {})),
            exit_code=exit_code,
            duration_seconds=result.duration_seconds,
            stdout=stdout,
            packet_id=packet.packet_id,
            request_id=packet.route.get("master_request_id"),
            completion_status=result.completion_status,
        )
        result.accounting_recorded = True
    except Exception:
        # Accounting must never make an otherwise successful work task fail.
        pass

    (Path(spec.result_dir) / "result.json").write_text(
        json.dumps(result.to_dict(), indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    if packet.project == "lupita" and action == "launch":
        try:
            from .master_continuity import record_result
            record_result(project_root=Path(packet.root), runtime_root=control_root(),
                          result_path=Path(spec.result_dir) / "result.json")
        except (OSError, ValueError, TypeError, RuntimeError) as exc:
            logging.getLogger(__name__).warning(
                "Master continuity could not record this attempt (%s); original result preserved.",
                type(exc).__name__,
            )

    if packet.project == "lupita" and os.environ.get("AI_CONTROL_MASTER_AUDIT_ROOT"):
        from .master_telemetry import active_correlation, record as audit
        audit("worker", "run_finished", correlation_id=active_correlation(packet.packet_id),
              agent=spec.agent, exit_code=result.exit_code,
              duration_ms=round(result.duration_seconds * 1000),
              status=result.completion_status, verification="not_verified",
              recorded=result.accounting_recorded)

    return result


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
