"""Read-only GitLab entitlement and credit observations; never invent a balance."""
from __future__ import annotations

import json
import math
import subprocess
from datetime import datetime, timezone
from decimal import Decimal


def _api(*args: str) -> dict:
    result = subprocess.run(
        ["glab", "api", *args, "--hostname", "gitlab.com"],
        capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=3,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    if result.returncode:
        raise RuntimeError("GitLab API request failed")
    payload = json.loads(result.stdout)
    if not isinstance(payload, dict) or payload.get("errors"):
        raise RuntimeError("GitLab API response unavailable")
    return payload


def _graphql(query: str) -> dict:
    data = _api("graphql", "-f", "query=" + query).get("data")
    if not isinstance(data, dict):
        raise RuntimeError("GitLab API response unavailable")
    return data


def _object(value: object) -> dict:
    return value if isinstance(value, dict) else {}


def _credit_number(value: object) -> int | float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        return value if math.isfinite(value) and value >= 0 else None
    except OverflowError:
        return None


def _current_user_usage(connection: object, username: str) -> dict:
    nodes = _object(connection).get("nodes")
    if not isinstance(nodes, list):
        return {}
    matches = [row for row in nodes if isinstance(row, dict) and row.get("username") == username]
    return _object(matches[0].get("usage")) if len(matches) == 1 else {}


def collect_gitlab() -> dict:
    """Return fresh default-namespace facts without changing account or local state."""
    observed = datetime.now(timezone.utc).isoformat()
    record = {"observed_at": observed, "status": "unavailable", "available": False,
              "source": "GitLab namespaces API + GraphQL default namespace and credits"}
    try:
        user = _object(_graphql("query { currentUser { username duoChatAvailable "
                        "userPreferences { duoDefaultNamespace { id fullPath } } } }").get("currentUser"))
        namespace = _object(_object(user.get("userPreferences")).get("duoDefaultNamespace"))
        namespace_id = str(namespace.get("id", "")).rsplit("/", 1)[-1]
        namespace_path = namespace.get("fullPath")
        username = user.get("username")
        if not namespace_id.isdigit() or not isinstance(namespace_path, str) or not namespace_path or not isinstance(username, str) or not username:
            record["reason"] = "No default GitLab Duo namespace"
            return record
        metadata = _api("namespaces/" + namespace_id)
        plan = metadata.get("plan")
        is_trial = metadata.get("trial") is True and plan == "ultimate_trial"
        trial_query = ("trialUsage(namespacePath:" + json.dumps(namespace_path) + ") { "
                       "activeTrial { startDate endDate } usersUsage { users(first:100) { "
                       "nodes { username usage { totalCredits creditsUsed } } "
                       "pageInfo { hasNextPage endCursor } } } } ") if is_trial else ""
        data = _graphql(
            "query { gitlabCreditsAvailable(namespaceId:" + json.dumps("gid://gitlab/Namespace/" + namespace_id) + ") "
            + trial_query +
            "subscriptionUsage(namespacePath:" + json.dumps(namespace_path) + ") { enabled creditsUsed "
            "startDate endDate overageTermsAccepted paidTierTrial { isActive } "
            "monthlyCommitment { totalCredits creditsUsed } monthlyWaiver { totalCredits creditsUsed } "
            "usersUsage { users(username:" + json.dumps(username) + ") "
            "{ nodes { username usage { creditsUsed paidTierTrialCreditsUsed } } } } } }")
        credits_available = data.get("gitlabCreditsAvailable")
        credits_available = credits_available if isinstance(credits_available, bool) else None
        subscription = _object(data.get("subscriptionUsage"))
        enabled = subscription.get("enabled") is True
        usage = _current_user_usage(_object(subscription.get("usersUsage")).get("users"), username)
        quota = {
            "kind": "trial" if is_trial else "monthly_credits", "plan": plan,
            "namespace": namespace_path, "namespace_id": namespace_id,
            "expires_on": metadata.get("trial_ends_on") if is_trial else None,
            "expires_at": metadata.get("trial_ends_on") if is_trial else subscription.get("endDate"),
            "credits_available": credits_available, "telemetry_enabled": enabled and not is_trial,
            "subscription_telemetry_enabled": enabled,
            "credits_used": _credit_number(usage.get("creditsUsed")) if enabled and not is_trial else None,
            "credits_remaining": None, "credits_total": None,
            "windows_5h": "not_applicable", "weekly": "not_applicable",
            "overage_terms_accepted": subscription.get("overageTermsAccepted"),
            "monthly_commitment": subscription.get("monthlyCommitment"),
            "monthly_waiver": subscription.get("monthlyWaiver"),
            "period_start": subscription.get("startDate"), "period_end": subscription.get("endDate"),
        }
        if is_trial:
            quota["documented_allocation_credits"] = 24
            quota["allocation_source"] = "https://docs.gitlab.com/subscriptions/free_trials/"
            trial = _object(data.get("trialUsage"))
            active_trial = _object(trial.get("activeTrial"))
            connection = _object(_object(trial.get("usersUsage")).get("users"))
            trial_usage = _current_user_usage(connection, username)
            total = _credit_number(trial_usage.get("totalCredits"))
            used = _credit_number(trial_usage.get("creditsUsed"))
            quota["trial_page_has_next"] = _object(connection.get("pageInfo")).get("hasNextPage") is True
            # Trial counters have their own endpoint; subscription enabled=false
            # does not invalidate them. Neither a plan nor documented 24 is a balance.
            if active_trial and total is not None and used is not None:
                remaining = float(max(Decimal(0), Decimal(str(total)) - Decimal(str(used))))
                quota.update(credits_total=total, credits_used=used, credits_remaining=remaining,
                             telemetry_enabled=True, telemetry_source="trialUsage", usage_scope="current_user",
                             period_start=active_trial.get("startDate"), period_end=active_trial.get("endDate"))
                if active_trial.get("endDate"):
                    quota["expires_at"] = active_trial["endDate"]
        # A zero observed allowance must not silently switch to paid overage.
        available = credits_available is True and user.get("duoChatAvailable") is True and quota["credits_remaining"] != 0
        record.update(available=available, quota=quota,
                      status="trial_access_confirmed" if available and is_trial else ("access_confirmed" if available else "blocked"),
                      quota_kind=quota["kind"], namespace=namespace_path,
                      credits_available=credits_available, plan=plan,
                      telemetry_detail="GitLab trial credit telemetry for current user" if quota.get("telemetry_source") == "trialUsage"
                      else ("Balance not exposed by GitLab" if not quota["telemetry_enabled"] else "GitLab credit telemetry enabled"))
    except (OSError, ValueError, subprocess.SubprocessError, RuntimeError):
        record["reason"] = "GitLab read-only entitlement refresh failed"
    return record


if __name__ == "__main__":
    print(json.dumps(collect_gitlab(), ensure_ascii=True))
