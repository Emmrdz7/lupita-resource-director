"""Task authority belongs to the controller, never to worker environment flags.

The context is populated only by the in-process broker after authenticating a
short-lived capability. This is not a replacement for OS/harness isolation.
"""
from __future__ import annotations

import os
import math
import time
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any, Iterator

from .config import ConfigError, normalize_project

_scope: ContextVar[dict[str, Any] | None] = ContextVar("ai_control_authority", default=None)


def worker_context() -> bool:
    return bool(os.environ.get("AI_CONTROL_AGENT_ACTIVE") or
                os.environ.get("AI_CONTROL_PACKET_ID") or
                os.environ.get("AI_CONTROL_BROKER_TOKEN"))


def is_broker_context() -> bool:
    return _scope.get() is not None


def resolve_task_authority(project: str, session: str | None = None) -> dict[str, Any] | None:
    scope = _scope.get()
    if scope is None:
        if worker_context():
            raise ConfigError("Worker browser access must use the task broker; environment flags do not authorize actions.")
        return None
    if scope.get("project") != normalize_project(project):
        raise ConfigError("Task capability does not authorize this project")
    if session and scope.get("session") != session:
        raise ConfigError("Task capability does not authorize this browser session")
    try:
        expiry = float(scope.get("expires_at", 0))
    except (TypeError, ValueError) as exc:
        raise ConfigError("Invalid task capability expiry") from exc
    if not math.isfinite(expiry) or expiry <= time.time() or scope.get("revoked") or scope.get("state") != "RUNNING":
        raise ConfigError("Task capability expired or was revoked")
    return dict(scope)


@contextmanager
def controller_scope(scope: dict[str, Any]) -> Iterator[None]:
    token = _scope.set(dict(scope))
    try:
        yield
    finally:
        _scope.reset(token)
