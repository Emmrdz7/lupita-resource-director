"""Verify one target against the sealed, context-free CLI capability release."""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
import zipfile


REPO = Path(__file__).resolve().parents[1]
TARGETS = {"rpminc", "personal", "station", "tcna", "smurfit", "new-project"}


def verify(target: str) -> dict:
    if target not in TARGETS:
        raise ValueError("unsupported target")
    release = REPO / "releases/project-cli-capabilities-3.6.1"
    manifest = json.loads((release / "manifest.json").read_text(encoding="utf-8"))
    archive = release / manifest["artifact"]
    actual = hashlib.sha256(archive.read_bytes()).hexdigest()
    if (manifest.get("context_payloads") != [] or target not in manifest.get("targets", [])
            or actual != manifest.get("artifact_sha256")):
        raise ValueError("release boundary or artifact hash mismatch")
    forbidden = (".env", "auth.json", "transcript", "cookie", "credential",
                 ".sqlite", ".db", "context/")
    with zipfile.ZipFile(archive) as bundle:
        names = [name.casefold() for name in bundle.namelist()]
    if any(marker in name for name in names for marker in forbidden):
        raise ValueError("context or runtime artifact entered the package")
    required_console = {"project_console.py", "console_input.py", "project_agent.py",
                        "console_display.py", "console_live.py",
                        "codex_conversation.py", "agy_conversation.py", "console_session.py", "guarded_tools.py", "guarded_command.py", "guarded_worker.py"}
    for name in required_console:
        if "project-cli-capabilities-3.6.1/console/" + name not in names:
            raise ValueError("protected console is missing: " + name)
    template = REPO / "templates/project-cli-kit/src/work_control"
    if target in {"personal", "station"}:
        profile = REPO / "profiles" / target / "work_control"
        for source in template.glob("*.py"):
            if (profile / source.name).read_bytes() != source.read_bytes():
                raise ValueError("profile runtime drift: " + source.name)
    return {"target": target, "release": manifest["release"],
            "artifact_sha256": actual, "context_payloads": 0,
            "capabilities": manifest["capabilities"]}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("target", choices=sorted(TARGETS))
    print(json.dumps(verify(parser.parse_args().target), indent=2))
