"""Explicit acceptance phases; prepare is offline and never contacts a provider.

Each output folder owns one immutable UUID per requested mode. Live phases need
--allow-live; collect never sends, and confirm-plan requires the observed hash.
No existing job, uncertain request, provider owner or enrollment is overwritten.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import sys
from uuid import uuid4

SOURCE = Path(__file__).resolve().parents[1] / "src/bridges/web_chat"
MODES = ("pro", "deep-research")
OBJECTIVES = {
    "pro": "Synthetic mode acceptance: briefly explain the difference between a checksum and a digital signature. Do not browse, use tools, execute code, access files or accounts, send messages, or take external actions. Return only the explanatory text.",
    "deep-research": "Synthetic research acceptance: using only public official RFC Editor and NIST web pages, compare checksums for detecting accidental data corruption with digital signatures. Produce a short sourced report with exact URLs, dates and limitations. No private sources, accounts, downloads, communications, purchases or external changes.",
}


def read(path):
    return json.loads(Path(path).read_text(encoding="utf-8-sig"))


def write_once(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("x", encoding="utf-8") as handle:
        json.dump(value, handle, ensure_ascii=False, indent=2)
        handle.write("\n")


def prepare(config_path, output, mode):
    if mode not in MODES:
        raise ValueError("Unsupported acceptance mode")
    config_path, output = Path(config_path).resolve(), Path(output).resolve()
    config = read(config_path)
    projects = config.get("allowed_projects")
    if config.get("transport") != "chrome-devtools-mcp" or not isinstance(projects, list) or len(projects) != 1:
        raise ValueError("An explicitly enrolled single-project native client is required")
    project = projects[0]
    binding = config["research"]["project_bindings"][project]
    target = config["advisors"]["chatgpt-personal"]
    identity = str(uuid4())
    sys.path.insert(0, str(SOURCE))
    from research_context import build_dossier
    dossier = build_dossier(project=project, project_root=binding["project_root"],
        memory_namespace=binding["memory_namespace"], request_id=identity, objective=OBJECTIVES[mode], sources=[],
        constraints=["Synthetic public acceptance only. No project source files or private context.",
                     "Use only the expressly requested mode; never silently substitute another mode."],
        created_utc=datetime.now(timezone.utc).isoformat(),
        destination={"provider":"chatgpt", "account_route":"chatgpt-personal", "workspace":target["workspace_name"]},
        authorization={"authorized":True, "basis":"current_user_request",
                       "reference":"Explicit request to finish native Pro and Deep Research bridge acceptance."},
        confidentiality="public")
    packet = {"advisor":"chatgpt-personal", "requested_mode":mode, "dossier":dossier,
              "timeout_seconds":180, "deep_think":False}
    record = {"id":identity, "mode":mode, "config_path":str(config_path),
              "config_sha256":hashlib.sha256(config_path.read_bytes()).hexdigest(), "packet":packet}
    path = output / (mode + "-job.json")
    write_once(path, record)
    return {"id":identity, "mode":mode, "packet_record":str(path), "provider_calls":0}


def phase(config_path, output, mode, action, *, allow_live=False, plan_sha256=None):
    if action not in {"submit", "get", "send", "commit", "collect", "confirm-plan", "archive"}:
        raise ValueError("Unsupported phase")
    if action in {"send", "commit", "collect", "confirm-plan"} and not allow_live:
        raise ValueError("This explicit browser phase requires --allow-live")
    output = Path(output).resolve()
    record = read(output / (mode + "-job.json"))
    if Path(config_path).resolve() != Path(record["config_path"]) or record["mode"] != mode:
        raise ValueError("Config path or mode changed; existing UUID preserved")
    sys.path.insert(0, str(SOURCE))
    from research_broker import ResearchBroker
    broker = ResearchBroker(output / "runtime", Path(config_path).resolve())
    identity = record["id"]
    if action == "submit":
        result = broker.submit(record["packet"])
    elif action == "get":
        result = broker.get(identity, include_report=True)
    elif action == "commit":
        existing = broker.get(identity)
        if existing.get("status") != "prepared":
            raise ValueError("Only the existing prepared UUID may be committed; never retry an uncertain send")
        result = broker.commit(identity, existing["pending_action"]["preparation_sha256"])
    elif action == "confirm-plan":
        existing = broker.get(identity)
        expected = existing.get("pending_action", {}).get("plan_sha256")
        if not plan_sha256 or expected != plan_sha256:
            raise ValueError("Review the existing complete plan and pass its exact --plan-sha256")
        result = broker.confirm_plan(identity, plan_sha256)
    else:
        result = getattr(broker, action)(identity)
    path = output / (mode + "-" + action + "-" + str(uuid4()) + ".json")
    write_once(path, result)
    return {"id":identity, "mode":mode, "status":result.get("status"), "reason":result.get("reason"),
            "record":str(path), "pending_action":result.get("pending_action"), "evidence":result.get("evidence")}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--mode", required=True, choices=MODES)
    parser.add_argument("--allow-live", action="store_true")
    parser.add_argument("--plan-sha256")
    parser.add_argument("action", choices=("prepare", "submit", "get", "send", "commit", "collect", "confirm-plan", "archive"))
    args = parser.parse_args(argv)
    result = prepare(args.config,args.output,args.mode) if args.action == "prepare" else phase(
        args.config,args.output,args.mode,args.action,allow_live=args.allow_live,plan_sha256=args.plan_sha256)
    print(json.dumps(result, ensure_ascii=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
