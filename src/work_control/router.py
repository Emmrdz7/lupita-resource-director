from __future__ import annotations

import os
import re
import unicodedata
from datetime import datetime, timezone
from typing import Any

from .config import (
    ConfigError,
    load_launch,
    load_routing,
    load_usage,
    normalize_project,
    save_usage,
)
from .policy import usage_effective_status
from .resource_balancer import balance_candidates, load_resource_config, refresh_usage
from .jev_router import evaluate_route_advice


VALID_STATUSES = {"green", "yellow", "red", "blocked", "unknown"}
VALID_COMPLEXITIES = {"auto", "simple", "normal", "complex", "critical"}
VALID_MODES = {"auto", "meeting", "build", "plan", "review", "browser", "critical"}

_COMPLEX_PATTERNS = (
    r"\barchitecture\b",
    r"\barchitect\b",
    r"\bmigration\b",
    r"\bmigrate\b",
    r"\broot cause\b",
    r"\broot-cause\b",
    r"\bend[- ]to[- ]end\b",
    r"\bcross[- ]system\b",
    r"\bmulti[- ]step\b",
    r"\brefactor\b",
    r"\bdesign\b",
    r"\bstrategy\b",
    r"\bproduction incident\b",
    r"\bservice now\b",
    r"\bservicenow\b",
    r"\bcmdb\b",
)

_BROWSER_PATTERNS = (
    r"\b(use|open|launch|control|navigate|click|log ?in|sign ?in)\b.{0,80}\b(chrome|edge|browser|teams|slack|servicenow|bigquery|looker|outlook)\b",
    r"\b(read|search|find|check|send|message|post|update|create|edit|fill|submit|save|approve|reject)\b.{0,80}\b(teams|slack|servicenow|bigquery|looker|outlook)\b",
    r"\b(teams|slack|servicenow|bigquery|looker|outlook)\b.{0,80}\b(read|search|find|check|send|message|post|update|create|edit|fill|submit|save|approve|reject)\b",
    r"\b(chrome|edge|browser) automation\b",
    r"\bin (?:chrome|edge|the browser)\b",
)

_CRITICAL_PATTERNS = (
    r"\bcritical incident\b",
    r"\bproduction outage\b",
    r"\bdata loss\b",
    r"\bsecurity incident\b",
    r"\bsev[ -]?[01]\b",
)

_PLAN_PATTERNS = (
    r"\bplan\b",
    r"\bdesign\b",
    r"\barchitecture\b",
    r"\banaly[sz]e\b",
    r"\bstrategy\b",
    r"\bproposal\b",
)

_REVIEW_PATTERNS = (
    r"\breview\b",
    r"\baudit\b",
    r"\bvalidate\b",
    r"\bverify\b",
    r"\bcheck\b",
    r"\binspect\b",
)

_BUILD_PATTERNS = (
    r"\bimplement\b",
    r"\bfix\b",
    r"\bcreate\b",
    r"\bupdate\b",
    r"\bchange\b",
    r"\bbuild\b",
    r"\bexecute\b",
    r"\brun\b",
    r"\bdeploy\b",
    r"\bwrite\b",
)

# Accent folding below keeps ordinary Spanish commands (including attached
# pronouns such as "mejóralo") usable without turning how-to questions into
# permission to edit. Explicit --mode remains authoritative.
_SPANISH_BUILD_PATTERNS = (
    r"\b(?:arregla(?:lo|la|los|las)?|arreglar|arregles)\b",
    r"\b(?:corrige(?:lo|la|los|las)?|corregir|corrijas)\b",
    r"\b(?:implementa(?:lo|la|los|las)?|implementar|implementes)\b",
    r"\b(?:mejora(?:lo|la|los|las)?|mejorar|mejores)\b",
    r"\b(?:agrega(?:lo|la|los|las)?|agregar|agregues|anade|anadir)\b",
    r"\b(?:crea(?:lo|la|los|las)?|crear|crees)\b",
    r"\b(?:actualiza(?:lo|la|los|las)?|actualizar|actualices)\b",
    r"\b(?:modifica(?:lo|la|los|las)?|modificar|modifiques|cambia|cambiar)\b",
    r"\b(?:desarrolla(?:lo|la|los|las)?|desarrollar|desarrolles)\b",
    r"\b(?:optimiza(?:lo|la|los|las)?|optimizar|optimices|refactoriza|refactorizar)\b",
    r"\b(?:ejecuta(?:lo|la|los|las)?|ejecutar|ejecutes)\b",
)

_SPANISH_EXPLANATION_PATTERNS = (
    r"\b(?:explica(?:me)?|aclara(?:me)?|describe(?:me)?|ensename)\b",
    r"\b(?:dime|muestrame|revisa|analiza)\s+(?:como|por que|si)\b",
    r"\bayudame a entender\b",
    r"^(?:[¿\s]*)(?:como|por que)\b",
)

_SPANISH_PLAN_REQUEST_PATTERNS = (
    r"\b(?:planifica|planificar|disena|disenar)\b",
    r"\b(?:haz|crea|dame|elabora|prepara|quiero)\s+(?:un\s+)?plan\b",
)

_SPANISH_READ_ONLY_PATTERNS = (
    r"\bsolo\s+(?:revisa|audita|analiza|explica|inspecciona)\b",
    r"\bsin\s+(?:hacer\s+)?cambios\b",
    r"\bno\s+hagas\s+cambios\b",
    r"\bno\s+(?:implementes|corrijas|arregles|ejecutes|actualices|crees)\b",
    r"\b(?:sin\s+(?:modificar|editar|cambiar)|no\s+(?:modifiques|edites|cambies|toques))\s+(?:archivos|nada|el\s+codigo)\b",
)

_SPANISH_REVIEW_PATTERNS = (r"\b(?:revisa|audita|verifica|valida|inspecciona)\b",)
_SPANISH_PLAN_PATTERNS = (r"\b(?:analiza|arquitectura|estrategia|propuesta)\b",)


def _utc_now() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def status_from_remaining(remaining_percent: float | None) -> str:
    if remaining_percent is None:
        return "unknown"
    if remaining_percent >= 60:
        return "green"
    if remaining_percent >= 30:
        return "yellow"
    return "red"


def usage_show() -> dict[str, Any]:
    data = load_usage()
    pools = data.get("pools", {})
    for record in pools.values():
        if not isinstance(record, dict):
            continue
        effective, stale, age = usage_effective_status(record)
        record["effective_status"] = effective
        record["stale"] = stale
        record["age_hours"] = round(age, 2) if age is not None else None
    return data


def usage_set(
    pool: str,
    *,
    remaining_percent: float | None = None,
    status: str | None = None,
) -> dict[str, Any]:
    data = load_usage()
    pools = data.setdefault("pools", {})
    if pool not in pools:
        pools[pool] = {}

    if status is not None:
        status = status.strip().lower()
        if status not in VALID_STATUSES:
            raise ConfigError(
                f"Invalid status '{status}'. Allowed: {', '.join(sorted(VALID_STATUSES))}"
            )

    if remaining_percent is not None:
        remaining_percent = max(0.0, min(float(remaining_percent), 100.0))
        pools[pool]["remaining_percent"] = remaining_percent
        if status is None:
            status = status_from_remaining(remaining_percent)

    if status is not None:
        pools[pool]["status"] = status

    pools[pool]["updated_at"] = _utc_now()
    save_usage(data)
    return data


def _pool_status(usage: dict[str, Any], pool: str) -> str:
    record = usage.get("pools", {}).get(pool, {})
    if not isinstance(record, dict):
        return "unknown"
    status, _, _ = usage_effective_status(record)
    if status in VALID_STATUSES:
        return status
    return "unknown"


def _runtime_excluded_pools() -> set[str]:
    return {
        item.strip().lower()
        for item in os.environ.get("AI_CONTROL_EXCLUDED_POOLS", "").split(",")
        if item.strip()
    }


def _matches_any(text: str, patterns: tuple[str, ...]) -> bool:
    lowered = text.lower()
    return any(re.search(pattern, lowered, flags=re.IGNORECASE) for pattern in patterns)


def infer_complexity(task: str, requested: str = "auto") -> str:
    requested = requested.strip().lower()
    if requested not in VALID_COMPLEXITIES:
        raise ConfigError(
            f"Unknown complexity '{requested}'. Available: {', '.join(sorted(VALID_COMPLEXITIES))}"
        )
    if requested != "auto":
        return requested

    cleaned = task.strip()
    if not cleaned:
        return "normal"
    if len(cleaned) >= 1800:
        return "complex"
    pattern_hits = sum(
        1 for pattern in _COMPLEX_PATTERNS if re.search(pattern, cleaned, re.IGNORECASE)
    )
    if pattern_hits >= 2 or (pattern_hits >= 1 and len(cleaned) >= 700):
        return "complex"
    if len(cleaned) <= 240 and pattern_hits == 0:
        return "simple"
    return "normal"


def infer_mode(
    task: str,
    requested: str = "auto",
    *,
    has_transcript: bool = False,
) -> str:
    requested = requested.strip().lower()
    if requested not in VALID_MODES:
        raise ConfigError(
            f"Unknown mode '{requested}'. Available: {', '.join(sorted(VALID_MODES))}"
        )
    if requested != "auto":
        return requested
    if has_transcript:
        return "meeting"

    cleaned = task.strip()
    spanish_text = "".join(
        character
        for character in unicodedata.normalize("NFD", cleaned.lower())
        if unicodedata.category(character) != "Mn"
    )
    if _matches_any(spanish_text, _SPANISH_READ_ONLY_PATTERNS):
        if _matches_any(spanish_text, _SPANISH_PLAN_REQUEST_PATTERNS):
            return "plan"
        return "review"
    if _matches_any(spanish_text, _SPANISH_EXPLANATION_PATTERNS):
        return "review"
    if _matches_any(spanish_text, _SPANISH_PLAN_REQUEST_PATTERNS):
        return "plan"
    if _matches_any(cleaned, _CRITICAL_PATTERNS):
        return "critical"
    if _matches_any(cleaned, _BROWSER_PATTERNS):
        return "browser"
    if _matches_any(cleaned, _BUILD_PATTERNS) or _matches_any(
        spanish_text, _SPANISH_BUILD_PATTERNS
    ):
        return "build"
    if _matches_any(cleaned, _REVIEW_PATTERNS) or _matches_any(
        spanish_text, _SPANISH_REVIEW_PATTERNS
    ):
        return "review"
    if _matches_any(cleaned, _PLAN_PATTERNS) or _matches_any(
        spanish_text, _SPANISH_PLAN_PATTERNS
    ):
        return "plan"
    return "review"


def _cost_rank(cost_class: str, complexity: str, mode: str) -> int:
    value = cost_class.strip().lower()
    if mode in {"meeting", "review"}:
        order = {"economical": 0, "standard": 1, "heavy": 2, "expensive": 3}
    elif mode == "build":
        # Complex builds are planned separately. Keep the executor on the
        # effective standard profile instead of paying for a second heavy model.
        order = {"standard": 0, "economical": 1, "heavy": 2, "expensive": 3}
    elif mode in {"plan", "critical"} and complexity in {"complex", "critical"}:
        order = {"heavy": 0, "standard": 1, "economical": 2, "expensive": 3}
    elif complexity == "simple":
        order = {"economical": 0, "standard": 1, "heavy": 2, "expensive": 3}
    else:
        order = {"standard": 0, "economical": 1, "heavy": 2, "expensive": 3}
    return order.get(value, 1)


def filter_controlled_agy(routing: dict, *, refresh: bool = True) -> dict:
    """Only certified isolated AGY models are offered to Jev in every CLI.

    This never enables profiles, lifts suspensions or selects a worker. Menus
    use refresh=False, so opening /command cannot start any provider process.
    """
    rows = routing.get("profiles", {})
    if not any(isinstance(row, dict) and row.get("agent") == "agy" and row.get("enabled", True)
               for row in rows.values()):
        return routing
    from .guard_state import shared_root
    from .agy_models import load_catalog, filter_available_profiles
    root = shared_root()
    try:
        from .agy_controlled import require_adapter_ready
        certified = require_adapter_ready(root=root)
        if 'agy' in {str(name).lower() for name in (load_resource_config() or {}).get('disabled_agents', [])}:
            raise ConfigError("AGY remains disabled")
        approved = set(certified.get('eligible_models', certified['models']))
        catalog = [row for row in load_catalog(cached_only=not refresh, root=root) if row['id'] in approved]
    except (ConfigError, OSError, ImportError, ValueError, KeyError, TypeError):
        catalog = []
    result = filter_available_profiles(routing, catalog)
    for row in result.get("profiles", {}).values():
        if isinstance(row, dict) and row.get("agent") == "agy":
            # Isolated adapter owns its own agent. Historical custom personas
            # cannot silently become a different uncustomized worker.
            expected_pool = 'antigravity_gemini' if str(row.get('model', '')).startswith('gemini-') else 'antigravity_claude_gpt'
            if row.get('agy_agent') or row.get('pool') != expected_pool:
                row['enabled'] = False
            if not row.get('enabled', True):
                row['adapter_status'] = 'unavailable'
    return result


def select_route(
    project: str,
    mode: str,
    *,
    complexity: str = "normal",
    task: str = "",
    action: str | None = None,
) -> dict[str, Any]:
    project_id = normalize_project(project)
    resolved_mode = infer_mode(task, mode, has_transcript=False)
    resolved_complexity = infer_complexity(task, complexity)
    from . import jev_director
    jev_is_director = jev_director.enabled(project_id)
    from .resource_override import require_director_for_override
    require_director_for_override(project_id, jev_is_director)

    # Legacy installations keep advisory behavior. Master director mode skips
    # that call and makes one authoritative Jev resource choice below.
    try:
        jev_advice = {"applied": False} if jev_is_director else evaluate_route_advice(
            project=project_id,
            task=task,
            base_mode=resolved_mode,
            base_complexity=resolved_complexity,
            requested_mode=mode,
        )
    except Exception as exc:
        jev_advice = {
            "available": False,
            "queried": False,
            "base_mode": resolved_mode,
            "base_complexity": resolved_complexity,
            "effective_mode": resolved_mode,
            "effective_complexity": resolved_complexity,
            "economy_hint": False,
            "applied": False,
            "reason": f"Jev fallback: {exc}",
        }

    if bool(jev_advice.get("applied", False)):
        resolved_mode = str(jev_advice.get("effective_mode") or resolved_mode)
        resolved_complexity = str(
            jev_advice.get("effective_complexity") or resolved_complexity
        )

    action_name = action.strip().lower() if action else None

    # Resource refresh is deterministic and free of model turns. Antigravity's
    # read-only /usage command refreshes its live quota buckets; GitLab is
    # checked for authenticated Duo availability. Failures never block routing.
    try:
        refresh_usage(force=False)
    except Exception:
        pass

    from .codex_accounts import expand_routing
    routing = expand_routing(load_routing())
    from .provider_health import apply_cooldowns
    routing = filter_controlled_agy(apply_cooldowns(routing))
    usage = load_usage()
    if project_id == "lupita" and os.environ.get("AI_CONTROL_MASTER_AUDIT_ROOT"):
        from .master_telemetry import active_correlation, pool_snapshot
        pool_snapshot(usage, source="route", correlation_id=active_correlation())
    modes = routing.get("modes", {})
    profiles = routing.get("profiles", {})

    if resolved_mode not in modes:
        raise ConfigError(
            f"Unknown mode '{resolved_mode}'. Available modes: {', '.join(sorted(modes))}"
        )

    candidates = modes[resolved_mode]
    if not isinstance(candidates, list) or not candidates:
        raise ConfigError(f"Mode '{resolved_mode}' has no route candidates")

    evaluated: list[dict[str, Any]] = []
    excluded_pools = _runtime_excluded_pools()

    for order_index, candidate in enumerate(candidates):
        profile_name = candidate.get("profile")
        profile = profiles.get(profile_name)
        if not isinstance(profile, dict):
            raise ConfigError(
                f"Routing profile '{profile_name}' referenced by '{resolved_mode}' is missing"
            )

        pool = str(profile.get("pool", "unknown"))
        excluded_by_policy = pool.lower() in excluded_pools
        enabled = bool(profile.get("enabled", True)) and not excluded_by_policy
        supported_actions = profile.get("actions", ["ask", "launch"])
        action_supported = action_name is None or action_name in supported_actions
        status = _pool_status(usage, pool)
        pool_record = usage.get("pools", {}).get(pool, {})
        availability_confirmed = bool(pool_record.get("available", False)) if isinstance(pool_record, dict) else False
        cost_class = str(profile.get("cost_class", "standard"))

        evaluated.append(
            {
                "profile": profile_name,
                "pool": pool,
                "account_pool_id": profile.get("account_pool_id"),
                "account_binding_id": profile.get("account_binding_id"),
                "account_binding_email": profile.get("account_binding_email"),
                "provider_family": profile.get("provider_family"),
                "status": status,
                "availability_confirmed": availability_confirmed,
                "agent": profile.get("agent"),
                "model": profile.get("model"),
                "effort": profile.get("effort"),
                "context_chars": int(
                    candidate.get(
                        "context_chars",
                        profile.get("context_chars", 6000),
                    )
                ),
                "cost_class": cost_class,
                "quality_tier": int(
                    profile.get(
                        "quality_tier",
                        {"economical": 1, "standard": 3, "heavy": 4, "expensive": 5}.get(cost_class, 3),
                    )
                ),
                "quality_metadata_explicit": "quality_tier" in profile,
                "certified": bool(profile.get("certified", True)),
                "certification_metadata_explicit": "certified" in profile,
                "capabilities": list(profile.get("capabilities", [])),
                "catalog_display_name": profile.get("catalog_display_name"),
                "source_catalog": profile.get("source_catalog"),
                "provider_cost": profile.get("provider_cost"),
                "agy_agent": profile.get("agy_agent"),
                "agent_description": profile.get("agent_description"),
                "task_keywords": list(profile.get("task_keywords", [])),
                "task_text": task,
                "enabled": enabled,
                "excluded_by_runtime_policy": excluded_by_policy,
                "action_supported": action_supported,
                "actions": list(supported_actions),
                "order": order_index,
                "execution_mode": profile.get("execution_mode"),
                "workflow_type": profile.get("workflow_type"),
                "jev_economy_hint": bool(jev_advice.get("economy_hint", False)),
            }
        )

    eligible = [
        item for item in evaluated if item["enabled"] and item["action_supported"]
    ]
    if not eligible:
        raise ConfigError(
            f"No enabled profile supports action '{action_name}' for mode '{resolved_mode}'."
        )

    resource_balanced = False
    selected: dict[str, Any] | None = None
    operational_input = [dict(item) for item in evaluated]
    if load_resource_config() is not None:
        try:
            evaluated, selected = balance_candidates(
                evaluated, mode=resolved_mode, complexity=resolved_complexity, usage=usage,
            )
        except Exception:
            if not jev_is_director:
                raise
            evaluated, selected = operational_input, None
        resource_balanced = True

    # Preserve the legacy deterministic status/cost routing when the resource
    # balancer config is absent (notably isolated tests and recovery installs).
    if selected is None and not resource_balanced:
        status_order = ["green", "yellow", "unknown"]
        if resolved_mode == "critical":
            status_order.append("red")

        for desired_status in status_order:
            same_status = [item for item in eligible if item["status"] == desired_status]
            if not same_status:
                continue
            same_status.sort(
                key=lambda item: (
                    _cost_rank(item["cost_class"], resolved_complexity, resolved_mode),
                    item["order"],
                )
            )
            selected = same_status[0]
            break

    if jev_is_director:
        # The old ranking is observation only: never a fallback, quality gate,
        # shortlist, or hint shown to Jev. Explicit operational gates remain.
        selected, jev_advice = jev_director.choose(
            project=project_id, task=task, mode=resolved_mode, complexity=resolved_complexity,
            candidates=operational_input, usage=usage,
            resource_config=load_resource_config() or {}, shadow=selected,
        )
        active_ids = {row["profile"] for row in jev_director.operational_candidates(
            operational_input, usage, load_resource_config() or {}, resolved_mode)}
        evaluated = [{**row, "shadow_eligible": row.get("eligible"),
                      "eligible": row["profile"] in active_ids} for row in evaluated]
        resource_balanced = True

    if selected is None:
        if resolved_mode != "critical":
            raise ConfigError(
                f"No usable route is available for '{resolved_mode}'. "
                "All eligible resource pools are blocked, disabled, or unavailable."
            )
        raise ConfigError(f"All route candidates for '{resolved_mode}' are blocked")

    if project_id == "lupita" and os.environ.get("AI_CONTROL_MASTER_AUDIT_ROOT"):
        from .master_telemetry import active_correlation, record
        record("pool", "selected", correlation_id=active_correlation(),
               pool=str(selected.get("pool") or "unknown"),
               profile=str(selected.get("profile") or "unknown"),
               agent=str(selected.get("agent") or "unknown"),
               model=str(selected.get("model") or "unknown"),
               effort=str(selected.get("effort") or "unknown"),
               mode=resolved_mode, authority="jev" if jev_is_director else "programmatic")

    warning = None
    if selected["status"] in {"red", "unknown"}:
        warning = (
            f"Selected pool '{selected['pool']}' has status "
            f"'{selected['status']}'. Review usage before launching."
        )

    two_stage_recommended = (
        resolved_mode == "build" and resolved_complexity in {"complex", "critical"}
    )

    return {
        "project": project_id,
        "requested_mode": mode.strip().lower(),
        "mode": resolved_mode,
        "requested_complexity": complexity.strip().lower(),
        "complexity": resolved_complexity,
        "selected": selected,
        "evaluated": evaluated,
        "warning": warning,
        "two_stage_recommended": two_stage_recommended,
        "browser_required": resolved_mode == "browser",
        "launch_enabled": bool(load_launch().get("execution_enabled", False)),
        "resource_balanced": resource_balanced,
        "jev": jev_advice,
        "selection_authority": "jev" if jev_is_director else "programmatic",
        "note": (
            "Jev selects the worker. Programmatic ranking is shadow-only; operational permissions remain enforced."
            if jev_is_director else
            "Routing is deterministic first. Jev, when configured, is a bounded "
            "structured decision layer that may only escalate risk or influence "
            "economy tie-breaks inside the enforced quality floor."
        ),
    }
