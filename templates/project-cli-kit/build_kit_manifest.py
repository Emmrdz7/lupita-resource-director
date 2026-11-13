"""Rebuild the deterministic, context-free project CLI source manifest."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path


ROOT = Path(__file__).resolve().parent
FIXED = (
    "native_command_hook.py",
    "project_director_hook.py",
    "chat/session-runtime/remote_registry.py",
    "chat/session-runtime/session_launcher.py",
    "chat/session-runtime/stderr_filter.py",
    "statusline/private_jev_status.py",
    "statusline/private_memory_status.py",
    "statusline/usage_status.py",
    "statusline/footer_cache_refresh.py",
)


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def build() -> dict:
    required_console = ("project_console.py", "project_agent.py", "console_input.py",
                        "console_display.py", "console_live.py",
                        "codex_conversation.py", "agy_conversation.py", "console_session.py", "guarded_tools.py", "guarded_command.py", "guarded_worker.py")
    for name in required_console:
        if not (ROOT / "console" / name).is_file():
            raise FileNotFoundError("Protected console module missing: " + name)
    paths = list(FIXED)
    paths.extend("src/work_control/" + path.name
                 for path in sorted((ROOT / "src/work_control").glob("*.py")))
    paths.extend("console/" + path.name
                 for path in sorted((ROOT / "console").glob("*.py")))
    files = []
    for relative in paths:
        path = ROOT / relative
        if not path.is_file():
            raise FileNotFoundError(relative)
        files.append({"path": relative, "sha256": sha256(path)})
    return {
        "schema": 1,
        "template_version": "3.6.2",
        "base_release": "project-cli-capabilities-3.6.2",
        "native_execution_guard_required": True,
        "default_frontend": "guarded-conversation",
        "native_agy_gateway": False,
        "context_payloads": [],
        "files": files,
    }


if __name__ == "__main__":
    target = ROOT / "kit-manifest.json"
    target.write_text(json.dumps(build(), indent=2, ensure_ascii=False) + "\n",
                      encoding="utf-8")
    print(target)
