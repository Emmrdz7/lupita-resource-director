from __future__ import annotations

import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .config import ConfigError, control_root, load_json


VALID_APPROVAL_MODES = {"normal", "full"}
COMMUNICATION_POLICY = "preview-only"

_FULL_PATTERNS = (
    r"\bdale\s+full\b",
    r"\bfull\s+autonomy\b",
    r"\bgo\s+full\b",
    r"\bfull\s+permission\b",
    r"\bfull\s+permissions\b",
    r"\bdo\s+everything\s+without\s+asking\b",
    r"\bno\s+me\s+preguntes\b",
    r"\bsin\s+preguntar(?:me)?\b",
)

_COMMUNICATION_HOST_PATTERN = re.compile(
    r"(^|\.)("
    r"slack\.com|"
    r"teams\.cloud\.microsoft|teams\.microsoft\.com|"
    r"outlook\.cloud\.microsoft|outlook\.office\.com|outlook\.live\.com|"
    r"mail\.google\.com|gmail\.com"
    r")$",
    re.IGNORECASE,
)

_COMMUNICATION_COMMIT_PATTERN = re.compile(
    r"\b(send|send now|send message|post|post message|publish message)\b",
    re.IGNORECASE,
)


def policy_path() -> Path:
    from .runtime_paths import read_config_path
    return read_config_path("policy.json")


def load_policy() -> dict[str, Any]:
    path = policy_path()
    if not path.exists():
        return {
            "version": 1,
            "default_approval_mode": "normal",
            "communications": {"policy": COMMUNICATION_POLICY},
            "usage_stale_after_hours": 8,
        }
    return load_json(path)


def normalize_approval_mode(value: str | None) -> str:
    mode = str(value or "normal").strip().lower()
    if mode not in VALID_APPROVAL_MODES:
        raise ConfigError(
            f"Invalid approval mode '{mode}'. Allowed: {', '.join(sorted(VALID_APPROVAL_MODES))}"
        )
    return mode


def infer_approval_mode(task: str, *, explicit_full: bool = False) -> str:
    if explicit_full:
        return "full"
    text = task.replace("\x00", " ").strip()
    if any(re.search(pattern, text, re.IGNORECASE) for pattern in _FULL_PATTERNS):
        return "full"
    return normalize_approval_mode(load_policy().get("default_approval_mode", "normal"))


def communication_policy() -> str:
    policy = load_policy().get("communications", {})
    if isinstance(policy, dict):
        value = str(policy.get("policy") or COMMUNICATION_POLICY).strip().lower()
        return value or COMMUNICATION_POLICY
    return COMMUNICATION_POLICY


def usage_stale_after_hours() -> float:
    raw = load_policy().get("usage_stale_after_hours", 8)
    try:
        value = float(raw)
    except (TypeError, ValueError):
        value = 8.0
    return max(1.0, min(value, 168.0))


def parse_timestamp(value: Any) -> datetime | None:
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=datetime.now().astimezone().tzinfo)
    return parsed.astimezone(timezone.utc)


def usage_age_hours(updated_at: Any, *, now: datetime | None = None) -> float | None:
    parsed = parse_timestamp(updated_at)
    if parsed is None:
        return None
    current = now or datetime.now(timezone.utc)
    if current.tzinfo is None:
        current = current.replace(tzinfo=timezone.utc)
    seconds = max(0.0, (current.astimezone(timezone.utc) - parsed).total_seconds())
    return seconds / 3600.0


def usage_effective_status(record: dict[str, Any], *, now: datetime | None = None) -> tuple[str, bool, float | None]:
    raw = str(record.get("status", "unknown")).strip().lower()
    if raw not in {"green", "yellow", "red", "blocked", "unknown"}:
        raw = "unknown"

    age = usage_age_hours(record.get("updated_at"), now=now)
    stale = age is not None and age > usage_stale_after_hours()

    # Never upgrade a known danger state merely because it is stale.
    if raw in {"red", "blocked"}:
        return raw, stale, age
    if stale:
        return "unknown", True, age
    return raw, False, age


def is_communication_host(hostname: str | None) -> bool:
    if not hostname:
        return False
    return _COMMUNICATION_HOST_PATTERN.search(hostname.strip().lower()) is not None


def communication_commit_text(text: str) -> bool:
    return _COMMUNICATION_COMMIT_PATTERN.search(text or "") is not None


def approval_guardrails(approval_mode: str) -> list[str]:
    mode = normalize_approval_mode(approval_mode)
    always = [
        "COMMUNICATIONS ARE PREVIEW-ONLY: you may draft or fill a Teams, Slack, or email message and leave it visible, but never Send/Post/Publish it. The user always performs the final communication action manually.",
        "Never enter or expose passwords, MFA codes, tokens, cookies, API keys, secrets, or private keys.",
    ]
    if mode == "full":
        return always + [
            "FULL TASK AUTHORIZATION: the user explicitly authorizes non-communication external mutations that are necessary to complete this task. You may proceed without asking again, but you must still use the local work.ps1 guardrails and stay within the task scope.",
            "Full authorization never overrides the preview-only communications rule, secret protections, project isolation, or browser storage restrictions.",
        ]
    return always + [
        "NORMAL TASK AUTHORIZATION: local files, code, terminal work, tests, analysis, and safe browser navigation are autonomous.",
        "Before committing an external mutation such as ServiceNow Save/Update/Delete/Submit, a BigQuery write, deployment, remote push/merge, destructive API call, or similar irreversible/business-impacting action, stop and ask the user for approval.",
        "In NORMAL mode you must never self-approve a protected action or call browser-approve on the user's behalf.",
    ]
