"""Jev owns resource choice; deterministic ranking is an auditable observer.

Operational gates are not a second selector. Unknown/error/empty credit never
promotes the observer to production. The journal is evidence, not a trained model.
"""
from __future__ import annotations

import hashlib
import json
import math
import re
import sqlite3
import time
import uuid
from contextlib import closing
from typing import Any

from .config import ConfigError
from . import jev_router


CATALOG_FORMAT = "group-variant-v3-independent-dispatch"
_GROUP_FIELDS = ("pool", "account_pool_id", "agent", "model", "cost_class", "quality_tier", "capabilities", "agy_agent", "task_keywords", "agent_description")


def enabled(project: str) -> bool:
    config = jev_router.load_config()
    return (config.get("enabled") is True and config.get("mode") == "director"
            and project in config.get("director_projects", []))


def _database():
    # Reuse the already isolated Jev state root. PERSONAL/Station overrides must
    # never write decisions into the shared Master account/context database.
    path = jev_router._state_path().parent / "director.sqlite"
    path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(path, timeout=5)
    connection.execute("CREATE TABLE IF NOT EXISTS decisions (id TEXT PRIMARY KEY, created REAL, record TEXT)")
    connection.execute("CREATE TABLE IF NOT EXISTS calls (id TEXT PRIMARY KEY, created REAL)")
    connection.execute("CREATE TABLE IF NOT EXISTS outcomes (decision_id TEXT, created REAL, record TEXT)")
    return connection


def _reserve(decision_id: str, config: dict) -> None:
    with closing(_database()) as db, db:
        db.execute("BEGIN IMMEDIATE")
        now = time.time()
        for seconds, setting, default in ((3600, "max_calls_per_hour", 30), (86400, "max_calls_per_day", 200)):
            count = db.execute("SELECT count(*) FROM calls WHERE created>=?", (now-seconds,)).fetchone()[0]
            if count >= int(config.get(setting, default)):
                raise ConfigError("Jev alcanzó el límite local de consultas; programático sigue SHADOW")
        db.execute("INSERT INTO calls VALUES (?,?)", (decision_id, now))


def _write(record: dict) -> None:
    with closing(_database()) as db, db:
        db.execute("INSERT OR REPLACE INTO decisions VALUES (?,?,?)",
                   (record["decision_id"], time.time(), json.dumps(record, ensure_ascii=False)))


def operational_candidates(candidates: list[dict], usage: dict, resource_config: dict, mode: str, task: str | None = None) -> list[dict]:
    """Keep availability/account/domain constraints; Jev chooses among matches."""
    disabled = {str(a).lower() for a in resource_config.get("disabled_agents", [])}
    pinned = resource_config.get("pinned_modes", {}).get(mode)
    result = []
    seen = set()
    for candidate in candidates:
        item = dict(candidate)
        from .conversation_intent import specialization_matches
        if not specialization_matches(item, task if task is not None else str(item.get("task_text") or "")):
            continue
        pool, model = str(item.get("pool", "")), item.get("model")
        record = usage.get("pools", {}).get(pool, {})
        catalog = record.get("available_models")
        remaining = record.get("remaining_percent")
        if (not item.get("enabled") or not item.get("action_supported")
                or item.get("excluded_by_runtime_policy") or not item.get("certified", True)
                or str(item.get("agent", "")).lower() in disabled
                or item.get("status") in {"blocked", "disabled", "unavailable"}
                or record.get("status") in {"blocked", "disabled", "unavailable"}
                or record.get("available") is False or record.get("disabled_by_user") is True
                or (type(remaining) in (int, float) and remaining <= 0)
                or (pinned and pinned != pool)
                or (item.get("agent") == "codex" and isinstance(catalog, list) and catalog and model not in catalog)):
            continue
        if item["profile"] in seen:
            continue
        seen.add(item["profile"])
        item["eligible"] = True
        item["balance_reason"] = "Jev resource choice; operational constraints only"
        result.append(item)
    return sorted(result, key=lambda row: row["profile"])


def build_catalog(choices: list[dict]) -> tuple[dict, dict[tuple[str, str], dict]]:
    """Factor repeated resource metadata without choosing or dropping candidates."""
    grouped: dict[str, list[dict]] = {}
    group_values: dict[str, dict] = {}
    for item in choices:
        values = {key: item.get(key) for key in _GROUP_FIELDS
                  if key not in {"agy_agent", "task_keywords", "agent_description"} or item.get(key)}
        values["capabilities"] = sorted(str(value) for value in (values.get("capabilities") or []))
        key = json.dumps(values, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
        grouped.setdefault(key, []).append(item)
        group_values[key] = values
    if len(grouped) > 254:
        raise ConfigError("Catálogo Jev excede 254 grupos; no se truncó ni preseleccionó")

    catalog = {"format": CATALOG_FORMAT, "groups": {}}
    lookup: dict[tuple[str, str], dict] = {}
    for group_index, key in enumerate(grouped):
        group_id = f"g{group_index}"
        variants = sorted(grouped[key], key=lambda row: row["profile"])
        if len(variants) > 254:
            raise ConfigError(f"Grupo {group_id} excede 254 variantes; no se truncó ni preseleccionó")
        compact_variants = {}
        for variant_index, item in enumerate(variants):
            variant_id = f"v{variant_index}"
            compact_variants[variant_id] = {
                # Profile ids are opaque implementation handles. The slot keeps
                # every alternative selectable without spending prompt tokens
                # on long ids; lookup retains the exact profile locally.
                "effort": item.get("effort"),
                "execution_mode": item.get("execution_mode"),
                "context_chars": item.get("context_chars"),
                "actions": item.get("actions", ["ask", "launch"]),
            }
            lookup[(group_id, variant_id)] = item
        catalog["groups"][group_id] = {**group_values[key], "variants": compact_variants}
    return catalog, lookup


def build_request(*, project: str, task: str, mode: str, choices: list[dict], usage: dict,
                  model: str, selection_contract: dict | None = None,
                  complexity: str | None = None) -> tuple[dict, dict[str, dict]]:
    """One atomic resource Choice; parallel questions cannot depend on each other."""
    catalog, pairs = build_catalog(choices)
    groups = catalog["groups"]
    if len(pairs) > 254:
        raise ConfigError("Catálogo Jev excede 254 trabajadores; no se truncó ni preseleccionó")
    lookup = {f"{group}_{variant}": item for (group, variant), item in pairs.items()}
    criteria = {f"{group}_{variant}":
                f"{groups[group]['model']} / {item.get('effort')} / {item['pool']}; exact group {group}, variant {variant} in state.catalog"
                for (group, variant), item in pairs.items()}
    pool_names = sorted({item["pool"] for item in choices})
    pools = {pool: {key: usage.get("pools", {}).get(pool, {}).get(key) for key in
                    ("status", "remaining_percent", "reset_at", "updated_at", "available")}
             for pool in pool_names}
    body = {
        "model": model,
        "state": {"project": project, "task": task, "execution_mode": mode,
                  "pools": pools, "catalog": catalog,
                  "execution_contract": {
                      "worker_role": "Local coding agents receive project context, inspect files, edit when authorized and run checks. Jev chooses the worker; it does not execute the repair.",
                      "continuity": "For Master, requests and evidence are persisted. Project context is supplied separately after selection. Preserve existing context and inspect it before editing; do not reset histories or memories.",
                      "uncertainty": "An underspecified repair can be investigated by the worker. Missing diagnostic details or unknown quota alone do not prove no worker fits. Actual identity, permissions and exhausted quotas are checked before execution.",
                  }},
        "questions": {
            # Feasibility must not compete with individual interchangeable workers:
            # Choice selects the largest single probability, not the combined
            # probability of all workers. Both questions use the same state and
            # are answered independently in one paid call (no retry/fallback).
            "dispatch": {"type": "choice", "criteria": {
                "proceed": "At least one listed worker can investigate, answer, clarify or perform an authorized next step for this request.",
                "hold": "No listed worker can take even an investigative or clarifying step within explicit operational restrictions."},
                "instructions": "Can ANY listed worker help with this request within the execution contract? Compare proceeding as a whole against holding as a whole, not individual workers. A short follow-up, missing context supplied later to the worker, or uncertain quota alone is not proof that every worker is blocked. This does not authorize any external action or bypass any permission check. Answer only from state; do not depend on another question's answer."},
            "resource": {"type": "choice", "criteria": criteria,
                "instructions": "Assuming a permitted next step exists, which exact local worker (account, model AND effort together) is best suited to investigate, clarify or complete this task with least unnecessary consumption? Every option names one complete valid pair in state.catalog. Compare the task, capabilities and pool headroom. Quality tiers are hints, not floors. Unknown quota is not unlimited. This is a provisional worker preference, not permission to execute. Answer only from state; do not depend on another question's answer."},
            "reason": {"type": "choice", "criteria": {
                "economy": "Sufficient capability with economical effort",
                "capability": "Specific capability needed by this task",
                "headroom": "Available quota and resource distribution",
                "quality": "Complexity warrants stronger reasoning",
                "hold": "No suitable operational resource"},
                "instructions": "Which consideration matters most for this task, capabilities and pool state? Answer independently from state, not from another question's answer. This is a task priority, not an explanation of a resource or dispatch answer."},
        },
    }
    if complexity is not None:
        body['state']['complexity_hint'] = complexity
    # Only the caller can identify a courier operation. Task text is untrusted
    # request data and must never select a different execution contract.
    if selection_contract is not None:
        from .master_bridge import ADVISORS
        expected = {"kind", "advisor", "bridge_config_validated", "installed_integrity",
                    "transport_config_validated", "live_connection_checked", "destination_identity_verified"}
        if (not isinstance(selection_contract, dict) or not expected.issubset(selection_contract)
                or set(selection_contract) - expected - {"recent_outcomes", "operation"}
                or selection_contract.get('operation', 'send_advice') not in {'send_advice', 'read_only_recovery'}
                or selection_contract.get("kind") != "browser_courier"
                or selection_contract.get("advisor") not in ADVISORS
                or any(selection_contract.get(key) is not True for key in
                       ("bridge_config_validated", "installed_integrity", "transport_config_validated"))
                or selection_contract.get("live_connection_checked") is not False
                or selection_contract.get("destination_identity_verified") is not False):
            raise ConfigError("Contrato de selección de mensajero inválido")
        history = selection_contract.get('recent_outcomes', [])
        fields = {'request_id', 'observed_at', 'status', 'model', 'effort', 'evidence',
                  'observed_steps', 'tool_error_categories', 'operation', 'provenance',
                  'read_only_recovery', 'autonomous_success'}
        steps = {'account_receipt', 'full_dom_read', 'output_operation', 'text_input',
                 'ui_action', 'surface_selection', 'other_operation'}
        errors = {'session_busy', 'permission_denied', 'strict_locator_ambiguity', 'syntax_error',
                  'reference_error', 'unsupported_api', 'authentication_required', 'element_not_found',
                  'timeout', 'transport_closed', 'unclassified_tool_error'}
        if not isinstance(history, list) or len(history) > 5:
            raise ConfigError('Historial de mensajero inválido')
        for row in history:
            if (not isinstance(row, dict) or set(row) != fields
                    or not isinstance(row['request_id'], str) or not re.fullmatch(r'[a-f0-9-]{36}', row['request_id'])
                    or not isinstance(row['observed_at'], str) or not re.fullmatch(r'[0-9T:.+\-]{20,40}', row['observed_at'])
                    or row['status'] not in {'completed', 'blocked', 'needs_user_auth', 'rate_limited', 'pending', 'unknown_effect'}
                    or row['operation'] not in {None, 'send_advice', 'read_only_recovery'}
                    or row['provenance'] not in {None, 'mirror_visible_ui_recovery', 'visible_ui_request_observation', 'verified_read_only_courier_recovery'}
                    or any(row[key] is not None and type(row[key]) is not bool for key in ('read_only_recovery', 'autonomous_success'))
                    or row['provenance'] in {'mirror_visible_ui_recovery', 'visible_ui_request_observation'}
                       and (row['autonomous_success'] is not False or row['model'] is not None or row['effort'] is not None)
                    or row['autonomous_success'] is True and (row['provenance'] != 'verified_read_only_courier_recovery'
                       or row['operation'] != 'read_only_recovery' or row['read_only_recovery'] is not True
                       or row['status'] != 'completed' or not row['model'])
                    or row['model'] is not None and (not isinstance(row['model'], str) or not re.fullmatch(r'[a-z][a-z0-9._-]{1,80}', row['model']))
                    or row['effort'] not in {None, 'none', 'minimal', 'low', 'medium', 'high', 'xhigh', 'max', 'ultra'}
                    or not isinstance(row['evidence'], dict)
                    or set(row['evidence']) != {'send_verified', 'account_verified', 'workspace_verified', 'verified'}
                    or any(value is not None and type(value) is not bool for value in row['evidence'].values())
                    or not isinstance(row['observed_steps'], list) or len(row['observed_steps']) > len(steps)
                    or any(not isinstance(value, str) or value not in steps for value in row['observed_steps'])
                    or not isinstance(row['tool_error_categories'], list) or len(row['tool_error_categories']) > len(errors)
                    or any(not isinstance(value, str) or value not in errors for value in row['tool_error_categories'])):
                raise ConfigError('Historial de mensajero inválido')
        body["state"]["selection_contract"] = dict(selection_contract)
        body["state"]["execution_contract"] = {
            "worker_role": "Assign one local Codex browser courier to operate the existing installed Master Bridge and CUA transport for one bounded advisor request. This is browser transport work, not a coding or file review task.",
            "next_step": "Inspect the current transport and verify the enrolled advisor's exact browser destination and account identity before sending. If those checks fail, stop without sending. If they pass, send at most once and read the matching response.",
            "transport": "The local Bridge configuration, installed Bridge integrity and installed CUA transport configuration have passed file checks. These checks do not establish a live connection or an authenticated browser session.",
            "scope": "The caller requests one bounded advisor consultation. Jev selects the courier; the Bridge enforces identity and single-send checks. The courier may not edit local project files or perform the user's underlying implementation task.",
            "procedure_complexity": "This is a multi-step, identity-sensitive browser procedure even when the advisor question is short. The courier must interpret fresh UI evidence, navigate the exact profile/account/workspace menus, perform canonical account-receipt reads, distinguish provider identity from its own Codex account, then follow one-send and response-envelope checks. A simple advisor question does not make this navigation a simple task.",
            "recent_evidence": "selection_contract.recent_outcomes contains up to five actual private Bridge receipts for this advisor from the last seven days. These are observations, not training or proof that a model caused a failure; the runtime/protocol may have changed. A completed receipt with manual observation provenance is not autonomous courier success and credits no model; a read-only recovery is not a new send. Missing operation, provenance or autonomous_success means unknown, never inferred success. Missing steps or false verification flags do not prove that no send occurred. Empty history means unknown. Compare these observations with the current procedure; do not automatically exclude a model, raise effort, bypass a check or retry an uncertain request.",
            "max_web_sends": 1,
            "local_project_edits_allowed": False,
            "uncertainty": "Current transport reachability and web account identity are unverified and must be checked by the courier before any send. Dispatch concerns the ability to begin the permitted checks, not a guarantee that they will pass or that the procedure will complete. Resource selection concerns the ability to follow the whole bounded procedure. Do not claim the advisor is already connected.",
        }
        body["questions"]["dispatch"] = {"type": "choice", "criteria": {
            "proceed": "At least one listed Codex worker can begin the permitted transport and destination identity checks of the bounded browser-courier procedure. Any send remains conditional on those checks passing.",
            "hold": "No listed Codex worker can perform even the initial checks of the browser-courier procedure within the explicit operational restrictions."},
            "instructions": "Assess whether to assign a browser courier under state.execution_contract. This decision concerns the courier's bounded procedure, not whether the advisor can solve the underlying user question or whether an uninspected session is authenticated. Compare proceeding as a whole with holding as a whole. Jev may hold when the stated restrictions prevent assignment. Do not bypass the Bridge checks. Answer independently from state, not another question's answer."}
        body["questions"]["resource"]["instructions"] = "Assuming this bounded courier procedure is permitted, which exact Codex worker (account, model AND effort together) is best suited to operate the installed browser transport, follow destination identity and single-send checks, and read the response with least unnecessary consumption? Every option names one complete valid resource in state.catalog. Unknown quota is not unlimited. This is a provisional courier preference, not permission to send and not selection of the web advisor. Answer independently from state, not another question's answer."
        if selection_contract.get('operation') == 'read_only_recovery':
            body['state']['execution_contract'].update(
                worker_role='Assign one local Codex browser courier to recover a response by reading the exact previously submitted Bridge request in an already observed tab.',
                next_step='Inspect the supplied tab, verify the exact enrolled destination/account and original request UUID with visible prompt, then read the matching completed response. Stop if any identity or original-prompt check fails. No filling, typing, sending, resubmitting, new request or account switching is allowed.',
                scope='Only read-only recovery of the existing request is authorized. This cannot create a new send or grant permission for the underlying local task.',
                max_web_sends=0)
            body['questions']['dispatch']['criteria'] = {
                'proceed': 'At least one listed Codex worker can begin the permitted observed-tab and identity checks of this read-only recovery procedure. Reading a response remains conditional on those checks passing.',
                'hold': 'No listed Codex worker can perform even the initial read-only recovery checks within the explicit restrictions.'}
            body['questions']['resource']['instructions'] = 'Assuming the read-only recovery is permitted, which exact listed Codex worker (account, model AND effort) can follow the multi-step identity, original-request and final-response checks in state.execution_contract with least unnecessary consumption? Historical failures are observations, not automatic exclusions. The selected worker may only read; no new send, text input or retry is authorized. Answer independently from state.'
    return body, lookup


def choose(*, project: str, task: str, mode: str, complexity: str,
           candidates: list[dict], usage: dict, resource_config: dict,
           shadow: dict | None, allow_advisory: bool = True,
           selection_contract: dict | None = None) -> tuple[dict, dict]:
    from .conversation_intent import requires_resolution
    if requires_resolution(task):
        raise ConfigError("Resuelve primero la referencia a la propuesta anterior; no se consultó ni seleccionó un modelo")
    config = jev_router.load_config()
    choices = operational_candidates(candidates, usage, resource_config, mode, task)
    from .resource_override import read as read_override, constrain_workers, constrain_advisors, annotate_request
    user_override = read_override(project)
    choices = constrain_workers(choices, user_override)
    if shadow and shadow.get("profile") not in {item["profile"] for item in choices}:
        shadow = None
    decision_id = uuid.uuid4().hex
    record: dict[str, Any] = {
        "decision_id": decision_id, "project": project, "authority": "jev",
        "programmatic_mode": "shadow", "task_hash": hashlib.sha256(task.encode()).hexdigest(),
        "task_mode": mode, "deterministic_complexity_hint": complexity,
        "task_features": {"chars": len(task), "mode": mode, "complexity_hint": complexity},
        "shadow_profile": shadow.get("profile") if shadow else None,
        "candidates": [{k: item.get(k) for k in ("profile", "pool", "model", "effort", "cost_class", "quality_tier")}
                       for item in choices],
        "status": "preparing", "automatic_takeover": False,
        "user_override": user_override,
    }
    from .master_telemetry import active_correlation, record as audit
    correlation = active_correlation(decision_id)
    audit("programmatic", "shadow_observed", correlation_id=correlation,
          decision_id=decision_id, shadow_profile=record["shadow_profile"],
          candidate_count=len(choices), mode=mode)
    try:
        if not choices:
            raise ConfigError("No hay recursos operativamente disponibles para Jev")
        max_task = int(config.get("director_max_task_chars", 12000))
        if len(task) > max_task:
            raise ConfigError("Tarea demasiado larga para Jev; no se enviará contexto truncado")
        body, lookup = build_request(project=project, task=task, mode=mode, choices=choices,
                                     usage=usage, model=str(config.get("model", "jev-latest")),
                                     selection_contract=selection_contract, complexity=complexity)
        if selection_contract is not None:
            record["selection_contract"] = body["state"]["selection_contract"]
        from .master_orchestration import advisory_options, add_advisory_question
        advisors = advisory_options(project) if allow_advisory else {}
        if allow_advisory:
            advisors = constrain_advisors(advisors, user_override)
        add_advisory_question(body, advisors)
        annotate_request(body, user_override, advisor_question='advisory' if allow_advisory else None)
        if len(json.dumps(body).encode("utf-8")) > 150000:
            raise ConfigError("Contexto Jev excede el límite local; no se truncará el catálogo")
        _reserve(decision_id, config)
        record["status"] = "requested"
        record["catalog_format"] = CATALOG_FORMAT
        _write(record)  # Durable before the paid request. Failure stops dispatch.
        audit("jev", "decision_requested", correlation_id=correlation,
              decision_id=decision_id, candidate_count=len(choices),
              task_sha256=record["task_hash"], mode=mode)
        from .resource_menu import decision_trace
        decision_trace(project, choices, usage, stage='catalog', record=record, advisors=advisors)
        decision_started = time.monotonic()
        payload = jev_router._send_request(body, config)
        record["decision_duration_seconds"] = round(time.monotonic() - decision_started, 3)
        record["usage"] = payload.get("usage")
        record["model"] = payload.get("model")
        answer = jev_router._answer(payload, "resource")
        label, confidence = answer.get("choice"), answer.get("confidence")
        dispatch = jev_router._answer(payload, "dispatch")
        dispatch_label, dispatch_confidence = dispatch.get("choice"), dispatch.get("confidence")
        reason = jev_router._answer(payload, "reason").get("choice")
        allowed_labels = set(lookup)
        # Keep only catalogue labels and numeric metadata, not provider text.
        probabilities = answer.get("probabilities", {})
        record["answer"] = {"choice": label if label in allowed_labels else "invalid",
            "confidence": confidence if type(confidence) in (int, float) and math.isfinite(confidence) else None,
            "reason": reason if reason in {"economy", "capability", "headroom", "quality", "hold"} else "unknown",
            "probabilities": {key: value for key, value in probabilities.items()
                              if key in allowed_labels and type(value) in (int, float) and math.isfinite(value) and 0 <= value <= 1}
                              if isinstance(probabilities, dict) else {}}
        dispatch_probabilities = dispatch.get("probabilities", {})
        record["dispatch"] = {
            "choice": dispatch_label if dispatch_label in {"proceed", "hold"} else "invalid",
            "confidence": dispatch_confidence if type(dispatch_confidence) in (int, float) and math.isfinite(dispatch_confidence) else None,
            "probabilities": {key: value for key, value in dispatch_probabilities.items()
                              if key in {"proceed", "hold"} and type(value) in (int, float) and math.isfinite(value) and 0 <= value <= 1}
                              if isinstance(dispatch_probabilities, dict) else {},
        }
        valid_dispatch = not (dispatch_label not in {"proceed", "hold"}
                or type(dispatch_confidence) not in (int, float)
                or not math.isfinite(dispatch_confidence) or not 0 <= dispatch_confidence <= 1)
        gate_probabilities = record["dispatch"]["probabilities"]
        tied_dispatch = (set(gate_probabilities) == {"proceed", "hold"}
                         and gate_probabilities["proceed"] == gate_probabilities["hold"])
        record["dispatch"]["assessment"] = ("invalid" if not valid_dispatch else
            "undetermined" if dispatch_confidence == 0 or tied_dispatch else dispatch_label)
        _write(record)
        if not valid_dispatch:
            raise ConfigError("Jev devolvió una decisión de asignación inválida; no se sustituye por shadow")
        if record["dispatch"]["assessment"] == "undetermined":
            raise ConfigError(f"Jev dejó la asignación indeterminada entre {len(choices)} recursos (confianza cero o empate); decisión {decision_id}. No se ejecuta ni se sustituye por shadow")
        if dispatch_label == "hold":
            raise ConfigError(f"Jev pidió detener la asignación entre {len(choices)} recursos en la evaluación de viabilidad; confianza {dispatch_confidence:.2f}, decisión {decision_id}")
        if type(confidence) not in (int, float) or not math.isfinite(confidence) or not 0 <= confidence <= 1:
            raise ConfigError("Jev devolvió una selección inválida; no se sustituye por shadow")
        if label not in lookup:
            raise ConfigError("Jev devolvió un recurso inválido; no se sustituye por shadow")
        selected = dict(lookup[label])
        if advisors:
            advisory = jev_router._answer(payload, 'advisory').get('choice')
            if user_override['advisor'] not in {'auto', 'none'} and advisory != user_override['advisor']:
                raise ConfigError('Jev no confirmó el Bridge elegido en /command; no se ejecuta una sustitución')
            if advisory not in {'none', *advisors}:
                raise ConfigError('Jev devolvio una asesoria invalida; no se envia ni sustituye')
            mode_options = body['questions'].get('advisor_mode',{}).get('criteria',{})
            mode_answer = jev_router._answer(payload,'advisor_mode') if mode_options else {}
            advisory_mode = mode_answer.get('choice') if mode_options else 'chat'
            mode_confidence = mode_answer.get('confidence')
            if advisory != 'none' and (advisory_mode not in advisors[advisory].get('supported_modes',['chat'])
                    or mode_options and (advisory_mode not in mode_options or type(mode_confidence) not in (int,float)
                        or not math.isfinite(mode_confidence) or not 0 < mode_confidence <= 1)
                    or user_override.get('advisor_mode','auto') != 'auto' and advisory_mode != user_override['advisor_mode']):
                raise ConfigError('Jev devolvió un modo Bridge no disponible o distinto al elegido; no se degrada')
            selected['advisory'] = advisory
            selected['advisory_mode'] = advisory_mode if advisory != 'none' else None
            record['advisory'] = advisory
            record['advisory_mode'] = selected['advisory_mode']
        selected["jev_decision_id"] = decision_id
        selected["selection_authority"] = "jev"
        selected["user_override"] = user_override
        record.update(status="selected", selected_profile=selected["profile"], confidence=confidence,
                      selected_resource=label,
                      reason=reason, agrees_with_shadow=selected["profile"] == record["shadow_profile"])
        _write(record)
        decision_trace(project, choices, usage, stage='selected', record=record, selected=selected)
        audit("jev", "decision_selected", correlation_id=correlation,
              decision_id=decision_id, profile=selected["profile"],
              pool=str(selected.get("pool") or "unknown"),
              reason_code=str(reason) if reason in {"economy", "capability", "headroom", "quality", "hold"} else "unknown",
              duration_ms=round(record["decision_duration_seconds"] * 1000),
              input_tokens=(record.get("usage") or {}).get("input_tokens") if isinstance(record.get("usage"), dict) else None,
              output_tokens=(record.get("usage") or {}).get("output_tokens") if isinstance(record.get("usage"), dict) else None)
        audit("programmatic", "shadow_compared", correlation_id=correlation,
              decision_id=decision_id, shadow_profile=record["shadow_profile"],
              profile=selected["profile"], matches_shadow=record["agrees_with_shadow"])
        return selected, {"available": True, "queried": True, "applied": True,
                          "effective_mode_name": "director", "authority": "jev",
                          "programmatic_mode": "shadow", "decision_id": decision_id,
                          "shadow_profile": record["shadow_profile"], "reason": reason,
                          "confidence": confidence, "usage": record.get("usage"), "model": record.get("model")}
    except Exception as exc:
        # Errors contain no credentials or provider response bodies.
        record.update(status="stopped", error=str(exc)[:300])
        _write(record)
        audit("jev", "decision_stopped", correlation_id=correlation,
              decision_id=decision_id, status="stopped", reason_code=type(exc).__name__)
        raise ConfigError(f"JEV DIRECTOR detenido: {exc}. Programático permanece SHADOW; sin cambio automático ni recarga.") from exc


def _reported_cost(usage: dict) -> float | None:
    for key in ("reported_cost_usd", "cost_usd", "charged_usd"):
        value = usage.get(key) if isinstance(usage, dict) else None
        if type(value) in (int, float) and math.isfinite(value) and value >= 0:
            return round(float(value), 6)
    return None


def record_outcome(decision_id: str, *, exit_code: int, duration_seconds: float, usage: dict,
                   verification: str = "not_independently_verified",
                   verification_evidence: str | None = None, packet_id: str | None = None,
                   request_id: str | None = None, completion_status: str | None = None) -> None:
    """Append outcome revisions; one Jev decision identifies one execution.

    Re-delivery is idempotent. Verification revisions remain auditable but do not
    become extra executions/cost samples. This records evidence, never training.
    """
    from pathlib import Path
    import re
    allowed = {"not_independently_verified", "verified_passed", "verified_failed"}
    if verification not in allowed:
        raise ValueError("invalid verification status")
    if (not isinstance(decision_id, str) or not re.fullmatch(r"[A-Za-z0-9._-]{1,96}", decision_id)
            or type(exit_code) is not int or type(duration_seconds) not in (int, float)
            or not math.isfinite(duration_seconds) or duration_seconds < 0 or not isinstance(usage, dict)):
        raise ValueError("invalid execution outcome")
    for value in (packet_id, request_id, completion_status):
        if value is not None and (not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9._-]{1,96}", value)):
            raise ValueError("invalid outcome metadata")
    evidence_hash = None
    if verification != "not_independently_verified":
        if not isinstance(verification_evidence, str):
            raise ValueError("verified outcome requires existing file evidence")
        evidence = Path(verification_evidence)
        if (not evidence.is_absolute() or not evidence.is_file()
                or not 0 < evidence.stat().st_size <= 2_000_000):
            raise ValueError("verified outcome requires bounded existing file evidence")
        if verification == "verified_passed" and exit_code != 0:
            raise ValueError("failed execution cannot be verified passed")
        verification_evidence = str(evidence.resolve())
        evidence_hash = hashlib.sha256(evidence.read_bytes()).hexdigest()
    from .execution_feedback import usage_status
    record = {"exit_code": exit_code, "duration_seconds": duration_seconds, "usage": usage,
              "usage_status": usage_status(usage),
              "reported_cost_usd": _reported_cost(usage), "verification": verification,
              "verification_evidence": verification_evidence,
              "verification_evidence_sha256": evidence_hash,
              "packet_id": packet_id, "request_id": request_id, "completion_status": completion_status}
    with closing(_database()) as db, db:
        db.execute("BEGIN IMMEDIATE")
        previous = db.execute("SELECT record FROM outcomes WHERE decision_id=? ORDER BY created DESC,rowid DESC LIMIT 1",
                              (decision_id,)).fetchone()
        if previous:
            previous = json.loads(previous[0])
            if previous.get("exit_code") != exit_code or previous.get("duration_seconds") != duration_seconds:
                raise ValueError("execution facts cannot change in a verification revision")
            for key in ("packet_id", "request_id"):
                if record[key] and previous.get(key) and record[key] != previous[key]:
                    raise ValueError("outcome identity cannot change between revisions")
            for key in ("packet_id", "request_id", "completion_status"):
                record[key] = record[key] or previous.get(key)
            def merge_usage(before, after):
                merged = dict(before)
                for key, value in after.items():
                    if key in merged and isinstance(merged[key], dict) and isinstance(value, dict):
                        merged[key] = merge_usage(merged[key], value)
                    elif key in merged and merged[key] != value:
                        raise ValueError("reported usage cannot change in a verification revision")
                    else:
                        merged[key] = value
                return merged
            record["usage"] = merge_usage(previous.get("usage", {}), usage)
            record["usage_status"] = usage_status(record["usage"])
            if (record["reported_cost_usd"] is not None and previous.get("reported_cost_usd") is not None
                    and record["reported_cost_usd"] != previous["reported_cost_usd"]):
                raise ValueError("reported cost cannot change in a verification revision")
            if record["reported_cost_usd"] is None:
                record["reported_cost_usd"] = previous.get("reported_cost_usd")
            # A repeated process receipt must not erase later verification.
            if verification == "not_independently_verified" and previous.get("verification") in {"verified_passed", "verified_failed"}:
                for key in ("verification", "verification_evidence", "verification_evidence_sha256"):
                    record[key] = previous.get(key)
            if record == previous:
                return
        db.execute("INSERT INTO outcomes VALUES (?,?,?)", (decision_id, time.time(), json.dumps(record)))
    from .master_telemetry import record as audit
    audit("jev", "execution_outcome", correlation_id=record.get("request_id") or decision_id,
          decision_id=decision_id, exit_code=exit_code,
          duration_ms=round(duration_seconds * 1000), verification=record["verification"],
          cost_usd=record["reported_cost_usd"])


def summary(root=None) -> dict:
    """Read-only evidence for later evaluation; does not train or auto-promote."""
    path = ((root / "jev") if root is not None else jev_router._state_path().parent) / "director.sqlite"
    if not path.is_file():
        return {"decisions": 0, "outcomes": 0, "automatic_takeover": False}
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        rows = [json.loads(r[0]) for r in db.execute("SELECT record FROM decisions ORDER BY created DESC LIMIT 500")]
        outcome_events = [(r[0], json.loads(r[1])) for r in
                          db.execute("SELECT decision_id,record FROM outcomes ORDER BY created,rowid")]
    # Historical revisions (including legacy duplicate deliveries) count once.
    latest_outcomes = {decision_id: record for decision_id, record in outcome_events}
    outcome_rows = list(latest_outcomes.values())
    selected = [r for r in rows if r.get("status") == "selected"]
    token_usage = sum(r.get("usage", {}).get("input_tokens", 0) + r.get("usage", {}).get("output_tokens", 0)
                      for r in rows if isinstance(r.get("usage"), dict))
    decision_durations = [r["decision_duration_seconds"] for r in selected
                          if type(r.get("decision_duration_seconds")) in (int, float)]
    execution_durations = [r["duration_seconds"] for r in outcome_rows
                           if type(r.get("duration_seconds")) in (int, float)]
    reported_costs = [r["reported_cost_usd"] for r in outcome_rows
                      if type(r.get("reported_cost_usd")) in (int, float)]
    return {"decisions": len(rows), "selected": len(selected),
            "disagreements": sum(r.get("agrees_with_shadow") is False for r in selected),
            "outcomes": len(outcome_rows), "outcome_events": len(outcome_events), "reported_tokens": token_usage,
            "average_decision_seconds": (round(sum(decision_durations) / len(decision_durations), 3)
                                         if decision_durations else None),
            "average_execution_seconds": (round(sum(execution_durations) / len(execution_durations), 3)
                                          if execution_durations else None),
            "reported_cost_usd": (round(sum(reported_costs), 6) if reported_costs else None),
            "verified_passed": sum(r.get("verification") == "verified_passed" for r in outcome_rows),
            "verified_failed": sum(r.get("verification") == "verified_failed" for r in outcome_rows),
            "unverified": sum(r.get("verification", "not_independently_verified") == "not_independently_verified" for r in outcome_rows),
            "recent_outcomes": [{"decision_id": key, **{field: value.get(field) for field in
                ("packet_id", "request_id", "exit_code", "completion_status", "verification", "reported_cost_usd")}}
                for key, value in list(latest_outcomes.items())[-20:]],
            "worker_usage_reported": sum(r.get("usage_status") == "reported" for r in outcome_rows),
            "worker_usage_not_reported": sum(r.get("usage_status") != "reported" for r in outcome_rows),
            "shadow_verified_outcomes": sum(latest_outcomes.get(r.get("decision_id"), {}).get("verification") == "verified_passed" for r in selected),
            "evidence_kind": "production_observations", "trained": False,
            "automatic_takeover": False}
