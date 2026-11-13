from __future__ import annotations

import json
import os
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator

from .config import control_root, normalize_project


class ProjectLockError(RuntimeError):
    """Raised when a project already has an active writer."""


def _lock_path(project: str) -> Path:
    project_id = normalize_project(project)
    path = control_root() / "locks" / f"{project_id}.lock"
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


@contextmanager
def project_writer_lock(
    project: str,
    *,
    stale_after_seconds: int = 3600,
) -> Iterator[Path]:
    path = _lock_path(project)
    now = time.time()

    if path.exists():
        try:
            age = now - path.stat().st_mtime
        except OSError:
            age = 0

        if age > stale_after_seconds:
            try:
                path.unlink()
            except OSError as exc:
                raise ProjectLockError(
                    f"Stale lock could not be removed: {path}"
                ) from exc

    flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY
    try:
        descriptor = os.open(path, flags)
    except FileExistsError as exc:
        owner = ""
        try:
            owner = path.read_text(encoding="utf-8", errors="replace").strip()
        except OSError:
            pass
        detail = f" ({owner})" if owner else ""
        raise ProjectLockError(
            f"Another writer holds the lock for '{normalize_project(project)}': "
            f"{path}{detail}"
        ) from exc

    payload = {
        "pid": os.getpid(),
        "created_utc": datetime.now(timezone.utc).isoformat(),
    }
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            json.dump(payload, handle)
        yield path
    finally:
        try:
            path.unlink()
        except FileNotFoundError:
            pass
