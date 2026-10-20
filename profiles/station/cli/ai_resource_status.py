"""Station quotas with the shared locked refresher; isolated Station session/ledger."""
from __future__ import annotations

import json
import ntpath
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

sys.path.insert(0, r"C:\AI-Control\statusline\rpm-v3")
from resource_windows import agy_windows, load_json, number, timestamp

CONTROL = Path(r"C:\AI-Control\projects\station")
SHARED = Path(r"C:\AI-Control")
USAGE_PATH = CONTROL / "config" / "usage.json"
CACHE_PATH = SHARED / "runtime" / "resource-windows.json"
REMOTE_STATE = CONTROL / "runtime" / "remote-control.json"
REFRESHER = SHARED / "statusline" / "rpm-v3" / "refresh_resources.py"
REFRESH_LOCK = SHARED / "runtime" / "resource-windows-refresh.lock"
REFRESH_ATTEMPT = SHARED / "runtime" / "resource-windows-refresh.attempt"
REFRESH_SECONDS = 900



def observe_remote(remote, project, control):
    """Load only pinned private observer bytes; fail closed on any drift."""
    import hashlib
    import re
    import types
    sys.dont_write_bytecode = True
    if project != 'station':
        return dict(remote) if isinstance(remote, dict) else {}
    try:
        source = CONTROL/'statusline/remote_observer.py'
        if source.resolve() != source or source.stat().st_size > 131072:
            raise ValueError('redirected_or_oversized_observer')
        for parent in (source, *source.parents):
            if parent.is_symlink() or getattr(parent,'is_junction',lambda:False)():
                raise ValueError('redirected_observer')
        raw = source.read_bytes()
        if hashlib.sha256(raw).hexdigest() != '343699fe2c7432f1ec580aedec3f01758c4a7de175a1167210f233f44ac899d9':
            raise ValueError('private_observer_drift')
        module = types.ModuleType('own_pinned_remote_observer')
        module.__file__ = str(source)
        exec(compile(raw,str(source),'exec'),module.__dict__)
        return module.observe_remote(remote,project,CONTROL)
    except Exception:
        result = dict(remote) if isinstance(remote,dict) else {}
        sessions = result.get('sessions',{})
        sessions = dict(sessions) if isinstance(sessions,dict) else {}
        row = sessions.get('station',{})
        row = dict(row) if isinstance(row,dict) else {}
        url = row.get('url','')
        if not isinstance(url,str) or not re.fullmatch(r'https://antigravity\.google\.com/r/[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}-v2',url):
            url = ''
        sessions['station'] = {**row,'enabled':False,'connection_status':'unknown','url':url}
        result['sessions'] = sessions
        return result


def _countdown(record: dict[str, Any], now: float) -> str:
    reset = timestamp(record.get("resets_at"))
    seconds = reset - now if reset is not None else number(record.get("reset_in_seconds"))
    if seconds is None:
        return "reinicio no informado"
    if seconds <= 0:
        return "actualizando"
    total = int(seconds)
    days, rem = divmod(total, 86400)
    hours, rem = divmod(rem, 3600)
    minutes, secs = divmod(rem, 60)
    return f"{days:02d}:{hours:02d}:{minutes:02d}:{secs:02d}"


def _window_text(windows: list[dict[str, Any]], minutes: int, now: float, pool: str | None = None) -> str:
    selected = [row for row in windows if isinstance(row, dict)
                and row.get("window_minutes") == minutes
                and (pool is None or row.get("pool") == pool)
                and number(row.get("remaining_percent")) is not None]
    if not selected:
        return "no informado"
    row = min(selected, key=lambda item: float(item["remaining_percent"]))
    percent = max(0.0, min(100.0, float(row["remaining_percent"])))
    return f"{percent:.2f}% {_countdown(row, now)}"


def _canonical_windows_cwd(value: object) -> str | None:
    """Canonicalize absolute DOS paths without filesystem access or cwd inference."""
    if not isinstance(value, str) or not value:
        return None
    path = value.replace('/', '\\')
    drive, tail = ntpath.splitdrive(path)
    if len(drive) != 2 or drive[0] not in 'abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ' or drive[1] != ':' or not tail.startswith('\\'):
        return None
    if any(ord(char) < 32 or ord(char) == 127 or 0xD800 <= ord(char) <= 0xDFFF or char in '<>:"|?*' for char in tail):
        return None
    # Win32 trims trailing dots/spaces: reject that ambiguity instead of guessing.
    if any(part not in ('', '.', '..') and part.endswith((' ', '.')) for part in tail.split('\\')):
        return None
    return ntpath.normpath(path).casefold()


def _current_project(payload: dict[str, Any]) -> str | None:
    cwd = _canonical_windows_cwd(payload.get("cwd"))
    if cwd is None:
        return None
    for root, project in {r"d:\lupita-work\lupita-station": "station"}.items():
        if cwd == root or cwd.startswith(root + "\\"):
            return project
    return None


def _remote_session_text(sessions: dict[str, Any], project: str | None) -> str:
    if project is None:
        return "REMOTE CONTROL STATUS: UNKNOWN | URL:n/a"
    row = sessions.get(project, {})
    if not isinstance(row, dict):
        return "REMOTE CONTROL STATUS: FALSE | URL:n/a"
    if not bool(row.get("enabled", False)):
        state = row.get("connection_status", "")
        label = {"starting": "INICIANDO", "reconnecting": "RECONECTANDO",
                 "disconnected": "DESCONECTADO", "unknown": "SIN VERIFICAR"}.get(state)
        url = str(row.get("url") or "").strip() or "n/a"
        if label:
            return f"REMOTE CONTROL STATUS: FALSE ({label}) | URL:{url}"
        return "REMOTE CONTROL STATUS: FALSE | URL:n/a"
    return f"REMOTE CONTROL STATUS: TRUE | URL:{str(row.get('url') or '').strip() or 'PENDING'}"


def _jev_text() -> str:
    config = load_json(SHARED / "config" / "jev.json")
    if not config.get("enabled", False):
        return "JEV: OFF"
    if not os.environ.get("TYPESAFE_API_KEY", "").strip() and not (SHARED / "secrets" / "typesafe-api-key.dpapi").exists():
        return "JEV: WAITING_KEY"
    mode = str(config.get("mode") or "shadow").lower()
    if mode == "shadow":
        return "JEV: SHADOW"
    return f"JEV: {mode.upper()}"


def _stale(provider: dict[str, Any], now: float) -> str:
    observed = timestamp(provider.get("observed_at"))
    return " [cache antigua]" if observed is not None and now - observed > REFRESH_SECONDS * 2 else ""


def _gitlab_text(record: dict[str, Any], now: float) -> str:
    """Credit-specific telemetry is supplied by the separate Duo collector."""
    quota = record.get("quota", {})
    if not isinstance(quota, dict):
        quota = {}
    remaining = number(quota.get("remaining", quota.get("credits_remaining")))
    total = number(quota.get("total", quota.get("credits_total")))
    unit = str(quota.get("unit") or "creditos")
    parts = []
    if quota.get("kind") == "trial":
        parts.append("TRIAL")
    namespace = quota.get("namespace")
    if namespace:
        parts.append(str(namespace))
    if remaining is not None and total is not None:
        parts.append(f"{remaining:g}/{total:g} {unit} restantes")
    elif remaining is not None:
        parts.append(f"{remaining:g} {unit} restantes")
    elif record.get("status") == "blocked" or record.get("available") is False:
        parts.append("sin acceso verificado")
    else:
        parts.append("saldo no expuesto")
    if remaining == 0:
        parts.append("agotados")
    if record.get("last_known_quota"):
        parts.append("saldo anterior; ultima consulta sin saldo")
    if quota.get("credits_available") is True and remaining != 0:
        parts.append("creditos disponibles")
    if quota.get("expires_at"):
        parts.append("vence " + str(quota["expires_at"]))
    period = quota.get("period")
    if period:
        parts.append(f"periodo {period}")
    if quota.get("resets_at"):
        parts.append("reinicio " + _countdown(quota, now))
    if record.get("entitlement"):
        parts.append(str(record["entitlement"]))
    if record.get("last_success_at"):
        parts.append("uso verificado")
    # Credits have their own actual period, not an invented rolling window.
    no_windows = quota.get("windows_5h") == "not_applicable" and quota.get("weekly") == "not_applicable"
    parts.append("5h/sem: no aplica" if no_windows else "5h/sem: no informado")
    return "GITLAB DUO: " + " | ".join(parts) + _stale(record, now)


def _gitlab_observation(shared: object, private: object) -> dict[str, Any]:
    records = [row for row in (shared, private) if isinstance(row, dict) and row]
    if not records:
        return {}
    observed = lambda row: timestamp(row.get("observed_at")) or 0
    latest = max(records, key=observed)
    balances = []
    for row in records:
        quota = row.get("quota")
        remaining = number(quota.get("remaining", quota.get("credits_remaining"))) if isinstance(quota, dict) else None
        if remaining is not None and remaining >= 0:
            balances.append(row)
    selected = max(balances, key=observed) if balances else latest
    if balances and observed(selected) < observed(latest):
        # Keep the dated balance, not an assertion of current availability.
        # A newer failed/empty probe does not erase confirmed credit telemetry.
        return {**selected, "last_known_quota": True, "available": False,
                "status": "unavailable", "quota": {**selected["quota"], "credits_available": None}}
    return selected


def _gitlab_cache_path(project: str | None) -> Path | None:
    if project != 'station':
        return None
    return CONTROL / 'runtime' / 'gitlab-pool.json'


def _duo_execution_text(project: str | None) -> str:
    if project != 'station':
        return ''
    label = 'Station'
    ledger = load_json(CONTROL / 'config' / 'resource-ledger.json')
    events = ledger.get('events', [])
    events = [row for row in events if isinstance(row, dict) and row.get('pool') == 'gitlab' and row.get('project') == project] if isinstance(events, list) else []
    if events:
        last = max(events, key=lambda row: timestamp(row.get('timestamp')) or 0)
        # Process exit is reported as such, never as proof of business correctness.
        return f"uso {label}: {len(events)} ejecuciones | ultima salida {last.get('exit_code', '?')}"
    canary = load_json(CONTROL / 'runtime' / 'gitlab-duo-canary.json')
    if canary.get('success') is True:
        return f'canario OK | tareas {label}: 0'
    return f'uso {label}: sin ejecuciones registradas'


def _codex_account_text(record: dict[str, Any], logical_id: str, now: float) -> str:
    label = "CODEX PERSONAL" if logical_id == "personal" else "CODEX EMPRESA"
    if (record.get("account_verified") is not True
            or record.get("account_pool_id") != logical_id):
        return label + ": PENDIENTE DE VERIFICAR CUENTA Y CUOTAS"
    windows = record.get("windows")
    windows = windows if isinstance(windows, list) else []
    credits = record.get("credits")
    credits = credits if isinstance(credits, dict) else {}
    parts = []
    if windows:
        parts.append(f"5h {_window_text(windows, 300, now)}")
        parts.append(f"sem {_window_text(windows, 10080, now)}")
    elif not credits:
        parts.append("5h no informado")
        parts.append("sem no informado")
    # Additional purchased credits are separate from included subscription quota.
    # hasCredits=false must never mark positive included windows as exhausted.
    balance = credits.get("balance")
    credit_label = "creditos adicionales" if windows else "creditos"
    if credits.get("unlimited") is True:
        parts.append(credit_label + ": sin limite")
    elif isinstance(balance, str):
        parts.append(credit_label + ": " + balance)
    elif credits.get("hasCredits") is False:
        parts.append(credit_label + ": no disponibles")
    elif credits.get("hasCredits") is True:
        parts.append(credit_label + ": saldo no informado")
    plan = record.get("plan_type")
    if isinstance(plan, str) and plan:
        parts.append("plan " + plan)
    if record.get("refresh_error"):
        parts.append("ultima lectura fallida; cuota anterior")
    return label + ": " + " | ".join(parts) + _stale(record, now)


def render(payload: dict[str, Any], usage: dict[str, Any], cache: dict[str, Any],
           remote: dict[str, Any], gitlab: dict[str, Any] | None = None,
           now: float | None = None) -> str:
    # A shared formatter keeps account identity and quota thresholds identical
    # across projects. Existing project detection and refresh locking remain.
    sys.path.insert(0, str(SHARED / "statusline"))
    from usage_status import bridge_snapshot, render_footer
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from private_memory_status import obsidian_text
    project = _current_project(payload)
    remote = observe_remote(remote, project, CONTROL)
    obsidian_control = SHARED / "projects" / project if project in ("personal", "station", "rpminc") else SHARED
    return render_footer(payload, usage, cache, remote, bridge_snapshot(),
                         project=project, jev=_jev_text(),
                         obsidian=obsidian_text(obsidian_control, project), now=now)


def _kick_background_refresh_if_stale(cache: dict[str, Any]) -> None:
    if os.environ.get("AI_CONTROL_DISABLE_RESOURCE_REFRESH", "") == "1":
        return
    now = time.time()
    last = timestamp(cache.get("last_attempt_at"))
    if last is not None and 0 <= now - last < REFRESH_SECONDS:
        return
    try:
        if 0 <= now - REFRESH_ATTEMPT.stat().st_mtime < REFRESH_SECONDS:
            return
    except OSError:
        pass
    if not REFRESHER.exists():
        return
    interpreter = shutil.which("pythonw.exe") or shutil.which("python.exe") or sys.executable
    try:
        REFRESH_LOCK.parent.mkdir(parents=True, exist_ok=True)
        # Atomic claim happens BEFORE spawning, avoiding a process per redraw.
        fd = os.open(str(REFRESH_LOCK), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        os.close(fd)
    except FileExistsError:
        # Individual collectors are time bounded. Reclaim abandoned locks.
        try:
            if now - REFRESH_LOCK.stat().st_mtime > 180:
                REFRESH_LOCK.unlink()
        except OSError:
            pass
        return
    except OSError:
        return
    try:
        REFRESH_ATTEMPT.touch()
        subprocess.Popen([interpreter, str(REFRESHER), "--claimed"],
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL, close_fds=True,
                         creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                         env={**os.environ, "AI_CONTROL_ROOT": str(SHARED)})
    except OSError:
        try:
            REFRESH_LOCK.unlink()
        except OSError:
            pass


def main() -> int:
    try:
        payload = json.load(sys.stdin)
    except (ValueError, OSError):
        payload = {}
    if not isinstance(payload, dict):
        payload = {}
    cache = load_json(CACHE_PATH)
    _kick_background_refresh_if_stale(cache)
    output = render(payload, load_json(USAGE_PATH), cache, load_json(REMOTE_STATE))
    sys.stdout.write(output)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
