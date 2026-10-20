"""Secret-free local bridge counters and separately observed web allowances.

Reads only SQL projections of job metadata, never prompt/answer text. It never
contacts a browser, network endpoint, account file, or Codex credential store.
"""
from __future__ import annotations
from datetime import datetime, timezone
from contextlib import closing
import json
import math
import re
from pathlib import Path
import sqlite3
import sys
import unicodedata

SOURCES = {
    "chatgpt_personal": "chatgpt-personal",
    "chatgpt_enterprise_standard": "chatgpt-enterprise-standard",
    "chatgpt_enterprise_premium": "chatgpt-enterprise-premium",
    "deepseek": "deepseek",
}
PROJECTS = {"personal", "station", "rpminc", "therealreal"}
PROJECT_ID = re.compile(r"[a-z][a-z0-9]*(?:-[a-z0-9]+)*\Z", re.ASCII)
EXCLUDED_IDS = {"trr", "therealreal", "con", "prn", "aux", "nul",
                *("com"+str(i) for i in range(1, 10)), *("lpt"+str(i) for i in range(1, 10))}


def valid_project_id(value):
    return (isinstance(value, str) and len(value) <= 48 and PROJECT_ID.fullmatch(value) is not None
            and value not in EXCLUDED_IDS)


ACTIVE_STATUSES = {"ready", "disponible", "available", "asignado", "assigned", "operativo", "verified"}
SIMPLE_EMAIL = re.compile(r"[a-z0-9][a-z0-9._%+\-]{0,63}@[a-z0-9](?:[a-z0-9\-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9\-]{0,61}[a-z0-9])?)+", re.ASCII)


def timestamp(value):
    if (not isinstance(value, str) or len(value) > 45
            or any(unicodedata.category(c).startswith("C") for c in value)):
        return None
    try:
        moment = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return moment.timestamp() if moment.tzinfo is not None else None
    except (ValueError, TypeError, OverflowError):
        return None


def number(value):
    return float(value) if type(value) in (float, int) and math.isfinite(value) else None


def text(value, maximum=180):
    if not isinstance(value, str):
        return None
    return "".join(c for c in value if not unicodedata.category(c).startswith("C"))[:maximum]


def email(value):
    """Allow ordinary nonsecret account labels, never URLs/control escapes."""
    if (not isinstance(value, str) or len(value) > 254
            or any(unicodedata.category(c).startswith("C") for c in value)):
        return None
    value = value.strip().lower()
    return value if SIMPLE_EMAIL.fullmatch(value) else None


def is_fresh(value, now, seconds=86400):
    moment = timestamp(value)
    return moment is not None and 0 <= now - moment <= seconds


def seat_inventory(value):
    if not isinstance(value, dict):
        return None
    required = ("purchased", "assigned", "available")
    if not all(type(value.get(key)) is int and value[key] >= 0 for key in required):
        return None
    if value["purchased"] != value["assigned"] + value["available"]:
        return None
    return {key: value[key] for key in required}


def load(path):
    try:
        value = json.loads(path.read_text(encoding="utf-8-sig"))
        return value if isinstance(value, dict) else {}
    except (OSError, UnicodeError, ValueError):
        return {}


def project_counters(database, projects=None):
    counters = {project: {key: {"requests_submitted": 0, "responses_completed": 0, "requests_attempted": 0} for key in SOURCES} for project in (PROJECTS if projects is None else projects)}
    if not database.is_file():
        return counters
    # A read-only connection and explicit SQL fields exclude text and secrets.
    try:
        with closing(sqlite3.connect("file:" + database.resolve().as_posix() + "?mode=ro", uri=True, timeout=0.1)) as connection:
            rows = connection.execute("""
              SELECT json_extract(request,'$.project'), json_extract(request,'$.provider'),
                     json_extract(request,'$.advisor'), status,
                     CASE WHEN json_type(result,'$.evidence.send_verified') = 'true' THEN 1 ELSE 0 END,
                     CASE WHEN json_type(result,'$.evidence.verified') = 'true' THEN 1 ELSE 0 END
              FROM jobs
            """)
            for project, provider, advisor, status, sent, verified in rows:
                if project not in counters:
                    continue
                # Historical chatgpt jobs predate workspace routing: personal.
                advisor = advisor or ("chatgpt-personal" if provider == "chatgpt" else "deepseek" if provider == "deepseek" else "")
                key = next((key for key, value in SOURCES.items() if value == advisor), None)
                if key is None:
                    continue
                if provider != ("deepseek" if key == "deepseek" else "chatgpt"):
                    continue
                count = counters[project][key]
                count["requests_attempted"] += int(status != "queued")
                completed = status == "completed" and verified == 1
                count["responses_completed"] += int(completed)
                # Verified final answers imply the single correlated request
                # reached the provider even after read-only receipt recovery.
                count["requests_submitted"] += int(status != "queued" and (sent == 1 or completed))
    except (sqlite3.Error, OSError):
        for project in counters.values():
            for count in project.values():
                count["counter_status"] = "unavailable"
    return counters


def safe_source(observed, now, key=None):
    observed = observed if isinstance(observed, dict) else {}
    observed_at = text(observed.get("observed_at"), 45)
    moment = timestamp(observed.get("observed_at"))
    fresh = moment is not None and 0 <= now - moment <= 86400
    verified = observed.get("verified") is True and fresh
    account_email = email(observed.get("account_email"))
    # Seat inventory may be proven by a screenshot. Browser connectivity needs
    # independent authenticated UI evidence, so screenshot assignment alone
    # cannot turn a pending account into a connected identity.
    identity_proof = observed.get("identity_evidence_source", observed.get("evidence_source"))
    identity_time = observed.get("identity_observed_at", observed.get("observed_at"))
    identity_connected = (observed.get("identity_connected") is True and verified
                          and account_email is not None
                          and identity_proof == "visible_web_ui"
                          and is_fresh(identity_time, now))
    account_proof_valid = (identity_connected if "account_email" in observed or "identity_connected" in observed else True)
    active = observed.get("status") in ACTIVE_STATUSES and observed.get("enabled") is not False
    seat_valid = observed.get("seat_assigned") is True if isinstance(key, str) and key.startswith("chatgpt_enterprise_") else observed.get("seat_assigned") is not False
    quota = observed.get("quota") if isinstance(observed.get("quota"), dict) else {}
    remaining = number(quota.get("remaining_percent"))
    # A percentage requires its own explicit authenticated visible UI proof;
    # neither Codex data nor request counts are inputs to this calculation.
    proof = quota.get("evidence_source")
    quota_time = timestamp(quota.get("observed_at"))
    quota_fresh = quota_time is not None and 0 <= now - quota_time <= 900
    quota_valid = (observed.get("verified") is True and remaining is not None
                   and 0 <= remaining <= 100 and proof == "visible_web_ui"
                   and quota_fresh and fresh and active and seat_valid and account_proof_valid)
    output = {
        "status": text(observed.get("status")) or "no_verificado",
        "verified": verified,
        "observed_at": observed_at, "stale": not fresh,
        "quota": {"remaining_percent": remaining if quota_valid else None,
                  "status": "verified" if quota_valid else "not_exposed",
                  "observed_at": text(quota.get("observed_at"), 45),
                  "resets_at": text(quota.get("resets_at"), 45)},
        "seat_assigned": observed.get("seat_assigned") if type(observed.get("seat_assigned")) is bool else None,
        "shared_quota_group": text(observed.get("shared_quota_group")),
        "workspace": text(observed.get("workspace")), "plan": text(observed.get("plan")),
    }
    if account_email is not None:
        output["account_email"] = account_email
    output["identity_connected"] = identity_connected
    kind = observed.get("seat_type")
    if isinstance(kind, str) and kind.casefold() in {"standard", "premium"}:
        output["seat_type"] = kind.casefold()
    inventory = seat_inventory(observed.get("seat_inventory"))
    if verified and inventory is not None:
        output["seat_inventory"] = inventory
    mode = observed.get("chat_mode")
    if isinstance(mode, dict):
        mode_email = email(mode.get("account_email"))
        own_mode = "account_email" not in mode or (mode_email is not None and mode_email == account_email)
        if (identity_connected and own_mode and mode.get("name") == "Pro"
                and mode.get("available") is True
                and mode.get("evidence_source") in {"visible_web_ui", "user_screenshot"}
                and is_fresh(mode.get("observed_at"), now)):
            output["chat_mode"] = {"name": "Pro", "available": True,
                                   "observed_at": mode["observed_at"],
                                   "evidence_source": mode["evidence_source"]}
    # Workspace credits are supplemental and may be shared with Codex/Work.
    credits = number(observed.get("shared_extra_credits"))
    if credits is not None and credits >= 0 and fresh and observed.get("verified") is True and active and seat_valid and account_proof_valid:
        output["shared_extra_credits"] = credits
    return output


def snapshot(root, *, now=None):
    root = Path(root)
    now = datetime.now(timezone.utc).timestamp() if now is None else now
    observation = load(root / "runtime" / "web-observations.json")
    observed_sources = observation.get("sources", {})
    observed_sources = observed_sources if isinstance(observed_sources, dict) else {}
    sources = {key: safe_source(observed_sources.get(key), now, key) for key in SOURCES}
    known_projects = set(PROJECTS)
    for candidate in root.glob("*.json"):
        identity = candidate.stem
        if (valid_project_id(identity) and candidate.is_file() and not candidate.is_symlink()
                and not getattr(candidate.lstat(), "st_file_attributes", 0) & 0x400
                and load(candidate).get("allowed_projects") == [identity]):
            known_projects.add(identity)
    counters = project_counters(root / "runtime" / "jobs.sqlite", known_projects)
    projects = {}
    for project in known_projects:
        config_name = "trr.json" if project == "therealreal" else project + ".json"
        config = load(root / config_name)
        allowed = config.get("allowed_projects", [])
        registry_present = "advisors" in config
        targets = config.get("advisors", {})
        valid_registry = (isinstance(targets, dict) and bool(targets)
                          and set(targets) <= set(SOURCES.values())
                          and all(isinstance(value, dict) and type(value.get("enabled")) is bool for value in targets.values()))
        targets = targets if isinstance(targets, dict) else {}
        enabled = isinstance(allowed, list) and project in allowed
        allowed_sources = []
        for key, advisor in SOURCES.items():
            configured = targets.get(advisor)
            advisor_enabled = (valid_registry and isinstance(configured, dict) and configured.get("enabled") is True
                               if registry_present else advisor in {"chatgpt-personal", "deepseek"})
            if advisor_enabled and key.startswith("chatgpt_enterprise_"):
                assigned_at = timestamp(configured.get("seat_verified_at"))
                expected_email = email(configured.get("expected_email"))
                observed_email = sources[key].get("account_email")
                raw_observed = observed_sources.get(key)
                email_present = isinstance(raw_observed, dict) and "account_email" in raw_observed
                advisor_enabled = (configured.get("seat_status") == "assigned"
                                   and isinstance(configured.get("workspace_name"), str)
                                   and bool(configured["workspace_name"].strip())
                                   and assigned_at is not None and 0 <= now - assigned_at
                                   and expected_email is not None
                                   and (not email_present or expected_email == observed_email))
            if enabled and advisor_enabled:
                allowed_sources.append(key)
        projects[project] = {"allowed_sources": allowed_sources, "sources": counters[project]}
    enterprise = [sources[key] for key in ("chatgpt_enterprise_standard", "chatgpt_enterprise_premium")]
    distinct_members = (all(item["verified"] and item["seat_assigned"] is True
                            and item.get("account_email") for item in enterprise)
                        and enterprise[0]["account_email"] != enterprise[1]["account_email"])
    return {
        "schema": 1, "generated_at": datetime.fromtimestamp(now, timezone.utc).isoformat(timespec="seconds"),
        "sources": sources, "projects": projects,
        "web_quota_is_codex_quota": False, "independent_enterprise_seats_confirmed": False,
        "distinct_enterprise_members_confirmed": bool(distinct_members),
        "note": "Distinct assigned members do not prove independent remaining allowances or workspace credit balances. Counters are local confirmed bridge activity, not a remaining web allowance. Shared workspace credits must not be added across product views.",
    }


def main():
    root = Path(__file__).resolve().parent
    output = snapshot(root)
    path = root / "runtime" / "usage-status.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + "." + str(__import__('os').getpid()) + ".tmp")
    temporary.write_text(json.dumps(output, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    temporary.replace(path)
    if "--print" in sys.argv:
        print(json.dumps(output, ensure_ascii=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
