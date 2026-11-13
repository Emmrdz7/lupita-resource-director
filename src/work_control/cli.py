from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

from .browser_control import (
    browser_action,
    browser_approve,
    browser_approval_status,
    browser_close,
    browser_find,
    browser_open,
    browser_set_enabled,
    browser_set_interactive,
    browser_set_write,
    browser_snapshot,
    browser_status,
    browser_tabs,
)
from .config import (
    ConfigError,
    control_root,
    load_launch,
    load_projects,
    normalize_project,
    project_memory_dir,
    project_root,
    set_project_enabled,
)
from .doctor import run_doctor
from .indexer import index_status, rebuild_index, search_index
from .launcher import (
    build_command_spec,
    execute_packet,
    launch_config_set,
)
from .locks import ProjectLockError
from .memory import (
    build_context,
    checkpoint,
    decision_add,
    ensure_memory,
    meeting_ingest,
    meeting_packet,
    meeting_state_update,
    task_add,
    task_complete,
    update_handoff,
)
from .outbox import consume_outbox
from .packet import TaskPacket, create_task_packet
from .policy import infer_approval_mode
from .resource_balancer import refresh_usage, resource_status
from .router import (
    infer_complexity,
    infer_mode,
    select_route,
    usage_set,
    usage_show,
)


def _kebab(value: str) -> str:
    value = re.sub(r"(.)([A-Z][a-z]+)", r"\1-\2", value)
    value = re.sub(r"([a-z0-9])([A-Z])", r"\1-\2", value)
    return value.lower()


def _normalize_args(arguments: list[str]) -> list[str]:
    normalized: list[str] = []
    for value in arguments:
        if (
            value.startswith("-")
            and not value.startswith("--")
            and len(value) > 1
            and not re.fullmatch(r"-\d+(?:\.\d+)?", value)
        ):
            normalized.append("--" + _kebab(value[1:]))
        else:
            normalized.append(value)
    return normalized


def _print_json(payload: Any) -> None:
    print(json.dumps(payload, indent=2, ensure_ascii=False, default=str))


def _read_input(text: str | None, file_path: str | None) -> str:
    if text is not None:
        return text
    if file_path:
        path = Path(file_path).expanduser().resolve()
        return path.read_text(encoding="utf-8-sig", errors="replace")
    raise ConfigError("Provide either -Text or -File")


def _read_optional_input(text: str | None, file_path: str | None) -> str | None:
    if text is None and not file_path:
        return None
    return _read_input(text, file_path)


def _read_task(args: argparse.Namespace) -> str:
    return _read_input(getattr(args, "task", None), getattr(args, "task_file", None))


def _render_doctor(payload: dict[str, Any]) -> None:
    print(f"DOCTOR: {'PASS' if payload['pass'] else 'FAIL'}")
    for name, record in payload["tools"].items():
        status = "PASS" if record["available"] else "MISSING"
        version = str(record.get("version", "")).splitlines()[0] if record.get("version") else ""
        print(f"{name}: {status}" + (f" | {version}" if version else ""))
    print(f"chrome: {payload['browsers'].get('chrome') or 'not found'}")
    print(f"edge: {payload['browsers'].get('edge') or 'not found'}")
    print("playwright: integrated for bounded read-only browser evidence")


def _status_payload(project: str | None) -> dict[str, Any]:
    projects = load_projects()
    selected = [normalize_project(project)] if project else sorted(projects)
    result: dict[str, Any] = {
        "control_root": str(control_root()),
        "launch": load_launch(),
        "projects": {},
    }
    for project_id in selected:
        if project_id not in projects:
            raise ConfigError(f"Project '{project_id}' is not configured")
        record = projects[project_id]
        root_value = record.get("root")
        memory_value = record.get("memory")
        index = index_status(project_id)
        result["projects"][project_id] = {
            "enabled": bool(record.get("enabled", False)),
            "root": root_value,
            "root_exists": bool(root_value and Path(str(root_value)).exists()),
            "memory": memory_value,
            "memory_exists": bool(memory_value and Path(str(memory_value)).exists()),
            "browser_profile": record.get("browserProfile"),
            "browser": browser_status(project_id),
            "index": index,
        }
    return result


def _render_status(payload: dict[str, Any]) -> None:
    print(f"CONTROL ROOT: {payload['control_root']}")
    launch = payload.get("launch", {})
    print(f"AI EXECUTION: {'ENABLED' if launch.get('execution_enabled') else 'DISABLED'}")
    print(f"BROWSER EXECUTION: {'ENABLED' if launch.get('browser_enabled') else 'DISABLED'}")
    for project_id, record in payload["projects"].items():
        print()
        print(f"PROJECT: {project_id}")
        print(f"enabled: {record['enabled']}")
        print(f"root: {record['root']} | exists: {record['root_exists']}")
        print(f"memory: {record['memory']} | exists: {record['memory_exists']}")
        browser = record.get("browser", {})
        print(
            "browser: "
            f"{browser.get('browser')} / {browser.get('session')} | "
            f"allowed={browser.get('allowed')} | "
            f"open={browser.get('session_open')} | "
            f"read-only-enabled={browser.get('execution_enabled')}"
        )
        index = record["index"]
        print(
            "index: "
            + (
                f"{index.get('documents', 0)} documents / "
                f"{index.get('chunks', 0)} chunks / {index.get('fts_mode')}"
                if index.get("exists")
                else "missing"
            )
        )


def _validate_enable(project: str) -> dict[str, Any]:
    project_id = normalize_project(project)
    root = project_root(project_id)
    memory = ensure_memory(project_id)
    index = index_status(project_id)

    problems = []
    if not root.exists():
        problems.append(f"Root does not exist: {root}")
    if not memory.exists():
        problems.append(f"Memory does not exist: {memory}")
    if not index.get("exists") or int(index.get("documents", 0)) <= 0:
        problems.append("A populated local index is required")

    if project_id == "therealreal":
        report = control_root() / "TRR_VALIDATION_REPORT.txt"
        if not report.exists() or "TRR VALIDATION: PASS" not in report.read_text(
            encoding="utf-8-sig", errors="replace"
        ):
            problems.append("TRR validation report is missing or did not pass")

    if problems:
        raise ConfigError("Cannot enable project:\n- " + "\n- ".join(problems))

    set_project_enabled(project_id, True)
    return {
        "project": project_id,
        "enabled": True,
        "root": str(root),
        "memory": str(memory),
        "index": index,
    }


def _add_task_arguments(parser: argparse.ArgumentParser, *, execution: bool = False) -> None:
    parser.add_argument("--project", required=True)
    parser.add_argument("--mode", default="auto")
    parser.add_argument("--complexity", default="auto")
    task_group = parser.add_mutually_exclusive_group(required=True)
    task_group.add_argument("--task")
    task_group.add_argument("--task-file")
    transcript_group = parser.add_mutually_exclusive_group()
    transcript_group.add_argument("--transcript")
    transcript_group.add_argument("--transcript-file")
    parser.add_argument("--max-chars", type=int)
    parser.add_argument("--meeting-id", default="active")
    parser.add_argument("--meeting-source", default="pasted transcript")
    if execution:
        parser.add_argument("--allow-yellow", action="store_true")
        parser.add_argument("--allow-unknown", action="store_true")
        parser.add_argument("--allow-red", action="store_true")
        parser.add_argument("--allow-expensive", action="store_true")
        parser.add_argument(
            "--full",
            action="store_true",
            help="Authorize all necessary non-communication external mutations for this task.",
        )
        parser.add_argument("--remember-meeting", action="store_true")
        parser.add_argument("--no-remember-meeting", action="store_true")
        parser.add_argument(
            "--strategy",
            choices=("auto", "single", "two-stage"),
            default="auto",
        )


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="work",
        description="Deterministic local AI-control and compact memory CLI.",
    )
    parser.add_argument("--json", action="store_true", help="Emit JSON output")
    sub = parser.add_subparsers(dest="command", required=True)
    menu = sub.add_parser("command", help="Interactive local resource selector; no provider calls")
    menu.add_argument("--project", required=True)
    menu.add_argument("action", nargs="?", default="menu")
    menu.add_argument("--list", dest="list_options", action="store_true")

    sub.add_parser("doctor")
    status = sub.add_parser("status")
    status.add_argument("--project")

    index = sub.add_parser("index")
    index.add_argument("--project", required=True)

    search = sub.add_parser("search")
    search.add_argument("--project", required=True)
    search.add_argument("--query", required=True)
    search.add_argument("--top", type=int)
    search.add_argument("--max-chars", type=int)

    context = sub.add_parser("context")
    context.add_argument("--project", required=True)
    context.add_argument("--mode", default="build")
    context.add_argument("--query", default="")
    context.add_argument("--max-chars", type=int)

    check = sub.add_parser("checkpoint")
    check.add_argument("--project", required=True)
    check.add_argument("--summary", required=True)
    check.add_argument("--next-step", required=True)
    check.add_argument("--blockers", default="None recorded.")
    check.add_argument("--evidence", default="None recorded.")

    handoff = sub.add_parser("handoff")
    handoff.add_argument("--project", required=True)
    handoff.add_argument("--completed", required=True)
    handoff.add_argument("--result", required=True)
    handoff.add_argument("--evidence", required=True)
    handoff.add_argument("--remaining", required=True)
    handoff.add_argument("--next-action", required=True)

    task_add_parser = sub.add_parser("task-add")
    task_add_parser.add_argument("--project", required=True)
    task_add_parser.add_argument("--text", required=True)
    task_add_parser.add_argument("--owner", default="")

    task_complete_parser = sub.add_parser("task-complete")
    task_complete_parser.add_argument("--project", required=True)
    task_complete_parser.add_argument("--match", required=True)

    decision = sub.add_parser("decision-add")
    decision.add_argument("--project", required=True)
    decision.add_argument("--decision", required=True)
    decision.add_argument("--reason", required=True)
    decision.add_argument("--consequences", default="")

    meeting = sub.add_parser("meeting-ingest")
    meeting.add_argument("--project", required=True)
    meeting.add_argument("--text")
    meeting.add_argument("--file")
    meeting.add_argument("--meeting-id", default="active")
    meeting.add_argument("--source", default="pasted transcript")

    meeting_state = sub.add_parser("meeting-state")
    meeting_state.add_argument("--project", required=True)
    meeting_state.add_argument("--text")
    meeting_state.add_argument("--file")

    meeting_packet_parser = sub.add_parser("meeting-packet")
    meeting_packet_parser.add_argument("--project", required=True)
    meeting_packet_parser.add_argument("--current-chunk")
    meeting_packet_parser.add_argument("--file")
    meeting_packet_parser.add_argument("--question", required=True)
    meeting_packet_parser.add_argument("--max-chars", type=int)

    route = sub.add_parser("route")
    route.add_argument("--project", required=True)
    route.add_argument("--mode", default="auto")
    route.add_argument("--complexity", default="auto")
    route.add_argument("--task", default="")
    route.add_argument("--action", choices=("ask", "launch"), default="ask")

    packet_parser = sub.add_parser("packet")
    _add_task_arguments(packet_parser)
    packet_parser.add_argument("--for-action", choices=("ask", "launch"), default="ask")

    dry_run_parser = sub.add_parser("dry-run")
    _add_task_arguments(dry_run_parser)
    dry_run_parser.add_argument("--action", choices=("ask", "launch"), default="ask")
    dry_run_parser.add_argument(
        "--strategy",
        choices=("auto", "single", "two-stage"),
        default="auto",
    )

    ask_parser = sub.add_parser("ask")
    _add_task_arguments(ask_parser, execution=True)

    launch_parser = sub.add_parser("launch")
    _add_task_arguments(launch_parser, execution=True)

    do_parser = sub.add_parser("do")
    _add_task_arguments(do_parser, execution=True)

    delegate_parser = sub.add_parser(
        "delegate",
        help=argparse.SUPPRESS,
    )
    _add_task_arguments(delegate_parser, execution=True)

    launch_enable = sub.add_parser("launch-enable")
    launch_enable.add_argument("--confirm", required=True)
    sub.add_parser("launch-disable")

    browser_status_parser = sub.add_parser("browser-status")
    browser_status_parser.add_argument("--project", required=True)

    browser_enable_parser = sub.add_parser("browser-enable")
    browser_enable_parser.add_argument("--confirm", required=True)

    sub.add_parser("browser-disable")

    browser_open_parser = sub.add_parser("browser-open")
    browser_open_parser.add_argument("--project", required=True)

    browser_close_parser = sub.add_parser("browser-close")
    browser_close_parser.add_argument("--project", required=True)

    browser_tabs_parser = sub.add_parser("browser-tabs")
    browser_tabs_parser.add_argument("--project", required=True)
    browser_tabs_parser.add_argument("--max-chars", type=int)

    browser_snapshot_parser = sub.add_parser("browser-snapshot")
    browser_snapshot_parser.add_argument("--project", required=True)
    browser_snapshot_parser.add_argument("--max-chars", type=int)

    browser_find_parser = sub.add_parser("browser-find")
    browser_find_parser.add_argument("--project", required=True)
    browser_find_parser.add_argument("--text", required=True)
    browser_find_parser.add_argument("--max-chars", type=int, default=2500)

    browser_interactive_enable = sub.add_parser("browser-interactive-enable")
    browser_interactive_enable.add_argument("--project", required=True)
    browser_interactive_enable.add_argument("--confirm", required=True)

    browser_interactive_disable = sub.add_parser("browser-interactive-disable")
    browser_interactive_disable.add_argument("--project", required=True)

    browser_write_enable = sub.add_parser("browser-write-enable")
    browser_write_enable.add_argument("--project", required=True)
    browser_write_enable.add_argument("--confirm", required=True)

    browser_write_disable = sub.add_parser("browser-write-disable")
    browser_write_disable.add_argument("--project", required=True)

    browser_act = sub.add_parser("browser-act")
    browser_act.add_argument("--project", required=True)
    browser_act.add_argument(
        "--action",
        required=True,
        choices=(
            "tab-select", "go-back", "go-forward", "reload", "goto",
            "hover", "click", "fill", "select", "check", "uncheck",
            "press", "type",
        ),
    )
    browser_act.add_argument("--target")
    browser_act.add_argument("--value")
    browser_act.add_argument("--url")
    browser_act.add_argument("--tab", type=int)
    browser_act.add_argument("--max-chars", type=int, default=2500)

    browser_approve_parser = sub.add_parser("browser-approve")
    browser_approve_parser.add_argument("--project", required=True)
    browser_approve_parser.add_argument(
        "--action", required=True, choices=("click", "press", "type")
    )
    browser_approve_parser.add_argument("--target", required=True)
    browser_approve_parser.add_argument("--minutes", type=int, default=10)
    browser_approve_parser.add_argument("--confirm", required=True)

    browser_approval_status_parser = sub.add_parser("browser-approval-status")
    browser_approval_status_parser.add_argument("--project", required=True)

    outbox_parser = sub.add_parser("outbox-consume")
    outbox_parser.add_argument("--project", required=True)
    outbox_parser.add_argument("--packet-id", required=True)
    outbox_parser.add_argument("--path", required=True)

    sub.add_parser("usage-show")
    sub.add_parser("usage-refresh")
    sub.add_parser("resource-status")
    usage = sub.add_parser("usage-set")
    usage.add_argument("--pool", required=True)
    usage.add_argument("--remaining-percent", type=float)
    usage.add_argument("--status")

    enable = sub.add_parser("project-enable")
    enable.add_argument("--project", required=True)
    disable = sub.add_parser("project-disable")
    disable.add_argument("--project", required=True)

    sub.add_parser("test")
    return parser


def _packet_inputs(args: argparse.Namespace) -> tuple[str, str | None]:
    task = _read_task(args)
    transcript = _read_optional_input(
        getattr(args, "transcript", None),
        getattr(args, "transcript_file", None),
    )
    return task, transcript


def _create_packet_from_args(args: argparse.Namespace, action: str) -> tuple[TaskPacket, str | None]:
    task, transcript = _packet_inputs(args)
    approval_mode = infer_approval_mode(
        task,
        explicit_full=bool(getattr(args, "full", False)),
    )
    setattr(args, "_approval_mode", approval_mode)
    packet = create_task_packet(
        args.project,
        mode=args.mode,
        action=action,
        task=task,
        complexity=args.complexity,
        transcript=transcript,
        max_chars=args.max_chars,
        approval_mode=approval_mode,
    )
    return packet, transcript


def _remember_meeting(args: argparse.Namespace) -> bool:
    if getattr(args, "no_remember_meeting", False):
        return False
    if getattr(args, "remember_meeting", False):
        return True
    return bool(load_launch().get("remember_meeting_by_default", True))


def _execution_kwargs(args: argparse.Namespace, transcript: str | None) -> dict[str, Any]:
    return {
        "allow_yellow": bool(args.allow_yellow),
        "allow_unknown": bool(args.allow_unknown),
        "allow_red": bool(args.allow_red),
        "allow_expensive": bool(args.allow_expensive),
        "remember_meeting": _remember_meeting(args),
        "meeting_transcript": transcript,
        "meeting_id": args.meeting_id,
        "meeting_source": args.meeting_source,
    }


def _should_two_stage(packet: TaskPacket, strategy: str) -> bool:
    if strategy == "single":
        return False
    if strategy == "two-stage":
        return packet.mode in {"build", "critical"}
    return bool(
        load_launch().get("auto_two_stage_complex_build", True)
        and packet.mode == "build"
        and packet.route.get("two_stage_recommended")
    )


def _plan_task(original_task: str) -> str:
    return (
        "Create a concise, executable implementation plan for the task below. "
        "Do not modify files. Identify the smallest file set, ordered steps, "
        "verification, rollback, and any unresolved assumptions.\n\n"
        f"ORIGINAL TASK:\n{original_task}"
    )


def _run_two_stage(
    args: argparse.Namespace,
    *,
    original_packet: TaskPacket,
    original_task: str,
    transcript: str | None,
) -> dict[str, Any]:
    if transcript:
        raise ConfigError("Two-stage execution is not used for meeting mode")

    planner = create_task_packet(
        args.project,
        mode="plan",
        action="ask",
        task=_plan_task(original_task),
        complexity="complex",
        max_chars=min(args.max_chars or 12000, 12000),
        approval_mode="normal",
    )
    planner_result = execute_packet(
        planner,
        action="ask",
        advisory_packet=original_packet,
        **_execution_kwargs(args, None),
    )
    if planner_result.exit_code != 0:
        raise ConfigError(
            f"Planner failed with exit code {planner_result.exit_code}. "
            f"See {planner_result.result_dir}"
        )
    plan_text = planner_result.final_text.strip()
    if not plan_text:
        raise ConfigError("Planner returned no usable plan")

    maximum_task = int(load_launch().get("max_task_chars", 8000))
    header = "\n\nPLANNER OUTPUT (review it against local evidence before executing):\n"
    original_budget = min(len(original_task), max(1000, int(maximum_task * 0.68)))
    bounded_original = original_task[:original_budget].rstrip()
    remaining = maximum_task - len(bounded_original) - len(header)
    if remaining < 600:
        bounded_original = original_task[: max(500, maximum_task - len(header) - 1200)].rstrip()
        remaining = maximum_task - len(bounded_original) - len(header)
    bounded_plan = plan_text[: max(200, remaining)].rstrip()
    executor_task = bounded_original + header + bounded_plan
    executor = create_task_packet(
        args.project,
        mode="build",
        action="launch",
        task=executor_task,
        complexity=original_packet.route["complexity"],
        max_chars=args.max_chars,
        approval_mode=str(original_packet.route.get("approval_mode", "normal")),
    )
    executor_result = execute_packet(
        executor,
        action="launch",
        advisory_packet=original_packet,
        **_execution_kwargs(args, None),
    )
    return {
        "strategy": "two-stage",
        "planner_packet": planner.to_dict(),
        "planner_result": planner_result.to_dict(),
        "executor_packet": executor.to_dict(),
        "executor_result": executor_result.to_dict(),
    }


def _render_execution_result(result: Any) -> None:
    if result.final_text:
        print(result.final_text)
    print()
    print(f"AGENT: {result.agent}")
    print(f"EXIT CODE: {result.exit_code}")
    print(f"RESULTS: {result.result_dir}")
    print(f"COMPLETION: {result.completion_status} | {result.duration_seconds}s")
    print(f"ACCOUNTING RECORDED: {result.accounting_recorded}")
    if result.outbox:
        print(f"OUTBOX: {result.outbox.get('status')}")
    if result.meeting_state_path:
        print(f"MEETING STATE: {result.meeting_state_path}")


def _director_route_record(route: dict[str, Any]) -> dict[str, Any]:
    selected = route.get("selected", {})
    return {
        "project": route.get("project"),
        "mode": route.get("mode"),
        "agent": selected.get("agent"),
        "pool": selected.get("pool"),
        "profile": selected.get("profile"),
        "model": selected.get("model"),
        "effort": selected.get("effort"),
        "account_pool_id": selected.get("account_pool_id"),
        "status_at_selection": selected.get("status"),
    }


def _render_director_route(route: dict[str, Any]) -> None:
    record = _director_route_record(route)
    override = route.get('selected', {}).get('user_override', {})
    if override and (override.get('worker', {}).get('kind') != 'auto' or override.get('advisor') != 'auto'):
        from .resource_override import describe
        print(describe(override))
    if route.get("selection_authority") == "jev":
        print("DIRECCIÓN: JEV | PROGRAMÁTICO: SHADOW | motivo: " + str(route.get("jev", {}).get("reason", "no informado")))
    print(
        "DIRECTOR ROUTE: "
        f"{record['agent']} | pool {record['pool']} | "
        f"{record['profile']} | {record['model']} ({record['effort']}) | "
        f"status {record['status_at_selection']}"
    )


def _run_managed_do(args: argparse.Namespace, *, as_json: bool, headless_worker: bool = False) -> int:
    task, transcript = _packet_inputs(args)
    approval_mode = infer_approval_mode(
        task,
        explicit_full=bool(getattr(args, "full", False)),
    )
    setattr(args, "_approval_mode", approval_mode)

    previous_headless_worker = os.environ.get("AI_CONTROL_HEADLESS_WORKER")
    if headless_worker:
        os.environ["AI_CONTROL_HEADLESS_WORKER"] = "1"

    resolved_mode = infer_mode(
        task,
        args.mode,
        has_transcript=bool(transcript),
    )
    action = (
        "ask"
        if resolved_mode in {"meeting", "review", "plan"}
        else "launch"
    )

    browser_touched = False
    try:
        if resolved_mode == "browser":
            browser_set_enabled(True, "ENABLE-BROWSER-READONLY")
            browser_touched = True
            status = browser_status(args.project)
            if not status.get("session_open"):
                browser_open(args.project)
            if action == "launch":
                browser_set_interactive(
                    args.project,
                    True,
                    "ENABLE-BROWSER-INTERACTIVE",
                )
                # Staging lets the agent prepare forms/messages. Commit actions
                # remain protected in NORMAL mode and communications are always
                # preview-only.
                browser_set_write(
                    args.project,
                    True,
                    "ENABLE-BROWSER-WRITE-STAGING",
                )

        launch_config_set(True, "ENABLE-AI-LAUNCH")

        packet = create_task_packet(
            args.project,
            mode=resolved_mode,
            action=action,
            task=task,
            complexity=args.complexity,
            transcript=transcript,
            max_chars=args.max_chars,
            approval_mode=approval_mode,
        )

        # The conversational gateway should not stop the user for ordinary
        # quota state prompts after the deterministic resource balancer has
        # selected a usable worker. Never auto-authorize red/blocked pools.
        if headless_worker and packet.route.get("resource_balanced"):
            selected = packet.route.get("selected", {})
            selected_status = str(selected.get("status", "unknown")).lower()
            selected_pool = str(selected.get("pool", ""))
            if selected_status == "yellow":
                args.allow_yellow = True
            if (
                selected_status == "unknown"
                and selected_pool == "gitlab"
                and bool(selected.get("availability_confirmed", False))
            ):
                args.allow_unknown = True
            if (
                str(selected.get("cost_class", "standard")) == "expensive"
                and str(packet.route.get("complexity", "normal")) == "critical"
            ):
                args.allow_expensive = True

        if action == "launch" and _should_two_stage(packet, args.strategy):
            payload = _run_two_stage(
                args,
                original_packet=packet,
                original_task=task,
                transcript=transcript,
            )
            exit_code = int(payload["executor_result"]["exit_code"])
            if as_json:
                _print_json(
                    {
                        "approval_mode": approval_mode,
                        "communication_policy": "preview-only",
                        "director_route": _director_route_record(payload["executor_packet"]["route"]),
                        **payload,
                    }
                )
            else:
                print(f"APPROVAL MODE: {approval_mode.upper()}")
                print("COMMUNICATIONS: PREVIEW-ONLY")
                _render_director_route(payload["executor_packet"]["route"])
                print("STRATEGY: two-stage")
                print(f"PLANNER RESULT: {payload['planner_result']['result_dir']}")
                print(f"EXECUTOR RESULT: {payload['executor_result']['result_dir']}")
                print(payload["executor_result"].get("final_text", ""))
            return exit_code

        if not as_json:
            _render_director_route(packet.route)
        result = execute_packet(
            packet,
            action=action,
            **_execution_kwargs(args, transcript),
        )
        if as_json:
            payload = result.to_dict()
            payload["approval_mode"] = approval_mode
            payload["communication_policy"] = "preview-only"
            payload["director_route"] = _director_route_record(packet.route)
            _print_json(payload)
        else:
            print(f"APPROVAL MODE: {approval_mode.upper()}")
            print("COMMUNICATIONS: PREVIEW-ONLY")
            _render_director_route(packet.route)
            _render_execution_result(result)
        if headless_worker and result.exit_code == 0 and not result.final_text.strip():
            print("No se recibió respuesta final; la tarea no se considera terminada.")
            return 3
        return result.exit_code
    finally:
        # Managed tasks are one-shot. Always return to a safe idle state.
        try:
            launch_config_set(False)
        except Exception:
            pass
        if browser_touched:
            try:
                browser_set_write(args.project, False)
            except Exception:
                pass
            try:
                browser_set_interactive(args.project, False)
            except Exception:
                pass
            try:
                browser_set_enabled(False)
            except Exception:
                pass
        if headless_worker:
            if previous_headless_worker is None:
                os.environ.pop("AI_CONTROL_HEADLESS_WORKER", None)
            else:
                os.environ["AI_CONTROL_HEADLESS_WORKER"] = previous_headless_worker


def _render_route(payload: dict[str, Any]) -> None:
    selected = payload["selected"]
    print(f"PROJECT: {payload['project']}")
    print(f"MODE: {payload['mode']}")
    print(f"COMPLEXITY: {payload['complexity']}")
    print(f"AGENT: {selected['agent']}")
    print(f"POOL: {selected['pool']} ({selected['status']})")
    print(f"PROFILE: {selected['profile']}")
    print(f"MODEL: {selected['model']}")
    print(f"EFFORT: {selected['effort']}")
    print(f"CONTEXT LIMIT: {selected['context_chars']}")
    print(f"TWO-STAGE RECOMMENDED: {str(payload['two_stage_recommended']).lower()}")
    print(f"AI EXECUTION: {'enabled' if payload['launch_enabled'] else 'disabled'}")
    if payload["warning"]:
        print(f"WARNING: {payload['warning']}")


def main(arguments: list[str] | None = None) -> int:
    arguments = _normalize_args(list(sys.argv[1:] if arguments is None else arguments))
    if arguments and arguments[0] == "worker-task":
        from .request_api import main as request_main
        return request_main(arguments)
    parser = _build_parser()
    args = parser.parse_args(arguments)
    as_json = bool(args.json)

    try:
        if args.command == 'command':
            from .resource_menu import command
            _print_json(command(args.project, 'list' if args.list_options else args.action))
            return 0
        if args.command == "doctor":
            payload = run_doctor()
            _print_json(payload) if as_json else _render_doctor(payload)
            return 0 if payload["pass"] else 1

        if args.command == "status":
            payload = _status_payload(args.project)
            _print_json(payload) if as_json else _render_status(payload)
            return 0

        if args.command == "index":
            payload = rebuild_index(args.project)
            if as_json:
                _print_json(payload)
            else:
                print("INDEX: PASS")
                for key, value in payload.items():
                    print(f"{key}: {value}")
            return 0

        if args.command == "search":
            payload = search_index(
                args.project,
                args.query,
                top=args.top,
                max_chars=args.max_chars,
            )
            if as_json:
                _print_json(payload)
            else:
                print(
                    f"SEARCH: {payload['project']} | "
                    f"{len(payload['results'])} result(s) | {payload['fts_mode']}"
                )
                for result in payload["results"]:
                    print()
                    print(
                        f"{result['path']}:{result['start_line']}-"
                        f"{result['end_line']} [{result['source_type']}]"
                    )
                    print(result["snippet"])
            return 0

        if args.command == "context":
            payload = build_context(
                args.project,
                mode=args.mode,
                query=args.query,
                max_chars=args.max_chars,
            )
            if as_json:
                _print_json(payload)
            else:
                print(payload["context"])
                print()
                print(f"[context {payload['actual_chars']}/{payload['max_chars']} chars]")
            return 0

        if args.command == "checkpoint":
            path = checkpoint(
                args.project,
                summary=args.summary,
                next_step=args.next_step,
                blockers=args.blockers,
                evidence=args.evidence,
            )
            payload = {"updated": str(path)}
            _print_json(payload) if as_json else print(f"UPDATED: {path}")
            return 0

        if args.command == "handoff":
            path = update_handoff(
                args.project,
                completed=args.completed,
                result=args.result,
                evidence=args.evidence,
                remaining=args.remaining,
                next_action=args.next_action,
            )
            payload = {"updated": str(path)}
            _print_json(payload) if as_json else print(f"UPDATED: {path}")
            return 0

        if args.command == "task-add":
            path, task_id = task_add(args.project, args.text, owner=args.owner)
            payload = {"updated": str(path), "task_id": task_id}
            _print_json(payload) if as_json else print(
                f"TASK ADDED: {task_id}\nUPDATED: {path}"
            )
            return 0

        if args.command == "task-complete":
            path, count = task_complete(args.project, args.match)
            payload = {"updated": str(path), "completed": count}
            _print_json(payload) if as_json else print(
                f"TASKS COMPLETED: {count}\nUPDATED: {path}"
            )
            return 0 if count else 1

        if args.command == "decision-add":
            path = decision_add(
                args.project,
                decision=args.decision,
                reason=args.reason,
                consequences=args.consequences,
            )
            payload = {"updated": str(path)}
            _print_json(payload) if as_json else print(f"UPDATED: {path}")
            return 0

        if args.command == "meeting-ingest":
            text = _read_input(args.text, args.file)
            path = meeting_ingest(
                args.project,
                text=text,
                meeting_id=args.meeting_id,
                source=args.source,
            )
            payload = {"stored": str(path), "auto_indexed": False}
            _print_json(payload) if as_json else print(
                f"STORED: {path}\nAUTO-INDEXED: false"
            )
            return 0

        if args.command == "meeting-state":
            text = _read_input(args.text, args.file)
            path = meeting_state_update(args.project, text)
            payload = {"updated": str(path)}
            _print_json(payload) if as_json else print(f"UPDATED: {path}")
            return 0

        if args.command == "meeting-packet":
            text = _read_input(args.current_chunk, args.file)
            payload = meeting_packet(
                args.project,
                current_chunk=text,
                question=args.question,
                max_chars=args.max_chars,
            )
            if as_json:
                _print_json(payload)
            else:
                print(payload["packet"])
                print()
                print(f"[packet {payload['actual_chars']}/{payload['max_chars']} chars]")
            return 0

        if args.command == "route":
            payload = select_route(
                args.project,
                args.mode,
                complexity=args.complexity,
                task=args.task,
                action=args.action,
            )
            _print_json(payload) if as_json else _render_route(payload)
            return 0

        if args.command == "packet":
            packet, _ = _create_packet_from_args(args, args.for_action)
            _print_json(packet.to_dict()) if as_json else print(packet.packet_path)
            return 0

        if args.command == "dry-run":
            packet, _ = _create_packet_from_args(args, args.action)
            spec = build_command_spec(packet, action=args.action)
            payload: dict[str, Any] = {
                "strategy": "single",
                "packet": packet.to_dict(),
                "command": spec.to_dict(),
                "executed": False,
            }
            if _should_two_stage(packet, args.strategy) and args.action == "launch":
                task, _ = _packet_inputs(args)
                planner = create_task_packet(
                    args.project,
                    mode="plan",
                    action="ask",
                    task=_plan_task(task),
                    complexity="complex",
                    max_chars=min(args.max_chars or 12000, 12000),
                    approval_mode="normal",
                )
                planner_spec = build_command_spec(planner, action="ask")
                payload = {
                    "strategy": "two-stage",
                    "planner_packet": planner.to_dict(),
                    "planner_command": planner_spec.to_dict(),
                    "executor_packet": packet.to_dict(),
                    "executor_command": spec.to_dict(),
                    "note": "Planner output will be injected into a newly generated executor packet at runtime.",
                    "executed": False,
                }
            if as_json:
                _print_json(payload)
            else:
                print(f"STRATEGY: {payload['strategy']}")
                if payload["strategy"] == "two-stage":
                    print(f"PLANNER: {payload['planner_command']['display_command']}")
                    print(f"EXECUTOR: {payload['executor_command']['display_command']}")
                else:
                    print(f"COMMAND: {payload['command']['display_command']}")
                print("EXECUTED: false")
            return 0

        if args.command == "do":
            return _run_managed_do(args, as_json=as_json)

        if args.command == "delegate":
            return _run_managed_do(args, as_json=as_json, headless_worker=True)

        if args.command in {"ask", "launch"}:
            action = args.command
            packet, transcript = _create_packet_from_args(args, action)
            task, _ = _packet_inputs(args)
            if action == "launch" and _should_two_stage(packet, args.strategy):
                payload = _run_two_stage(
                    args,
                    original_packet=packet,
                    original_task=task,
                    transcript=transcript,
                )
                exit_code = int(payload["executor_result"]["exit_code"])
                if as_json:
                    _print_json(payload)
                else:
                    print("STRATEGY: two-stage")
                    print(f"PLANNER RESULT: {payload['planner_result']['result_dir']}")
                    print(f"EXECUTOR RESULT: {payload['executor_result']['result_dir']}")
                    outbox = payload["executor_result"].get("outbox")
                    if outbox:
                        print(f"OUTBOX: {outbox.get('status')}")
                return exit_code

            result = execute_packet(
                packet,
                action=action,
                **_execution_kwargs(args, transcript),
            )
            if as_json:
                _print_json(result.to_dict())
            else:
                if result.final_text:
                    print(result.final_text)
                print()
                print(f"AGENT: {result.agent}")
                print(f"EXIT CODE: {result.exit_code}")
                print(f"RESULTS: {result.result_dir}")
                if result.outbox:
                    print(f"OUTBOX: {result.outbox.get('status')}")
                if result.meeting_state_path:
                    print(f"MEETING STATE: {result.meeting_state_path}")
            return result.exit_code

        if args.command == "launch-enable":
            payload = launch_config_set(True, args.confirm)
            _print_json(payload) if as_json else print("AI EXECUTION: ENABLED")
            return 0

        if args.command == "launch-disable":
            payload = launch_config_set(False)
            _print_json(payload) if as_json else print("AI EXECUTION: DISABLED")
            return 0

        if args.command == "browser-status":
            payload = browser_status(args.project)
            if as_json:
                _print_json(payload)
            else:
                print(f"PROJECT: {payload['project']}")
                print(f"BROWSER: {payload['browser']}")
                print(f"SESSION: {payload['session']}")
                print(f"PROFILE: {payload['profile']}")
                print(f"PROJECT ENABLED: {payload['project_enabled']}")
                print(f"ALLOWED: {payload['allowed']}")
                print(f"SESSION OPEN: {payload['session_open']}")
                print(f"READ-ONLY EXECUTION: {payload['execution_enabled']}")
                print(f"WRITE ACTIONS: {payload['write_actions_enabled']}")
                if payload.get("error"):
                    print(f"ERROR: {payload['error']}")
            return 0

        if args.command == "browser-enable":
            payload = browser_set_enabled(True, args.confirm)
            _print_json(payload) if as_json else print(
                "BROWSER READ-ONLY EXECUTION: ENABLED\n"
                "BROWSER WRITE ACTIONS: DISABLED"
            )
            return 0

        if args.command == "browser-disable":
            payload = browser_set_enabled(False)
            _print_json(payload) if as_json else print("BROWSER EXECUTION: DISABLED")
            return 0

        if args.command == "browser-open":
            payload = browser_open(args.project)
            _print_json(payload) if as_json else print(
                f"BROWSER OPEN: {payload['project']} | "
                f"{payload['browser']} | {payload['session']}"
            )
            return 0

        if args.command == "browser-close":
            payload = browser_close(args.project)
            _print_json(payload) if as_json else print(
                f"BROWSER CLOSED: {payload['project']} | {payload['session']}"
            )
            return 0

        if args.command == "browser-tabs":
            payload = browser_tabs(args.project, max_chars=args.max_chars)
            _print_json(payload) if as_json else print(payload["tabs"])
            return 0

        if args.command == "browser-snapshot":
            payload = browser_snapshot(args.project, max_chars=args.max_chars)
            _print_json(payload) if as_json else print(payload["snapshot"])
            return 0

        if args.command == "browser-find":
            payload = browser_find(
                args.project,
                args.text,
                max_chars=args.max_chars,
            )
            _print_json(payload) if as_json else print(payload["result"])
            return 0

        if args.command == "browser-interactive-enable":
            payload = browser_set_interactive(args.project, True, args.confirm)
            _print_json(payload) if as_json else print(
                f"BROWSER INTERACTIVE: ENABLED | {payload['project']}"
            )
            return 0

        if args.command == "browser-interactive-disable":
            payload = browser_set_interactive(args.project, False)
            _print_json(payload) if as_json else print(
                f"BROWSER INTERACTIVE: DISABLED | {payload['project']}"
            )
            return 0

        if args.command == "browser-write-enable":
            payload = browser_set_write(args.project, True, args.confirm)
            _print_json(payload) if as_json else print(
                f"BROWSER WRITE STAGING: ENABLED | {payload['project']}"
            )
            return 0

        if args.command == "browser-write-disable":
            payload = browser_set_write(args.project, False)
            _print_json(payload) if as_json else print(
                f"BROWSER WRITE STAGING: DISABLED | {payload['project']}"
            )
            return 0

        if args.command == "browser-act":
            payload = browser_action(
                args.project,
                action=args.action,
                target=args.target,
                value=args.value,
                url=args.url,
                tab=args.tab,
                max_chars=args.max_chars,
            )
            if as_json:
                _print_json(payload)
            else:
                print(payload["result"])
                if payload.get("target_context"):
                    print()
                    print(f"TARGET: {payload['target_context']}")
                print(f"ACTION: {payload['action']}")
                print(f"APPROVAL USED: {str(payload['approval_used']).lower()}")
            return 0

        if args.command == "browser-approve":
            payload = browser_approve(
                args.project,
                action=args.action,
                target=args.target,
                confirmation=args.confirm,
                minutes=args.minutes,
            )
            _print_json(payload) if as_json else print(
                f"BROWSER HIGH-IMPACT APPROVAL: ACTIVE | "
                f"{payload['action']} | {payload['target']} | expires {payload['expires_at']}"
            )
            return 0

        if args.command == "browser-approval-status":
            payload = browser_approval_status(args.project)
            _print_json(payload) if as_json else print(
                json.dumps(payload, indent=2, ensure_ascii=False)
            )
            return 0

        if args.command == "outbox-consume":
            payload = consume_outbox(
                args.project,
                packet_id=args.packet_id,
                outbox_path=args.path,
            )
            _print_json(payload) if as_json else print(f"OUTBOX: {payload['status']}")
            return 0

        if args.command == "usage-show":
            payload = usage_show()
            _print_json(payload)
            return 0

        if args.command == "usage-refresh":
            payload = refresh_usage(force=True)
            _print_json(payload)
            return 0

        if args.command == "resource-status":
            payload = resource_status(refresh=False)
            _print_json(payload)
            return 0

        if args.command == "usage-set":
            if args.remaining_percent is None and args.status is None:
                raise ConfigError("Provide -RemainingPercent, -Status, or both")
            payload = usage_set(
                args.pool,
                remaining_percent=args.remaining_percent,
                status=args.status,
            )
            _print_json(payload)
            return 0

        if args.command == "project-enable":
            payload = _validate_enable(args.project)
            _print_json(payload) if as_json else print(
                f"PROJECT ENABLED: {payload['project']}"
            )
            return 0

        if args.command == "project-disable":
            project_id = normalize_project(args.project)
            set_project_enabled(project_id, False)
            payload = {"project": project_id, "enabled": False}
            _print_json(payload) if as_json else print(
                f"PROJECT DISABLED: {project_id}"
            )
            return 0

        if args.command == "test":
            tests = control_root() / "tests"
            command = [
                sys.executable,
                "-m",
                "unittest",
                "discover",
                "-s",
                str(tests),
                "-p",
                "test_*.py",
                "-v",
            ]
            completed = subprocess.run(command, check=False)
            return completed.returncode

        parser.error(f"Unhandled command: {args.command}")
        return 2
    except (ConfigError, ProjectLockError, OSError, ValueError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
