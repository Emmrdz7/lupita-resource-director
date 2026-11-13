from __future__ import annotations

import hashlib
import json
import math
import os
import re
import sys
import time
import uuid
from contextlib import contextmanager
import subprocess
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .config import config_dir, control_root


DEFAULT_CONFIG: dict[str, Any] = {
    "version": 1,
    "enabled": False,
    "mode": "shadow",
    "auto_promote_to_guarded": False,
    "min_shadow_successes": 20,
    "max_api_failure_rate": 0.10,
    "api_url": "https://api.typesafe.ai/v1/systemone",
    "model": "jev-latest",
    "timeout_seconds": 7.0,
    "max_state_chars": 6000,
    "min_task_chars": 120,
    "request_total_timeout_seconds": 2.5,
    "cache_ttl_seconds": 300,
    "cache_max_entries": 256,
    "max_calls_per_hour": 30,
    "max_calls_per_day": 200,
    "circuit_failure_threshold": 3,
    "circuit_cooldown_seconds": 60,
    "task_kind_confidence": 0.72,
    "strong_model_threshold": 0.70,
    "economy_bounded_threshold": 0.88,
    "economy_strong_max": 0.22,
    "economy_max_risk_score": 1,
    "mode_changes": {
        "allow_auto_review_to_build": True,
        "allow_auto_review_to_plan": True,
        "allow_auto_to_browser": False,
        "allow_critical_escalation": True,
    },
}

_COMPLEXITY_ORDER = {"simple": 0, "normal": 1, "complex": 2, "critical": 3}
_RISK_TO_COMPLEXITY = {0: "simple", 1: "normal", 2: "complex", 3: "critical"}


def _now() -> datetime:
    return datetime.now(timezone.utc).astimezone()


def _iso_now() -> str:
    return _now().isoformat(timespec="seconds")


def _root() -> Path:
    return control_root()


def _config_path() -> Path:
    # Authority is project-local. A global legacy guarded configuration must
    # never silently replace this project's explicitly enabled AI director.
    return config_dir() / "jev.json"



def _state_path() -> Path:
    return config_dir().parent / "jev" / "state.json"


def _log_path() -> Path:
    return config_dir().parent / "jev" / "decisions.jsonl"


def _secret_path() -> Path:
    return _root() / "secrets" / "typesafe-api-key.dpapi"


def _load_json(path: Path, default: Any) -> Any:
    try:
        if path.exists():
            return json.loads(path.read_text(encoding="utf-8-sig"))
    except Exception:
        pass
    return default


def _save_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + f".{os.getpid()}.{uuid.uuid4().hex}.tmp")
    try:
        tmp.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def load_config() -> dict[str, Any]:
    raw = _load_json(_config_path(), {})
    data = json.loads(json.dumps(DEFAULT_CONFIG))
    if isinstance(raw, dict):
        for key, value in raw.items():
            if key == "mode_changes" and isinstance(value, dict):
                data["mode_changes"].update(value)
            else:
                data[key] = value
    return data


def load_state() -> dict[str, Any]:
    raw = _load_json(_state_path(), {})
    if not isinstance(raw, dict):
        raw = {}
    raw.setdefault("successful_calls", 0)
    raw.setdefault("failed_calls", 0)
    raw.setdefault("shadow_successes", 0)
    raw.setdefault("auto_promoted_guarded", False)
    raw.setdefault("last_success_at", None)
    raw.setdefault("last_error_at", None)
    raw.setdefault("last_error", None)
    return raw


def _decrypt_dpapi_secret(timeout_seconds: float = 6.0) -> str | None:
    env = os.environ.get("TYPESAFE_API_KEY")
    if env and env.strip():
        return env.strip()

    path = _secret_path()
    if not path.exists() or os.name != "nt":
        return None

    powershell = os.environ.get("SystemRoot")
    executable = str(Path(powershell) / "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe") if powershell else "powershell.exe"
    script = (
        "$ErrorActionPreference='Stop';"
        "$securityModule=[IO.Path]::Combine($PSHOME,'Modules','Microsoft.PowerShell.Security','Microsoft.PowerShell.Security.psd1');"
        "Import-Module -Name $securityModule -Force -ErrorAction Stop;"
        f"$s=Get-Content -LiteralPath '{str(path).replace("'", "''")}' -Raw | ConvertTo-SecureString;"
        "$p=[Runtime.InteropServices.Marshal]::SecureStringToBSTR($s);"
        "try {[Runtime.InteropServices.Marshal]::PtrToStringBSTR($p)} finally {[Runtime.InteropServices.Marshal]::ZeroFreeBSTR($p)}"
    )
    try:
        completed = subprocess.run(
            [executable, "-NoProfile", "-NonInteractive", "-Command", script],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=max(0.01, min(6.0, timeout_seconds)),
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except Exception:
        return None
    if completed.returncode != 0:
        return None
    value = completed.stdout.strip()
    return value or None


def key_configured() -> bool:
    return bool(os.environ.get("TYPESAFE_API_KEY", "").strip()) or _secret_path().exists()


def _append_log(record: dict[str, Any]) -> None:
    try:
        path = _log_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n")
    except Exception:
        pass


def effective_mode(config: dict[str, Any] | None = None, state: dict[str, Any] | None = None) -> str:
    config = config or load_config()
    state = state or load_state()
    requested = str(config.get("mode") or "shadow").strip().lower()
    if requested not in {"shadow", "guarded", "active", "director", "off"}:
        requested = "shadow"
    # Historical HTTP-success counters are not a semantic evaluation. A stale
    # auto_promoted_guarded flag never grants authority to influence routing.
    return requested


def status() -> dict[str, Any]:
    config = load_config()
    state = load_state()
    successes = int(state.get("shadow_successes") or 0)
    required = int(config.get("min_shadow_successes") or 20)
    return {
        "enabled": bool(config.get("enabled", False)),
        "configured": key_configured(),
        "requested_mode": str(config.get("mode") or "shadow"),
        "effective_mode": effective_mode(config, state),
        "shadow_successes": successes,
        "shadow_required": required,
        "successful_calls": int(state.get("successful_calls") or 0),
        "failed_calls": int(state.get("failed_calls") or 0),
        "last_success_at": state.get("last_success_at"),
        "last_error_at": state.get("last_error_at"),
        "last_error": state.get("last_error") if state.get("last_error") in _ERROR_CATEGORIES else None,
        "cache_hits": int(state.get("cache_hits") or 0),
        "shadow_decisions": _observed_decision_counter(state, "shadow_decisions"),
        "applied_decisions": _observed_decision_counter(state, "applied_decisions"),
        "decision_counters_observed_since": _decision_counter_since(state),
        "decision_counter_scope": "valid routing advice including cache, since instrumentation began",
        "applied_is_execution_receipt": False,
        "quality_or_savings_verified": False,
        "advice_deltas": _advice_delta_status(state),
        "local_call_usage": local_usage_status(),
        **_budget_status(config),
    }


def _decision_counter_since(state: dict) -> str | None:
    value = state.get("decision_counters_observed_since")
    if not isinstance(value, str) or len(value) > 80:
        return None
    try:
        stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return value if stamp.tzinfo is not None else None
    except ValueError:
        return None


def _observed_decision_counter(state: dict, name: str) -> int | None:
    value = state.get(name)
    return value if _decision_counter_since(state) is not None and type(value) is int and value >= 0 else None


def _budget_status(config: dict) -> dict:
    """Read shared local attempt capacity without a lock, mutation, or API call."""
    result = {
        "budget_remaining_hour": None, "budget_remaining_day": None,
        "breaker_open": None, "breaker_retry_after_seconds": None,
        "budget_metadata_available": False, "budget_scope": "shared credential across controllers",
        "budget_kind": "local request attempts; not provider credits",
    }
    try:
        now = _wall_time()
        state = _read_metadata(_controls_path())
        budget, breaker = state.get("budget", {}), state.get("breaker", {})
        if not isinstance(budget, dict) or not isinstance(breaker, dict):
            raise ValueError("Invalid routing controls")
        remaining = {}
        for unit, period, default in (("hour", int(now // 3600), 30), ("day", int(now // 86400), 200)):
            prior = budget.get(unit + "_period", period)
            if type(prior) is not int:
                raise ValueError("Invalid budget period")
            # Match admission: rollover resets usage, a clock rollback never does.
            used = 0 if period > prior else budget.get(unit + "_used", 0)
            if type(used) is not int or used < 0:
                raise ValueError("Invalid attempt count")
            limit = int(_setting(config, "max_calls_per_" + unit, default, 0, 10000))
            remaining["budget_remaining_" + unit] = max(0, limit - used)
        deadlines = [breaker.get(name, 0) for name in ("open_until", "half_open_until")]
        if any(type(v) not in (int, float) or not math.isfinite(v) or v < 0 for v in deadlines):
            raise ValueError("Invalid breaker deadline")
        until = max(deadlines)
        result.update(remaining, breaker_open=until > now,
                      breaker_retry_after_seconds=math.ceil(max(0, until - now)),
                      budget_metadata_available=True)
    except (OSError, ValueError, TypeError, OverflowError, JevUnavailable):
        pass
    return result


def _should_query(task: str, base_mode: str, base_complexity: str, config: dict[str, Any]) -> bool:
    if not bool(config.get("enabled", False)) or effective_mode(config) == "off":
        return False
    cleaned = task.strip()
    if not cleaned:
        return False
    if base_mode == "critical" and base_complexity == "critical":
        return False  # No upward risk headroom or permissible economy hint.
    minimum = int(_setting(config, "min_task_chars", 120, 0, 10000))
    # Length alone must never suppress short production/security/build work.
    return not (len(cleaned) < minimum and base_complexity == "simple" and base_mode in {"meeting", "review"})


def _provider_catalog_summary(project: str, *, max_chars: int = 1400) -> dict[str, Any]:
    """Expose bounded routing metadata without keys, URLs, or raw errors."""
    summary: dict[str, Any] = {"model_selection": "deterministic_router", "providers": []}
    try:
        from .vendor_runtime import catalog_status
        catalog = catalog_status(project)
        providers = catalog.get("providers", [])
        if not isinstance(providers, list):
            return summary
        identifier = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,79}\Z")
        for provider in providers[:16]:
            if not isinstance(provider, dict) or not identifier.fullmatch(str(provider.get("id") or "")):
                continue
            item = {"id": provider["id"], "enabled": provider.get("enabled") is True,
                    "available": provider.get("available") is True, "models": []}
            models = provider.get("models", [])
            if isinstance(models, list):
                for model in models[:4]:
                    if not isinstance(model, dict) or not identifier.fullmatch(str(model.get("id") or "")):
                        continue
                    item["models"].append({"id": model["id"], "available": model.get("available") is True,
                        "access_verified": model.get("access_verified") is True,
                        "task_qualified": model.get("task_qualified") is True})
            summary["providers"].append(item)
            if len(json.dumps(summary, separators=(",", ":"))) > max_chars:
                summary["providers"].pop()
                break
    except Exception:
        summary["available"] = False
    return summary


def _request_http(task: str, *, project: str, base_mode: str, base_complexity: str, config: dict[str, Any], deadline: float) -> dict[str, Any]:
    if config.get("api_url", DEFAULT_CONFIG["api_url"]) != DEFAULT_CONFIG["api_url"]:
        raise JevUnavailable("unsupported_endpoint")
    key = _decrypt_dpapi_secret(timeout_seconds=min(6.0, _remaining(deadline)))
    _remaining(deadline)
    if not key:
        raise JevUnavailable("credential_missing")

    max_chars = int(config.get("max_state_chars") or 6000)
    provider_catalog = json.dumps(_provider_catalog_summary(project, max_chars=min(1400, max_chars // 4)), separators=(",", ":"))
    state_text = (
        f"Project: {project}\n"
        f"Deterministic mode: {base_mode}\n"
        f"Deterministic complexity: {base_complexity}\n"
        "External API catalog (metadata only; advisory; project permissions and accuracy floors apply): "
        f"{provider_catalog}\n"
        f"User task:\n{task.strip()}"
    )[:max_chars]

    body = {
        "state": state_text,
        "model": str(config.get("model") or "jev-latest"),
        "questions": {
            "task_kind": {
                "type": "choice",
                "instructions": "Which work class best describes the task?",
                "criteria": {
                    "meeting": "Short communication, translation, meeting response, or lightweight status explanation.",
                    "review": "Read, inspect, validate, audit, summarize evidence, or answer a bounded factual question.",
                    "build": "Create, modify, implement, fix, execute, test, or change code/files/systems.",
                    "plan": "Architecture, design, research strategy, multi-step planning, or ambiguous analysis before execution.",
                    "browser": "Requires interacting with a browser or external UI such as ServiceNow, Teams, Slack, Looker, BigQuery, or Outlook.",
                    "critical": "Production outage, security incident, destructive/high-impact action, data-loss risk, or work where an incorrect result can materially harm the business.",
                },
            },
            "risk": {
                "type": "score",
                "instructions": "How much capability and verification does this task require to protect work accuracy?",
                "criteria": [
                    "Low: bounded, reversible, easy to verify, little consequence if retried.",
                    "Moderate: ordinary professional work requiring careful execution and verification.",
                    "High: complex, ambiguous, cross-system, production-impacting, or difficult to verify.",
                    "Critical: security, outage, destructive change, high business impact, or severe consequences if wrong.",
                ],
            },
            "needs_strong_model": {
                "type": "noul",
                "instructions": "A stronger reasoning model would materially reduce the risk of an incorrect or incomplete result for this task.",
            },
            "bounded_economical": {
                "type": "noul",
                "instructions": "This task is focused and bounded enough for an efficient economical worker, provided deterministic verification and the normal quality floor are still enforced.",
            },
        },
    }

    data = json.dumps(body).encode("utf-8")
    request = urllib.request.Request(
        str(config.get("api_url") or DEFAULT_CONFIG["api_url"]),
        data=data,
        method="POST",
        headers={
            "Authorization": f"Bearer {key}",
            "Content-Type": "application/json",
            "User-Agent": "AI-Control-Jev-Router/1.0",
        },
    )
    timeout = min(_setting(config, "timeout_seconds", 7, 0.05, 10), _remaining(deadline))
    try:
        with urllib.request.build_opener(_NoRedirect).open(request, timeout=timeout) as response:
            data = response.read(65537)
            _remaining(deadline)
            if len(data) > 65536:
                raise JevUnavailable("invalid_response")
            payload = json.loads(data.decode("utf-8"))
    except urllib.error.HTTPError as exc:
        raise
    except urllib.error.URLError as exc:
        raise JevUnavailable("connection_failed") from None

    if not isinstance(payload, dict):
        raise RuntimeError("TypeSafe returned a non-object response")
    return payload

def _request(task: str, *, project: str, base_mode: str, base_complexity: str,
             config: dict[str, Any], deadline: float | None = None) -> dict[str, Any]:
    deadline = deadline if deadline is not None else _monotonic() + _setting(config, "request_total_timeout_seconds", 2.5, 0.1, 10)
    if config.get("api_url", DEFAULT_CONFIG["api_url"]) != DEFAULT_CONFIG["api_url"]:
        raise JevUnavailable("unsupported_endpoint")
    lease = _admit(config, deadline)
    category = None
    started_at, started, received = _wall_time(), _monotonic(), None
    try:
        maximum = int(_setting(config, "max_state_chars", 6000, 100, 20000))
        worker_config = {key: config.get(key, DEFAULT_CONFIG.get(key)) for key in ("api_url", "model", "max_state_chars", "timeout_seconds")}
        body = {"task": task.strip()[:maximum], "project": project, "base_mode": base_mode,
                "base_complexity": base_complexity, "config": worker_config, "deadline": deadline}
        environment = dict(os.environ)
        environment["AI_CONTROL_ROOT"] = str(_root())
        completed = subprocess.run(_worker_command(), input=json.dumps(body), stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, text=True, encoding="utf-8", errors="replace", env=environment,
            timeout=_remaining(deadline), creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        _remaining(deadline)
        if completed.returncode != 0 or len(completed.stdout) > 65536:
            raise JevUnavailable("invalid_response")
        envelope = json.loads(completed.stdout)
        if not isinstance(envelope, dict):
            raise JevUnavailable("invalid_response")
        if envelope.get("ok") is not True:
            failure = JevUnavailable(envelope.get("error_category", "verification_failed"), envelope.get("http_status"))
            if failure.http_status is not None:
                failure.__cause__ = urllib.error.HTTPError(DEFAULT_CONFIG["api_url"], failure.http_status, "TypeSafe service error", {}, None)
            raise failure
        received = _safe_payload(envelope.get("payload", {}), config)
        return received
    except Exception as error:
        category = _error_category(error)
        if isinstance(error, JevUnavailable):
            raise
        raise JevUnavailable(category) from None
    finally:
        try:
            from .jev_telemetry import record_call
            record_call(_root(), request_id=lease, project=project, started_at=started_at,
                        elapsed_ms=(_monotonic() - started) * 1000, category=category, payload=received)
        except Exception:
            pass
        _finish_attempt(lease, config, category)


def _answer(payload: dict[str, Any], name: str) -> dict[str, Any]:
    answers = payload.get("answers")
    if not isinstance(answers, dict):
        return {}
    value = answers.get(name)
    return value if isinstance(value, dict) else {}


def _safe_director_payload(payload: dict, body: dict) -> dict:
    """Retain only catalog labels, bounded probabilities and provider usage."""
    from .jev_telemetry import safe_usage
    if not isinstance(payload, dict) or not isinstance(payload.get("answers"), dict):
        raise JevUnavailable("invalid_response")
    answers = {}
    for name, question in body["questions"].items():
        answer = _answer(payload, name)
        allowed = set(question["criteria"])
        if answer.get("choice") not in allowed:
            raise JevUnavailable("invalid_response")
        confidence = answer.get("confidence")
        if name in {"dispatch", "resource"} and (type(confidence) not in (int, float)
                or not math.isfinite(confidence) or not 0 <= confidence <= 1):
            raise JevUnavailable("invalid_response")
        clean = {"choice": answer["choice"]}
        if type(confidence) in (int, float) and math.isfinite(confidence) and 0 <= confidence <= 1:
            clean["confidence"] = confidence
        probabilities = answer.get("probabilities")
        if isinstance(probabilities, dict):
            clean["probabilities"] = {key: value for key, value in probabilities.items()
                if key in allowed and type(value) in (int, float)
                and math.isfinite(value) and 0 <= value <= 1}
        answers[name] = clean
    model = payload.get("model")
    return {"answers": answers, "usage": safe_usage(payload.get("usage")),
            "model": model if isinstance(model, str) and _SAFE_MODELS.fullmatch(model) else None}


def _director_http(body: dict, config: dict, deadline: float) -> dict:
    if config.get("api_url", DEFAULT_CONFIG["api_url"]) != DEFAULT_CONFIG["api_url"]:
        raise JevUnavailable("unsupported_endpoint")
    key = _decrypt_dpapi_secret(timeout_seconds=min(6.0, _remaining(deadline)))
    _remaining(deadline)
    if not key:
        raise JevUnavailable("credential_missing")
    request = urllib.request.Request(DEFAULT_CONFIG["api_url"],
        data=json.dumps(body, allow_nan=False).encode("utf-8"), method="POST",
        headers={"Authorization": "Bearer " + key, "Content-Type": "application/json",
                 "User-Agent": "AI-Control-Jev-Director/3.2"})
    with urllib.request.build_opener(_NoRedirect).open(request,
            timeout=min(_setting(config, "timeout_seconds", 7, .05, 10), _remaining(deadline))) as response:
        data = response.read(65537)
        _remaining(deadline)
        if len(data) > 65536:
            raise JevUnavailable("invalid_response")
        return _safe_director_payload(json.loads(data.decode("utf-8")), body)


def _send_request(body: dict[str, Any], config: dict[str, Any]) -> dict[str, Any]:
    """One AI choice, shared call budget, hard wall deadline, no retries."""
    if config.get("api_url", DEFAULT_CONFIG["api_url"]) != DEFAULT_CONFIG["api_url"]:
        raise JevUnavailable("unsupported_endpoint")
    if (not isinstance(body, dict) or not ({"dispatch", "resource", "reason"} <= set(body.get("questions", {})) <= {"dispatch", "resource", "reason", "advisor", "advisor_mode"})
            or any(q.get("type") != "choice" or not isinstance(q.get("criteria"), dict)
                   for q in body["questions"].values())):
        raise JevUnavailable("invalid_response")
    from .config import normalize_project
    project = normalize_project(body.get("state", {}).get("project"))
    deadline = _monotonic() + _setting(config, "request_total_timeout_seconds", 8, .1, 10)
    lease = _admit(config, deadline)
    started_at, started, received, category = _wall_time(), _monotonic(), None, None
    try:
        envelope = {"director_body": body, "config": {key: config.get(key, DEFAULT_CONFIG.get(key))
                    for key in ("api_url", "timeout_seconds")}, "deadline": deadline}
        serialized = json.dumps(envelope, allow_nan=False)
        if len(serialized.encode("utf-8")) > 160 * 1024:
            raise JevUnavailable("invalid_response")
        environment = dict(os.environ)
        environment["AI_CONTROL_ROOT"] = str(_root())
        completed = subprocess.run(_worker_command(), input=serialized, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, text=True, encoding="utf-8", errors="replace", env=environment,
            timeout=_remaining(deadline), creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        _remaining(deadline)
        if completed.returncode or len(completed.stdout) > 65536:
            raise JevUnavailable("invalid_response")
        reply = json.loads(completed.stdout)
        if not isinstance(reply, dict) or reply.get("ok") is not True:
            raise JevUnavailable(reply.get("error_category", "invalid_response") if isinstance(reply, dict) else "invalid_response",
                                 reply.get("http_status") if isinstance(reply, dict) else None)
        received = _safe_director_payload(reply.get("payload"), body)
        return received
    except Exception as error:
        category = _error_category(error)
        raise JevUnavailable(category, getattr(error, "http_status", None)) from None
    finally:
        from .jev_telemetry import record_call
        record_call(_root(), request_id=lease, project=project, started_at=started_at,
                    elapsed_ms=(_monotonic()-started)*1000, category=category, payload=received)
        _finish_attempt(lease, config, category)
        _record_outcome(success=category is None, current_mode="director", category=category)


def _bump_complexity(base: str, suggested: str) -> str:
    b = _COMPLEXITY_ORDER.get(base, 1)
    s = _COMPLEXITY_ORDER.get(suggested, b)
    return suggested if s > b else base


def _validate_payload(payload: dict[str, Any]) -> None:
    if not isinstance(payload, dict) or not isinstance(payload.get("answers"), dict):
        raise ValueError("Jev response requires structured answers")
    task_kind = _answer(payload, "task_kind")
    if task_kind.get("choice") not in {"meeting", "review", "build", "plan", "browser", "critical"}:
        raise ValueError("Jev task_kind is missing or invalid")
    for name, field, maximum in (("task_kind", "confidence", 1), ("risk", "score", 3),
                                  ("needs_strong_model", "noul", 1), ("bounded_economical", "noul", 1)):
        value = _answer(payload, name).get(field)
        if type(value) not in (int, float) or not math.isfinite(value) or not 0 <= value <= maximum:
            raise ValueError(f"Jev {name}.{field} must be a finite number in [0, {maximum}]")



def _promote_if_ready(config: dict[str, Any], state: dict[str, Any]) -> None:
    # Deliberately no automatic promotion: validated structure still does not
    # establish accuracy against a labelled risk/language evaluation corpus.
    state["auto_promoted_guarded"] = False


def _render_advice(payload: dict, *, project: str, config: dict, current_mode: str,
                   base_mode: str, base_complexity: str, requested_mode: str,
                   queried: bool, cached: bool) -> dict:
    task_kind = _answer(payload, "task_kind")
    risk = _answer(payload, "risk")
    strong = _answer(payload, "needs_strong_model")
    bounded = _answer(payload, "bounded_economical")

    suggested_mode = str(task_kind.get("choice") or "").strip().lower()
    mode_conf = float(task_kind.get("confidence") or 0.0)
    risk_score = math.ceil(float(risk.get("score") or 0.0))
    risk_score = max(0, min(3, risk_score))
    strong_noul = float(strong.get("noul") or 0.0)
    bounded_noul = float(bounded.get("noul") or 0.0)

    effective_task_mode = base_mode
    effective_complexity = base_complexity
    changes: list[str] = []

    # Accuracy guardrail: Jev can only increase risk/complexity. It cannot lower
    # a deterministic quality requirement.
    suggested_complexity = _RISK_TO_COMPLEXITY[risk_score]
    effective_complexity = _bump_complexity(effective_complexity, suggested_complexity)
    if effective_complexity != base_complexity:
        changes.append(f"complexity {base_complexity}->{effective_complexity}")

    if strong_noul >= float(config.get("strong_model_threshold") or 0.70):
        bumped = _bump_complexity(effective_complexity, "complex")
        if bumped != effective_complexity:
            changes.append(f"strong-model escalation {effective_complexity}->{bumped}")
            effective_complexity = bumped

    auto_requested = str(requested_mode or "auto").lower() == "auto"
    mode_cfg = config.get("mode_changes", {}) if isinstance(config.get("mode_changes"), dict) else {}
    threshold = float(config.get("task_kind_confidence") or 0.72)
    if auto_requested and mode_conf >= threshold:
        if suggested_mode == "critical" and bool(mode_cfg.get("allow_critical_escalation", True)):
            if effective_task_mode != "critical":
                changes.append(f"mode {effective_task_mode}->critical")
                effective_task_mode = "critical"
            effective_complexity = "critical"
        elif suggested_mode == "browser":
            # Informational only. Browser effects belong to the project-bound
            # browser helper, never to a classifier's routing suggestion.
            pass
        elif effective_task_mode == "review" and suggested_mode == "build" and bool(mode_cfg.get("allow_auto_review_to_build", True)):
            changes.append("mode review->build")
            effective_task_mode = "build"
        elif effective_task_mode == "review" and suggested_mode == "plan" and bool(mode_cfg.get("allow_auto_review_to_plan", True)):
            changes.append("mode review->plan")
            effective_task_mode = "plan"

    economy_hint = (
        bounded_noul >= float(config.get("economy_bounded_threshold") or 0.88)
        and strong_noul <= float(config.get("economy_strong_max") or 0.22)
        and risk_score <= int(config.get("economy_max_risk_score") or 1)
        and effective_complexity in {"simple", "normal"}
        and effective_task_mode not in {"critical"}
    )

    # Shadow decisions are logged only. Guarded/active may apply escalations and
    # economy tie-break hints, but never relax the quality floor.
    now_effective_mode = current_mode
    applied = now_effective_mode in {"guarded", "active"}
    if not applied:
        effective_task_mode = base_mode
        effective_complexity = base_complexity
        economy_hint = False

    result = {
        "available": True,
        "queried": queried,
        "cached": cached,
        "effective_mode_name": now_effective_mode,
        "base_mode": base_mode,
        "base_complexity": base_complexity,
        "suggested_mode": suggested_mode or None,
        "suggested_mode_confidence": round(mode_conf, 4),
        "risk_score": risk_score,
        "risk_expected_score": float(risk.get("score") or 0.0),
        "needs_strong_model": round(strong_noul, 4),
        "bounded_economical": round(bounded_noul, 4),
        "effective_mode": effective_task_mode,
        "effective_complexity": effective_complexity,
        "economy_hint": economy_hint,
        "applied": applied,
        "changes": changes if applied else [],
        "advice_changed": bool(applied and (changes or economy_hint)),
        "mode_or_complexity_changed": bool(applied and changes),
        "economy_hint_only": bool(applied and economy_hint and not changes),
        "reason": "guarded advice applied" if applied else "shadow only",
        "usage": payload.get("usage"),
        "model": payload.get("model"),
    }

    return result


def evaluate_route_advice(*, project: str, task: str, base_mode: str,
                          base_complexity: str, requested_mode: str = "auto") -> dict[str, Any]:
    config = load_config()
    current_mode = effective_mode(config)
    deadline = _monotonic() + _setting(config, "request_total_timeout_seconds", 2.5, 0.1, 10)
    default = {"available": False, "queried": False, "cached": False,
        "effective_mode_name": current_mode, "base_mode": base_mode, "base_complexity": base_complexity,
        "effective_mode": base_mode, "effective_complexity": base_complexity,
        "economy_hint": False, "applied": False, "reason": "not queried"}
    if not bool(config.get("enabled", False)):
        return {**default, "reason": "Jev disabled"}
    if not _should_query(task, base_mode, base_complexity, config):
        if base_mode == "critical" and base_complexity == "critical":
            return {**default, "available": True, "reason": "deterministic critical ceiling bypass"}
        return {**default, "available": True, "reason": "deterministic trivial-task bypass"}
    if not key_configured():
        return {**default, "reason": "WAITING_FOR_KEY"}
    signature = _cache_key(project=project, task=task, base_mode=base_mode, base_complexity=base_complexity,
                           requested_mode=requested_mode, config=config)
    lease = None
    queried = False
    try:
        payload, lease = _cache_begin(signature, config, deadline)
        cached = payload is not None
        if not cached:
            queried = True
            payload = _safe_payload(_request(task, project=project, base_mode=base_mode,
                                  base_complexity=base_complexity, config=config, deadline=deadline), config)
        result = _render_advice(payload, project=project, config=config, current_mode=current_mode,
            base_mode=base_mode, base_complexity=base_complexity, requested_mode=requested_mode, queried=queried, cached=cached)
        if lease:
            _cache_finish(signature, lease, payload, config)
        _record_outcome(success=None if cached else True, cached=cached, current_mode=current_mode, advice=result)
        _append_log({"ts": _iso_now(), "project_key": _fingerprint(project), "task_key": signature,
            "success": True, "cached": cached, "mode": current_mode, "applied": result["applied"],
            "suggested_mode": result["suggested_mode"], "risk_score": result["risk_score"],
            "advice_changed": result["advice_changed"], "mode_or_complexity_changed": result["mode_or_complexity_changed"],
            "economy_hint_only": result["economy_hint_only"]})
        return result
    except Exception as error:
        if lease:
            _cache_finish(signature, lease, None, config)
        category = _error_category(error)
        if queried and category not in {"budget_exhausted", "circuit_open", "controls_unavailable"}:
            _record_outcome(success=False, current_mode=current_mode, category=category)
        _append_log({"ts": _iso_now(), "project_key": _fingerprint(project), "task_key": signature,
                     "success": False, "category": category, "mode": current_mode})
        return {**default, "available": True, "queried": queried and category not in {"budget_exhausted", "circuit_open"},
                "reason": "fallback: " + category}


def probe() -> dict[str, Any]:
    config = load_config()
    if not bool(config.get("enabled", False)):
        return {"ok": False, "reason": "Jev disabled"}
    if not key_configured():
        return {"ok": False, "reason": "WAITING_FOR_KEY"}
    try:
        payload = _request(
            "Health-check only. No business action. Classify this as a bounded review task.",
            project="healthcheck",
            base_mode="review",
            base_complexity="simple",
            config=config,
        )
        _validate_payload(payload)
        return {
            "ok": True,
            "model": payload.get("model"),
            "usage": payload.get("usage"),
        }
    except Exception as exc:
        return {"ok": False, "reason": _error_category(exc)}


"""Embedded by the stage builder into the Jev router; metadata contains no task text."""

# These functions are module attributes for deterministic clock injection in tests.
_wall_time = time.time
_monotonic = time.monotonic
_CONTROL_VERSION = 2
_MAX_METADATA_BYTES = 512 * 1024
_SAFE_MODELS = re.compile(r"jev-[a-z0-9-]{1,40}\Z")
_ERROR_CATEGORIES = {"deadline_exceeded", "credential_missing", "authentication_failed", "rate_limited",
                     "service_http_error", "connection_failed", "invalid_response", "unsupported_endpoint",
                     "budget_exhausted", "circuit_open", "request_inflight", "controls_unavailable", "verification_failed"}


class JevUnavailable(RuntimeError):
    def __init__(self, category: str, http_status: int | None = None):
        self.category = category if category in _ERROR_CATEGORIES else "verification_failed"
        self.http_status = http_status if type(http_status) is int and 100 <= http_status <= 599 else None
        super().__init__(f"TypeSafe HTTP {self.http_status}" if self.http_status is not None else self.category)


def _setting(config: dict, name: str, default: float, minimum: float, maximum: float) -> float:
    value = config.get(name, default)
    if type(value) not in (int, float) or not math.isfinite(value):
        value = default
    return max(minimum, min(maximum, float(value)))


def _remaining(deadline: float) -> float:
    value = deadline - _monotonic()
    if value <= 0:
        raise JevUnavailable("deadline_exceeded")
    return value


def _fingerprint(value: object) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode()).hexdigest()


def _controls_path() -> Path:
    # The four controllers share one TypeSafe credential and one attempt budget.
    return _root() / "jev" / "routing-controls-v2.json"


def _cache_path() -> Path:
    # config_dir is already project-bound by each existing entry point.
    return config_dir().parent / "jev" / "advice-cache-v2.json"


@contextmanager
def _metadata_lock(path: Path, timeout: float = 0.05):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.with_suffix(path.suffix + ".lock").open("a+b") as stream:
        end = _monotonic() + timeout
        while True:
            try:
                stream.seek(0)
                if os.name == "nt":
                    import msvcrt
                    msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError:
                if _monotonic() >= end:
                    raise JevUnavailable("controls_unavailable")
                time.sleep(0.005)
        try:
            if os.fstat(stream.fileno()).st_size == 0:
                stream.write(b"0")
                stream.flush()
            yield
        finally:
            stream.seek(0)
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl
                fcntl.flock(stream.fileno(), fcntl.LOCK_UN)


def _read_metadata(path: Path) -> dict:
    if not path.exists():
        return {"version": _CONTROL_VERSION}
    try:
        if path.stat().st_size > _MAX_METADATA_BYTES:
            raise ValueError("metadata too large")
        value = json.loads(path.read_text(encoding="utf-8-sig"))
        if not isinstance(value, dict) or value.get("version") != _CONTROL_VERSION:
            raise ValueError("invalid metadata")
        return value
    except (OSError, ValueError, TypeError):
        raise JevUnavailable("controls_unavailable") from None


def _write_metadata(path: Path, value: dict) -> None:
    data = json.dumps(value, ensure_ascii=True, separators=(",", ":"))
    if len(data) > _MAX_METADATA_BYTES:
        raise JevUnavailable("controls_unavailable")
    _save_json(path, value)


def _safe_payload(payload: dict, config: dict) -> dict:
    _validate_payload(payload)
    answers = {}
    for name, fields in (("task_kind", ("choice", "confidence")), ("risk", ("score",)),
                         ("needs_strong_model", ("noul",)), ("bounded_economical", ("noul",))):
        answers[name] = {field: _answer(payload, name)[field] for field in fields}
    from .jev_telemetry import safe_usage
    usage = safe_usage(payload.get("usage"))
    model = payload.get("model") or config.get("model")
    return {"answers": answers, "usage": usage,
            "model": model if isinstance(model, str) and _SAFE_MODELS.fullmatch(model) else None}


def _cache_key(*, project: str, task: str, base_mode: str, base_complexity: str,
               requested_mode: str, config: dict) -> str:
    policy = {key: config.get(key) for key in ("api_url", "model", "max_state_chars", "mode",
              "task_kind_confidence", "strong_model_threshold", "economy_bounded_threshold",
              "economy_strong_max", "economy_max_risk_score", "mode_changes")}
    return _fingerprint([_CONTROL_VERSION, project, task.strip(), base_mode, base_complexity, requested_mode, policy])


def _cache_begin(signature: str, config: dict, deadline: float) -> tuple[dict | None, str | None]:
    path = _cache_path()
    now = _wall_time()
    ttl = _setting(config, "cache_ttl_seconds", 300, 0, 3600)
    with _metadata_lock(path, min(0.05, _remaining(deadline))):
        state = _read_metadata(path)
        entries = state.get("entries", {})
        inflight = state.get("inflight", {})
        if not isinstance(entries, dict) or not isinstance(inflight, dict):
            raise JevUnavailable("controls_unavailable")
        entries = {key: item for key, item in entries.items() if ttl > 0 and isinstance(item, dict)
                   and type(item.get("created")) in (int, float) and 0 <= now - item["created"] <= ttl}
        pending = inflight.get(signature)
        if signature in entries:
            payload = _safe_payload(entries[signature].get("payload", {}), config)
            return payload, None
        if isinstance(pending, dict) and type(pending.get("until")) in (int, float) and pending["until"] > now:
            raise JevUnavailable("request_inflight")
        inflight = {key: item for key, item in inflight.items() if isinstance(item, dict)
                    and type(item.get("until")) in (int, float) and item["until"] > now}
        if len(inflight) >= 64:
            raise JevUnavailable("controls_unavailable")
        lease = uuid.uuid4().hex
        inflight[signature] = {"lease": lease, "until": now + _remaining(deadline) + 1}
        state.update(entries=entries, inflight=inflight)
        _write_metadata(path, state)
        return None, lease


def _cache_finish(signature: str, lease: str, payload: dict | None, config: dict) -> None:
    path = _cache_path()
    try:
        with _metadata_lock(path):
            state = _read_metadata(path)
            inflight = state.get("inflight", {})
            if inflight.get(signature, {}).get("lease") != lease:
                return
            inflight.pop(signature, None)
            state["inflight"] = inflight
            if payload is not None:
                entries = state.get("entries", {})
                entries[signature] = {"created": _wall_time(), "payload": _safe_payload(payload, config)}
                maximum = int(_setting(config, "cache_max_entries", 256, 1, 1024))
                state["entries"] = dict(sorted(entries.items(), key=lambda item: item[1].get("created", 0), reverse=True)[:maximum])
            _write_metadata(path, state)
    except (OSError, ValueError, TypeError, JevUnavailable):
        pass


def _admit(config: dict, deadline: float) -> str:
    path = _controls_path()
    now = _wall_time()
    with _metadata_lock(path, min(0.05, _remaining(deadline))):
        state = _read_metadata(path)
        breaker = state.get("breaker", {})
        if not isinstance(breaker, dict):
            raise JevUnavailable("controls_unavailable")
        if breaker.get("open_until", 0) > now or breaker.get("half_open_until", 0) > now:
            raise JevUnavailable("circuit_open")
        hour = int(now // 3600)
        day = int(now // 86400)
        budget = state.get("budget", {})
        if not isinstance(budget, dict):
            raise JevUnavailable("controls_unavailable")
        # A clock rollback never resets a previously used budget bucket.
        for unit, period in (("hour", hour), ("day", day)):
            prior = budget.get(unit + "_period", period)
            if type(prior) is not int:
                raise JevUnavailable("controls_unavailable")
            if period > prior:
                budget[unit + "_used"] = 0
            budget[unit + "_period"] = max(period, prior)
            used = budget.get(unit + "_used", 0)
            if type(used) is not int or used < 0:
                raise JevUnavailable("controls_unavailable")
            limit = int(_setting(config, "max_calls_per_" + unit, 30 if unit == "hour" else 200, 0, 10000))
            if used >= limit:
                raise JevUnavailable("budget_exhausted")
            budget[unit + "_used"] = used + 1
        lease = uuid.uuid4().hex
        if breaker.get("consecutive_failures", 0) >= int(_setting(config, "circuit_failure_threshold", 3, 1, 10)):
            breaker["half_open_until"] = now + _remaining(deadline) + 1
            breaker["half_open_lease"] = lease
        state.update(budget=budget, breaker=breaker)
        _write_metadata(path, state)
        return lease


def _finish_attempt(lease: str, config: dict, category: str | None) -> None:
    try:
        with _metadata_lock(_controls_path()):
            state = _read_metadata(_controls_path())
            breaker = state.get("breaker", {})
            half_open = breaker.get("half_open_lease")
            if half_open and half_open != lease:
                return
            if category is None:
                breaker = {"consecutive_failures": 0, "open_until": 0, "half_open_until": 0}
            else:
                failed = int(breaker.get("consecutive_failures", 0)) + 1
                breaker.update(consecutive_failures=min(failed, 1000), last_category=category)
                threshold = int(_setting(config, "circuit_failure_threshold", 3, 1, 10))
                if failed >= threshold:
                    breaker["open_until"] = _wall_time() + _setting(config, "circuit_cooldown_seconds", 60, 1, 3600)
                breaker.pop("half_open_lease", None)
                breaker["half_open_until"] = 0
            state["breaker"] = breaker
            _write_metadata(_controls_path(), state)
    except (OSError, ValueError, TypeError, JevUnavailable):
        pass


def _error_category(error: Exception) -> str:
    if isinstance(error, JevUnavailable):
        return error.category
    if isinstance(error, (TimeoutError, subprocess.TimeoutExpired)):
        return "deadline_exceeded"
    if isinstance(error, urllib.error.HTTPError):
        return "authentication_failed" if error.code in (401, 403) else "rate_limited" if error.code == 429 else "service_http_error"
    if isinstance(error, urllib.error.URLError):
        return "connection_failed"
    if isinstance(error, (ValueError, TypeError, KeyError)):
        return "invalid_response"
    return "verification_failed"


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def _worker_command() -> list[str]:
    # Fixed program text and source path only. Tasks and credentials never enter argv.
    code = "import sys;sys.path.insert(0,sys.argv[1]);from work_control import jev_router;j=jev_router._worker_main();raise SystemExit(j)"
    return [sys.executable, "-B", "-c", code, str(Path(__file__).resolve().parents[1])]


def _worker_main() -> int:
    try:
        data = sys.stdin.buffer.read(160 * 1024 + 1)
        if len(data) > 160 * 1024:
            raise JevUnavailable("invalid_response")
        request = json.loads(data)
        if "director_body" in request:
            payload = _director_http(request["director_body"], request["config"], request["deadline"])
        else:
            payload = _request_http(request["task"], project=request["project"], base_mode=request["base_mode"],
                                    base_complexity=request["base_complexity"], config=request["config"], deadline=request["deadline"])
            payload = _safe_payload(payload, request["config"])
        envelope = {"ok": True, "payload": payload}
    except Exception as error:
        envelope = {"ok": False, "error_category": _error_category(error)}
        if isinstance(error, urllib.error.HTTPError):
            envelope["http_status"] = error.code
    print(json.dumps(envelope, ensure_ascii=True, separators=(",", ":")))
    return 0


def _record_outcome(*, success: bool | None = None, cached: bool = False, current_mode: str, category: str | None = None, advice=None) -> None:
    try:
        with _metadata_lock(_state_path()):
            state = load_state()
            # Count actual accepted advice, including cache reuse. Legacy transport
            # counters cannot establish past applied decisions and are not backfilled.
            if (cached or success is True) and current_mode in {"shadow", "guarded", "active"}:
                if "decision_counters_observed_since" not in state:
                    state.update(shadow_decisions=0, applied_decisions=0,
                                 decision_counters_observed_since=_iso_now())
                field = "shadow_decisions" if current_mode == "shadow" else "applied_decisions"
                observed = _observed_decision_counter(state, field)
                if observed is None:
                    raise ValueError("Invalid decision counter")
                state[field] = observed + 1
                if isinstance(advice, dict) and current_mode in {"guarded", "active"}:
                    if "advice_deltas_observed_since" not in state:
                        state.update(advice_deltas_observed_since=_iso_now(), changed_advice_decisions=0,
                                     escalation_decisions=0, economy_hint_only_decisions=0, unchanged_advice_decisions=0)
                    delta = "changed_advice_decisions" if advice.get("advice_changed") else "unchanged_advice_decisions"
                    state[delta] = int(state.get(delta, 0)) + 1
                    for condition, counter in (("mode_or_complexity_changed", "escalation_decisions"), ("economy_hint_only", "economy_hint_only_decisions")):
                        if advice.get(condition):
                            state[counter] = int(state.get(counter, 0)) + 1
            if cached:
                state["cache_hits"] = int(state.get("cache_hits", 0)) + 1
            elif success is True:
                for field in ("successful_calls", "transport_successes"):
                    state[field] = int(state.get(field, 0)) + 1
                if current_mode == "shadow":
                    state["shadow_successes"] = int(state.get("shadow_successes", 0)) + 1
                state["last_success_at"] = _iso_now()
                state["last_error"] = None
            elif success is False:
                state["failed_calls"] = int(state.get("failed_calls", 0)) + 1
                state["last_error_at"] = _iso_now()
                state["last_error"] = category if category in _ERROR_CATEGORIES else "verification_failed"
            state["auto_promoted_guarded"] = False
            _save_json(_state_path(), state)
    except (OSError, ValueError, TypeError, JevUnavailable):
        pass


def local_usage_status(project=None):
    from .jev_telemetry import summary
    return summary(_root(), project)


def _advice_delta_status(state):
    fields = ("changed_advice_decisions", "escalation_decisions", "economy_hint_only_decisions", "unchanged_advice_decisions")
    since = state.get("advice_deltas_observed_since")
    try:
        valid_since = isinstance(since, str) and len(since) <= 80 and datetime.fromisoformat(since.replace("Z", "+00:00")).tzinfo is not None
    except ValueError:
        valid_since = False
    if not valid_since or any(type(state.get(k)) is not int or state[k] < 0 for k in fields):
        return {"observed_since": None, "scope": "routing advice delta, not task execution or verified savings"}
    return {"observed_since": since, **{k: state[k] for k in fields}, "scope": "routing advice delta, not task execution or verified savings"}

