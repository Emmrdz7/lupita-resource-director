"""Separate read-only pool configuration from a client's writable runtime."""
from __future__ import annotations

import os
from pathlib import Path

from .config import ConfigError, control_root


SHARED_CONFIG = frozenset({
    "limits.json", "routing.json", "usage.json", "launch.json",
    "resource-balancer.json", "policy.json", "jev.json", "codex-accounts.json",
})


def configuration_source_root() -> Path:
    value = os.environ.get("AI_CONTROL_CONFIG_SOURCE_ROOT", "").strip()
    return Path(value).expanduser().resolve() if value else control_root()


def read_config_path(name: str) -> Path:
    """Local overrides first; explicitly allowed shared settings are read-only.

    Writers must continue using config_dir()/control_root(), never this helper.
    Project registries, browser bindings and other clients' state never fall back.
    """
    if name not in SHARED_CONFIG:
        raise ConfigError(f"Configuration is not shareable: {name}")
    local = control_root() / "config" / name
    if local.exists():
        return local
    return configuration_source_root() / "config" / name


def jev_secret_path() -> Path:
    # Read the already-configured encrypted credential in place, never copy it.
    return configuration_source_root() / "secrets" / "typesafe-api-key.dpapi"
