"""Build the context-free Windows project CLI release artifact."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import zipfile


REPO = Path(__file__).resolve().parents[1]
SOURCE = REPO / "templates" / "project-cli-kit"
VERSION = "3.6.2"
NAME = "project-cli-capabilities-" + VERSION
OUTPUT = REPO / "releases" / NAME
ROOT_FILES = (
    "native_command_hook.py",
    "README.txt", "kit-manifest.json", "provision_project.py", "upgrade_existing.py",
    "memory_initialize.py", "project_director_hook.py", "research_templates.py", "command_templates.py",
    "runtime_templates.py", "build_kit_manifest.py", "statusline_dispatcher.py", "project-cli-template.pyproj",
)
FOLDERS = ("src/work_control", "chat/session-runtime", "statusline", "console")


def digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def sources() -> list[tuple[str, Path]]:
    rows = [(name, SOURCE / name) for name in ROOT_FILES]
    for folder in FOLDERS:
        rows.extend((str(path.relative_to(SOURCE)).replace("\\", "/"), path)
                    for path in sorted((SOURCE / folder).glob("*.py")))
    if any(not path.is_file() for _, path in rows):
        raise FileNotFoundError("Release source is incomplete")
    return sorted(rows)


def build() -> dict:
    kit = json.loads((SOURCE / "kit-manifest.json").read_text(encoding="utf-8"))
    if kit.get("template_version") != VERSION or kit.get("context_payloads") != []:
        raise ValueError("Kit version or context boundary is invalid")
    OUTPUT.mkdir(parents=True, exist_ok=True)
    archive = OUTPUT / (NAME + ".zip")
    manifest_rows = []
    with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_DEFLATED,
                         compresslevel=9) as bundle:
        for relative, path in sources():
            data = path.read_bytes()
            info = zipfile.ZipInfo(NAME + "/" + relative,
                                   date_time=(2026, 10, 12, 0, 0, 0))
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = 0o644 << 16
            bundle.writestr(info, data)
            manifest_rows.append({"path": relative,
                                  "sha256": hashlib.sha256(data).hexdigest()})
    result = {"schema": 1, "release": NAME, "artifact": archive.name,
              "artifact_sha256": digest(archive),
              "targets": ["rpminc", "personal", "station", "tcna", "smurfit", "new-project"],
              "excluded_targets": ["TRR"], "context_payloads": [],
              "capabilities": ["shared-resource-pool", "bridge", "jev-director",
                               "programmatic-shadow", "layer-telemetry", "obsidian-context",
                               "guarded-conversation", "persistent-provider-holds",
                               "certified-agy-adapter", "fresh-agy-catalog-required",
                               "cached-pool-footer", "single-owner-terminal-output"],
              "files": manifest_rows}
    (OUTPUT / "manifest.json").write_text(
        json.dumps(result, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    (OUTPUT / (archive.name + ".sha256")).write_text(
        result["artifact_sha256"] + "  " + archive.name + "\n", encoding="ascii")
    return result


if __name__ == "__main__":
    print(json.dumps(build(), indent=2))
