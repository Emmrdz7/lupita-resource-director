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
from typing import Any

from .config import ConfigError
from . import jev_router


CATALOG_FORMAT = "group-variant-v2-single-choice"
_GROUP_FIELDS = ("pool", "account_pool_id", "agent", "model", "cost_class", "quality_tier", "capabilities")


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


def operational_candidates(candidates: list[dict], usage: dict, resource_config: dict, mode: str) -> list[dict]:
    """Keep availability/user/account constraints, not heuristic quality floors."""
    disabled = {str(a).lower() for a in resource_config.get("disabled_agents", [])}
    pinned = resource_config.get("pinned_modes", {}).get(mode)
    result = []
    seen = set()
    for candidate in candidates:
        item = dict(candidate)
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
        values = {key: item.get(key) for key in _GROUP_FIELDS}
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
                  model: str) -> tuple[dict, dict[str, dict]]:
    """One atomic resource Choice; parallel questions cannot depend on each other."""
    catalog, pairs = build_catalog(choices)
    groups = catalog["groups"]
    if len(pairs) > 254:
        raise ConfigError("Catálogo Jev excede 254 trabajadores; no se truncó ni preseleccionó")
    lookup = {f"{group}_{variant}": item for (group, variant), item in pairs.items()}
    criteria = {f"{group}_{variant}":
                f"{groups[group]['model']} / {item.get('effort')} / {item['pool']}; exact group {group}, variant {variant} in state.catalog"
                for (group, variant), item in pairs.items()}
    criteria["hold"] = "No listed worker can investigate or perform this task, or an explicit operational restriction prevents all of them."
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
            "resource": {"type": "choice", "criteria": criteria,
                "instructions": "Which exact local worker (account, model AND effort together) should investigate and complete this task reliably with least unnecessary consumption? Every option names one complete valid pair in state.catalog. Compare the task, capabilities and pool headroom. Quality tiers are hints, not floors. Unknown quota is not unlimited. Use hold only when no listed worker can investigate or execute within the stated operational restrictions. No other question's answer is needed."},
            "reason": {"type": "choice", "criteria": {
                "economy": "Sufficient capability with economical effort",
                "capability": "Specific capability needed by this task",
                "headroom": "Available quota and resource distribution",
                "quality": "Complexity warrants stronger reasoning",
                "hold": "No suitable operational resource"},
                "instructions": "What is the main reason for your resource selection?"},
        },
    }
    return body, lookup


def choose(*, project: str, task: str, mode: str, complexity: str,
           candidates: list[dict], usage: dict, resource_config: dict,
           shadow: dict | None) -> tuple[dict, dict]:
    config = jev_router.load_config()
    choices = operational_candidates(candidates, usage, resource_config, mode)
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
        body, lookup = build_request(project=project, task=task, mode=mode, choices=choices,
                                     usage=usage, model=str(config.get("model", "jev-latest")))
        if len(json.dumps(body).encode("utf-8")) > 150000:
            raise ConfigError("Contexto Jev excede el límite local; no se truncará el catálogo")
        _reserve(decision_id, config)
        record["status"] = "requested"
        record["catalog_format"] = CATALOG_FORMAT
        _write(record)  # Durable before the paid request. Failure stops dispatch.
        audit("jev", "decision_requested", correlation_id=correlation,
              decision_id=decision_id, candidate_count=len(choices),
              task_sha256=record["task_hash"], mode=mode)
        decision_started = time.monotonic()
        payload = jev_router._send_request(body, config)
        record["decision_duration_seconds"] = round(time.monotonic() - decision_started, 3)
        record["usage"] = payload.get("usage")
        record["model"] = payload.get("model")
        answer = jev_router._answer(payload, "resource")
        label, confidence = answer.get("choice"), answer.get("confidence")
        reason = jev_router._answer(payload, "reason").get("choice")
        allowed_labels = set(lookup) | {"hold"}
        # Keep only catalogue labels and numeric metadata, not provider text.
        probabilities = answer.get("probabilities", {})
        record["answer"] = {"choice": label if label in allowed_labels else "invalid",
            "confidence": confidence if type(confidence) in (int, float) and math.isfinite(confidence) else None,
            "reason": reason if reason in {"economy", "capability", "headroom", "quality", "hold"} else "unknown",
            "probabilities": {key: value for key, value in probabilities.items()
                              if key in allowed_labels and type(value) in (int, float) and math.isfinite(value) and 0 <= value <= 1}
                              if isinstance(probabilities, dict) else {}}
        _write(record)
        if type(confidence) not in (int, float) or not math.isfinite(confidence) or not 0 <= confidence <= 1:
            raise ConfigError("Jev devolvió una selección inválida; no se sustituye por shadow")
        if label == "hold":
            raise ConfigError(f"Jev pidió detener la asignación entre {len(choices)} recursos; motivo {record['answer']['reason']}, confianza {confidence:.2f}, decisión {decision_id}")
        if label not in lookup:
            raise ConfigError("Jev devolvió un recurso inválido; no se sustituye por shadow")
        selected = dict(lookup[label])
        selected["jev_decision_id"] = decision_id
        selected["selection_authority"] = "jev"
        record.update(status="selected", selected_profile=selected["profile"], confidence=confidence,
                      selected_resource=label,
                      reason=reason, agrees_with_shadow=selected["profile"] == record["shadow_profile"])
        _write(record)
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
                   verification_evidence: str | None = None) -> None:
    allowed = {"not_independently_verified", "verified_passed", "verified_failed"}
    if verification not in allowed:
        raise ValueError("invalid verification status")
    record = {"exit_code": exit_code, "duration_seconds": duration_seconds, "usage": usage,
              "reported_cost_usd": _reported_cost(usage), "verification": verification,
              "verification_evidence": verification_evidence}
    with closing(_database()) as db, db:
        db.execute("INSERT INTO outcomes VALUES (?,?,?)", (decision_id, time.time(), json.dumps(record)))
    from .service_telemetry import active_correlation, record as audit
    audit("jev", "execution_outcome", correlation_id=active_correlation(decision_id),
          decision_id=decision_id, exit_code=exit_code,
          duration_ms=round(duration_seconds * 1000), verification=verification,
          cost_usd=record["reported_cost_usd"])


def summary(root=None) -> dict:
    """Read-only evidence for later evaluation; does not train or auto-promote."""
    path = ((root / "jev") if root is not None else jev_router._state_path().parent) / "director.sqlite"
    if not path.is_file():
        return {"decisions": 0, "outcomes": 0, "automatic_takeover": False}
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        rows = [json.loads(r[0]) for r in db.execute("SELECT record FROM decisions ORDER BY created DESC LIMIT 500")]
        outcome_rows = [json.loads(r[0]) for r in db.execute("SELECT record FROM outcomes")]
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
            "automatic_takeover": False}
