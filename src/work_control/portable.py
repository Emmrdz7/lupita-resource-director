"""Reproducible source releases and isolated, context-free machine bootstrap.

This complements the existing sealed Windows project-cli kit. It never reads
installed provider state and never copies a user's live controller or context.
"""
from __future__ import annotations

import argparse
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import subprocess
import sys
import tempfile
import uuid
import zipfile

VERSION = "3.1.0"
ALLOWED_POOLS = {"openai", "openai_personal", "antigravity_gemini", "antigravity_claude_gpt"}
BLOCKED_POOLS = ["gitlab", "openai_enterprise", "openai_enterprise_standard"]
MODES = ("meeting", "review", "build", "plan", "critical", "browser")


def _json(path: Path) -> dict:
    value = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(value, dict):
        raise ValueError(f"Expected object in {path.name}")
    return value


def _write(path: Path, value: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + "." + uuid.uuid4().hex + ".tmp")
    try:
        tmp.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def _plain(path: Path) -> Path:
    path = path.expanduser().absolute()
    for item in (path, *path.parents):
        if item.is_symlink() or (item.exists() and getattr(item.lstat(), "st_file_attributes", 0) & 0x400):
            raise ValueError("Linked paths are not allowed for installation or runtime")
    if path.resolve() != path:
        raise ValueError("Installation paths must be canonical")
    return path


def _safe_name(value: str) -> str:
    path = PurePosixPath(value)
    if (not value or path.is_absolute() or "\\" in value or ":" in value
            or any(piece in {"", ".", ".."} for piece in value.split("/"))):
        raise ValueError("Unsafe archive path")
    return value


def digest(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def build(repo: Path, output: Path, *, commit: str | None = None) -> dict:
    repo = repo.resolve()
    if commit is None:
        proc = subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo, capture_output=True, text=True, check=False)
        commit = proc.stdout.strip() if proc.returncode == 0 else "uncommitted"
    if not re.fullmatch(r"[a-f0-9]{40,64}|uncommitted", commit):
        raise ValueError("Invalid commit identity")
    files: dict[str, bytes] = {}
    # Explicit source allowlist: no config/, profiles/, state/, tests/ or live data.
    roots = [(repo / "src/work_control", "src/work_control", {".py"}),
             (repo / "src/bridges/web_chat", "bridge-source", {".py", ".json", ".ps1"}),
             (repo / "templates/project-cli-kit", "project-cli-kit", {".py", ".txt", ".json"}),
             (repo / "templates/portable", "templates/portable", {".json", ".txt"})]
    for directory, prefix, extensions in roots:
        for path in sorted(directory.rglob("*")):
            if path.is_file() and path.suffix in extensions and "__pycache__" not in path.parts:
                if path.name == "legacy_hold_resolutions.py":
                    continue  # Installed-owner history is never portable source.
                _plain(path)
                relative = prefix + "/" + path.relative_to(directory).as_posix()
                files[_safe_name(relative)] = path.read_bytes()
    for relative in ("pyproject.toml", "PORTABLE-RUNTIME.txt"):
        files[relative] = (repo / relative).read_bytes()
    if not files or "src/work_control/request_api.py" not in files:
        raise ValueError("Missing portable runtime source")
    rows = [{"path": name, "sha256": digest(raw), "bytes": len(raw)} for name, raw in sorted(files.items())]
    tree_hash = digest(json.dumps(rows, sort_keys=True, separators=(",", ":")).encode())
    manifest = {"schema_version": 1, "version": VERSION, "source_commit": commit,
                "release_id": f"{VERSION}-{digest((tree_hash + commit).encode())[:16]}", "content_sha256": tree_hash,
                "python": ">=3.12", "context_payloads": [], "credential_payloads": [],
                "platforms": {"windows": "primary; live providers require onboarding",
                              "linux": "packaging and request contract only; live provider validation required",
                              "macos": "packaging and request contract only; live provider validation required"},
                "files": rows}
    files["release-manifest.json"] = (json.dumps(manifest, sort_keys=True, indent=2) + "\n").encode()
    output.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(output, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=9) as bundle:
        for name, data in sorted(files.items()):
            info = zipfile.ZipInfo(name, (2026, 1, 1, 0, 0, 0))
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = 0o100644 << 16
            bundle.writestr(info, data)
    result = {**manifest, "artifact": output.name, "artifact_sha256": digest(output.read_bytes())}
    _write(output.with_suffix(".manifest.json"), result)
    output.with_suffix(output.suffix + ".sha256").write_text(result["artifact_sha256"] + "  " + output.name + "\n", encoding="ascii")
    return result


def _validate_manifest(manifest: dict) -> list[dict]:
    if (manifest.get("schema_version") != 1 or not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+-[0-9a-f]{16}", str(manifest.get("release_id")))
            or manifest.get("context_payloads") != [] or manifest.get("credential_payloads") != []):
        raise ValueError("Invalid release manifest")
    rows = manifest.get("files")
    if not isinstance(rows, list) or not rows or len(rows) > 2000:
        raise ValueError("Invalid manifest file list")
    names = []
    for row in rows:
        names.append(_safe_name(row["path"]))
        if (not re.fullmatch(r"[0-9a-f]{64}", row.get("sha256", "")) or type(row.get("bytes")) is not int
                or not 0 <= row["bytes"] <= 5_000_000):
            raise ValueError("Invalid manifest entry")
    if len(set(name.casefold() for name in names)) != len(names):
        raise ValueError("Duplicate manifest path")
    if digest(json.dumps(rows, sort_keys=True, separators=(",", ":")).encode()) != manifest.get("content_sha256"):
        raise ValueError("Manifest content seal mismatch")
    return rows


def verify_release(path: Path, expected_manifest_hash: str) -> dict:
    path = _plain(path)
    raw = (path / "release-manifest.json").read_bytes()
    if digest(raw) != expected_manifest_hash:
        raise ValueError("Release manifest seal mismatch")
    manifest = json.loads(raw)
    rows = _validate_manifest(manifest)
    for row in rows:
        target = _plain(path / row["path"])
        if not target.is_file() or digest(target.read_bytes()) != row["sha256"]:
            raise ValueError("Installed source was modified: " + row["path"])
    return manifest


@contextmanager
def _install_lock(destination: Path):
    lock = destination / ".install.lock"
    descriptor = os.open(lock, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        os.write(descriptor, str(os.getpid()).encode())
        yield
    finally:
        os.close(descriptor)
        lock.unlink()


LAUNCHER = '''"""Launch only the verified current release; runtime/context live elsewhere."""
import hashlib, json, os, pathlib, sys
home = pathlib.Path(__file__).resolve().parent
pointer = json.loads((home / "current.json").read_text(encoding="utf-8"))
release = home / "releases" / pointer["release_id"]
if not release.resolve().is_relative_to((home / "releases").resolve()):
    raise SystemExit("Invalid current release")
raw = (release / "release-manifest.json").read_bytes()
if hashlib.sha256(raw).hexdigest() != pointer["manifest_sha256"]:
    raise SystemExit("Release seal mismatch")
manifest = json.loads(raw)
for row in manifest["files"]:
    target = release / row["path"]
    if not target.resolve().is_relative_to(release.resolve()) or target.is_symlink():
        raise SystemExit("Invalid release path")
    if hashlib.sha256(target.read_bytes()).hexdigest() != row["sha256"]:
        raise SystemExit("Release file changed: " + row["path"])
sys.dont_write_bytecode = True
sys.path.insert(0, str(release / "src"))
from work_control.portable import main
raise SystemExit(main())
'''


def install(archive: Path, destination: Path, *, expected_sha256: str) -> dict:
    if not re.fullmatch(r"[0-9a-f]{64}", expected_sha256) or digest(archive.read_bytes()) != expected_sha256:
        raise ValueError("Artifact SHA256 does not match the reviewed release")
    destination = _plain(destination)
    destination.mkdir(parents=True, exist_ok=True)
    marker = destination / ".lupita-install.json"
    if any(destination.iterdir()) and not marker.exists():
        raise ValueError("Destination must be empty or an existing isolated LupItA installation")
    with _install_lock(destination), zipfile.ZipFile(archive) as bundle:
        infos = bundle.infolist()
        names = [_safe_name(info.filename) for info in infos]
        if len(set(name.casefold() for name in names)) != len(names) or sum(info.file_size for info in infos) > 100_000_000:
            raise ValueError("Duplicate or oversized artifact")
        if any(((info.external_attr >> 16) & 0o170000) == 0o120000 for info in infos):
            raise ValueError("Archive links are not allowed")
        raw = bundle.read("release-manifest.json")
        manifest = json.loads(raw)
        rows = _validate_manifest(manifest)
        if set(names) != {"release-manifest.json", *(row["path"] for row in rows)}:
            raise ValueError("Artifact contains undeclared files")
        release = destination / "releases" / manifest["release_id"]
        release.parent.mkdir(exist_ok=True)
        staging = Path(tempfile.mkdtemp(prefix=".staging-", dir=destination))
        try:
            for row in rows:
                data = bundle.read(row["path"])
                if len(data) != row["bytes"] or digest(data) != row["sha256"]:
                    raise ValueError("Artifact file seal mismatch")
                target = staging / row["path"]
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(data)
            (staging / "release-manifest.json").write_bytes(raw)
            verify_release(staging, digest(raw))
            if release.exists():
                verify_release(release, digest(raw))
            else:
                staging.rename(release)
            old = _json(destination / "current.json") if (destination / "current.json").exists() else None
            if old and old["release_id"] != manifest["release_id"]:
                verify_release(destination / "releases" / old["release_id"], old["manifest_sha256"])
                _write(destination / "previous.json", old)
            pointer = {"release_id": manifest["release_id"], "manifest_sha256": digest(raw),
                       "version": manifest["version"], "source_commit": manifest["source_commit"],
                       "artifact_sha256": expected_sha256}
            launcher = destination / "lupita.py"
            if launcher.exists() and launcher.read_text(encoding="utf-8") != LAUNCHER:
                raise ValueError("Installed launcher was edited; preserve and review it before updating")
            launcher.write_text(LAUNCHER, encoding="utf-8")
            _write(marker, {"schema_version": 1, "isolated_install": True})
            _write(destination / "current.json", pointer)
            return pointer
        finally:
            if staging.exists():
                shutil.rmtree(staging)


def rollback(destination: Path) -> dict:
    destination = _plain(destination)
    with _install_lock(destination):
        previous = _json(destination / "previous.json")
        current = _json(destination / "current.json")
        for pointer in (previous, current):
            if not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+-[0-9a-f]{16}", pointer["release_id"]):
                raise ValueError("Invalid release pointer")
            verify_release(destination / "releases" / pointer["release_id"], pointer["manifest_sha256"])
        _write(destination / "current.json", previous)
        _write(destination / "previous.json", current)
        return previous


def initialize(runtime: Path, workspace: Path, project: str, *, catalog: Path | None = None) -> dict:
    if not re.fullmatch(r"[a-z][a-z0-9_-]{0,39}", project) or project == "lupita":
        raise ValueError("Use a fresh project slug; lupita is reserved for the existing Master adapters")
    runtime, workspace = _plain(runtime), _plain(workspace)
    if runtime == workspace or runtime.is_relative_to(workspace) or workspace.is_relative_to(runtime):
        raise ValueError("Runtime and project workspace must be separate non-nested directories")
    if runtime.exists() and any(runtime.iterdir()):
        raise ValueError("Runtime must be empty; initialization never overwrites context or settings")
    routing = _json(catalog) if catalog else {"version": 1, "profiles": {}, "modes": {name: [] for name in MODES}}
    if not isinstance(routing.get("profiles"), dict) or not isinstance(routing.get("modes"), dict):
        raise ValueError("Invalid provider catalog")
    for row in routing["profiles"].values():
        if not isinstance(row, dict) or row.get("pool") not in ALLOWED_POOLS or row.get("agent") not in {"codex", "agy"}:
            raise ValueError("Portable defaults allow only Personal Codex and AGY pools")
    runtime.mkdir(parents=True, exist_ok=True)
    workspace.mkdir(parents=True, exist_ok=True)
    memory = runtime / "memory" / project
    memory.mkdir(parents=True)
    from .memory import MEMORY_FILES
    for name, contents in MEMORY_FILES.items():
        (memory / name).write_text(contents, encoding="utf-8")
    config = {
        "projects": {project: {"root": str(workspace), "memory": str(memory), "enabled": True}},
        "routing": routing,
        "jev": {"version": 2, "enabled": True, "mode": "director", "director_projects": [project],
                "programmatic_role": "shadow", "automatic_takeover": False, "automatic_topup": False,
                "auto_promote_to_guarded": False, "fallback_policy": "stop_and_review",
                "model": "jev-latest", "api_url": "https://api.typesafe.ai/v1/systemone",
                "timeout_seconds": 15, "max_calls_per_hour": 30, "max_calls_per_day": 200},
        "launch": {"execution_enabled": False, "managed_execution_enabled": True,
                   "browser_enabled": False, "headless_timeout_seconds": 1200, "max_task_chars": 8000,
                   "codex_windows_sandbox": "unelevated", "max_packet_chars": 64000},
        "limits": {"context_max_chars": 12000},
        "usage": {"version": 1, "pools": {pool: {"status": "unknown", "remaining_percent": None}
                                           for pool in sorted(ALLOWED_POOLS)}},
        "codex-accounts": {"version": 1, "accounts": {}},
        "resource-balancer": {"version": 1, "enabled": True, "disabled_agents": ["gitlab"], "pinned_modes": {}},
        "portable-integrations": {"schema_version": 1, "project": project,
                                  "bridge": {"status": "unbound", "enabled": False, "binding_file": None},
                                  "obsidian": {"status": "unbound", "enabled": False, "binding_file": None},
                                  "browser": {"status": "unbound", "enabled": False, "binding_file": None}},
        "policy": {"version": 1, "default_approval_mode": "normal", "communications": {"policy": "preview-only"}},
    }
    for name, value in config.items():
        _write(runtime / "config" / (name + ".json"), value)
    fields = ("answer", "confirmed_facts", "decisions", "questions", "actions", "unconfirmed")
    _write(runtime / "config/schemas/meeting-response.json", {
        "type": "object", "additionalProperties": False, "required": list(fields),
        "properties": {name: {"type": "string"} if name == "answer" else
                       {"type": "array", "items": {"type": "string"}} for name in fields}})
    result = {"schema_version": 1, "project": project, "workspace": str(workspace), "runtime_root": str(runtime),
              "runtime_version": VERSION, "context": "blank", "providers": "require_local_onboarding",
              "jev": "director_requires_key", "programmatic": "shadow", "bridge": "unbound", "obsidian": "unbound"}
    _write(runtime / "bootstrap-receipt.json", result)
    return result


def main(arguments: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if arguments is None else arguments)
    if argv and argv[0] == "worker-task":
        # Never inherit a different workstation's shared controller or aliases.
        for key in ("AI_CONTROL_CONFIG_SOURCE_ROOT", "AI_CONTROL_PROJECTS_OVERLAY", "AI_CONTROL_MEMORY_ROOT"):
            os.environ.pop(key, None)
        os.environ["AI_CONTROL_EXCLUDED_POOLS"] = ",".join(BLOCKED_POOLS)
        from .request_api import main as request_main
        return request_main(argv)
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    create = commands.add_parser("build")
    create.add_argument("--repo", required=True, type=Path)
    create.add_argument("--output", required=True, type=Path)
    create.add_argument("--commit")
    deploy = commands.add_parser("install")
    deploy.add_argument("--archive", required=True, type=Path)
    deploy.add_argument("--destination", required=True, type=Path)
    deploy.add_argument("--sha256", required=True)
    back = commands.add_parser("rollback")
    back.add_argument("--destination", required=True, type=Path)
    init = commands.add_parser("init")
    init.add_argument("--runtime-root", required=True, type=Path)
    init.add_argument("--workspace", required=True, type=Path)
    init.add_argument("--project", required=True)
    init.add_argument("--catalog", type=Path)
    shell = commands.add_parser("shell")
    shell.add_argument("--runtime-root", required=True, type=Path)
    shell.add_argument("--project", required=True)
    shell.add_argument("--mode", choices=["auto", *MODES], default="auto")
    args = parser.parse_args(argv)
    try:
        if args.command == "build":
            result = build(args.repo, args.output, commit=args.commit)
        elif args.command == "install":
            result = install(args.archive, args.destination, expected_sha256=args.sha256)
        elif args.command == "rollback":
            result = rollback(args.destination)
        elif args.command == "init":
            result = initialize(args.runtime_root, args.workspace, args.project, catalog=args.catalog)
        else:
            return interactive(args.runtime_root, args.project, args.mode)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    except (OSError, ValueError, KeyError, zipfile.BadZipFile) as exc:
        print(json.dumps({"status": "blocked", "error": str(exc)}))
        return 2


def interactive(runtime: Path, project: str, mode: str = "auto") -> int:
    """Human CLI over the same request boundary; no provider work at startup."""
    os.environ["AI_CONTROL_ROOT"] = str(_plain(runtime))
    for key in ("AI_CONTROL_CONFIG_SOURCE_ROOT", "AI_CONTROL_PROJECTS_OVERLAY", "AI_CONTROL_MEMORY_ROOT"):
        os.environ.pop(key, None)
    os.environ["AI_CONTROL_EXCLUDED_POOLS"] = ",".join(BLOCKED_POOLS)
    from .config import get_project
    from .request_api import dispatch_request
    from .router import infer_mode
    get_project(project)
    print(f"LupItA {VERSION} | {project} | runtime: {runtime}")
    print("Jev director; programmatic shadow. /status reads local evidence; /exit closes. No task runs at startup.")
    while True:
        try:
            task = input("LupItA> ").strip()
        except (EOFError, KeyboardInterrupt):
            print()
            return 0
        if task in {"/exit", "/quit"}:
            return 0
        if not task:
            continue
        if task == "/help":
            print("Write a task. /status: cached pool/configuration, /exit: exit. Each request is recorded once.")
            continue
        if task == "/status":
            for name in ("usage", "jev", "portable-integrations"):
                print(name.upper() + ": " + json.dumps(_json(runtime / "config" / (name + ".json")), ensure_ascii=False))
            continue
        request_id = str(uuid.uuid4())
        print("Request: " + request_id)
        request = {"schema_version": 1, "request_id": request_id, "project": project, "task": task,
                   "context": [], "mode": infer_mode(task, mode, has_transcript=False), "complexity": "auto",
                   "latency_budget_ms": 120000, "response_style": "detailed"}
        result = dispatch_request(request)
        print(result["answer"] or json.dumps(result["error"], ensure_ascii=False))
        print("Status: " + result["status"])


if __name__ == "__main__":
    raise SystemExit(main())
