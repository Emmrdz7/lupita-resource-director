from __future__ import annotations

import hashlib
import json
import os
import subprocess
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .config import control_root


DEFAULT_CONFIG: dict[str, Any] = {
    "version": 1,
    "enabled": False,
    "mode": "shadow",
    "auto_promote_to_guarded": True,
    "min_shadow_successes": 20,
    "max_api_failure_rate": 0.10,
    "api_url": "https://api.typesafe.ai/v1/systemone",
    "model": "jev-latest",
    "timeout_seconds": 7.0,
    "max_state_chars": 6000,
    "min_task_chars": 120,
    "task_kind_confidence": 0.72,
    "strong_model_threshold": 0.70,
    "economy_bounded_threshold": 0.88,
    "economy_strong_max": 0.22,
    "economy_max_risk_score": 1,
    "mode_changes": {
        "allow_auto_review_to_build": True,
        "allow_auto_review_to_plan": True,
        "allow_auto_to_browser": True,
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
    from .runtime_paths import read_config_path
    return read_config_path("jev.json")


def _state_path() -> Path:
    return _root() / "jev" / "state.json"


def _log_path() -> Path:
    return _root() / "jev" / "decisions.jsonl"


def _secret_path() -> Path:
    from .runtime_paths import jev_secret_path
    return jev_secret_path()


def _load_json(path: Path, default: Any) -> Any:
    try:
        if path.exists():
            return json.loads(path.read_text(encoding="utf-8-sig"))
    except Exception:
        pass
    return default


def _save_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    tmp.replace(path)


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


def _decrypt_dpapi_secret() -> str | None:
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
            timeout=6,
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
    if requested not in {"shadow", "guarded", "active", "off", "director"}:
        requested = "shadow"
    if requested == "shadow" and bool(state.get("auto_promoted_guarded")):
        return "guarded"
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
        "last_error": state.get("last_error"),
    }


def _should_query(task: str, base_mode: str, base_complexity: str, config: dict[str, Any]) -> bool:
    if not bool(config.get("enabled", False)):
        return False
    if effective_mode(config, load_state()) == "off":
        return False
    cleaned = task.strip()
    if not cleaned:
        return False
    min_chars = int(config.get("min_task_chars") or 120)
    if len(cleaned) < min_chars and base_complexity == "simple" and base_mode in {"meeting", "review"}:
        return False
    return True


def _request(task: str, *, project: str, base_mode: str, base_complexity: str, config: dict[str, Any]) -> dict[str, Any]:
    max_chars = int(config.get("max_state_chars") or 6000)
    state_text = (
        f"Project: {project}\n"
        f"Deterministic mode: {base_mode}\n"
        f"Deterministic complexity: {base_complexity}\n"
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

    return _send_request(body, config)


def _send_request(body: dict[str, Any], config: dict[str, Any]) -> dict[str, Any]:
    """One authenticated request; never retry or expose the credential."""
    key = _decrypt_dpapi_secret()
    if not key:
        raise RuntimeError("TypeSafe API key is not configured")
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
    timeout = float(config.get("timeout_seconds") or 7.0)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            payload = json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        raise RuntimeError(f"TypeSafe HTTP {exc.code}") from exc
    except urllib.error.URLError as exc:
        raise RuntimeError(f"TypeSafe connection error: {exc.reason}") from exc

    if not isinstance(payload, dict):
        raise RuntimeError("TypeSafe returned a non-object response")
    return payload


def _answer(payload: dict[str, Any], name: str) -> dict[str, Any]:
    answers = payload.get("answers")
    if not isinstance(answers, dict):
        return {}
    value = answers.get(name)
    return value if isinstance(value, dict) else {}


def _bump_complexity(base: str, suggested: str) -> str:
    b = _COMPLEXITY_ORDER.get(base, 1)
    s = _COMPLEXITY_ORDER.get(suggested, b)
    return suggested if s > b else base


def _promote_if_ready(config: dict[str, Any], state: dict[str, Any]) -> None:
    if str(config.get("mode") or "shadow").lower() != "shadow":
        return
    if not bool(config.get("auto_promote_to_guarded", True)):
        return
    required = int(config.get("min_shadow_successes") or 20)
    successes = int(state.get("shadow_successes") or 0)
    failures = int(state.get("failed_calls") or 0)
    total = max(1, int(state.get("successful_calls") or 0) + failures)
    failure_rate = failures / total
    if successes >= required and failure_rate <= float(config.get("max_api_failure_rate") or 0.10):
        state["auto_promoted_guarded"] = True
        state["auto_promoted_at"] = _iso_now()


def evaluate_route_advice(
    *,
    project: str,
    task: str,
    base_mode: str,
    base_complexity: str,
    requested_mode: str = "auto",
) -> dict[str, Any]:
    config = load_config()
    state = load_state()
    current_mode = effective_mode(config, state)
    default = {
        "available": False,
        "queried": False,
        "effective_mode_name": current_mode,
        "base_mode": base_mode,
        "base_complexity": base_complexity,
        "effective_mode": base_mode,
        "effective_complexity": base_complexity,
        "economy_hint": False,
        "applied": False,
        "reason": "not queried",
    }

    if not bool(config.get("enabled", False)):
        default["reason"] = "Jev disabled"
        return default
    if not key_configured():
        default["reason"] = "WAITING_FOR_KEY"
        return default
    if not _should_query(task, base_mode, base_complexity, config):
        default["available"] = True
        default["reason"] = "deterministic trivial-task bypass"
        return default

    task_hash = hashlib.sha256(task.encode("utf-8", errors="ignore")).hexdigest()[:16]
    try:
        payload = _request(
            task,
            project=project,
            base_mode=base_mode,
            base_complexity=base_complexity,
            config=config,
        )
        state["successful_calls"] = int(state.get("successful_calls") or 0) + 1
        state["last_success_at"] = _iso_now()
        state["last_error"] = None
        if current_mode == "shadow":
            state["shadow_successes"] = int(state.get("shadow_successes") or 0) + 1
        _promote_if_ready(config, state)
        _save_json(_state_path(), state)
    except Exception as exc:
        state["failed_calls"] = int(state.get("failed_calls") or 0) + 1
        state["last_error_at"] = _iso_now()
        state["last_error"] = str(exc)[:500]
        _save_json(_state_path(), state)
        default.update({"available": True, "queried": True, "reason": f"fallback: {exc}"})
        _append_log({
            "ts": _iso_now(), "project": project, "task_hash": task_hash,
            "success": False, "error": str(exc)[:500], "mode": current_mode,
            "base_mode": base_mode, "base_complexity": base_complexity,
        })
        return default

    task_kind = _answer(payload, "task_kind")
    risk = _answer(payload, "risk")
    strong = _answer(payload, "needs_strong_model")
    bounded = _answer(payload, "bounded_economical")

    suggested_mode = str(task_kind.get("choice") or "").strip().lower()
    mode_conf = float(task_kind.get("confidence") or 0.0)
    risk_score = int(round(float(risk.get("score") or 0.0)))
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
        elif suggested_mode == "browser" and bool(mode_cfg.get("allow_auto_to_browser", True)):
            if effective_task_mode in {"review", "plan", "build"}:
                changes.append(f"mode {effective_task_mode}->browser")
                effective_task_mode = "browser"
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
    post_state = load_state()
    now_effective_mode = effective_mode(config, post_state)
    applied = now_effective_mode in {"guarded", "active"}
    if not applied:
        effective_task_mode = base_mode
        effective_complexity = base_complexity
        economy_hint = False

    result = {
        "available": True,
        "queried": True,
        "effective_mode_name": now_effective_mode,
        "base_mode": base_mode,
        "base_complexity": base_complexity,
        "suggested_mode": suggested_mode or None,
        "suggested_mode_confidence": round(mode_conf, 4),
        "risk_score": risk_score,
        "needs_strong_model": round(strong_noul, 4),
        "bounded_economical": round(bounded_noul, 4),
        "effective_mode": effective_task_mode,
        "effective_complexity": effective_complexity,
        "economy_hint": economy_hint,
        "applied": applied,
        "changes": changes if applied else [],
        "reason": "guarded advice applied" if applied else "shadow only",
        "usage": payload.get("usage"),
        "model": payload.get("model"),
    }

    _append_log({
        "ts": _iso_now(),
        "project": project,
        "task_hash": task_hash,
        "success": True,
        "mode": now_effective_mode,
        "base_mode": base_mode,
        "base_complexity": base_complexity,
        "suggested_mode": suggested_mode or None,
        "suggested_mode_confidence": round(mode_conf, 4),
        "risk_score": risk_score,
        "needs_strong_model": round(strong_noul, 4),
        "bounded_economical": round(bounded_noul, 4),
        "effective_mode": effective_task_mode,
        "effective_complexity": effective_complexity,
        "economy_hint": economy_hint,
        "applied": applied,
        "usage": payload.get("usage"),
        "jev_model": payload.get("model"),
    })
    return result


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
        return {
            "ok": True,
            "model": payload.get("model"),
            "usage": payload.get("usage"),
        }
    except Exception as exc:
        return {"ok": False, "reason": str(exc)}
