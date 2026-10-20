"""Read-only private Obsidian status without opening project context."""
from __future__ import annotations

import json
from pathlib import Path


def _read(path: Path) -> dict:
    try:
        value = json.loads(path.read_text(encoding="utf-8-sig"))
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError):
        return {}


def obsidian_text(control: Path, project: str | None) -> str:
    config = _read(Path(control) / "config" / "obsidian-bridge.json")
    if config.get("enabled") is not True:
        return "INACTIVO"
    projects = config.get("projects", {})
    if not project or not isinstance(projects, dict) or project not in projects:
        return "SIN RUTA DEL PROYECTO"
    health_root = Path(control) / "runtime" / "memory-read-health"
    namespace = projects[project]
    health = _read(health_root / (str(namespace) + ".json"))
    if health.get("category") == "ready" and health.get("last_success_at"):
        return "CONECTADO (lectura comprobada)"
    return "CONFIGURADO (lectura pendiente)"
