"""Copy the reviewed guarded console into the blank kit before sealing it.

This is a source-packaging step, not a deployment. It touches only the local
template source directory and does not regenerate the manifest implicitly.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import uuid

from deploy_prevention_release import FILES, OPTIONAL_FILES


def sync(repo: Path) -> dict:
    repo = repo.resolve()
    source = repo / "scripts"
    target = repo / "templates/project-cli-kit/console"
    names = FILES + tuple(name for name in OPTIONAL_FILES if (source / name).exists())
    payload = {name: (source / name).read_bytes() for name in names}
    for name, raw in payload.items():
        compile(raw, str(source / name), "exec")
    if target.exists():
        for path in target.glob("*.py"):
            if path.name not in payload:
                raise ValueError("Untracked console module in template: " + path.name)
    target.mkdir(parents=True, exist_ok=True)
    rows = []
    for name, raw in payload.items():
        path = target / name
        if path.is_symlink() or getattr(path, "is_junction", lambda: False)():
            raise ValueError("Linked console template module refused")
        changed = not path.exists() or path.read_bytes() != raw
        if changed:
            temporary = path.with_name(path.name + "." + uuid.uuid4().hex + ".tmp")
            try:
                with temporary.open("xb") as stream:
                    stream.write(raw)
                    stream.flush()
                    os.fsync(stream.fileno())
                os.replace(temporary, path)
            finally:
                temporary.unlink(missing_ok=True)
        rows.append({"path": "console/" + name, "sha256": hashlib.sha256(raw).hexdigest(), "changed": changed})
    return {"files": rows, "manifest_regenerated": False, "live_deployment": False}


if __name__ == "__main__":
    print(json.dumps(sync(Path(__file__).resolve().parents[1]), indent=2))
