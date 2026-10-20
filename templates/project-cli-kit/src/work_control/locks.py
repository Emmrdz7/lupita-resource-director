from __future__ import annotations

import json
import os
import re
import threading
import time
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator

from .config import control_root, normalize_project


class ProjectLockError(RuntimeError):
    """Raised when a project already has an active writer."""


_held = threading.local()


def _lock_path(project: str) -> Path:
    path = control_root() / "locks" / f"{normalize_project(project)}.lock"
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


def _acquire(handle) -> None:
    handle.seek(0)
    if os.name == "nt":
        import msvcrt
        msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
    else:
        import fcntl
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)


def _release(handle) -> None:
    handle.seek(0)
    if os.name == "nt":
        import msvcrt
        msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
    else:
        import fcntl
        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


@contextmanager
def project_writer_lock(
    project: str,
    *,
    stale_after_seconds: int = 3600,
    wait_seconds: float = 0,
) -> Iterator[Path]:
    """OS-owned lock released on process exit, never by file age."""
    del stale_after_seconds
    with _file_writer_lock(_lock_path(project), normalize_project(project), wait_seconds) as path:
        yield path


@contextmanager
def named_writer_lock(name: str, *, wait_seconds: float = 15) -> Iterator[Path]:
    """Serialize controller-wide read/modify/write operations on a named store."""
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,79}", name):
        raise ValueError("Invalid named lock identifier")
    path = control_root() / "locks" / f"global-{name}.lock"
    path.parent.mkdir(parents=True, exist_ok=True)
    with _file_writer_lock(path, name, wait_seconds) as locked:
        yield locked


@contextmanager
def _file_writer_lock(path: Path, label: str, wait_seconds: float) -> Iterator[Path]:
    # The file remains present: unlinking it could let a second process lock a
    # different inode while the first owner is alive. PID/token are diagnostic;
    # only the kernel lock proves ownership, without a heartbeat race.
    key = str(path.resolve())
    held = getattr(_held, "paths", set())
    if key in held:
        raise ProjectLockError(f"Recursive writer lock rejected for '{label}'")
    descriptor = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
    handle = os.fdopen(descriptor, "r+b", buffering=0)
    deadline = time.monotonic() + max(0, wait_seconds)
    acquired = False
    try:
        while True:
            try:
                _acquire(handle)
                acquired = True
                break
            except OSError as exc:
                if time.monotonic() >= deadline:
                    raise ProjectLockError(
                        f"Another writer holds the lock for '{label}': {path}"
                    ) from exc
                time.sleep(min(0.025, max(0, deadline - time.monotonic())))
        _held.paths = held | {key}
        payload = {
            "pid": os.getpid(),
            "thread": threading.get_ident(),
            "owner_token": uuid.uuid4().hex,
            "created_utc": datetime.now(timezone.utc).isoformat(),
            "ownership": "operating-system-lock",
        }
        handle.seek(0)
        handle.write(json.dumps(payload).encode("utf-8"))
        handle.truncate()
        os.fsync(handle.fileno())
        yield path
    finally:
        if acquired:
            _held.paths = held
            _release(handle)
        handle.close()
