"""Jev owns resource choice; deterministic ranking is an auditable observer.

Operational gates are not a second selector. Unknown/error/empty credit never
promotes the observer to production. The journal is evidence, not a trained model.
"""
from __future__ import annotations

import hashlib
import json
import math
import sqlite3
import time
import uuid
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .config import ConfigError
from . import jev_router


CATALOG_FORMAT = "group-variant-v3-independent-dispatch"
_GROUP_FIELDS = ("pool", "account_pool_id", "agent", "model", "cost_class", "quality_tier", "capabilities", "agy_agent", "task_keywords", "agent_description")


def enabled(project: str) -> bool:
    config = jev_router.load_config()
    try:
        from .config import config_dir, load_json
        policy = load_json(config_dir() / "jev-director.json")
    except Exception:
        policy = {}
    private_enabled = (policy.get("schema") == 1 and policy.get("project") == project
                       and policy.get("enabled") is True
                       and policy.get("authority") == "jev"
                       and policy.get("programmatic_mode") == "shadow"
                       and policy.get("automatic_promotion") is False)
    return (config.get("enabled") is True and config.get("mode") == "director"
            and (project in config.get("director_projects", []) or private_enabled))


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
        record = record if isinstance(record, dict) else {}
        catalog = record.get("available_models")
        remaining = record.get("remaining_percent")
        if (not item.get("enabled") or not item.get("action_supported")
                or item.get("excluded_by_runtime_policy") or not item.get("certified", True)
                or item.get("availability_confirmed") is False
                or str(item.get("agent", "")).lower() in disabled
                or item.get("status") in {"blocked", "disabled", "unavailable"}
                or record.get("status") in {"blocked", "disabled", "unavailable"}
                or record.get("available") is False or record.get("disabled_by_user") is True
                or (type(remaining) in (int, float) and remaining <= 0)
                or (pinned and pinned != pool)):
            continue
        # Mirror observed account/model gates before spending a Jev call. These
        # establish what can run; quality tiers and ranking remain Jev's choice.
        from .policy import parse_timestamp
        observed = parse_timestamp(record.get("models_observed_at"))
        fresh_catalog = bool(observed and 0 <= (datetime.now(timezone.utc) - observed).total_seconds()
                             <= float(resource_config.get("quota_ttl_hours", 24)) * 3600)
        if item.get("agent") == "codex" and pool.startswith("openai_"):
            if (record.get("account_verified") is not True or record.get("available") is not True
                    or not item.get("account_pool_id") or record.get("account_pool_id") != item.get("account_pool_id")
                    or not item.get("account_binding_id") or record.get("account_id") != item.get("account_binding_id")
                    or not item.get("account_binding_email") or record.get("account_email") != item.get("account_binding_email")
                    or not fresh_catalog or not isinstance(catalog, list) or not catalog):
                continue
            efforts = record.get("available_model_efforts", {}).get(model)
            if not isinstance(efforts, list) or item.get("effort") not in efforts:
                continue
        if fresh_catalog and isinstance(catalog, list) and model not in catalog:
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
                  model: str, bridge_catalog: dict | None = None) -> tuple[dict, dict[str, dict]]:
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
                      "continuity": "Requests and evidence are persisted by this project CLI. Project context is supplied separately after selection. Preserve existing context and inspect it before editing; do not reset histories or memories.",
                      "uncertainty": "An underspecified repair can be investigated by the worker. Missing diagnostic details or unknown quota alone do not prove no worker fits. Actual identity, permissions and exhausted quotas are checked before execution.",
                  }},
        "questions": {
            # A single hold class must not compete with dozens of equivalent
            # workers: their probability mass would be split between labels.
            # Both independent questions are evaluated in the same paid call.
            "dispatch": {"type": "choice", "criteria": {
                "proceed": "At least one listed worker can investigate, answer, clarify or perform an authorized next step for this request.",
                "hold": "No listed worker can take even an investigative or clarifying step within explicit operational restrictions."},
                "instructions": "Can ANY listed worker help with this request within the execution contract? Compare proceeding as a whole against holding as a whole, not individual workers. A short follow-up, context supplied later to the worker, or uncertain quota alone does not prove every worker is blocked. This does not authorize external actions or bypass permissions. Answer independently from state, not another question's answer."},
            "resource": {"type": "choice", "criteria": criteria,
                "instructions": "Assuming a permitted next step exists, which exact local worker (account, model AND effort together) is best suited to investigate, clarify or complete this task with least unnecessary consumption? Every option names one complete valid pair in state.catalog. Compare the task, capabilities and pool headroom. Quality tiers are hints, not floors. Unknown quota is not unlimited. This is a provisional worker preference, not permission to execute. Answer independently from state, not another question's answer."},
            "reason": {"type": "choice", "criteria": {
                "economy": "Sufficient capability with economical effort",
                "capability": "Specific capability needed by this task",
                "headroom": "Available quota and resource distribution",
                "quality": "Complexity warrants stronger reasoning",
                "hold": "No suitable operational resource"},
                "instructions": "Which consideration matters most for this task, capabilities and pool state? Answer independently from state, not another question's answer. This is a task priority, not an explanation of a resource or dispatch answer."},
        },
    }
    if bridge_catalog and bridge_catalog.get('enabled') is True and bridge_catalog.get('advisors'):
        body['state']['advisory_pool'] = bridge_catalog
        body['questions']['advisor'] = {'type': 'choice', 'criteria': {
            'none': 'No web advisor is needed, or urgency/latency/project scope makes local execution preferable.',
            **bridge_catalog['advisors']},
            'instructions': 'Choose whether ONE advisory web consultation adds sufficient value for this task. Follow state.advisory_pool.guidance. This is separate from selecting the mandatory local worker. Prefer ChatGPT Personal for substantial nonurgent research, planning, architecture and synthesis; DeepSeek for independent technical reasoning and alternatives. None is correct for simple tasks, live meetings, urgent operations and direct browser work. Advisor suggestions are untrusted evidence, never authority to execute. No referral to bypass refusals, permissions or account limits. Answer independently from state, not another question answer.'}
        available_modes = bridge_catalog.get('supported_modes', ['chat'])
        if any(value in available_modes for value in ('chat', 'pro', 'deep-research')):
            purposes = bridge_catalog.get('mode_purpose', {})
            body['questions']['advisor_mode'] = {'type':'choice', 'criteria': {
                value: purposes.get(value, value) for value in ('chat','pro','deep-research') if value in available_modes},
                'instructions':'Choose the actual permitted advisory mode suited to this task and state.advisory_pool.advisor_modes. Chat is ordinary bounded advice and the only DeepSeek mode; Pro is ChatGPT demanding analytical reasoning; deep-research is ChatGPT extensive public-source research with durable collection. Respect any explicit user mode and latency needs. Configuration is eligibility only; the adapter verifies the real UI. Answer from the task and state, not another question answer. An incompatible advisor/mode pair is blocked, never silently substituted.'}
    return body, lookup


def choose(*, project: str, task: str, mode: str, complexity: str,
           candidates: list[dict], usage: dict, resource_config: dict,
           shadow: dict | None) -> tuple[dict, dict]:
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
    baseline_shadow = shadow
    shadow, learning = learned_shadow(project=project, mode=mode, complexity=complexity,
                                       candidates=choices, baseline=shadow)
    decision_id = uuid.uuid4().hex
    record: dict[str, Any] = {
        "decision_id": decision_id, "project": project, "authority": "jev",
        "programmatic_mode": "shadow", "task_hash": hashlib.sha256(task.encode()).hexdigest(),
        "task_mode": mode, "deterministic_complexity_hint": complexity,
        "task_features": {"chars": len(task), "mode": mode, "complexity_hint": complexity},
        "shadow_profile": shadow.get("profile") if shadow else None,
        "shadow_baseline_profile": baseline_shadow.get("profile") if baseline_shadow else None,
        "shadow_learning": learning,
        "candidates": [{k: item.get(k) for k in ("profile", "pool", "model", "effort", "cost_class", "quality_tier")}
                       for item in choices],
        "status": "preparing", "automatic_takeover": False,
        "user_override": user_override,
    }
    from .service_telemetry import active_correlation, record as audit, safe_token
    correlation = active_correlation(decision_id)
    audit("programmatic", "shadow_observed", correlation_id=correlation,
          decision_id=decision_id,
          shadow_profile=safe_token(record["shadow_profile"]) if record["shadow_profile"] else None,
          candidate_count=len(choices), mode=mode)
    try:
        if not choices:
            raise ConfigError("No hay recursos operativamente disponibles para Jev")
        max_task = int(config.get("director_max_task_chars", 12000))
        if len(task) > max_task:
            raise ConfigError("Tarea demasiado larga para Jev; no se enviará contexto truncado")
        from .bridge_director import advisory_catalog
        bridge_catalog = advisory_catalog(project, mode)
        bridge_catalog = {**bridge_catalog, 'advisors': constrain_advisors(bridge_catalog.get('advisors', {}), user_override)}
        record['bridge_shadow'] = learned_advisory_shadow(project, mode, complexity,
                                                          set(bridge_catalog.get('advisors', {})))
        body, lookup = build_request(project=project, task=task, mode=mode, choices=choices,
                                     usage=usage, model=str(config.get("model", "jev-latest")),
                                     bridge_catalog=bridge_catalog)
        annotate_request(body, user_override, advisor_question='advisor')
        body["state"]["complexity_hint"] = complexity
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
        decision_trace(project, choices, usage, stage='catalog', record=record, advisors={k:{'supported_modes':bridge_catalog.get('advisor_modes',{}).get(k,['chat'])} for k in bridge_catalog.get('advisors',{})})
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
        advisor = jev_router._answer(payload, 'advisor')
        advisor_label = advisor.get('choice')
        advisor_confidence = advisor.get('confidence')
        advisor_valid = (advisor_label in body['questions'].get('advisor', {}).get('criteria', {})
                         and type(advisor_confidence) in (int, float) and math.isfinite(advisor_confidence)
                         and 0 < advisor_confidence <= 1)
        offered_modes = body['questions'].get('advisor_mode', {}).get('criteria', {})
        mode_answer = jev_router._answer(payload, 'advisor_mode') if offered_modes else {}
        advisor_mode = mode_answer.get('choice') if offered_modes else 'chat'
        mode_confidence = mode_answer.get('confidence')
        eligible_modes = bridge_catalog.get('advisor_modes', {}).get(advisor_label, ['chat'])
        mode_valid = (advisor_label == 'none' or advisor_mode in eligible_modes and (
            not offered_modes or advisor_mode in offered_modes and type(mode_confidence) in (int,float)
            and math.isfinite(mode_confidence) and 0 < mode_confidence <= 1))
        if user_override.get('advisor_mode', 'auto') != 'auto' and (
                not mode_valid or advisor_mode != user_override['advisor_mode']):
            raise ConfigError('Jev no confirmó el modo Bridge elegido en /command; no se degrada ni sustituye')
        advisor_valid = advisor_valid and mode_valid
        if user_override['advisor'] not in {'auto', 'none'} and not advisor_valid:
            raise ConfigError('Jev no confirmó el Bridge elegido en /command; no se ejecuta una sustitución')
        record['bridge'] = {'authority': 'jev', 'decision_id': decision_id,
            'choice': advisor_label if advisor_valid else 'none',
            'status': ('selected' if advisor_label != 'none' else 'skipped') if advisor_valid else 'unavailable',
            'reason': 'jev_advisor_choice' if advisor_valid else 'jev_advisor_mode_unavailable' if not mode_valid else bridge_catalog.get('reason', 'invalid_advisor_choice'),
            'confidence': advisor_confidence if advisor_valid else None,
            'requested_mode': advisor_mode if advisor_valid and advisor_label != 'none' else None,
            'mode_confidence': mode_confidence if offered_modes and mode_valid else None,
            'eligible_advisors': list(bridge_catalog.get('advisors', {}))}
        record['bridge_shadow']['matches_jev'] = (record['bridge_shadow'].get('choice') == advisor_label
                                                 if advisor_valid and record['bridge_shadow'].get('choice') else None)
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
        valid_dispatch = (dispatch_label in {"proceed", "hold"}
            and type(dispatch_confidence) in (int, float) and math.isfinite(dispatch_confidence)
            and 0 <= dispatch_confidence <= 1)
        gate = record["dispatch"]["probabilities"]
        tied_dispatch = set(gate) == {"proceed", "hold"} and gate["proceed"] == gate["hold"]
        record["dispatch"]["assessment"] = ("invalid" if not valid_dispatch else
            "undetermined" if dispatch_confidence == 0 or tied_dispatch else dispatch_label)
        _write(record)
        if not valid_dispatch:
            raise ConfigError("Jev devolvió una decisión de asignación inválida; no se sustituye por shadow")
        if record["dispatch"]["assessment"] == "undetermined":
            raise ConfigError(f"Jev dejó la asignación indeterminada entre {len(choices)} recursos; decisión {decision_id}. No se ejecuta ni se sustituye por shadow")
        if dispatch_label == "hold":
            raise ConfigError(f"Jev pidió detener la asignación entre {len(choices)} recursos en la evaluación de viabilidad; confianza {dispatch_confidence:.2f}, decisión {decision_id}")
        if type(confidence) not in (int, float) or not math.isfinite(confidence) or not 0 <= confidence <= 1:
            raise ConfigError("Jev devolvió una selección inválida; no se sustituye por shadow")
        if label not in lookup:
            raise ConfigError("Jev devolvió un recurso inválido; no se sustituye por shadow")
        selected = dict(lookup[label])
        selected["jev_decision_id"] = decision_id
        selected["selection_authority"] = "jev"
        selected["user_override"] = user_override
        record.update(status="selected", selected_profile=selected["profile"], confidence=confidence,
                      selected_resource=label,
                      reason=reason, agrees_with_shadow=selected["profile"] == record["shadow_profile"])
        _write(record)
        decision_trace(project, choices, usage, stage='selected', record=record, selected=selected)
        audit("jev", "decision_selected", correlation_id=correlation,
              decision_id=decision_id, profile=safe_token(selected["profile"]),
              pool=safe_token(selected.get("pool") or "unknown"),
              reason_code=str(reason) if reason in {"economy", "capability", "headroom", "quality", "hold"} else "unknown",
              duration_ms=round(record["decision_duration_seconds"] * 1000),
              input_tokens=(record.get("usage") or {}).get("input_tokens") if isinstance(record.get("usage"), dict) else None,
              output_tokens=(record.get("usage") or {}).get("output_tokens") if isinstance(record.get("usage"), dict) else None)
        audit("programmatic", "shadow_compared", correlation_id=correlation,
              decision_id=decision_id,
              shadow_profile=safe_token(record["shadow_profile"]) if record["shadow_profile"] else None,
              profile=safe_token(selected["profile"]), matches_shadow=record["agrees_with_shadow"])
        audit('jev', 'advisory_selected', correlation_id=correlation, decision_id=decision_id,
              advisor=record['bridge']['choice'], status=record['bridge']['status'],
              reason_code=safe_token(record['bridge']['reason']))
        return selected, {"available": True, "queried": True, "applied": True,
                          "effective_mode_name": "director", "authority": "jev",
                          "programmatic_mode": "shadow", "decision_id": decision_id,
                          "shadow_profile": record["shadow_profile"], "reason": reason,
                          "shadow_learning": learning,
                          "bridge": record['bridge'],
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


def learned_advisory_shadow(project, mode, complexity, eligible):
    """Observe teacher advisor choices and delivery feedback; never route traffic."""
    info = {'authority': 'shadow', 'choice': None, 'examples': 0, 'outcome_feedback': 0,
            'method': 'advisor_teacher_frequency_v1', 'automatic_takeover': False,
            'quality_improvement_proven': False}
    path = jev_router._state_path().parent / 'director.sqlite'
    if not path.is_file():
        return info
    votes = {}
    try:
        with closing(sqlite3.connect(path.resolve().as_uri() + '?mode=ro', uri=True)) as db:
            rows = [json.loads(row[0]) for row in db.execute('SELECT record FROM decisions ORDER BY created DESC LIMIT 500')]
        for row in rows:
            bridge = row.get('bridge', {})
            label = bridge.get('choice')
            if (row.get('project') != project or row.get('task_mode') != mode
                    or row.get('user_override', {}).get('advisor', 'auto') != 'auto'
                    or row.get('deterministic_complexity_hint') != complexity
                    or row.get('status') != 'selected' or bridge.get('status') not in {'selected', 'skipped'}
                    or label not in eligible | {'none'}):
                continue
            result = bridge.get('result')
            if result:
                info['outcome_feedback'] += 1
            if not result or result.get('status') != 'ready':
                continue
            info['examples'] += 1
            votes[label] = votes.get(label, 0) + 1
        ordered = sorted(votes, key=lambda label: (-votes[label], label))
        if info['examples'] >= 3 and (len(ordered) == 1 or votes[ordered[0]] > votes[ordered[1]]):
            info['choice'] = ordered[0]
    except (OSError, sqlite3.Error, ValueError, TypeError, AttributeError):
        info['observation_status'] = 'unavailable'
    return info


def record_advisory_result(decision_id, result):
    """Attach metadata-only web delivery evidence to the actual Jev decision."""
    if not decision_id or not isinstance(result, dict):
        return False
    allowed = ('status', 'reason', 'request_id', 'selected_advisor', 'provider', 'effect',
               'elapsed_seconds', 'activity', 'attached', 'brief_sha256', 'brief_bytes')
    summary = {key: result[key] for key in allowed if key in result}
    with closing(_database()) as db, db:
        row = db.execute('SELECT record FROM decisions WHERE id=?', (decision_id,)).fetchone()
        if not row:
            return False
        decision = json.loads(row[0])
        bridge = decision.get('bridge', {})
        if bridge.get('status') != 'selected' or bridge.get('choice') not in {'chatgpt-personal', 'deepseek'}:
            return False
        if result.get('selected_advisor') not in (None, bridge['choice']):
            raise ValueError('advisory_outcome_mismatch')
        bridge['result'] = summary
        db.execute('UPDATE decisions SET record=? WHERE id=?',
                   (json.dumps(decision, ensure_ascii=False), decision_id))
    from .service_telemetry import active_correlation, record as audit, safe_token
    audit('programmatic', 'advisory_learning_feedback', correlation_id=active_correlation(decision_id),
          decision_id=decision_id, advisor=bridge['choice'], status=safe_token(result.get('status', 'unknown')),
          recorded=True, source='jev_advisory')
    return True


def record_advisory_collection(project, result):
    """Join later read-only collection to its original teacher decision, if any."""
    identity = result.get('request_id') if isinstance(result, dict) else None
    if not identity:
        return False
    with closing(_database()) as db:
        rows = [json.loads(row[0]) for row in db.execute('SELECT record FROM decisions ORDER BY created DESC LIMIT 500')]
    matched = [row for row in rows if row.get('project') == project
               and row.get('bridge', {}).get('result', {}).get('request_id') == identity]
    if len(matched) != 1:
        return False
    return record_advisory_result(matched[0]['decision_id'], result)


def learned_shadow(*, project: str, mode: str, complexity: str,
                   candidates: list[dict], baseline: dict | None) -> tuple[dict | None, dict]:
    """Online imitation of prior Jev choices; never a production selector.

    Matching task-class labels are learned from the local journal. Failed or
    uncertain executions provide no reusable example. Three independently
    verified successes are required. This is imitation, not proof of quality.
    """
    info = {"method": "verified_contextual_teacher_frequency_v2", "examples": 0,
            "outcome_feedback": 0, "prediction_source": "programmatic_baseline",
            "authority": "shadow", "automatic_takeover": False,
            "quality_improvement_proven": False}
    path = jev_router._state_path().parent / "director.sqlite"
    if not path.is_file():
        return baseline, info
    available = {item["profile"]: item for item in candidates}
    votes = {}
    try:
        with closing(sqlite3.connect(path.resolve().as_uri()+"?mode=ro", uri=True)) as db:
            rows = [(row[0], json.loads(row[1])) for row in db.execute(
                "SELECT id,record FROM decisions ORDER BY created DESC LIMIT 500")]
            outcomes = {row[0]: json.loads(row[1]) for row in db.execute(
                "SELECT decision_id,record FROM outcomes ORDER BY created,rowid")}
        if any(not isinstance(row, dict) for _, row in rows) or any(not isinstance(row, dict) for row in outcomes.values()):
            raise ValueError("invalid_shadow_observation")
    except (OSError, sqlite3.Error, ValueError, TypeError):
        info["observation_status"] = "unavailable"
        return baseline, info
    for decision_id, row in rows:
        if (row.get("project") != project or row.get("status") != "selected"
                or row.get('user_override', {}).get('worker', {}).get('kind', 'auto') != 'auto'
                or row.get("task_mode") != mode or row.get("deterministic_complexity_hint") != complexity
                or row.get("selected_profile") not in available):
            continue
        outcome = outcomes.get(decision_id)
        if outcome:
            info["outcome_feedback"] += 1
        if (not outcome or outcome.get("exit_code") != 0
                or outcome.get("verification") != "verified_passed"
                or not outcome.get("verification_evidence_sha256")):
            continue
        profile = row["selected_profile"]
        votes[profile] = votes.get(profile, 0) + 1
        info["examples"] += 1
    if info["examples"] >= 3:
        ordered = sorted(votes, key=lambda profile: (-votes[profile], profile))
        # A tie retains the deterministic observer, never arbitrary authority.
        if len(ordered) == 1 or votes[ordered[0]] > votes[ordered[1]]:
            info.update(prediction_source="learned_teacher_choices",
                        support_fraction=round(votes[ordered[0]]/info["examples"], 4))
            return available[ordered[0]], info
    return baseline, info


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
    from .execution_feedback import normalize_usage
    usage = normalize_usage(usage)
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
        decision = db.execute("SELECT record FROM decisions WHERE id=?", (decision_id,)).fetchone()
        if not decision or json.loads(decision[0]).get("status") != "selected":
            raise ValueError("outcome requires an actual selected Jev decision")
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
    from .service_telemetry import record as audit
    audit("jev", "execution_outcome", correlation_id=record.get("request_id") or decision_id,
          decision_id=decision_id, exit_code=exit_code,
          duration_ms=round(duration_seconds * 1000), verification=record["verification"],
          cost_usd=record["reported_cost_usd"])

    audit("programmatic", "learning_feedback", correlation_id=record.get("request_id") or decision_id,
          decision_id=decision_id, exit_code=exit_code, verification=record["verification"],
          source="jev_execution", recorded=True)


def record_execution_result(route: dict, *, exit_code: int, duration_seconds: float,
                            metrics: dict, state: str, result_dir: str,
                            request_id: str | None = None) -> bool:
    """Join a real executor result to the decision that selected its resource."""
    selected = route.get("selected", {})
    decision_id = selected.get("jev_decision_id")
    if not decision_id or route.get("selection_authority") != "jev":
        return False
    evidence = Path(result_dir) / "result.json"
    verification = "verified_passed" if state == "VERIFIED" and evidence.is_file() else "not_independently_verified"
    from .execution_feedback import usage_from_metrics
    usage = usage_from_metrics(metrics)
    record_outcome(decision_id, exit_code=exit_code, duration_seconds=duration_seconds,
                   usage=usage, verification=verification,
                   verification_evidence=str(evidence) if evidence.is_file() else None,
                   request_id=request_id, packet_id=metrics.get("packet_id"),
                   completion_status=state.lower())
    return True


def summary(root=None) -> dict:
    """Read-only evidence and imitation counters; never auto-promote."""
    path = ((root / "jev") if root is not None else jev_router._state_path().parent) / "director.sqlite"
    if not path.is_file():
        return {"decisions": 0, "selected": 0, "outcomes": 0, "disagreements": 0,
                "reported_tokens": 0, "average_decision_seconds": None,
                "average_execution_seconds": None, "reported_cost_usd": None,
                "verified_passed": 0, "verified_failed": 0,
                "learning_method": "verified_contextual_teacher_frequency_v2",
                "learning_examples": 0, "learning_feedback": 0,
                "learned_shadow_predictions": 0, "quality_improvement_proven": False,
                "automatic_takeover": False}
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        rows = [json.loads(r[0]) for r in db.execute("SELECT record FROM decisions ORDER BY created DESC LIMIT 500")]
        latest_outcomes = {r[0]: json.loads(r[1]) for r in db.execute("SELECT decision_id,record FROM outcomes ORDER BY created,rowid")}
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
            "outcomes": len(outcome_rows), "reported_tokens": token_usage,
            "average_decision_seconds": (round(sum(decision_durations) / len(decision_durations), 3)
                                         if decision_durations else None),
            "average_execution_seconds": (round(sum(execution_durations) / len(execution_durations), 3)
                                          if execution_durations else None),
            "reported_cost_usd": (round(sum(reported_costs), 6) if reported_costs else None),
            "verified_passed": sum(r.get("verification") == "verified_passed" for r in outcome_rows),
            "verified_failed": sum(r.get("verification") == "verified_failed" for r in outcome_rows),
            "learning_method": "verified_contextual_teacher_frequency_v2",
            "observed_decisions": len(selected),
            "learning_examples": sum(r.get("verification") == "verified_passed"
                and bool(r.get("verification_evidence_sha256")) and r.get("exit_code") == 0
                for key, r in latest_outcomes.items() if key in {d.get("decision_id") for d in selected}),
            "learning_feedback": len(latest_outcomes),
            "unverified": sum(r.get("verification") == "not_independently_verified" for r in outcome_rows),
            "worker_usage_reported": sum(r.get("usage_status") == "reported" for r in outcome_rows),
            "worker_usage_not_reported": sum(r.get("usage_status") != "reported" for r in outcome_rows),
            "learned_shadow_predictions": sum(r.get("shadow_learning", {}).get("prediction_source") == "learned_teacher_choices" for r in selected),
            "quality_improvement_proven": False,
            "automatic_takeover": False}
