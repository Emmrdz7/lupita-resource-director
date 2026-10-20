"""STATION-only entry point. The shared release pointer and controller stay unchanged."""
from __future__ import annotations

import os
from pathlib import Path
import sys


def guard_arguments(arguments: list[str]) -> None:
    from work_control.cli import _build_parser, _normalize_args
    from work_control.config import ConfigError, normalize_project
    parsed = _build_parser().parse_args(_normalize_args(arguments))
    if parsed.command.startswith("browser-"):
        raise ConfigError("Station browser is UNBOUND; no profile has been authorized")
    project = getattr(parsed, "project", None)
    if project:
        if normalize_project(project) != "station":
            raise ConfigError("The STATION controller cannot operate on another project")
    elif parsed.command not in {"usage-show", "usage-refresh", "resource-status"}:
        raise ConfigError("STATION commands must specify --project station; global task management is unavailable")


def main() -> int:
    root = Path(r"C:\AI-Control")
    source = Path(__file__).resolve().parent / "src"
    os.environ["AI_CONTROL_ROOT"] = str(root)
    os.environ.pop("AI_CONTROL_RPM_CONFIG_DIR", None)
    os.environ.pop("AI_CONTROL_PERSONAL_CONFIG_DIR", None)
    os.environ["AI_CONTROL_STATION_CONFIG_DIR"] = str(root / "projects" / "station" / "config")
    os.environ["AI_CONTROL_SOURCE_ROOT"] = str(source)
    os.environ["PYTHONDONTWRITEBYTECODE"] = "1"
    sys.dont_write_bytecode = True
    sys.path.insert(0, str(source))
    from work_control import cli
    from work_control.config import ConfigError, config_dir, load_projects
    try:
        config_dir()
        load_projects()
        guard_arguments(sys.argv[1:])
    except ConfigError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    return cli.main(sys.argv[1:])


if __name__ == "__main__":
    raise SystemExit(main())
