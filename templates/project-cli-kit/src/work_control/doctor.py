from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any


def _run(command: list[str], timeout: int = 15) -> dict[str, Any]:
    try:
        completed = subprocess.run(
            command,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
        output = (completed.stdout or completed.stderr or "").strip()
        return {
            "ok": completed.returncode == 0,
            "exit_code": completed.returncode,
            "output": output[:1000],
        }
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {
            "ok": False,
            "exit_code": None,
            "output": str(exc),
        }


def _powershell_executable() -> str | None:
    return shutil.which("powershell") or shutil.which("pwsh")


def _ps(command: str, timeout: int = 15) -> dict[str, Any]:
    executable = _powershell_executable()
    if not executable:
        return {"ok": False, "exit_code": None, "output": "PowerShell not found"}
    return _run(
        [executable, "-NoLogo", "-NoProfile", "-Command", command],
        timeout=timeout,
    )


def _command_record(name: str, version_command: str) -> dict[str, Any]:
    if os.name == "nt":
        path_result = _ps(
            f"$c = Get-Command {name} -ErrorAction SilentlyContinue; "
            "if ($null -eq $c) { exit 1 }; $c.Source"
        )
        version_result = _ps(version_command)
        return {
            "available": bool(path_result["ok"] and version_result["ok"]),
            "path": path_result["output"],
            "version": version_result["output"],
        }

    path = shutil.which(name)
    if not path:
        return {"available": False, "path": "", "version": ""}
    result = _run(version_command.split())
    return {
        "available": result["ok"],
        "path": path,
        "version": result["output"],
    }


def browser_paths() -> dict[str, str | None]:
    if os.name != "nt":
        return {
            "chrome": shutil.which("google-chrome") or shutil.which("chromium"),
            "edge": shutil.which("microsoft-edge"),
        }

    roots = [
        os.environ.get("PROGRAMFILES"),
        os.environ.get("PROGRAMFILES(X86)"),
        os.environ.get("LOCALAPPDATA"),
    ]
    candidates = {
        "chrome": [
            Path(root) / "Google/Chrome/Application/chrome.exe"
            for root in roots
            if root
        ],
        "edge": [
            Path(root) / "Microsoft/Edge/Application/msedge.exe"
            for root in roots
            if root
        ],
    }
    return {
        key: str(next((path for path in paths if path.exists()), "")) or None
        for key, paths in candidates.items()
    }


def run_doctor() -> dict[str, Any]:
    records = {
        "python": {
            "available": True,
            "path": sys.executable,
            "version": sys.version.split()[0],
        },
        "powershell": {
            "available": bool(_powershell_executable()),
            "path": _powershell_executable() or "",
            "version": _ps("$PSVersionTable.PSVersion.ToString()")["output"],
        },
        "codex": _command_record("codex", "codex --version"),
        "antigravity": _command_record("agy", "agy --version"),
        "gitlab_cli": _command_record("glab", "glab --version"),
        "gitlab_duo": _command_record("glab", "glab duo cli --version"),
        "git": _command_record("git", "git --version"),
    }

    if os.name == "nt":
        records["playwright_cli"] = _command_record(
            "playwright-cli",
            "playwright-cli --version",
        )
    else:
        path = shutil.which("playwright-cli")
        records["playwright_cli"] = {
            "available": bool(path),
            "path": path or "",
            "version": _run(["playwright-cli", "--version"])["output"]
            if path
            else "",
        }

    required = (
        "python",
        "powershell",
        "codex",
        "antigravity",
        "gitlab_cli",
        "gitlab_duo",
        "git",
    )
    return {
        "pass": all(records[name]["available"] for name in required),
        "tools": records,
        "browsers": browser_paths(),
        "playwright_required_now": False,
    }
