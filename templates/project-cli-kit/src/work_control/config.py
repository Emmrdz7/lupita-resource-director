from __future__ import annotations

import json
import os
import re
import tempfile
from pathlib import Path
from typing import Any

PROJECT_ALIASES = {}  # Initialized from the sealed descriptor by entry.


class ConfigError(RuntimeError):
    """Raised when local configuration is missing or unsafe."""


def project_descriptor() -> dict[str, Any]:
    """The release descriptor is sealed by the immutable wrapper manifest."""
    import re
    path = Path(__file__).resolve().parents[2] / "project-descriptor.json"
    descriptor = load_json(path)
    project = descriptor.get("id")
    if descriptor.get("schema") != 1 or not isinstance(project, str) or not re.fullmatch(r"[a-z][a-z0-9]*(?:-[a-z0-9]+)*", project) or len(project)>48:
        raise ConfigError("Invalid private project descriptor")
    root = Path(str(descriptor.get("control_root_ref", ""))).absolute()
    expected = root / "projects" / project / "config"
    if str(expected) != descriptor.get("config_dir") or expected.resolve() != expected:
        raise ConfigError("Private descriptor configuration path is invalid")
    public = root / "projects" / project / "project-descriptor.json"
    if public.is_symlink() or getattr(public, "is_junction", lambda: False)():
        raise ConfigError("Linked public project descriptor refused")
    if public.read_bytes() != path.read_bytes():
        raise ConfigError("Public/private project descriptor mismatch")
    return descriptor


def control_root() -> Path:
    descriptor = project_descriptor()
    expected = Path(descriptor["control_root_ref"]).absolute()
    override = os.environ.get("AI_CONTROL_ROOT")
    if override and Path(override).absolute() != expected:
        raise ConfigError("Private controller root override refused")
    return expected



def config_dir() -> Path:
    descriptor = project_descriptor()
    expected = Path(descriptor["config_dir"]).absolute()
    override = os.environ.get("AI_CONTROL_PROJECT_CONFIG_DIR")
    if override and Path(override).absolute() != expected:
        raise ConfigError("Cross-project configuration override refused")
    if expected.resolve() != expected:
        raise ConfigError("Linked private configuration directory refused")
    return expected



def projects_path() -> Path:
    return config_dir() / "projects.json"


def limits_path() -> Path:
    return config_dir() / "limits.json"


def routing_path() -> Path:
    return control_root() / "config" / "routing.json"



def usage_path() -> Path:
    return control_root() / "config" / "usage.json"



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
    fd, name = tempfile.mkstemp(prefix=path.name+".",suffix=".tmp",dir=path.parent)
    temp = Path(name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            json.dump(data, handle, indent=2, ensure_ascii=False, allow_nan=False)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        temp.replace(path)
    finally:
        temp.unlink(missing_ok=True)


def normalize_project(project: str) -> str:
    own = project_descriptor()["id"]
    if not isinstance(project, str) or project.strip().lower() != own:
        raise ConfigError("Private controller cannot operate on another project")
    return own



def load_projects() -> dict[str, Any]:
    projects = load_json(projects_path())
    descriptor = project_descriptor()
    own = descriptor["id"]
    if set(projects) != {own}:
        raise ConfigError("Private controller requires exactly its own project")
    record = projects[own]
    contract = descriptor["integration_contract"]
    namespace = contract.get("local_memory_namespace", contract["memory_namespace"])
    if (not isinstance(namespace, str) or len(namespace) > 80
            or not re.fullmatch(r"[a-z][a-z0-9]*(?:-[a-z0-9]+)*", namespace)):
        raise ConfigError("Invalid private local memory namespace")
    expected_memory = Path(descriptor["control_root_ref"]) / "memory" / namespace
    if (not isinstance(record, dict) or record.get("root") != descriptor["root"]
            or record.get("memory") != str(expected_memory)
            or type(record.get("enabled")) is not bool):
        raise ConfigError("Private project root/memory binding mismatch")
    for value in (record["root"], record["memory"]):
        path = Path(value)
        if not path.is_absolute() or path.absolute() != path.resolve():
            raise ConfigError("Redirected private project root/memory refused")
        cursor = path
        while cursor.parent != cursor:
            if cursor.is_symlink() or getattr(cursor, "is_junction", lambda: False)():
                raise ConfigError("Linked private project path refused")
            cursor = cursor.parent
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
    return Path(str(value)).expanduser().resolve()


def project_memory_dir(project: str) -> Path:
    project_id, record = get_project(project)
    value = record.get("memory")
    if not value:
        raise ConfigError(f"Project '{project_id}' does not have a memory path configured")
    path = Path(str(value)).expanduser().resolve()
    allowed = (control_root() / "memory").resolve()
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
    path = Path(str(value)).expanduser().resolve()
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
    return Path(str(value)).expanduser().resolve()


def project_index_candidates(project: str) -> Path | None:
    _, record = get_project(project)
    value = record.get("indexCandidates")
    if not value:
        return None
    return Path(str(value)).expanduser().resolve()


def project_enabled(project: str) -> bool:
    _, record = get_project(project)
    return bool(record.get("enabled", False))


def set_project_enabled(project: str, enabled: bool) -> None:
    project_id = normalize_project(project)
    projects = load_projects()
    if project_id not in projects:
        raise ConfigError(f"Project '{project_id}' is not configured")
    projects[project_id]["enabled"] = bool(enabled)
    save_json(projects_path(), projects)


def load_limits() -> dict[str, Any]:
    return load_json(limits_path())


def load_routing() -> dict[str, Any]:
    return load_json(routing_path())


def load_usage() -> dict[str, Any]:
    return load_json(usage_path())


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
