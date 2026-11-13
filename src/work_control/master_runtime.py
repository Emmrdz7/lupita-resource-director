"""Private runtime for the engineering Master, with no production-state writes."""
from __future__ import annotations

import os
from pathlib import Path

from .config import ConfigError, is_within, load_json, save_json


def prepare_runtime(workspace: Path, source: Path) -> Path:
    source = source.resolve()
    runtime = (workspace / "lupita" / ".lupita-state" / "runtime").resolve()
    if not is_within(runtime, workspace) or is_within(runtime, source):
        raise ConfigError("Master runtime must be private to the developer workspace")
    config = runtime / "config"
    config.mkdir(parents=True, exist_ok=True)
    # Read only operational controls. No credentials, client project records,
    # browser bindings, historical tasks or conversations are copied.
    source_launch = load_json(source / "config" / "launch.json")
    launch = {key: source_launch[key] for key in (
        "max_task_chars", "max_packet_chars", "headless_timeout_seconds",
        "codex_windows_sandbox",
    ) if key in source_launch}
    launch.update({
        "execution_enabled": False,
        "browser_enabled": False,
        "auto_two_stage_complex_build": False,
        "remember_meeting_by_default": False,
        "managed_execution_enabled": True,
        "stream_progress": True,
        "emergency_stop": bool(source_launch.get("emergency_stop", False)),
    })
    # A second console must not reset controls belonging to an active task.
    # Serialize first initialization; ordinary starts preserve all live state.
    bootstrap_lock = runtime / "bootstrap.lock"
    try:
        descriptor = os.open(bootstrap_lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    except FileExistsError as exc:
        raise ConfigError("Otro Master está inicializando este runtime") from exc
    try:
        os.close(descriptor)
        for name, value in {
            "projects.json": {}, "launch.json": launch,
            "browser.json": {"execution_enabled": False, "projects": {}},
        }.items():
            if not (config / name).exists():
                save_json(config / name, value)
    finally:
        bootstrap_lock.unlink(missing_ok=True)
    os.environ["AI_CONTROL_CONFIG_SOURCE_ROOT"] = str(source)
    # Account suspension and workflow holds are shared with the project CLIs.
    # Only task artifacts/memory belong to Master's private runtime.
    os.environ["AI_CONTROL_GUARD_ROOT"] = str(source)
    os.environ["AI_CONTROL_ROOT"] = str(runtime)
    os.environ["AI_CONTROL_REQUIRE_SANDBOX"] = "1"
    jev_template = workspace / "lupita-resource-director" / "config" / "jev-director.template.json"
    if not (config / "jev.json").exists() and jev_template.is_file():
        save_json(config / "jev.json", load_json(jev_template))
    ui_template = workspace / "lupita-resource-director" / "config" / "master-ui.template.json"
    if not (config / "master-ui.json").exists() and ui_template.is_file():
        save_json(config / "master-ui.json", load_json(ui_template))
    memory_path = config / 'obsidian-bridge.json'
    shared_memory = source / 'config' / 'obsidian-bridge.json'
    if not memory_path.exists() and shared_memory.is_file():
        installed = load_json(shared_memory)
        settings = {key: installed[key] for key in ('python', 'server', 'vault', 'timeout_seconds', 'context_chars') if key in installed}
        settings.update(enabled=installed.get('enabled') is True, projects={'lupita': 'lupita'}, timeout_seconds=12.0, context_chars=4000)
        save_json(memory_path, settings)
    return runtime


def assert_source_running() -> None:
    from .runtime_paths import configuration_source_root
    source = load_json(configuration_source_root() / "config" / "launch.json")
    if source.get("emergency_stop") is True:
        raise ConfigError("El Director tiene la parada de emergencia activa")
    if source.get("managed_execution_enabled") is False:
        raise ConfigError("La ejecución administrada está desactivada en el Director")
