"""Read-only pool panel for LupItA Master.

The prompt hot path reads bounded caches and local metadata only.  It never
starts a provider CLI, refresh process, browser, or model request.
"""
from __future__ import annotations

import hashlib
import importlib.util
import json
import math
import os
import re
import sqlite3
import sys
import time
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path
from typing import Any, Callable


STALE_SECONDS = 1800
JEV_STALE_SECONDS = 900
MAX_CACHE_BYTES = 2 * 1024 * 1024
ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")
ESC = "\x1b["
RESET = ESC + "0m"

LABEL_RGB = {
    "AGY GEMINI": (80, 230, 160),
    "AGY CLAUDE/GPT": (255, 185, 75),
    "CODEX PERSONAL": (80, 210, 255),
    "CODEX EMPRESA PREMIUM": (175, 145, 255),
    "CODEX EMPRESA STANDARD": (235, 180, 255),
    "JEV": (245, 170, 225),
    "OBSIDIAN": (185, 190, 205),
    "BRIDGE GPT PERSONAL": (110, 160, 255),
    "BRIDGE GPT EMPRESA STANDARD": (215, 195, 255),
    "BRIDGE GPT EMPRESA PREMIUM": (225, 240, 255),
    "BRIDGE DEEPSEEK": (130, 220, 230),
    "REMOTE CONTROL STATUS": (255, 215, 90),
}

CODEX_POOLS = (
    ("openai_personal", "personal", "CODEX PERSONAL"),
    ("openai_enterprise", "enterprise", "CODEX EMPRESA PREMIUM"),
    (
        "openai_enterprise_standard",
        "enterprise_standard",
        "CODEX EMPRESA STANDARD",
    ),
)

BRIDGE_SOURCES = (
    ("chatgpt_personal", "BRIDGE GPT PERSONAL"),
    ("chatgpt_enterprise_standard", "BRIDGE GPT EMPRESA STANDARD"),
    ("chatgpt_enterprise_premium", "BRIDGE GPT EMPRESA PREMIUM"),
    ("deepseek", "BRIDGE DEEPSEEK"),
)


@dataclass(frozen=True)
class PanelPaths:
    workspace_root: Path
    private_root: Path
    shared_root: Path


def panel_paths(
    workspace_root: Path,
    shared_root: Path,
    *,
    private_root: Path | None = None,
) -> PanelPaths:
    private = private_root or Path(
        os.environ.get("AI_CONTROL_ROOT")
        or workspace_root / "lupita" / ".lupita-state" / "runtime"
    )
    return PanelPaths(
        workspace_root=workspace_root.resolve(),
        private_root=Path(private).resolve(),
        shared_root=Path(shared_root).resolve(),
    )


def _load_json(path: Path, *, maximum: int = MAX_CACHE_BYTES) -> dict[str, Any]:
    """Read one bounded metadata document without following a file symlink."""
    try:
        if path.is_symlink() or not path.is_file() or path.stat().st_size > maximum:
            return {}
        value = json.loads(path.read_text(encoding="utf-8-sig"))
        return value if isinstance(value, dict) else {}
    except (OSError, UnicodeError, ValueError, RecursionError):
        return {}


def _number(value: Any) -> float | None:
    return float(value) if type(value) in (int, float) and math.isfinite(value) else None


def _disabled_accounts(shared_root: Path) -> set[str]:
    """The shared account registry, not cached usage, owns retirement state."""
    accounts = _load_json(shared_root / "config" / "codex-accounts.json").get("accounts", {})
    if not isinstance(accounts, dict):
        return set()
    return {key for key, row in accounts.items()
            if isinstance(row, dict) and row.get("enabled") is False}


def _timestamp(value: Any) -> float | None:
    numeric = _number(value)
    if numeric is not None:
        return numeric
    if not isinstance(value, str) or len(value) > 64:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.timestamp()
    except (ValueError, OSError, OverflowError):
        return None


def _clean(value: Any, limit: int = 180) -> str:
    if not isinstance(value, str):
        return ""
    return "".join(
        character if ord(character) >= 32 and ord(character) != 127 else " "
        for character in value
    )[:limit].strip()


def supports_color(
    *,
    env: dict[str, str] | None = None,
    stdout_isatty: bool | None = None,
) -> bool:
    env = os.environ if env is None else env
    if (
        "NO_COLOR" in env
        or env.get("TERM") == "dumb"
        or env.get("AI_CONTROL_STATUS_COLOR") == "0"
    ):
        return False
    if env.get("AI_CONTROL_STATUS_COLOR") == "1":
        return True
    return sys.stdout.isatty() if stdout_isatty is None else stdout_isatty


def _fg(rgb: tuple[int, int, int]) -> str:
    return ESC + "38;2;" + ";".join(map(str, rgb)) + "m"


def _label(label: str, color: bool) -> str:
    rgb = LABEL_RGB.get(label)
    return _fg(rgb) + ESC + "1m" + label + RESET if color and rgb else label


def _percent(value: Any, *, color: bool, stale: bool) -> str:
    numeric = _number(value)
    if numeric is None:
        return "no informado"
    numeric = max(0.0, min(100.0, numeric))
    text = f"{numeric:.2f}%"
    if not color:
        return text
    if stale:
        return _fg((155, 155, 165)) + text + RESET
    if numeric >= 75:
        rgb = (0, 255, 90)
    elif numeric >= 50:
        rgb = (255, 245, 0)
    elif numeric >= 25:
        rgb = (255, 120, 80)
    else:
        rgb = (255, 55, 80)
    return _fg(rgb) + ESC + "1m" + text + RESET


def _is_stale(record: dict[str, Any], now: float, seconds: int = STALE_SECONDS) -> bool:
    observed = _timestamp(
        record.get("observed_at")
        or record.get("quota_observed_at")
        or record.get("updated_at")
    )
    return observed is None or not 0 <= now - observed <= seconds


def _countdown(record: dict[str, Any], now: float) -> str:
    reset = _timestamp(record.get("resets_at", record.get("reset_at")))
    seconds = reset - now if reset is not None else _number(record.get("reset_in_seconds"))
    if seconds is None:
        return "reinicio no informado"
    if seconds <= 0:
        return "reinicio pendiente de actualizar"
    days, remainder = divmod(int(seconds), 86400)
    hours, remainder = divmod(remainder, 3600)
    minutes, secs = divmod(remainder, 60)
    return f"reinicia {days:02d}:{hours:02d}:{minutes:02d}:{secs:02d}"


def _normal_windows(record: dict[str, Any]) -> list[dict[str, Any]]:
    raw = record.get("windows")
    if not isinstance(raw, list):
        raw = record.get("quota_windows")
    result: list[dict[str, Any]] = []
    for item in raw if isinstance(raw, list) else []:
        if not isinstance(item, dict) or _number(item.get("remaining_percent")) is None:
            continue
        row = dict(item)
        if "resets_at" not in row and "reset_at" in row:
            row["resets_at"] = row["reset_at"]
        result.append(row)
    return result


def _usage_provider(usage: dict[str, Any], provider: str) -> dict[str, Any]:
    pools = usage.get("pools", {})
    record = pools.get(provider, {}) if isinstance(pools, dict) else {}
    if not isinstance(record, dict):
        return {}
    result = dict(record)
    result["windows"] = _normal_windows(record)
    result.setdefault("observed_at", record.get("quota_observed_at") or record.get("updated_at"))
    return result


def _cache_provider(cache: dict[str, Any], provider: str) -> dict[str, Any]:
    providers = cache.get("providers", {})
    record = providers.get(provider, {}) if isinstance(providers, dict) else {}
    return dict(record) if isinstance(record, dict) else {}


def _provider_verified(provider: str, record: dict[str, Any]) -> bool:
    windows = _normal_windows(record)
    if provider == "antigravity":
        return bool(windows)
    expected = provider.removeprefix("openai_")
    return (
        record.get("account_verified") is True
        and record.get("account_pool_id") == expected
        and bool(windows)
    )


def select_provider_record(
    provider: str,
    *,
    private_cache: dict[str, Any],
    shared_cache: dict[str, Any],
    private_usage: dict[str, Any] | None = None,
    shared_usage: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Choose the newest verified observation; private wins an exact tie."""
    candidates: list[dict[str, Any]] = []
    sources = (
        (_cache_provider(private_cache, provider), "runtime privado", 1),
        (_usage_provider(private_usage or {}, provider), "runtime privado", 1),
        (_cache_provider(shared_cache, provider), "cache compartida", 0),
        (_usage_provider(shared_usage or {}, provider), "cache compartida", 0),
    )
    for record, source, priority in sources:
        if not record:
            continue
        record = dict(record)
        record["windows"] = _normal_windows(record)
        record["_panel_source"] = source
        record["_panel_private"] = bool(priority)
        record["_panel_verified"] = _provider_verified(provider, record)
        record["_panel_observed"] = _timestamp(
            record.get("observed_at")
            or record.get("quota_observed_at")
            or record.get("updated_at")
        )
        candidates.append(record)
    if not candidates:
        return {}
    verified = [item for item in candidates if item["_panel_verified"]]
    available = verified or candidates
    return max(
        available,
        key=lambda item: (
            item["_panel_observed"] if item["_panel_observed"] is not None else float("-inf"),
            int(item["_panel_private"]),
        ),
    )


def _window_text(
    record: dict[str, Any],
    minutes: int,
    now: float,
    color: bool,
    *,
    pool: str | None = None,
) -> str:
    rows = [
        item
        for item in _normal_windows(record)
        if item.get("window_minutes") == minutes
        and (pool is None or item.get("pool") == pool)
    ]
    if not rows:
        return "no informado"
    row = min(rows, key=lambda item: float(item["remaining_percent"]))
    stale = _is_stale(record, now)
    return _percent(row["remaining_percent"], color=color, stale=stale) + " " + _countdown(row, now)


def _quota_lines(
    private_cache: dict[str, Any],
    shared_cache: dict[str, Any],
    private_usage: dict[str, Any],
    shared_usage: dict[str, Any],
    *,
    now: float,
    color: bool,
    disabled_accounts: set[str] | frozenset[str] = frozenset(),
) -> list[str]:
    result: list[str] = []
    agy = select_provider_record(
        "antigravity",
        private_cache=private_cache,
        shared_cache=shared_cache,
        private_usage=private_usage,
        shared_usage=shared_usage,
    )
    for pool, name in (("gemini", "AGY GEMINI"), ("claude_gpt", "AGY CLAUDE/GPT")):
        suffix = " [CACHE ANTIGUA]" if agy and _is_stale(agy, now) else ""
        result.append(
            f"{_label(name, color)}: 5h {_window_text(agy, 300, now, color, pool=pool)}"
            f" | sem {_window_text(agy, 10080, now, color, pool=pool)}{suffix}"
        )

    for provider, logical_id, name in CODEX_POOLS:
        if logical_id in disabled_accounts:
            continue
        record = select_provider_record(
            provider,
            private_cache=private_cache,
            shared_cache=shared_cache,
            private_usage=private_usage,
            shared_usage=shared_usage,
        )
        prefix = _label(name, color) + ": "
        if not record or not _provider_verified(provider, record):
            result.append(prefix + "PENDIENTE DE VERIFICAR CUENTA Y CUOTAS")
            continue
        suffix = " [CACHE ANTIGUA]" if _is_stale(record, now) else ""
        result.append(
            prefix
            + f"5h {_window_text(record, 300, now, color)}"
            + f" | sem {_window_text(record, 10080, now, color)}"
            + suffix
        )
    return result


def _first_json(paths: list[Path]) -> tuple[dict[str, Any], Path | None]:
    for path in paths:
        value = _load_json(path)
        if value:
            return value, path
    return {}, None


def _jev_provider_record(paths: PanelPaths, now: float) -> dict[str, Any]:
    candidates = []
    for private, path in (
        (True, paths.private_root / "runtime" / "jev-usage.json"),
        (True, paths.private_root / "jev-usage.json"),
        (False, paths.shared_root / "runtime" / "jev-usage.json"),
    ):
        record = _load_json(path, maximum=65536)
        if (
            record.get("schema_version") == 1
            and record.get("provider") == "typesafe"
            and record.get("verified") is True
            and record.get("source") == "https://console.typesafe.ai/usage"
            and _timestamp(record.get("observed_at")) is not None
        ):
            record = dict(record)
            record["_private"] = private
            candidates.append(record)
    if not candidates:
        return {}
    return max(
        candidates,
        key=lambda item: (_timestamp(item.get("observed_at")) or float("-inf"), int(item["_private"])),
    )


def _jev_local_state(paths: PanelPaths) -> dict[str, Any]:
    state, _ = _first_json(
        [
            paths.private_root / "jev" / "state.json",
            paths.private_root / "runtime" / "jev" / "state.json",
        ]
    )
    successes = state.get("successful_calls")
    failures = state.get("failed_calls")
    if type(successes) is int and successes >= 0 and type(failures) is int and failures >= 0:
        return {
            "attempts": successes + failures,
            "responses": successes,
            "last_call": state.get("last_success_at") or state.get("last_error_at"),
            "source": "runtime privado",
        }
    return _jev_local_sqlite(paths.shared_root / "runtime" / "jev-routing-usage.sqlite", "lupita")


def _jev_local_sqlite(path: Path, project: str) -> dict[str, Any]:
    try:
        if path.is_symlink() or not path.is_file() or path.stat().st_size > 8 * 1024 * 1024:
            return {}
        uri = path.resolve().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True, timeout=0.02)) as connection:
            if connection.execute("PRAGMA user_version").fetchone()[0] != 1:
                return {}
            row = connection.execute(
                "SELECT count(*),sum(outcome='success'),max(started_at) "
                "FROM calls WHERE project=?",
                (project,),
            ).fetchone()
        return {
            "attempts": row[0],
            "responses": row[1] or 0,
            "last_call": row[2],
            "source": "registro local del proyecto",
        }
    except (OSError, sqlite3.Error, ValueError, TypeError):
        return {}


def _jev_line(paths: PanelPaths, *, now: float, color: bool) -> str:
    config, _ = _first_json(
        [
            paths.private_root / "config" / "jev.json",
            paths.shared_root / "config" / "jev.json",
        ]
    )
    if config.get("enabled") is not True:
        mode = "OFF"
    else:
        mode = _clean(config.get("mode") or "shadow", 30).upper() or "SHADOW"
    parts = [f"modo {mode}"]
    if mode == "DIRECTOR":
        parts.append("programático SHADOW (sin relevo automático)")
        try:
            from .jev_director import summary
            observation = summary(paths.private_root)
            parts.append(f"decisiones {observation['decisions']} / resultados {observation['outcomes']}")
            parts.append(f"tokens director {observation.get('reported_tokens', 0)} (reportados)")
        except Exception:
            parts.append("registro de decisiones sin lectura")

    provider = _jev_provider_record(paths, now)
    usage = provider.get("usage", {}) if isinstance(provider.get("usage"), dict) else {}
    balance = provider.get("balance", {}) if isinstance(provider.get("balance"), dict) else {}
    requests = usage.get("requests")
    tokens = usage.get("tokens")
    amount = _number(balance.get("displayed_usd"))
    spend = _number(usage.get("estimated_spend_usd"))
    valid_provider = (
        type(requests) is int
        and requests >= 0
        and type(tokens) is int
        and tokens >= 0
        and amount is not None
        and amount >= 0
        and spend is not None
        and spend >= 0
        and balance.get("currency") == "USD"
    )
    if valid_provider:
        stale = _is_stale(provider, now, JEV_STALE_SECONDS)
        window_label = " 30d" if provider.get("window") == "last_30_days" else ""
        provider_text = (
            f"proveedor global{window_label}: {requests:,} solicitudes, {tokens:,} tok, "
            f"gasto est. ${spend:.12g}, saldo ${amount:.2f} USD"
        )
        if provider.get("stats_may_be_delayed") is True:
            provider_text += " (proveedor puede demorar estadisticas)"
        if stale:
            provider_text += " [CACHE ANTIGUA]"
        parts.append(provider_text)
    else:
        parts.append("proveedor global: sin lectura verificada")

    local = _jev_local_state(paths)
    if (
        type(local.get("attempts")) is int
        and local["attempts"] >= 0
        and type(local.get("responses")) is int
        and 0 <= local["responses"] <= local["attempts"]
    ):
        parts.append(
            f"{'asesoría anterior' if mode == 'DIRECTOR' else 'local lupita'}: {local['responses']} respuestas/{local['attempts']} intentos"
        )
    else:
        parts.append("local lupita: sin lectura")
    return _label("JEV", color) + ": " + " | ".join(parts)


def _obsidian_identity(config: dict[str, Any]) -> str | None:
    try:
        identity = {
            "schema": 1,
            "enabled": config.get("enabled") is True,
            "projects": config.get("projects", {}),
            "python": str(config.get("python", "")),
            "server": str(config.get("server", "")),
            "vault": str(config.get("vault", "")),
            "timeout_seconds": max(
                0.2, min(float(config.get("timeout_seconds", 6.0)), 12.0)
            ),
            "context_chars": max(200, min(int(config.get("context_chars", 1400)), 6000)),
        }
        raw = json.dumps(
            identity,
            sort_keys=True,
            ensure_ascii=False,
            separators=(",", ":"),
        ).encode("utf-8")
        return hashlib.sha256(raw).hexdigest()
    except (ValueError, TypeError):
        return None


def _obsidian_line(paths: PanelPaths, *, now: float, color: bool) -> str:
    candidates = [
        paths.private_root / "config" / "obsidian-bridge.json",
        paths.shared_root / "projects" / "lupita" / "config" / "obsidian-bridge.json",
        paths.shared_root / "config" / "obsidian-bridge.json",
    ]
    config: dict[str, Any] = {}
    for path in candidates:
        candidate = _load_json(path)
        projects = candidate.get("projects", {})
        if isinstance(projects, dict) and "lupita" in projects:
            config = candidate
            break
    prefix = _label("OBSIDIAN", color) + ": "
    if not config:
        return prefix + "SIN RUTA LUPITA (la memoria local no cuenta como Obsidian)"
    if config.get("enabled") is not True:
        return prefix + "INACTIVO PARA LUPITA"
    server = config.get("server")
    vault = config.get("vault")
    if (
        not isinstance(server, str)
        or not isinstance(vault, str)
        or not Path(server).is_file()
        or not Path(vault).is_dir()
    ):
        return prefix + "CONFIGURACIÓN INCOMPLETA"
    health, _ = _first_json(
        [
            paths.private_root / "runtime" / "memory-read-health" / "lupita.json",
            paths.private_root / "memory-read-health" / "lupita.json",
            paths.shared_root
            / "projects"
            / "lupita"
            / "runtime"
            / "memory-read-health"
            / "lupita.json",
            paths.shared_root / "runtime" / "memory-read-health" / "lupita.json",
        ]
    )
    stamp = _timestamp(health.get("last_success_at"))
    identity = _obsidian_identity(config)
    if (
        health.get("schema") != 1
        or health.get("project") != "lupita"
        or not identity
        or health.get("settings_hash") != identity
        or stamp is None
    ):
        return prefix + "CONFIGURADO; LECTURA OBSIDIAN PENDIENTE"
    if not 0 <= now - stamp <= 600:
        return prefix + "LECTURA OBSIDIAN ANTIGUA"
    if health.get("category") != "ready":
        return prefix + "ÚLTIMA LECTURA OBSIDIAN FALLIDA"
    return prefix + "CONECTADO (LECTURA OBSIDIAN COMPROBADA)"


@lru_cache(maxsize=1)
def _bridge_module(source: str) -> Any:
    spec = importlib.util.spec_from_file_location("_lupita_master_bridge_usage", source)
    if spec is None or spec.loader is None:
        raise ImportError("Bridge usage module unavailable")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _read_bridge_snapshot(paths: PanelPaths, now: float) -> dict[str, Any]:
    try:
        from .master_bridge import bridge_snapshot
        value = bridge_snapshot(paths.private_root, paths.shared_root, now=now)
        return value if isinstance(value, dict) else {}
    except Exception:
        return {}


def _bridge_lines(snapshot: dict[str, Any], *, color: bool,
                  disabled_accounts: set[str] | frozenset[str] = frozenset()) -> list[str]:
    sources = snapshot.get("sources", {})
    sources = sources if isinstance(sources, dict) else {}
    projects = snapshot.get("projects", {})
    project = projects.get("lupita", {}) if isinstance(projects, dict) else {}
    project = project if isinstance(project, dict) else {}
    allowed = project.get("allowed_sources", [])
    allowed = allowed if isinstance(allowed, list) else []
    counters = project.get("sources", {})
    counters = counters if isinstance(counters, dict) else {}
    result = []
    active_states = {"ready", "disponible", "available", "asignado", "assigned", "operativo", "verified"}
    for key, name in BRIDGE_SOURCES:
        if {"chatgpt_enterprise_premium": "enterprise", "chatgpt_enterprise_standard": "enterprise_standard"}.get(key) in disabled_accounts:
            continue
        source = sources.get(key, {})
        source = source if isinstance(source, dict) else {}
        configured = key in allowed
        connected = (
            configured
            and source.get("verified") is True
            and str(source.get("status", "")).casefold() in active_states
            and (key == "deepseek" or source.get("identity_connected") is True)
        )
        counter = counters.get(key, {})
        counter = counter if isinstance(counter, dict) else {}
        available = counter.get("counter_status") != "unavailable" and bool(project)
        submitted = counter.get("requests_submitted")
        completed = counter.get("responses_completed")
        submitted_text = (
            str(submitted)
            if available and type(submitted) is int and submitted >= 0
            else "no informado"
        )
        completed_text = (
            str(completed)
            if available and type(completed) is int and completed >= 0
            else "no informado"
        )
        # A successful old exchange is evidence, not a persistent connection.
        readiness = source.get("readiness")
        if not configured:
            state = "NO CONFIGURADO"
        elif readiness == "receipt_stale":
            state = "CONFIGURADO | VERIFICACIÓN VENCIDA"
        elif readiness in {"unknown_effect", "blocked", "ledger_unavailable", "invalid_receipt_time", "identity_unverified"}:
            state = {"unknown_effect": "RESULTADO INCIERTO", "blocked": "REQUIERE ATENCIÓN",
                     "ledger_unavailable": "REGISTRO NO DISPONIBLE", "invalid_receipt_time": "FECHA NO VÁLIDA",
                     "identity_unverified": "IDENTIDAD NO VERIFICADA"}[readiness]
        elif readiness == "receipt_fresh" or connected:
            state = "CONFIGURADO | PRUEBA RECIENTE"
        else:
            state = "CONFIGURADO | SIN VERIFICAR"
        result.append(
            f"{_label(name, color)}: {state} | consultas {submitted_text} | respuestas {completed_text}"
        )
    return result


def _own_remote_row(paths: PanelPaths) -> dict[str, Any]:
    candidates = [
        paths.private_root / "runtime" / "remote-control.json",
        paths.private_root / "remote-control.json",
        paths.shared_root / "projects" / "lupita" / "runtime" / "remote-control.json",
        paths.shared_root / "runtime" / "remote-control.json",
    ]
    for path in candidates:
        remote = _load_json(path)
        sessions = remote.get("sessions", {})
        row = sessions.get("lupita") if isinstance(sessions, dict) else None
        if isinstance(row, dict):
            return row
    return {}


def _remote_line(paths: PanelPaths, *, color: bool) -> str:
    row = _own_remote_row(paths)
    url = _clean(row.get("url"), 400)
    if url and not re.fullmatch(r"https?://[^\s]+", url, re.IGNORECASE):
        url = ""
    # An enabled flag without this project's registered URL is not an
    # operational remote endpoint and must remain FALSE.
    enabled = row.get("enabled") is True and bool(url)
    if type(row.get('pid')) is int:
        from .master_progress import alive
        living = alive(row['pid'])
        if living is False:
            enabled = False
        elif living is None:
            enabled = enabled and type(row.get('checked_at')) in (int, float) and 0 <= time.time() - row['checked_at'] <= 15
    state = "TRUE" if enabled else "FALSE"
    detail = _clean(row.get("connection_status"), 40).upper()
    if not enabled and detail:
        state += f" ({detail})"
    return f"{_label('REMOTE CONTROL STATUS', color)}: {state} | URL:{url or 'n/a'}"


_UNSET = object()


def build_pool_panel(
    workspace_root: Path,
    shared_root: Path,
    *,
    private_root: Path | None = None,
    now: float | None = None,
    color: bool | None = None,
    bridge_snapshot: dict[str, Any] | object = _UNSET,
) -> str:
    """Build a human-readable snapshot without refreshing any source."""
    now = time.time() if now is None else now
    color = supports_color() if color is None else color
    paths = panel_paths(workspace_root, shared_root, private_root=private_root)
    private_cache = _load_json(paths.private_root / "runtime" / "resource-windows.json")
    shared_cache = _load_json(paths.shared_root / "runtime" / "resource-windows.json")
    private_usage = _load_json(paths.private_root / "config" / "usage.json")
    shared_usage = _load_json(paths.shared_root / "config" / "usage.json")
    bridge = (
        _read_bridge_snapshot(paths, now)
        if bridge_snapshot is _UNSET
        else bridge_snapshot
    )
    bridge = bridge if isinstance(bridge, dict) else {}

    retired = _disabled_accounts(paths.shared_root)
    lines = ["═" * 18 + " POOL LUPITA · CACHÉ, SIN SONDEO " + "═" * 18]
    lines.extend(
        _quota_lines(
            private_cache,
            shared_cache,
            private_usage,
            shared_usage,
            now=now,
            color=color,
            disabled_accounts=retired,
        )
    )
    lines.append(_jev_line(paths, now=now, color=color))
    lines.append(_obsidian_line(paths, now=now, color=color))
    lines.extend(_bridge_lines(bridge, color=color, disabled_accounts=retired))
    lines.append(_remote_line(paths, color=color))
    lines.append("[CACHE ANTIGUA] indica datos fuera de vigencia; 'no informado' no implica cuota disponible.")
    return "\n".join(lines)


def render_pool_panel(
    workspace_root: Path,
    shared_root: Path,
    *,
    private_root: Path | None = None,
    output: Callable[[str], Any] = print,
) -> str:
    try:
        text = build_pool_panel(
            workspace_root,
            shared_root,
            private_root=private_root,
        )
    except Exception as exc:
        # Status display must never take down the prompt.  Do not print cache
        # contents or exception representations that may contain paths/data.
        text = "POOL LUPITA: estado no disponible (lectura local fallida)"
    output(text)
    return text


def visible_text(value: str) -> str:
    """Test/support helper for stripping only SGR color sequences."""
    return ANSI_RE.sub("", value)
