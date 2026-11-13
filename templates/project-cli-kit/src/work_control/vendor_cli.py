"""Local, explicit account management for optional external answer workers."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
from typing import Any

from .config import ConfigError, control_root, normalize_project, save_json


def add_parsers(sub: Any) -> None:
    for name in ("vendor-status", "vendor-connect", "vendor-verify", "vendor-budget", "vendor-qualify"):
        cmd = sub.add_parser(name)
        cmd.add_argument("--project", required=True)
        if name in {"vendor-connect", "vendor-verify", "vendor-qualify"}:
            cmd.add_argument("--provider", required=True)
        if name in {"vendor-verify", "vendor-qualify"}:
            cmd.add_argument("--model", required=True)
        if name == "vendor-budget":
            cmd.add_argument("--monthly-usd", type=float, required=True)
            cmd.add_argument("--per-call-usd", type=float, required=True)
            cmd.add_argument("--allow-api-context", action="store_true",
                help="Explicitly allow this project's bounded context to reach these providers")


def _qualify(provider: str, model: str, project: str) -> dict[str, Any]:
    from .vendor_runtime import run_request, save_model_qualification
    # A failed re-test must revoke the older qualification.
    save_model_qualification(provider, model, None)
    # Limited, independently scored probes. This grants tier 1 only; no broad
    # professional, critical or build capability follows from this small suite.
    fixtures = [
        ("Return only JSON. Sum integers 1 through 13 inclusive. Format: {\"sum\":integer}.", {"sum": 91}),
        ("Return only JSON with the exact Spanish translation of 'pending': {\"translation\":string}.", {"translation": "pendiente"}),
        ("Return only JSON. Evaluate Python len([1,2,3])*7. Format: {\"result\":integer}.", {"result": 21}),
    ]
    results = []
    proof_id = None
    for prompt, expected in fixtures:
        result = run_request({"provider_id": provider, "model": model, "project": project,
            "action": "ask", "mode": "review", "packet": {"text": prompt},
            "max_output_tokens": 512, "qualification_probe": True})
        current_proof = result.get("access_proof_id")
        if not current_proof or (proof_id is not None and proof_id != current_proof):
            raise ConfigError("Provider access changed during qualification; no tier granted")
        proof_id = current_proof
        try:
            answer = json.loads(result.get("final_text", ""))
            passed = answer == expected
        except (TypeError, ValueError):
            passed = False
        results.append(passed)
        if not passed:
            break
    if len(results) != len(fixtures) or not all(results):
        return {"provider_id": provider, "model": model, "passed": False,
            "checks": results, "quality_tier": 0, "scope": "bounded basic answers"}
    now = datetime.now(timezone.utc)
    qualification = {"suite": "bounded-answer-v1", "passed": True,
        "access_proof_id": proof_id,
        "quality_tier": 1, "observed_at": now.isoformat(),
        "expires_at": (now + timedelta(days=7)).isoformat(),
        "scope": "basic read-only answers; not a general coding-quality benchmark"}
    save_model_qualification(provider, model, qualification)
    return {"provider_id": provider, "model": model, "passed": True,
        "checks": results, "quality_tier": 1, "scope": qualification["scope"]}


def handle(args: Any) -> dict[str, Any]:
    from . import vendor_runtime as runtime
    project = normalize_project(args.project)
    if args.command == "vendor-status":
        return runtime.catalog_status(project)
    if args.command == "vendor-connect":
        # getpass belongs in the local terminal; credentials never enter chat,
        # command arguments, task packets or result receipts.
        return runtime.connect_credential(args.provider)
    if args.command == "vendor-verify":
        return runtime.validate_access(args.provider, args.model, project)
    if args.command == "vendor-qualify":
        return _qualify(args.provider, args.model, project)
    if args.command == "vendor-budget":
        result = runtime.set_budget(args.monthly_usd, args.per_call_usd)
        with runtime._shared_lock("vendor-registry"):
            registry = runtime.load_registry()
            policy = registry.setdefault("projects", {}).setdefault(project, {})
            policy["allow_external_api"] = bool(args.allow_api_context)
            policy["enabled"] = True
            save_json(control_root() / "config" / "vendor-pools.json", registry)
        return {"budget": result, "project": project,
            "allow_external_api": policy["allow_external_api"]}
    raise ConfigError("Unknown external provider command")
