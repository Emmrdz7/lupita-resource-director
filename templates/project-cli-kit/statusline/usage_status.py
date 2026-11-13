"""Shared account footer: provider identity colors and truthful remaining quotas.

The custom AGY status command is captured once per state change. SGR blink is a
terminal hint; deterministic phases also work on redraw and in --watch-preview.
This module never writes behind the TUI or polls providers from the hot path.
"""
from __future__ import annotations

import argparse
import importlib.util
import hashlib
import json
import math
import ntpath
import os
import re
import sqlite3
import sys
import time
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

ESC = "\x1b["
RESET = ESC + "0m"
ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")
STALE_SECONDS = 1800
WEB_METADATA_SECONDS = 86400
JEV_USAGE_SECONDS = 900
JEV_USAGE_PATH = Path(r"C:\AI-Control\runtime\jev-usage.json")
JEV_ROUTING_USAGE_PATH = Path(r"C:\AI-Control\runtime\jev-routing-usage.sqlite")
BRIDGE_PATH = Path(r"C:\AI-Control\web-chat-bridge\runtime\usage-status.json")
BRIDGE_ROOT = BRIDGE_PATH.parents[1]
CODEX_ACCOUNTS_PATH = Path(r"C:\AI-Control\config\codex-accounts.json")
LABEL_RGB = {
    "CODEX PERSONAL": (80, 210, 255),
    "CODEX EMPRESA PREMIUM": (175, 145, 255),
    "CODEX EMPRESA STANDARD": (235, 180, 255),
    "JEV": (245, 170, 225),
    "OBSIDIAN": (185, 190, 205),
    "BRIDGE GPT PERSONAL": (110, 160, 255),
    "BRIDGE GPT EMPRESA STANDARD": (215, 195, 255),
    "BRIDGE GPT EMPRESA PREMIUM": (225, 240, 255),
    "BRIDGE DEEPSEEK": (130, 220, 230),
}
CODEX_ACCOUNTS = {
    "personal": ("CODEX PERSONAL", "emmanuel.rod.ar@gmail.com"),
    "enterprise": ("CODEX EMPRESA PREMIUM", "emmanuel.rod.ar@gmail.com"),
    "enterprise_standard": ("CODEX EMPRESA STANDARD", "emmanuel.rod.ar@hotmail.com"),
}
BRIDGE_SOURCES = (
    ("chatgpt_personal", "BRIDGE GPT PERSONAL"),
    ("chatgpt_enterprise_standard", "BRIDGE GPT EMPRESA STANDARD"),
    ("chatgpt_enterprise_premium", "BRIDGE GPT EMPRESA PREMIUM"),
    ("deepseek", "BRIDGE DEEPSEEK"),
)
PROJECT_ROOTS = {
    r"d:\lupita-work\rpm-inc": "rpminc",
    r"d:\lupita-work\trr": "therealreal",
    r"d:\lupita-work\personal": "personal",
    r"d:\lupita-work\lupita-station": "station",
    r"d:\lupita-work\tcna": "tcna",
}
AGY_BUCKETS = {
    "gemini-5h": ("gemini", 300), "gemini-weekly": ("gemini", 10080),
    "3p-5h": ("claude_gpt", 300), "3p-weekly": ("claude_gpt", 10080),
}


def load_json(path: Path) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8-sig"))
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError):
        return {}


def disabled_accounts() -> set[str]:
    """Honor explicit retirements without treating unknown quota as retirement."""
    config = load_json(CODEX_ACCOUNTS_PATH)
    accounts = config.get("accounts", {})
    if not isinstance(accounts, dict):
        return set()
    return {key for key, row in accounts.items()
            if isinstance(row, dict) and row.get("enabled") is False}


def bridge_transport_health_by_project(root: Path) -> dict[str, Any]:
    """Local proof only. An enrolled native client never inherits a CUA denial."""
    result = {}
    verifier = None
    for path in sorted(Path(root).glob('*.json')):
        project = path.stem
        try:
            safe = (len(project) <= 48 and re.fullmatch(r'[a-z][a-z0-9]*(?:-[a-z0-9]+)*', project)
                    and not path.is_symlink() and not getattr(path.lstat(), 'st_file_attributes', 0) & 0x400
                    and path.is_file() and path.stat().st_size <= 1024 * 1024)
        except OSError:
            safe = False
        if not safe:
            continue
        config = load_json(path)
        if config.get('allowed_projects') != [project] or config.get('transport') != 'chrome-devtools-mcp':
            continue
        health = {'status': 'native_transport_unverified', 'fresh': False,
                  'transport': 'chrome-devtools-mcp'}
        try:
            if verifier is None:
                source = Path(root) / 'devtools_receipts.py'
                manifest = load_json(Path(root) / 'manifest.json')
                rows = [row for row in manifest.get('files', []) if isinstance(row, dict)
                        and row.get('path') == source.name]
                for item in (source, *source.parents):
                    if item.is_symlink() or (item.exists() and getattr(item.lstat(), 'st_file_attributes', 0) & 0x400):
                        raise ValueError('Redirected native verifier')
                if (len(rows) != 1 or source.stat().st_size > 131072
                        or hashlib.sha256(source.read_bytes()).hexdigest() != rows[0].get('sha256')):
                    raise ValueError('Native verifier seal mismatch')
                spec = importlib.util.spec_from_file_location('_footer_native_bridge_receipts', source)
                verifier = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(verifier)
            observed = verifier.read_native_transport_health(config, bridge_root=root)
            if isinstance(observed, dict):
                health = {**observed, 'transport': 'chrome-devtools-mcp'}
        except Exception:
            pass
        result[project] = health
    return result


def bridge_snapshot(root: Path = BRIDGE_ROOT) -> dict[str, Any]:
    """Read the broker's metadata projection, never provider/UI or prompt text.

    Load the installed exact file rather than a sys.path module with a colliding
    name. Keep the JSON fallback for installations being updated atomically.
    The broker snapshot does not write usage-status.json on statusline redraw.
    """
    source = Path(root) / "web_chat_usage.py"
    if source.is_file():
        try:
            spec = importlib.util.spec_from_file_location("_lupita_footer_bridge_usage", source)
            if spec is not None and spec.loader is not None:
                module = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(module)
                result = module.snapshot(Path(root))
                if isinstance(result, dict):
                    result['transport_health'] = load_json(Path(root) / 'runtime/transport-health.json')
                    result['transport_health_by_project'] = bridge_transport_health_by_project(root)
                    return result
        except Exception:
            # A metadata collector must never take down the interactive prompt.
            pass
    result = load_json(Path(root) / "runtime" / "usage-status.json")
    result['transport_health'] = load_json(Path(root) / 'runtime/transport-health.json')
    result['transport_health_by_project'] = bridge_transport_health_by_project(root)
    return result


def number(value: Any) -> float | None:
    return float(value) if type(value) in (int, float) and math.isfinite(value) else None


def timestamp(value: Any) -> float | None:
    numeric = number(value)
    if numeric is not None:
        return numeric
    if isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
            return parsed.replace(tzinfo=parsed.tzinfo or timezone.utc).timestamp()
        except (ValueError, OSError, OverflowError):
            return None
    return None


def clean(value: Any, limit: int = 180) -> str:
    if not isinstance(value, str):
        return ""
    return "".join(ch if ord(ch) >= 32 and ord(ch) != 127 else " " for ch in value)[:limit].strip()


def current_project(payload: dict[str, Any]) -> str | None:
    value = payload.get("cwd")
    if not isinstance(value, str) or not value:
        return None
    path = value.replace("/", "\\")
    drive, tail = ntpath.splitdrive(path)
    if len(drive) != 2 or not drive[0].isascii() or not drive[0].isalpha() or drive[1] != ":" or not tail.startswith("\\"):
        return None
    if any(ord(ch) < 32 or ord(ch) == 127 or 0xD800 <= ord(ch) <= 0xDFFF or ch in '<>:"|?*' for ch in tail):
        return None
    if any(part not in ("", ".", "..") and part.endswith((" ", ".")) for part in tail.split("\\")):
        return None
    normalized = ntpath.normpath(path).casefold()
    for root, project in PROJECT_ROOTS.items():
        if normalized == root or normalized.startswith(root + "\\"):
            return project
    return None


def supports_color(payload: dict[str, Any], env: dict[str, str] | None = None,
                   stdout_isatty: bool | None = None) -> bool:
    env = os.environ if env is None else env
    if "NO_COLOR" in env or env.get("TERM") == "dumb" or env.get("AI_CONTROL_STATUS_COLOR") == "0":
        return False
    if env.get("AI_CONTROL_STATUS_COLOR") == "1":
        return True
    # AGY documents captured statusline stdout with ANSI support. A generic
    # redirected shell invocation has no such contract and stays plain.
    if str(payload.get("product", "")).casefold() in ("antigravity", "agy"):
        return True
    return sys.stdout.isatty() if stdout_isatty is None else stdout_isatty


def fg(rgb: tuple[int, int, int]) -> str:
    return ESC + "38;2;" + ";".join(map(str, rgb)) + "m"


def label_text(label: str, color: bool) -> str:
    return fg(LABEL_RGB[label]) + label + RESET if color and label in LABEL_RGB else label


def quota_state(value: Any) -> tuple[float | None, str]:
    percent = number(value)
    if percent is None:
        return None, "unknown"
    percent = max(0.0, min(100.0, percent))
    if percent >= 75:
        return percent, "green"
    if percent >= 50:
        return percent, "yellow"
    if percent >= 25:
        return percent, "red"
    return percent, "rapid" if percent == 0 else "blink"


def blink_phase(state: str, now: float) -> bool:
    # 1 Hz below 25%, 2 Hz at zero: observable without flashing the whole UI.
    interval = .25 if state == "rapid" else .5
    return int(now / interval) % 2 == 0


def percent_text(value: Any, color: bool, now: float, stale: bool = False) -> str:
    percent, state = quota_state(value)
    if percent is None:
        return "no informado"
    text = f"{percent:.2f}%"
    if not color:
        return text
    if stale:
        return fg((155, 155, 165)) + text + RESET
    rgb = {"green": (0, 255, 90), "yellow": (255, 245, 0), "red": (255, 100, 110)}.get(state)
    blink = ""
    if state in ("blink", "rapid"):
        rgb = (255, 100, 110) if blink_phase(state, now) else (190, 45, 60)
        blink = ESC + ("6m" if state == "rapid" else "5m")
    return fg(rgb) + ESC + "1m" + blink + text + RESET


def countdown(record: dict[str, Any], now: float) -> str:
    reset = timestamp(record.get("resets_at"))
    seconds = reset - now if reset is not None else number(record.get("reset_in_seconds"))
    if seconds is None:
        return "reinicio no informado"
    if seconds <= 0:
        return "actualizando"
    days, rem = divmod(int(seconds), 86400)
    hours, rem = divmod(rem, 3600)
    minutes, secs = divmod(rem, 60)
    return f"{days:02d}:{hours:02d}:{minutes:02d}:{secs:02d}"


def is_stale(record: dict[str, Any], now: float) -> bool:
    observed = timestamp(record.get("observed_at"))
    # Verification of identity does not establish when a quota was measured.
    # Undated/invalid observations cannot be presented as current capacity.
    return observed is None or now - observed > STALE_SECONDS or observed > now + 60


def web_metadata_fresh(record: dict[str, Any], now: float) -> bool:
    """Seat enrollment is independent of short-lived quota observations."""
    observed = timestamp(record.get("observed_at"))
    return record.get("verified") is True and observed is not None and 0 <= now - observed <= WEB_METADATA_SECONDS


def enterprise_details(record: dict[str, Any], now: float) -> list[str]:
    """Show only dated, verified member/seat facts; these are not quota pools."""
    if not web_metadata_fresh(record, now):
        return []
    parts = []
    email = clean(record.get("account_email"), 254)
    if email and re.fullmatch(r"[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+", email):
        parts.append("cuenta " + email)
    seat = record.get("seat_type")
    if seat in ("standard", "premium"):
        name = "Standard" if seat == "standard" else "Premium"
        if record.get("seat_assigned") is True:
            parts.append("puesto " + name + " asignado")
        elif record.get("seat_assigned") is False:
            parts.append("puesto " + name + " sin asignar")
    inventory = record.get("seat_inventory")
    if isinstance(inventory, dict):
        values = tuple(inventory.get(key) for key in ("purchased", "assigned", "available"))
        if all(type(value) is int and value >= 0 for value in values):
            purchased, assigned, available = values
            if purchased == assigned + available:
                parts.append(f"puestos: comprados {purchased} / asignados {assigned} / disponibles {available}")
    if record.get("identity_connected") is True:
        parts.append("conexion verificada")
    mode = record.get("chat_mode")
    if isinstance(mode, dict) and record.get("identity_connected") is True:
        observed = timestamp(mode.get("observed_at"))
        if mode.get("name") == "Pro" and mode.get("available") is True and observed is not None and 0 <= now - observed <= WEB_METADATA_SECONDS:
            parts.append("modo Pro disponible")
    return parts


def window_text(rows: list[dict[str, Any]], minutes: int, now: float, color: bool,
                pool: str | None = None, stale: bool = False) -> str:
    selected = [row for row in rows if isinstance(row, dict)
                and row.get("window_minutes") == minutes
                and (pool is None or row.get("pool") == pool)
                and number(row.get("remaining_percent")) is not None]
    if not selected:
        return "no informado"
    row = min(selected, key=lambda item: float(item["remaining_percent"]))
    reset = timestamp(row.get("resets_at"))
    expired = reset is not None and reset <= now
    return percent_text(row["remaining_percent"], color, now, stale or expired or row.get("_stale") is True) + " " + countdown(row, now)


def agy_windows(payload: dict[str, Any]) -> list[dict[str, Any]]:
    records = dict(payload.get("quota", {})) if isinstance(payload.get("quota"), dict) else {}
    command = payload.get("command", {})
    data = command.get("data", {}) if isinstance(command, dict) else {}
    groups = data.get("groups", []) if isinstance(data, dict) else []
    for group in groups if isinstance(groups, list) else []:
        buckets = group.get("buckets", []) if isinstance(group, dict) else []
        for bucket in buckets if isinstance(buckets, list) else []:
            if isinstance(bucket, dict) and isinstance(bucket.get("id"), str):
                records[bucket["id"]] = bucket
    output = []
    for key, row in records.items():
        if key not in AGY_BUCKETS or not isinstance(row, dict):
            continue
        fraction = number(row.get("remaining_fraction"))
        remaining = fraction * 100 if fraction is not None else number(row.get("remaining_percent"))
        if remaining is None:
            continue
        pool, minutes = AGY_BUCKETS[key]
        output.append({"id": key, "pool": pool, "window_minutes": minutes,
                       "remaining_percent": max(0., min(100., remaining)),
                       "resets_at": row.get("reset_time") or row.get("resets_at"),
                       "reset_in_seconds": row.get("reset_in_seconds")})
    return output


def codex_text(record: dict[str, Any], logical_id: str, now: float, color: bool,
               *, compact: bool = False) -> str:
    identity = CODEX_ACCOUNTS.get(logical_id)
    if identity is None:
        return "CODEX CUENTA DESCONOCIDA: PENDIENTE DE VERIFICAR CUENTA Y CUOTAS"
    name, expected_email = identity
    label = label_text(name, color)
    if record.get("authentication_required") is True:
        return label + ": SESION VENCIDA | volver a autenticar; cuota actual no disponible"
    email = clean(record.get("account_email"), 254).casefold()
    if record.get("account_verified") is not True or record.get("account_pool_id") != logical_id or email != expected_email:
        if compact:
            return label + ": PENDIENTE DE VERIFICAR CUENTA Y CUOTAS"
        return label + ": PENDIENTE DE VERIFICAR CUENTA Y CUOTAS | correo esperado: " + expected_email
    rows = record.get("windows", [])
    rows = rows if isinstance(rows, list) else []
    stale = is_stale(record, now) or bool(record.get("refresh_error"))
    if compact:
        # Providers can expose a monthly allocation instead of 5h/weekly.
        # Display the actual reported periods; never relabel 30d as a week.
        periods = sorted({row.get("window_minutes") for row in rows
                          if isinstance(row, dict) and type(row.get("window_minutes")) is int
                          and row["window_minutes"] > 0})
        def period_label(minutes):
            if minutes == 300:
                return "5h"
            if minutes == 10080:
                return "sem"
            if minutes % 1440 == 0:
                return str(minutes // 1440) + "d"
            return str(minutes) + "min"
        parts = [period_label(minutes) + " " + window_text(rows, minutes, now, color, stale=stale)
                 for minutes in periods] or ["cuota no informada"]
        if stale:
            parts.append("CACHE ANTIGUA")
        if record.get("refresh_error"):
            parts.append("ultima lectura fallida")
        return label + ": " + " | ".join(parts)
    parts = ["correo " + email,
             "5h " + window_text(rows, 300, now, color, stale=stale),
             "sem " + window_text(rows, 10080, now, color, stale=stale)]
    credits = record.get("credits", {})
    credits = credits if isinstance(credits, dict) else {}
    if credits.get("unlimited") is True:
        parts.append("creditos adicionales: sin limite")
    elif isinstance(credits.get("balance"), str):
        parts.append("creditos adicionales: " + clean(credits["balance"]))
    elif credits.get("hasCredits") is False:
        parts.append("creditos adicionales: no disponibles")
    elif credits.get("hasCredits") is True:
        parts.append("creditos adicionales: saldo no informado")
    plan = clean(record.get("plan_type"))
    if plan:
        parts.append("plan " + plan)
    if record.get("refresh_error"):
        parts.append("ultima lectura fallida; cuota anterior")
    return label + ": " + " | ".join(parts) + (" [cache antigua]" if is_stale(record, now) else "")


def bridge_text(key: str, label: str, record: dict[str, Any], project_record: dict[str, Any],
                now: float, color: bool, *, compact: bool = False) -> str:
    if compact:
        scoped = project_record.get("sources", {})
        scoped = scoped.get(key, {}) if isinstance(scoped, dict) else {}
        scoped = scoped if isinstance(scoped, dict) else {}
        available = scoped.get("counter_status") != "unavailable"
        submitted = scoped.get("requests_submitted")
        completed = scoped.get("responses_completed")
        submitted_text = str(submitted) if available and type(submitted) is int and submitted >= 0 else "no informado"
        completed_text = str(completed) if available and type(completed) is int and completed >= 0 else "no informado"
        parts = ["consultas enviadas: " + submitted_text, "respuestas: " + completed_text]
        health = record.get('_transport_health', {})
        stamp = timestamp(health.get('observed_at')) if isinstance(health, dict) else None
        if isinstance(health, dict) and health.get('transport') == 'chrome-devtools-mcp':
            if health.get('status') == 'native_transport_unavailable':
                parts.append('transporte Chrome no disponible')
            elif health.get('status') != 'ready':
                parts.append('conexión Chrome pendiente de verificar')
            elif health.get('fresh') is not True or stamp is None or not 0 <= now - stamp <= 900:
                parts.append('conexión Chrome pendiente de revalidar')
        elif (isinstance(health, dict) and type(health.get('schema')) is int and health['schema'] == 1
                and health.get('status') == 'browser_access_disabled'
                and health.get('evidence_source') == 'cua_get_state'
                and isinstance(health.get('proof_sha256'), str)
                and re.fullmatch('[a-f0-9]{64}', health['proof_sha256'])
                and isinstance(health.get('observed_at'), str) and stamp is not None and now - stamp >= 0):
            parts.append('navegador bloqueado (permiso Work)' if now - stamp <= 900
                         else 'permiso Work pendiente de revalidar')
        if key == "deepseek" and is_stale(record, now) and (record.get("verified") is True or timestamp(record.get("observed_at")) is not None):
            parts.append("cache antigua")
        return label_text(label, color) + ": " + " | ".join(parts)
    parts = []
    verified = record.get("verified") is True
    state = clean(record.get("status"))
    parts.append(state or ("VERIFICADO" if verified else "SIN VERIFICAR"))
    shared = clean(record.get("shared_quota_group"))
    if shared:
        parts.append("bolsa compartida " + shared)
    enterprise = key in ("chatgpt_enterprise_standard", "chatgpt_enterprise_premium")
    details = enterprise_details(record, now) if enterprise else []
    parts.extend(details)
    windows = record.get("windows", [])
    windows = windows if isinstance(windows, list) else []
    quota = record.get("quota", {})
    quota = quota if isinstance(quota, dict) else {}
    active = record.get("seat_assigned") is not False and record.get("identity_connected") is not False
    if record.get("seat_assigned") is False:
        if not any(part.startswith("puesto ") for part in details):
            parts.append("seat sin asignar")
        if enterprise:
            parts.append("sin bolsa adicional activa")
    elif enterprise and record.get("identity_connected") is False:
        parts.append("cuenta pendiente de conectar")
    stale = is_stale(record, now) or not verified
    if windows and verified and active:
        for minutes, window_label in ((300, "5h"), (10080, "sem")):
            parts.append(window_label + " " + window_text(windows, minutes, now, color, stale=stale))
    elif number(quota.get("remaining_percent")) is not None and verified and active:
        parts.append("restante " + percent_text(quota["remaining_percent"], color, now, stale))
        if timestamp(quota.get("resets_at")) is not None:
            parts.append("reinicio " + countdown(quota, now))
    else:
        # Successful messages do not expose remaining subscription capacity.
        parts.append("cuota no expuesta")
    remaining, total = number(quota.get("remaining")), number(quota.get("total"))
    if verified and active and remaining is not None and total is not None and total > 0:
        parts.append(f"{max(0., remaining):g}/{total:g} " + (clean(quota.get("unit")) or "unidades"))
    counter = record.get("messages_submitted", record.get("requests_submitted"))
    if record.get("counter_status") == "unavailable":
        parts.append("uso local no disponible")
    else:
        if type(counter) is int and counter >= 0:
            parts.append(f"consultas enviadas: {counter}")
        completed = record.get("responses_completed")
        if type(completed) is int and completed >= 0:
            parts.append(f"respuestas: {completed}")
    extra = number(record.get("shared_extra_credits"))
    if extra is not None and extra >= 0 and active:
        parts.append(f"creditos extra compartidos: {extra:g}")
    allowed = project_record.get("allowed_sources")
    if isinstance(allowed, list) and key not in allowed:
        # The unused purchased seat is a seat inventory fact, not evidence that
        # the current member cannot use the visible Pro chat mode.
        if not (enterprise and record.get("seat_assigned") is False):
            parts.append("sin ruta para esta CLI")
    if is_stale(record, now) and (verified or timestamp(record.get("observed_at")) is not None):
        parts.append("cache antigua")
    return label_text(label, color) + ": " + " | ".join(parts)


def load_jev_usage(path: Path | None = None) -> dict[str, Any]:
    """Read bounded console metadata only; never refresh the provider here."""
    path = JEV_USAGE_PATH if path is None else path
    try:
        if path.is_symlink() or not path.is_file():
            return {}
        with path.open("r", encoding="utf-8-sig") as stream:
            raw = stream.read(65537)
        if len(raw) > 65536:
            return {}
        value = json.loads(raw)
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError, UnicodeError, RecursionError):
        return {}


def _jev_provider_usage_text(mode: str, record: dict[str, Any], now: float, color: bool) -> str:
    """Console money/usage are shared provider facts, not a remaining percentage."""
    prefix = label_text("JEV", color) + ": " + clean(mode.removeprefix("JEV:").strip())
    if (not isinstance(record, dict) or type(record.get("schema_version")) is not int
            or record.get("schema_version") != 1 or record.get("provider") != "typesafe"
            or record.get("verified") is not True or record.get("workspace") != "Ripplejam"
            or record.get("source") != "https://console.typesafe.ai/usage"):
        return prefix + " | uso pendiente"
    try:
        observed = record.get("observed_at")
        if not isinstance(observed, str) or len(observed) > 45:
            raise ValueError("Missing observation time")
        moment = datetime.fromisoformat(observed.replace("Z", "+00:00"))
        if moment.utcoffset() is None or moment.utcoffset().total_seconds() != 0:
            raise ValueError("Observation must be UTC")
        stamp = moment.timestamp()
        if stamp > now:
            raise ValueError("Future observation")
    except (ValueError, TypeError, OSError, OverflowError):
        return prefix + " | uso pendiente"
    usage, balance = record.get("usage"), record.get("balance")
    if not isinstance(usage, dict) or not isinstance(balance, dict):
        return prefix + " | uso pendiente"
    period_value = usage.get("period")
    period = {"all_time": "acum.", "last_7_days": "7d"}.get(period_value) if isinstance(period_value, str) else None
    requests, tokens = usage.get("requests"), usage.get("tokens")
    try:
        spend, amount = number(usage.get("estimated_spend_usd")), number(balance.get("displayed_usd"))
    except (OverflowError, TypeError):
        return prefix + " | uso pendiente"
    if (period is None or type(requests) is not int or not 0 <= requests <= 2**63 - 1
            or type(tokens) is not int or not 0 <= tokens <= 2**63 - 1 or spend is None or spend < 0
            or balance.get("currency") != "USD" or amount is None or amount < 0):
        return prefix + " | uso pendiente"
    time_label = ("cache antigua " + moment.strftime("%Y-%m-%d %H:%M UTC")
                  if now - stamp > JEV_USAGE_SECONDS else "lectura " + moment.strftime("%H:%M UTC"))
    return (prefix + f" | saldo ${amount:.2f} USD | proveedor {period}: {requests:,} solicitudes, "
            f"{tokens:,} tokens, gasto est. ${spend:.12g} USD | " + time_label)


def load_jev_local_usage(project: str | None, path: Path | None = None) -> dict[str, Any]:
    """Bounded read of this CLI's actual local attempts; no provider polling."""
    if not isinstance(project, str) or not re.fullmatch(r"[a-z][a-z0-9]*(?:-[a-z0-9]+)*", project):
        return {}
    path = JEV_ROUTING_USAGE_PATH if path is None else path
    try:
        if (not path.is_file() or path.stat().st_size > 8 * 1024 * 1024
                or any(p.is_symlink() or getattr(p, "is_junction", lambda: False)() for p in (path, path.parent))):
            return {}
        with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=0.02)) as c:
            if c.execute("PRAGMA user_version").fetchone()[0] != 1:
                return {}
            row = c.execute("SELECT count(*),sum(outcome='success'),sum(total_tokens),sum(input_tokens IS NULL OR output_tokens IS NULL),min(started_at),max(started_at) FROM calls WHERE project=?", (project,)).fetchone()
        return {"schema": 1, "project": project, "attempts": row[0], "responses": row[1] or 0,
                "tokens": row[2], "missing_usage": row[3] or 0, "since": row[4], "last_call": row[5]}
    except (OSError, sqlite3.Error, ValueError, TypeError):
        return {}


def jev_usage_text(mode: str, record: dict[str, Any], now: float, color: bool,
                   *, project: str | None = None, local_usage: dict[str, Any] | None = None) -> str:
    provider = _jev_provider_usage_text(mode, record, now, color)
    if not isinstance(project, str) or not re.fullmatch(r"[a-z][a-z0-9]*(?:-[a-z0-9]+)*", project):
        return provider  # No global activity is attributed to an unknown CLI.
    local = load_jev_local_usage(project) if local_usage is None else local_usage
    if (not isinstance(local, dict) or local.get("schema") != 1 or local.get("project") != project
            or any(type(local.get(k)) is not int or not 0 <= local[k] <= 2**63 - 1 for k in ("attempts", "responses", "missing_usage"))
            or local["responses"] > local["attempts"] or local["missing_usage"] > local["attempts"]):
        return provider + " | local: sin lectura"
    attempts, responses = local["attempts"], local["responses"]
    if attempts == 0:
        return provider + " | local: 0 intentos"
    tokens = local.get("tokens")
    reported_tokens = type(tokens) is int and 0 <= tokens <= 2**63 - 1
    tokens_text = f"{tokens:,} tok" if reported_tokens else "tokens no informados"
    if reported_tokens and local["missing_usage"]:
        tokens_text += " parciales"
    try:
        stamp = local["last_call"]
        if type(stamp) not in (int, float) or not math.isfinite(stamp) or not 0 <= stamp <= now:
            raise ValueError("Invalid local observation")
        moment = datetime.fromtimestamp(stamp, timezone.utc)
        last = moment.strftime("%H:%M UTC" if now - stamp < 86400 else "%Y-%m-%d %H:%M UTC")
    except (ValueError, TypeError, OSError, OverflowError):
        return provider + " | local: sin lectura"
    return provider + f" | local: {responses} resp/{attempts} intentos, {tokens_text} | última {last}"


def obsidian_text(control: Path, project: str | None) -> str:
    config = load_json(control / "config" / "obsidian-bridge.json")
    if not config:
        return "SIN CONFIG"
    if config.get("enabled") is not True:
        return "INACTIVO"
    projects = config.get("projects", {})
    if not project or not isinstance(projects, dict) or project not in projects:
        return "SIN RUTA DEL PROYECTO"
    server, vault = config.get("server"), config.get("vault")
    if not isinstance(server, str) or not isinstance(vault, str) or not Path(server).is_file() or not Path(vault).is_dir():
        return "CONFIG INCOMPLETA"
    shared = control.parent.parent if control.parent.name == "projects" else control
    health = load_json(shared / "runtime" / "memory-read-health" / (project + ".json"))
    try:
        identity = {"schema": 1, "enabled": config.get("enabled") is True,
                    "projects": config.get("projects", {}), "python": str(config.get("python", "")),
                    "server": str(config.get("server", "")), "vault": str(config.get("vault", "")),
                    "timeout_seconds": max(0.2, min(float(config.get("timeout_seconds", 2.7)), 2.7)),
                    "context_chars": max(200, min(int(config.get("context_chars", 1400)), 6000))}
        fingerprint = hashlib.sha256(json.dumps(identity, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")).hexdigest()
    except (ValueError, TypeError):
        fingerprint = None
    stamp = timestamp(health.get("last_success_at"))
    now = time.time()
    if (health.get("schema") != 1 or health.get("project") != project
            or not fingerprint or health.get("settings_hash") != fingerprint or stamp is None
            or not 0 <= now - stamp <= 600):
        parts = ["CONFIGURADO (lectura pendiente)" if stamp is None else "LECTURA ANTIGUA"]
    elif health.get("category") != "ready":
        parts = ["ULTIMA LECTURA FALLIDA (respaldo local)"]
    else:
        cache_stamp = timestamp(health.get("cache_updated_at"))
        age = max(0, int(now - cache_stamp)) if cache_stamp is not None and cache_stamp <= now else None
        parts = ["CONECTADO (lectura comprobada)"]
        if age is not None:
            parts.append("cache " + str(age) + "s")
    database = shared / "memory-bridge" / "outbox.sqlite"
    if database.is_file() and not database.is_symlink():
        try:
            import sqlite3
            from contextlib import closing
            with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True, timeout=0.05)) as connection:
                phases = dict(connection.execute("SELECT phase,count(*) FROM events WHERE project=? GROUP BY phase", (projects[project],)))
            pending = sum(count for phase, count in phases.items() if phase in {"pending", "sending"})
            parts.append("pendientes " + str(pending))
            parts.append("entregados " + str(phases.get("delivered", 0)))
            if phases.get("blocked", 0):
                parts.append("conflictos " + str(phases["blocked"]))
        except Exception:
            parts.append("cola sin verificar")
    return " | ".join(parts)


def remote_text(remote: dict[str, Any], project: str | None) -> str:
    if project is None:
        return "REMOTE CONTROL STATUS: UNKNOWN | URL:n/a"
    sessions = remote.get("sessions", {})
    row = sessions.get(project, {}) if isinstance(sessions, dict) else {}
    if not isinstance(row, dict):
        row = {}
    if row.get("enabled") is not True:
        state = {"starting": "INICIANDO", "reconnecting": "RECONECTANDO",
                 "disconnected": "DESCONECTADO", "unknown": "SIN VERIFICAR"}.get(row.get("connection_status"))
        # A registered URL is useful during reconnect, but only this project's.
        url = clean(row.get("url"), 400) or "n/a"
        return f"REMOTE CONTROL STATUS: FALSE ({state}) | URL:{url}" if state else "REMOTE CONTROL STATUS: FALSE | URL:n/a"
    return "REMOTE CONTROL STATUS: TRUE | URL:" + (clean(row.get("url"), 400) or "PENDING")


def visible_length(text: str) -> int:
    return len(ANSI_RE.sub("", text))


def wrap_cells(cells: list[str], width: int) -> list[str]:
    lines: list[str] = []
    previous_oversized = False
    for cell in cells:
        if visible_length(cell) > width:
            # A field is atomic: do not split labels, percentage/countdown
            # pairs, URLs or an ANSI sequence just to fill the last column.
            # All colored fields emitted by this renderer close their own SGR
            # state, so the existing separators are also safe color boundaries.
            fields = cell.split(" | ")
            current = fields[0]
            for field in fields[1:]:
                if visible_length(current) + visible_length(field) + 3 <= width:
                    current += " | " + field
                else:
                    lines.append(current)
                    current = "  " + field
            lines.append(current)
            previous_oversized = True
        elif lines and not previous_oversized and visible_length(lines[-1]) + visible_length(cell) + 3 <= width:
            lines[-1] += " / " + cell
        else:
            lines.append(cell)
            previous_oversized = False
    return lines


def render_footer(payload: dict[str, Any], usage: dict[str, Any], cache: dict[str, Any],
                  remote: dict[str, Any], bridge: dict[str, Any] | None = None,
                  *, project: str | None = None, jev: str = "JEV: SIN CONFIG",
                  obsidian: str = "SIN CONFIG", now: float | None = None,
                  color: bool | None = None, jev_usage: dict[str, Any] | None = None,
                  jev_local_usage: dict[str, Any] | None = None) -> str:
    now = time.time() if now is None else now
    color = supports_color(payload) if color is None else color
    providers = cache.get("providers", {})
    providers = providers if isinstance(providers, dict) else {}
    agy = providers.get("antigravity", {})
    agy = agy if isinstance(agy, dict) else {}
    cached = agy.get("windows", [])
    cached = cached if isinstance(cached, list) else []
    windows = {row.get("id"): {**row, "_stale": is_stale(agy, now)}
               for row in cached if isinstance(row, dict)}
    live = agy_windows(payload)
    windows.update({row["id"]: row for row in live})
    agy_rows = list(windows.values())
    agy_cells = []
    for label, pool in (("AGY Gemini", "gemini"), ("AGY Claude/GPT", "claude_gpt")):
        agy_cells.append(label + ": 5h " + window_text(agy_rows, 300, now, color, pool)
                         + " | sem " + window_text(agy_rows, 10080, now, color, pool)
                         + (" [CACHE ANTIGUA]" if is_stale(agy, now)
                            and not any(row.get("pool") == pool for row in live) else ""))
    codex_cells = []
    retired = disabled_accounts()
    for logical_id in CODEX_ACCOUNTS:
        if logical_id in retired:
            continue
        account = providers.get("openai_" + logical_id, {})
        codex_cells.append(codex_text(account if isinstance(account, dict) else {}, logical_id, now, color, compact=True))
    cells = [" / ".join(agy_cells)]
    cells.extend(" | ".join(codex_cells[index:index + 2]) for index in range(0, len(codex_cells), 2))
    cells.extend([
             jev_usage_text(jev, load_jev_usage() if jev_usage is None else jev_usage, now, color,
                            project=project, local_usage=jev_local_usage),
             label_text("OBSIDIAN", color) + ": " + clean(obsidian, 400)])
    bridge = bridge if isinstance(bridge, dict) else {}
    sources = bridge.get("sources", {})
    sources = sources if isinstance(sources, dict) else {}
    projects = bridge.get("projects", {})
    project_record = projects.get(project, {}) if isinstance(projects, dict) else {}
    project_record = project_record if isinstance(project_record, dict) else {}
    for key, label in BRIDGE_SOURCES:
        if {"chatgpt_enterprise_premium": "enterprise", "chatgpt_enterprise_standard": "enterprise_standard"}.get(key) in retired:
            continue
        record = sources.get(key, {})
        record = record if isinstance(record, dict) else {}
        project_counters = project_record.get("sources", {})
        counter = project_counters.get(key, {}) if isinstance(project_counters, dict) else {}
        if isinstance(counter, dict):
            # Query counts belong to this CLI; quotas remain account-level.
            record = {**record, **{name: counter[name] for name in (
                "requests_submitted", "responses_completed", "counter_status") if name in counter}}
        by_project = bridge.get('transport_health_by_project', {})
        health = by_project.get(project, bridge.get('transport_health', {})) if isinstance(by_project, dict) else bridge.get('transport_health', {})
        record = {**record, '_transport_health': health}
        cells.append(bridge_text(key, label, record, project_record, now, color, compact=True))
    width = payload.get("terminal_width")
    width = width if type(width) is int and width > 30 else 200
    # Keep the user's fixed row groups; wrap only a row that cannot fit.
    lines = [line for cell in cells for line in wrap_cells([cell], width)]
    lines.append(remote_text(remote, project))
    return "\n".join(lines)


def preview(now: float, color: bool) -> str:
    return "\n".join(f"{value:6.2f}: " + percent_text(value, color, now)
                     for value in (100, 75, 74.99, 50, 49.99, 25, 24.99, 1, 0))


def main() -> int:
    parser = argparse.ArgumentParser(description="Usage color and blink preview; never opens an AI session.")
    parser.add_argument("--preview", action="store_true")
    parser.add_argument("--watch-preview", action="store_true")
    parser.add_argument("--seconds", type=float, default=10)
    args = parser.parse_args()
    if not args.preview and not args.watch_preview:
        parser.error("use --preview or --watch-preview")
    color = supports_color({}, stdout_isatty=sys.stdout.isatty())
    if not args.watch_preview or not sys.stdout.isatty() or not color:
        print(preview(time.time(), color))
        return 0
    until = time.monotonic() + max(0, min(60, args.seconds))
    first = True
    try:
        while time.monotonic() < until:
            if not first:
                sys.stdout.write(ESC + "9A")
            sys.stdout.write(preview(time.time(), color) + "\n")
            sys.stdout.flush()
            first = False
            time.sleep(.25)
    except KeyboardInterrupt:
        pass
    finally:
        sys.stdout.write(RESET)
        sys.stdout.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
