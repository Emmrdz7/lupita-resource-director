"""AGY model syntax and locally cached availability; never selects a worker."""
from __future__ import annotations

import copy
import json
import math
import os
import re
import shutil
import subprocess
import tempfile
import time
from pathlib import Path

from .config import ConfigError, control_root

_EFFORT = re.compile(r"-(low|medium|high|xhigh|max)$")
_MODEL = re.compile(r"(?:gemini|claude|gpt)-[a-z0-9]+(?:[.-][a-z0-9]+)*")
_CACHE_SECONDS = 300


def model_arguments(model: str, effort: str | None) -> list[str]:
    """Fixed-effort model IDs must not also receive the CLI's --effort flag."""
    if not isinstance(model, str) or not model or model != model.strip():
        raise ConfigError("AGY requires a valid model identifier")
    configured = str(effort or "").strip().lower()
    suffix = _EFFORT.search(model)
    if suffix:
        if configured and configured != suffix.group(1):
            raise ConfigError("AGY model ID conflicts with its configured effort")
        return ["--model", model]
    return ["--model", model] + (["--effort", configured] if configured else [])


def _model_row(model: str, label: str) -> dict:
    if (not isinstance(model, str) or not _MODEL.fullmatch(model)
            or not isinstance(label, str) or not label.strip()
            or len(model) > 128 or len(label) > 256
            or any(ord(character) < 32 or ord(character) == 127 for character in label)):
        raise ConfigError("AGY returned an unrecognized model catalog")
    suffix = _EFFORT.search(model)
    return {"id": model, "label": label, "effort": suffix.group(1) if suffix else None,
            "pool": "antigravity_gemini" if model.startswith("gemini-") else "antigravity_claude_gpt"}


def _parse_catalog(stdout: str) -> list[dict]:
    if not isinstance(stdout, str) or not stdout.strip() or len(stdout) > 65536:
        raise ConfigError("AGY returned an empty or invalid model catalog")
    rows, seen = [], set()
    for line in stdout.splitlines():
        fields = line.split("\t")
        if len(fields) != 2:
            raise ConfigError("AGY returned an unrecognized model catalog")
        row = _model_row(*fields)
        if row["id"] in seen:
            raise ConfigError("AGY returned duplicate model IDs")
        rows.append(row)
        seen.add(row["id"])
    return rows


def _fresh_cache(path: Path) -> list[dict] | None:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(value, dict) or set(value) != {"version", "fetched_at", "models"}:
            return None
        stamp = value["fetched_at"]
        if (type(value["version"]) is not int or value["version"] != 1
                or type(stamp) not in (int, float) or not math.isfinite(stamp)
                or not 0 <= time.time() - stamp < _CACHE_SECONDS):
            return None
        rows = value["models"]
        if not isinstance(rows, list) or not rows:
            return None
        seen = set()
        for row in rows:
            if (not isinstance(row, dict) or set(row) != {"id", "label", "effort", "pool"}
                    or row != _model_row(row["id"], row["label"]) or row["id"] in seen):
                return None
            seen.add(row["id"])
        return rows
    except (OSError, ValueError, TypeError, ConfigError):
        return None


def _save_cache(path: Path, rows: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent,
                                         prefix=path.name + ".", suffix=".tmp", delete=False) as handle:
            temporary = Path(handle.name)
            json.dump({"version": 1, "fetched_at": time.time(), "models": rows}, handle)
        os.replace(temporary, path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def load_catalog(force: bool = False, *, cached_only: bool = False, root=None) -> list[dict]:
    path = (Path(root) if root is not None else control_root()) / "runtime" / "agy-models.json"
    cached = _fresh_cache(path)
    if cached is not None and not force:
        return cached
    if cached_only:
        raise ConfigError("No fresh local AGY catalog; no provider refresh was attempted")
    try:
        executable = shutil.which("agy")
        if not executable:
            raise ConfigError("AGY CLI is unavailable")
        command = [executable, "models"]
        if os.name == "nt" and Path(executable).suffix.lower() == ".ps1":
            powershell = shutil.which("powershell.exe") or shutil.which("pwsh.exe")
            if not powershell:
                raise ConfigError("PowerShell is required for the AGY CLI wrapper")
            command = [powershell, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", *command]
        result = subprocess.run(command, capture_output=True, text=True, encoding="utf-8",
                                errors="replace", timeout=15, check=False, shell=False,
                                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        if result.returncode != 0:
            raise ConfigError("AGY model catalog command failed")
        rows = _parse_catalog(result.stdout)
    except (OSError, subprocess.SubprocessError, ConfigError):
        cached = _fresh_cache(path)
        if cached is not None:
            return cached
        raise ConfigError("AGY model availability could not be verified; no fresh catalog is available") from None
    try:
        _save_cache(path, rows)
    except OSError:
        pass  # A verified live catalog remains usable if its cache cannot be saved.
    return rows


def filter_available_profiles(routing: dict, catalog: list[dict]) -> dict:
    """Disable unavailable AGY profiles without aliases, substitutions or ranking."""
    result = copy.deepcopy(routing)
    available = {row["id"] for row in catalog}
    for profile in result.get("profiles", {}).values():
        if profile.get("agent") != "agy":
            continue
        try:
            if profile.get("model") not in available:
                raise ConfigError("AGY model is absent from the current catalog")
            model_arguments(profile["model"], profile.get("effort"))
        except ConfigError:
            profile["enabled"] = False
    return result
