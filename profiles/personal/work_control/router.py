from __future__ import annotations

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
from .resource_balancer import balance_candidates, load_resource_config, refresh_usage, DEFAULT_CONFIG, _quality_requirement, vendor_candidate_reasons
from .jev_router import evaluate_route_advice
from .meeting_policy import meeting_requested


VALID_STATUSES = {"green", "yellow", "red", "blocked", "unknown"}
VALID_COMPLEXITIES = {"auto", "simple", "normal", "complex", "critical"}
VALID_MODES = {"auto", "meeting", "build", "plan", "review", "browser", "critical"}

_COMPLEX_PATTERNS = (
    r"\barquitectura\b", r"\bmigraci(?:on|ones)\b", r"\bmigra(?:r|cion)?\b",
    r"\b(?:disena|diseno|estrategia|refactoriza\w*|causa raiz)\b",
    r"\b(?:entre sistemas|multiples sistemas|de extremo a extremo)\b",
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
    r"\b(?:abre|abrir|usa|utiliza|navega|controla|entra|inicia sesion|haz clic)\b.{0,80}\b(?:chrome|edge|navegador|teams|slack|servicenow|bigquery|looker|outlook)\b",
    r"\b(?:lee|busca|revisa|envia|mensaje|publica|actualiza|crea|edita|rellena|guarda|aprueba|rechaza)\b.{0,80}\b(?:teams|slack|servicenow|bigquery|looker|outlook)\b",
    r"\b(use|open|launch|control|navigate|click|log ?in|sign ?in)\b.{0,80}\b(chrome|edge|browser|teams|slack|servicenow|bigquery|looker|outlook)\b",
    r"\b(read|search|find|check|send|message|post|update|create|edit|fill|submit|save|approve|reject)\b.{0,80}\b(teams|slack|servicenow|bigquery|looker|outlook)\b",
    r"\b(teams|slack|servicenow|bigquery|looker|outlook)\b.{0,80}\b(read|search|find|check|send|message|post|update|create|edit|fill|submit|save|approve|reject)\b",
    r"\b(chrome|edge|browser) automation\b",
    r"\bin (?:chrome|edge|the browser)\b",
)

_CRITICAL_PATTERNS = (
    r"\bincidente (?:critico|de seguridad|en produccion)\b",
    r"\b(?:perdida|borrado|destruccion|filtracion) de datos\b",
    r"\b(?:caida|interrupcion|fallo|falla|apagado)\b.{0,30}\bproduccion\b",
    r"\b(?:ransomware|brecha de seguridad|credenciales comprometidas)\b",
    r"\bcritical incident\b",
    r"\bproduction outage\b",
    r"\bdata loss\b",
    r"\bsecurity incident\b",
    r"\bsev[ -]?[01]\b",
    r"\b(?:security vulnerabilit\w*|vulnerabilidad(?:es)? (?:de seguridad|critica\w*))\b",
    r"\b(?:rce|remote code execution|ejecucion remota de codigo|actively exploited|explotacion activa)\b",
    r"\b(?:production|produccion)\b.{0,90}\b(?:vulnerabilit\w*|vulnerabilidad\w*|exploit\w*|destructive|destructiv\w*)\b",
    r"\b(?:vulnerabilit\w*|vulnerabilidad\w*|exploit\w*|destructive|destructiv\w*)\b.{0,90}\b(?:production|produccion)\b",
    r"\b(?:delete|drop|truncate|purge|destroy|borrar|eliminar|truncar|destruir)\b.{0,90}\b(?:production|produccion|all data|todos los datos|database|base de datos)\b",
    r"\b(?:production|produccion)\b.{0,90}\b(?:delete|drop|truncate|purge|destroy|borrar|eliminar|truncar|destruir)\b",
)

_PLAN_PATTERNS = (
    r"\b(?:planifica|planea|disena|arquitectura|analiza|estrategia|propuesta|investiga)\b",
    r"\bplan\b",
    r"\bdesign\b",
    r"\barchitecture\b",
    r"\banaly[sz]e\b",
    r"\bstrategy\b",
    r"\bproposal\b",
)

_REVIEW_PATTERNS = (
    r"\b(?:revisa|revisar|audita|auditar|auditoria|adutia|autiar|valida|verifica|comprueba|inspecciona)\b",
    r"\breview\b",
    r"\baudit\b",
    r"\bvalidate\b",
    r"\bverify\b",
    r"\bcheck\b",
    r"\binspect\b",
)

_BUILD_PATTERNS = (
    r"\b(?:implementa|implementalo|corrige|arregla|crea|actualiza|cambia|construye|ejecuta|despliega|escribe|mejora|mejoralo)\b",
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
        pools[pool]["quota_observed_at"] = _utc_now()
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


def _normalized(text: str) -> str:
    return "".join(c for c in unicodedata.normalize("NFKD", text.casefold()) if not unicodedata.combining(c))


def _matches_any(text: str, patterns: tuple[str, ...]) -> bool:
    lowered = _normalized(text)
    return any(re.search(pattern, lowered, flags=re.IGNORECASE) for pattern in patterns)


def infer_complexity(task: str, requested: str = "auto") -> str:
    requested = requested.strip().lower()
    if requested not in VALID_COMPLEXITIES:
        raise ConfigError(
            f"Unknown complexity '{requested}'. Available: {', '.join(sorted(VALID_COMPLEXITIES))}"
        )
    # A caller's estimate may raise the floor but cannot lower evidence from
    # the task. The classifier is a policy heuristic, not a quality benchmark.
    if _matches_any(task, _CRITICAL_PATTERNS):
        automatic = "critical"
    else:
        cleaned = _normalized(task.strip())
        pattern_hits = sum(
            1 for pattern in _COMPLEX_PATTERNS if re.search(pattern, cleaned, re.IGNORECASE)
        )
        # An explicit bounded estimate is not defeated by verbose instructions
        # alone. Real semantic complex/critical evidence still raises the floor.
        if requested == "simple" and cleaned and pattern_hits == 0:
            return "simple"
        if not cleaned:
            automatic = "normal"
        elif len(cleaned) >= 1800 or pattern_hits >= 2 or (pattern_hits >= 1 and len(cleaned) >= 700):
            automatic = "complex"
        elif len(cleaned) <= 240 and pattern_hits == 0:
            automatic = "simple"
        else:
            automatic = "normal"
    if requested == "auto":
        return automatic
    rank = {"simple": 0, "normal": 1, "complex": 2, "critical": 3}
    return max((requested, automatic), key=rank.__getitem__)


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
    if meeting_requested(task):
        return "meeting"

    cleaned = task.strip()
    if _matches_any(cleaned, _CRITICAL_PATTERNS):
        return "critical"
    if _matches_any(cleaned, _BROWSER_PATTERNS):
        return "browser"
    if _matches_any(cleaned, _BUILD_PATTERNS):
        return "build"
    if _matches_any(cleaned, _REVIEW_PATTERNS):
        return "review"
    if _matches_any(cleaned, _PLAN_PATTERNS):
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
    policy_config = load_resource_config() or DEFAULT_CONFIG
    base_quality_floor, base_quality_target = _quality_requirement(
        policy_config, mode=resolved_mode, complexity=resolved_complexity
    )
    if _matches_any(task, _CRITICAL_PATTERNS):
        risk_floor, risk_target = _quality_requirement(policy_config, mode="critical", complexity="critical")
        base_quality_floor = max(base_quality_floor, risk_floor)
        base_quality_target = max(base_quality_target, risk_target)

    # Jev is a fast structured decision layer. In shadow mode it only logs.
    # When explicitly configured in guarded mode it may escalate task risk/mode and
    # provide an economy tie-break hint, but it can never reduce the
    # deterministic complexity/quality floor. Any Jev/API failure falls back
    # to the deterministic route with no user-visible interruption.
    # No advisory escalation for an explicitly bounded task confirmed by the
    # semantic classifier. Auto and substantive complex/critical work retain Jev.
    if jev_is_director:
        # Director mode makes exactly one authoritative Jev resource choice
        # below. The deterministic result is retained only as shadow evidence.
        jev_advice = {"applied": False, "authority": "jev",
                      "programmatic_mode": "shadow"}
    elif (str(complexity).strip().lower() == "simple"
            and resolved_complexity == "simple" and resolved_mode != "critical"):
        jev_advice = {
            "available": False, "queried": False, "cached": False,
            "base_mode": resolved_mode, "base_complexity": resolved_complexity,
            "effective_mode": resolved_mode, "effective_complexity": resolved_complexity,
            "economy_hint": False, "applied": False,
            "reason": "deterministic explicit simple-task bypass",
        }
    else:
        try:
            jev_advice = evaluate_route_advice(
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
                "reason": "Jev fallback: unexpected classifier failure",
            }

    if bool(jev_advice.get("applied", False)):
        resolved_mode = str(jev_advice.get("effective_mode") or resolved_mode)
        resolved_complexity = str(
            jev_advice.get("effective_complexity") or resolved_complexity
        )

    action_name = action.strip().lower() if action else None

    # Routing is a cached decision. The managed delegate performs a bounded
    # quota refresh before packet creation when due; stale/unverified Codex
    # catalogs still fail closed through the existing eligibility gates.

    from .codex_accounts import expand_routing as expand_codex_routing
    routing = expand_codex_routing(load_routing())
    from .quota_projection import overlay_service_quotas
    usage = overlay_service_quotas(load_usage(), config=policy_config)
    vendor_pools = {"providers": [], "available": False,
        "reason": "external provider configuration unavailable"}
    try:
        from .vendor_runtime import expand_routing as expand_vendor_routing, overlay_usage, catalog_status
        vendor_routing = expand_vendor_routing(routing, project_id)
        vendor_usage = overlay_usage(usage, project_id)
        vendor_catalog = catalog_status(project_id)
    except Exception:
        # The optional registry cannot disable the existing local routes.
        # Any static vendor profiles still fail their independent API gate.
        pass
    else:
        routing, usage, vendor_pools = vendor_routing, vendor_usage, vendor_catalog
    from .provider_health import apply_cooldowns
    routing = filter_controlled_agy(apply_cooldowns(routing))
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

    for order_index, candidate in enumerate(candidates):
        profile_name = candidate.get("profile")
        profile = profiles.get(profile_name)
        if not isinstance(profile, dict):
            raise ConfigError(
                f"Routing profile '{profile_name}' referenced by '{resolved_mode}' is missing"
            )

        enabled = profile.get("enabled", True) is True
        supported_actions = profile.get("actions", ["ask", "launch"])
        action_supported = action_name is None or action_name in supported_actions
        pool = str(profile.get("pool", "unknown"))
        status = _pool_status(usage, pool)
        pool_record = usage.get("pools", {}).get(pool, {})
        availability_confirmed = bool(pool_record.get("available", False)) if isinstance(pool_record, dict) else False
        cost_class = str(profile.get("cost_class", "standard"))

        evaluated.append(
            {
                "profile": profile_name,
                "project": project_id,
                "complexity": resolved_complexity,
                "provider_id": profile.get("provider_id", profile.get("provider")),
                "provider": profile.get("provider", profile.get("provider_id")),
                "requested_action": action_name,
                "pool": pool,
                "provider_family": profile.get("provider_family", pool),
                "account_pool_id": profile.get("account_pool_id"),
                "account_binding_id": profile.get("account_binding_id"),
                "account_binding_email": profile.get("account_binding_email"),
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
                "quality_tier": profile.get(
                    "quality_tier",
                    {"economical": 1, "standard": 3, "heavy": 4, "expensive": 5}.get(cost_class, 3),
                ),
                "quality_metadata_explicit": "quality_tier" in profile,
                "certified": profile.get("certified") is True,
                "certification_metadata_explicit": "certified" in profile,
                "certification_state": profile.get("certification_state", "legacy-unverified"),
                "quality_basis": profile.get("quality_basis", "legacy-policy-not-benchmark"),
                "task_qualified": profile.get("task_qualified") is True,
                "model_identity_verified": profile.get("model_identity_verified") is True,
                "certification_observed_at": profile.get("certification_observed_at"),
                "certification_expires_at": profile.get("certification_expires_at"),
                "minimum_quality_floor": base_quality_floor,
                "minimum_quality_target": base_quality_target,
                "capabilities": list(profile.get("capabilities", [])),
                "catalog_display_name": profile.get("catalog_display_name"),
                "source_catalog": profile.get("source_catalog"),
                "provider_cost": profile.get("provider_cost"),
                "agy_agent": profile.get("agy_agent"),
                "agent_description": profile.get("agent_description"),
                "task_keywords": list(profile.get("task_keywords", [])),
                "task_text": task,
                "enabled": enabled,
                "action_supported": action_supported,
                "actions": list(supported_actions),
                "order": order_index,
                "execution_mode": profile.get("execution_mode"),
                "workflow_type": profile.get("workflow_type"),
                "jev_economy_hint": bool(jev_advice.get("economy_hint", False)),
            }
        )

    for item in evaluated:
        if item.get("agent") == "vendor-api":
            if item.get("task_qualified") is not True:
                item["quality_tier"] = 0
            reasons = vendor_candidate_reasons(item, mode=resolved_mode, floor=base_quality_floor)
            item["vendor_rejection_reasons"] = reasons
            if reasons:
                item["eligible"] = False
                item["rejection_reasons"] = reasons

    eligible = [
        item for item in evaluated if item["enabled"] and item["action_supported"]
        and not item.get("vendor_rejection_reasons")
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
                evaluated,
                mode=resolved_mode,
                complexity=resolved_complexity,
                usage=usage,
            )
        except Exception:
            if not jev_is_director:
                raise
            evaluated, selected = operational_input, None
        resource_balanced = True

    # Legacy routing is opt-in for isolated migration/recovery fixtures only.
    # Missing resource configuration must not silently abolish the quality floor.
    if selected is None and not resource_balanced and routing.get("legacy_profile_migration") is True:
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
        selected, jev_advice = jev_director.choose(
            project=project_id, task=task, mode=resolved_mode,
            complexity=resolved_complexity, candidates=operational_input,
            usage=usage, resource_config=load_resource_config() or {},
            shadow=selected,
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

    from .service_telemetry import active_correlation, record, safe_token
    record("pool", "selected", correlation_id=active_correlation(),
           pool=safe_token(selected.get("pool") or "unknown"),
           profile=safe_token(selected.get("profile") or "unknown"),
           agent=safe_token(selected.get("agent") or "unknown"),
           model=safe_token(selected.get("model") or "unknown"),
           effort=safe_token(selected.get("effort") or "unknown"),
           mode=safe_token(resolved_mode),
           authority="jev" if jev_is_director else "programmatic")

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
        "classification": {
            "basis": "deterministic task/risk policy heuristic; not a model benchmark",
            "automatic_complexity": infer_complexity(task, "auto"),
            "caller_can_only_raise_complexity": True,
            "critical_risk_detected": _matches_any(task, _CRITICAL_PATTERNS),
        },
        "selected": selected,
        "evaluated": evaluated,
        "warning": warning,
        "two_stage_recommended": two_stage_recommended,
        "browser_required": resolved_mode == "browser",
        "launch_enabled": bool(load_launch().get("execution_enabled") or load_launch().get("managed_execution_enabled")) and not bool(load_launch().get("emergency_stop")),
        "resource_balanced": resource_balanced,
        "jev": jev_advice,
        "selection_authority": "jev" if jev_is_director else "programmatic",
        "jev_routing_effect": {
            "mode_changed": resolved_mode != jev_advice.get("base_mode", resolved_mode),
            "complexity_changed": resolved_complexity != jev_advice.get("base_complexity", resolved_complexity),
            "economy_bonus_on_selected": selected.get("balance_components", {}).get("jev_economy_bonus", 0),
            "deterministic_quality_floor": base_quality_floor,
            "selected_quality_floor": selected.get("quality_floor"),
            "is_execution_receipt": False,
        },
        "vendor_pools": vendor_pools,
        "note": (
            "Jev selects the worker. Programmatic ranking is shadow-only; "
            "operational permissions remain enforced."
            if jev_is_director else
            "Routing is deterministic first. Jev, when configured, is a bounded "
            "structured decision layer that may only escalate risk or influence "
            "economy tie-breaks inside the enforced quality floor."
        ),
    }
