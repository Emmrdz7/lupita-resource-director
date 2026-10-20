"""Read-only, zero-provider status of the engineering workspace."""
from __future__ import annotations

import json
import subprocess
from pathlib import Path


def repository_status(workspace: Path) -> list[dict[str, object]]:
    manifest = json.loads((workspace / "lupita" / "workspace.json").read_text(encoding="utf-8-sig"))
    result = []
    for item in manifest["repositories"]:
        root = (workspace / item["path"]).resolve()
        if not root.is_relative_to(workspace.resolve()):
            raise ValueError("Repository path escapes workspace")
        def git(*args: str) -> subprocess.CompletedProcess[str]:
            return subprocess.run(["git", "-C", str(root), *args], capture_output=True,
                                  text=True, encoding="utf-8", errors="replace", timeout=10)
        branch = git("branch", "--show-current")
        head = git("rev-parse", "--verify", "HEAD")
        remotes = git("remote")
        changes = git("status", "--porcelain")
        result.append({"name": item["name"], "branch": branch.stdout.strip(),
                       "has_commits": head.returncode == 0, "has_remote": bool(remotes.stdout.strip()),
                       "has_changes": bool(changes.stdout.strip()),
                       "error": changes.stderr.strip() if changes.returncode else None})
    return result


def render_status(workspace: Path) -> None:
    for record in repository_status(workspace):
        print(f"{record['name']}: {record['branch'] or 'sin rama'} | "
              f"commits: {'sí' if record['has_commits'] else 'NO'} | "
              f"remoto: {'sí' if record['has_remote'] else 'NO'} | "
              f"cambios locales: {'sí' if record['has_changes'] else 'no'}")
    print("Master mantiene código local. Merge, publicación y actualización de instalaciones "
          "requieren el flujo de entrega; un agente terminado no acredita pruebas aprobadas.")
    from .master_orchestration import advisory_options
    print("Bridge web: " + ("Jev decide asesoría automática acotada." if advisory_options('lupita') else
                          "asesoría automática desactivada; disponible mediante /bridge.") +
          " Estado leído sin llamadas a modelos; /health live comprueba transporte y memoria.")
