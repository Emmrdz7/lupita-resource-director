from __future__ import annotations

import json
import os
import re
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

PROJECT_ALIASES = {
    "trr": "therealreal",
    "therealreal": "therealreal",
    "the-realreal": "therealreal",
    "rpm": "rpminc",
    "rpm-inc": "rpminc",
    "rpminc": "rpminc",
    "lupita": "lupita",
}
PROJECT_ID_PATTERN = re.compile(r"^[a-z][a-z0-9_-]{0,39}$")
# Bounded lock stripes: same-process writers of the same destination serialize.
_JSON_PUBLICATION_LOCKS = tuple(threading.Lock() for _ in range(64))


class ConfigError(RuntimeError):
    """Raised when local configuration is missing or unsafe."""


def control_root() -> Path:
    override = os.environ.get("AI_CONTROL_ROOT")
    if override:
        return Path(override).expanduser().resolve()
    # ...\AI-Control\src\work_control\config.py -> ...\AI-Control
    return Path(__file__).resolve().parents[2]


def config_dir() -> Path:
    return control_root() / "config"


def projects_path() -> Path:
    return config_dir() / "projects.json"


def projects_overlay_path() -> Path | None:
    value = os.environ.get("AI_CONTROL_PROJECTS_OVERLAY", "").strip()
    return Path(os.path.expandvars(value)).expanduser().resolve() if value else None


def memory_root() -> Path:
    value = os.environ.get("AI_CONTROL_MEMORY_ROOT", "").strip()
    if value:
        return Path(os.path.expandvars(value)).expanduser().resolve()
    return (control_root() / "memory").resolve()


def _configured_path(value: str | Path) -> Path:
    raw = os.path.expandvars(str(value))
    raw = re.sub(
        r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}",
        lambda match: os.environ.get(match.group(1), match.group(0)),
        raw,
    )
    unresolved = re.search(r"\$\{[A-Za-z_][A-Za-z0-9_]*\}", raw)
    if unresolved:
        raise ConfigError(f"Environment variable is not set: {unresolved.group(0)}")
    return Path(raw).expanduser().resolve()


def limits_path() -> Path:
    return config_dir() / "limits.json"


def routing_path() -> Path:
    return config_dir() / "routing.json"


def usage_path() -> Path:
    return config_dir() / "usage.json"


def launch_path() -> Path:
    return config_dir() / "launch.json"


def load_json(path: Path) -> dict[str, Any]:
    try:
        with path.open("r", encoding="utf-8-sig") as handle:
            data = json.load(handle)
    except FileNotFoundError as exc:
        raise ConfigError(f"Configuration file not found: {path}") from exc
    except json.JSONDecodeError as exc:
        raise ConfigError(f"Invalid JSON in {path}: {exc}") from exc
    if not isinstance(data, dict):
        raise ConfigError(f"Expected a JSON object in {path}")
    return data


def save_json(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    # Each writer owns its temporary file; the destination is always whole JSON.
    temp = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", newline="\n", delete=False,
            dir=path.parent, prefix=f".{path.name}.", suffix=".tmp",
        ) as handle:
            temp = Path(handle.name)
            json.dump(data, handle, indent=2, ensure_ascii=False)
            handle.write("\n")
        key = os.path.normcase(os.path.abspath(path))
        with _JSON_PUBLICATION_LOCKS[hash(key) % len(_JSON_PUBLICATION_LOCKS)]:
            # Windows readers can briefly deny replacement. Do not retry ACL errors.
            for attempt in range(5):
                try:
                    temp.replace(path)
                    break
                except PermissionError as exc:
                    if getattr(exc, "winerror", None) not in (32, 33) or attempt == 4:
                        raise
                    time.sleep(0.01 * (2 ** attempt))
    finally:
        if temp is not None:
            try:
                temp.unlink(missing_ok=True)
            except OSError:
                # Preserve the original write error if cleanup is also blocked.
                pass


def normalize_project(project: str) -> str:
    normalized = project.strip().lower()
    if normalized in PROJECT_ALIASES:
        return PROJECT_ALIASES[normalized]
    if PROJECT_ID_PATTERN.fullmatch(normalized):
        return normalized
    allowed = ", ".join(sorted(PROJECT_ALIASES))
    raise ConfigError(
        f"Invalid project identifier '{project}'. Use a configured project slug; "
        f"known aliases: {allowed}"
    )


def load_projects() -> dict[str, Any]:
    projects = load_json(projects_path())
    overlay_path = projects_overlay_path()
    if overlay_path is None:
        return projects

    overlay = load_json(overlay_path)
    for project_id, record in overlay.items():
        if not PROJECT_ID_PATTERN.fullmatch(project_id):
            raise ConfigError(
                f"Invalid project identifier '{project_id}' in {overlay_path}"
            )
        if project_id in projects:
            raise ConfigError(
                f"Project overlay may not replace central project '{project_id}'"
            )
        if not isinstance(record, dict):
            raise ConfigError(
                f"Project '{project_id}' in {overlay_path} must be an object"
            )
        projects[project_id] = record
    return projects


def get_project(project: str) -> tuple[str, dict[str, Any]]:
    project_id = normalize_project(project)
    projects = load_projects()
    if project_id not in projects:
        raise ConfigError(f"Project '{project_id}' is not configured")
    record = projects[project_id]
    if not isinstance(record, dict):
        raise ConfigError(f"Project '{project_id}' has an invalid configuration")
    return project_id, record


def project_root(project: str) -> Path:
    project_id, record = get_project(project)
    value = record.get("root")
    if not value:
        raise ConfigError(f"Project '{project_id}' does not have a root configured")
    return _configured_path(value)


def project_memory_dir(project: str) -> Path:
    project_id, record = get_project(project)
    value = record.get("memory")
    if not value:
        raise ConfigError(f"Project '{project_id}' does not have a memory path configured")
    path = _configured_path(value)
    allowed = memory_root()
    if not is_within(path, allowed):
        raise ConfigError(
            f"Unsafe memory path for '{project_id}': {path}. "
            f"It must remain under {allowed}."
        )
    return path


def project_browser_profile(project: str) -> Path:
    project_id, record = get_project(project)
    value = record.get("browserProfile")
    if not value:
        raise ConfigError(
            f"Project '{project_id}' does not have a browser profile configured"
        )
    path = _configured_path(value)
    allowed = (control_root() / "browser" / "profiles").resolve()
    if not is_within(path, allowed):
        raise ConfigError(
            f"Unsafe browser profile for '{project_id}': {path}. "
            f"It must remain under {allowed}."
        )
    return path


def project_index_policy(project: str) -> Path | None:
    _, record = get_project(project)
    value = record.get("indexPolicy")
    if not value:
        return None
    return _configured_path(value)


def project_index_candidates(project: str) -> Path | None:
    _, record = get_project(project)
    value = record.get("indexCandidates")
    if not value:
        return None
    return _configured_path(value)


def project_enabled(project: str) -> bool:
    _, record = get_project(project)
    return bool(record.get("enabled", False))


def set_project_enabled(project: str, enabled: bool) -> None:
    # Validate the merged view, but persist only the document that owns the
    # project. Saving the merged view would copy private overlay entries into
    # central configuration and make the next load reject them as duplicates.
    project_id, _ = get_project(project)
    destination = projects_path()
    projects = load_json(destination)
    if project_id not in projects:
        overlay = projects_overlay_path()
        if overlay is None:
            raise ConfigError(f"Project '{project_id}' is not configured")
        destination = overlay
        projects = load_json(destination)
    projects[project_id]["enabled"] = bool(enabled)
    save_json(destination, projects)


def load_limits() -> dict[str, Any]:
    from .runtime_paths import read_config_path
    return load_json(read_config_path("limits.json"))


def load_routing() -> dict[str, Any]:
    from .runtime_paths import read_config_path
    data = load_json(read_config_path("routing.json"))
    marker = data.get("_master_capacity_snapshot")
    if marker is not None:
        # Compatibility snapshot for an already-running Master. Old processes
        # read its disabled profile; new code follows the current shared catalog
        # and applies the expiring provider-health gate in router, avoiding a
        # permanently frozen clone of shared routing. Never discard user edits.
        import hashlib
        from .runtime_paths import configuration_source_root
        body = {key: value for key, value in data.items() if key != "_master_capacity_snapshot"}
        digest = hashlib.sha256(json.dumps(body, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
        if (not isinstance(marker, dict) or marker.get("schema") != 1
                or marker.get("snapshot_sha256") != digest
                or configuration_source_root().resolve() == control_root().resolve()):
            raise ConfigError("Master capacity snapshot changed; preserve it and reconcile local routing edits")
        data = load_json(configuration_source_root() / "config" / "routing.json")
    return data


def load_usage() -> dict[str, Any]:
    from .runtime_paths import read_config_path
    return load_json(read_config_path("usage.json"))


def load_launch() -> dict[str, Any]:
    return load_json(launch_path())


def save_launch(data: dict[str, Any]) -> None:
    save_json(launch_path(), data)


def save_usage(data: dict[str, Any]) -> None:
    save_json(usage_path(), data)


def is_within(path: Path, parent: Path) -> bool:
    try:
        path.resolve().relative_to(parent.resolve())
        return True
    except ValueError:
        return False


def safe_relative_path(root: Path, value: str | Path) -> Path:
    raw = str(value).replace("/", os.sep).replace("\\", os.sep)
    if re.match(r"^[A-Za-z]:", raw) or raw.startswith(os.sep):
        candidate = Path(raw).expanduser().resolve()
    else:
        candidate = (root / raw).resolve()
    if not is_within(candidate, root):
        raise ConfigError(f"Path traversal or out-of-scope path rejected: {value}")
    return candidate
