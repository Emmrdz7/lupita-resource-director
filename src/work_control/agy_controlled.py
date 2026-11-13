"""Local acceptance evidence for the isolated AGY ACP/owned-MCP adapter.

An enabled profile is not execution authority. A deployment must bind the tested
binary, adapter revision, exact model catalogue and independently saved acceptance
receipt. No native CLI fallback, credential copy, retry or account rotation lives
here. Suspension and workflow checks remain separate mandatory gates.
"""
from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path
import re

from .config import ConfigError
from .guard_state import shared_root

ADAPTER = "acp-owned-mcp-v1"
MODEL_PREFIXES = ("gemini-", "claude-", "gpt-oss-")
REQUIRED_CHECKS = (
    "isolated_customizations", "native_tools_disabled", "owned_tool_success",
    "unknown_permission_denied", "failed_tool_stops_followups",
    "restart_no_replay", "context_preserved",
)


def _digest(path: Path) -> str:
    value = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            value.update(block)
    return value.hexdigest()


def _file(value, digest, *, limit=None) -> Path:
    if not isinstance(value, str) or not isinstance(digest, str) or not re.fullmatch(r"[a-f0-9]{64}", digest):
        raise ValueError("Invalid acceptance reference")
    path = Path(value)
    if (not path.is_absolute() or path.is_symlink() or path.resolve() != path.absolute()
            or not path.is_file() or (limit is not None and path.stat().st_size > limit)):
        raise ValueError("Acceptance file unavailable or redirected")
    if _digest(path) != digest:
        raise ValueError("Tested adapter/binary/evidence changed")
    return path


def _utc_now():
    return datetime.now(timezone.utc)


def _eligible_models(models, data, proof):
    """Apply hash-bound retirement dates without changing the session contract.

    Existing Gemini-only certificates did not carry dates. A certificate for
    third-party models must explicitly bind even an empty retirement policy;
    GPT-OSS additionally requires its provider-announced date. Dates are part
    of both certificate and hashed proof, never inferred from a model reply.
    """
    if "model_not_after" not in data and "model_not_after" not in proof:
        if all(model.startswith("gemini-") for model in models):
            return list(models)
        raise ValueError("Third-party acceptance lacks a bound retirement policy")
    deadlines = data.get("model_not_after")
    if (not isinstance(deadlines, dict) or "model_not_after" not in proof
            or deadlines != proof["model_not_after"]
            or any(model not in models for model in deadlines)):
        raise ValueError("Model retirement policy differs from acceptance")
    if any(model.startswith("gpt-oss-") and model not in deadlines for model in models):
        raise ValueError("GPT-OSS acceptance requires a retirement date")
    parsed = {}
    for model, value in deadlines.items():
        if not isinstance(value, str) or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z", value):
            raise ValueError("Model retirement date must be explicit canonical UTC")
        parsed[model] = datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    now = _utc_now()
    return [model for model in models if model not in parsed or now < parsed[model]]


def require_adapter_ready(selected=None, *, root=None) -> dict:
    """Verify sealed acceptance, without contacting a provider or changing state."""
    try:
        path = shared_root(root) / "config/agy-controlled.json"
        if path.is_symlink() or path.resolve() != path.absolute() or path.stat().st_size > 131072:
            raise ValueError("Invalid adapter configuration")
        data = json.loads(path.read_text(encoding="utf-8-sig"))
        if data.get("schema") != 1 or data.get("adapter") != ADAPTER:
            raise ValueError("No accepted controlled adapter")
        _file(data.get("runtime_path"), data.get("runtime_sha256"))
        adapter_path = _file(data.get("adapter_path"), data.get("adapter_sha256"), limit=1048576)
        receipt_path = _file(data.get("acceptance_path"), data.get("acceptance_sha256"), limit=131072)
        proof = json.loads(receipt_path.read_text(encoding="utf-8-sig"))
        from .codex_accounts import normalized_email
        email = normalized_email(data.get("account_email"))
        if email is None or normalized_email(proof.get("account_email")) != email:
            raise ValueError("Provider account lacks acceptance binding")
        if (proof.get("adapter") != ADAPTER or proof.get("runtime_sha256") != data["runtime_sha256"]
                or proof.get("adapter_sha256") != data["adapter_sha256"]
                or any(proof.get("checks", {}).get(key) is not True for key in REQUIRED_CHECKS)):
            raise ValueError("Controlled adapter acceptance incomplete")
        models = data.get("models")
        if (not isinstance(models, list) or not models or len(models) != len(set(models))
                or not all(isinstance(model, str) and model.startswith(MODEL_PREFIXES)
                           and re.fullmatch(r"[a-zA-Z0-9_.-]{1,150}", model) for model in models)
                or not set(models).issubset(set(proof.get("eligible_models", [])))):
            raise ValueError("Model catalogue lacks acceptance evidence")
        eligible = _eligible_models(models, data, proof)
        if selected is not None:
            expected_pool = "antigravity_gemini" if str(selected.get("model", "")).startswith("gemini-") else "antigravity_claude_gpt"
            if (selected.get("agent") != "agy" or selected.get("model") not in eligible
                    or selected.get("pool") != expected_pool):
                raise ValueError("Selected model/pool has no controlled route")
        # Keep models immutable for an already-open ACP isolation manifest.
        # Eligibility can expire independently; every selected dispatch rechecks.
        return dict(data, adapter_path=str(adapter_path), account_email=email, eligible_models=eligible)
    except (OSError, ValueError, TypeError, KeyError, AttributeError) as exc:
        raise ConfigError("El adaptador AGY controlado no está certificado para esta instalación/modelo; no se envió ninguna tarea. " + str(exc)) from exc


def available(root=None) -> bool:
    try:
        require_adapter_ready(root=root)
        return True
    except ConfigError:
        return False
