"""Private namespace-aware memory meter; does not alter shared colors."""
import hashlib
import json
import re
import time
from pathlib import Path
from usage_status import load_json, timestamp

def obsidian_text(control: Path, project: str | None) -> str:
    config = load_json(control / "config" / "obsidian-bridge.json")
    if not config:
        return "SIN CONFIG"
    if config.get("enabled") is not True:
        return "INACTIVO"
    projects = config.get("projects", {})
    if not project or not isinstance(projects, dict) or project not in projects:
        return "SIN RUTA DEL PROYECTO"
    namespace = projects[project]
    if not isinstance(namespace, str) or not re.fullmatch(r"[a-z][a-z0-9-]{0,79}", namespace):
        return "SIN RUTA DEL PROYECTO"
    server, vault = config.get("server"), config.get("vault")
    if not isinstance(server, str) or not isinstance(vault, str) or not Path(server).is_file() or not Path(vault).is_dir():
        return "CONFIG INCOMPLETA"
    shared = control.parent.parent if control.parent.name == "projects" else control
    health = load_json(shared / "runtime" / "memory-read-health" / (namespace + ".json"))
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
    if (health.get("schema") != 1 or health.get("project") != namespace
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
