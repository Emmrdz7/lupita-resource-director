"""Local, project-scoped continuity snapshots; never restore or replay work.

SQLite is copied with the online backup API through a read-only source connection,
so committed WAL pages are included. Auth stores and browser profiles are excluded.
An existing destination is never reused. No providers or application CLIs run.
"""
from __future__ import annotations

import argparse
from contextlib import closing
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import time
import uuid


PROJECT = re.compile(r"[a-z][a-z0-9-]{0,47}\Z")
DENIED_NAMES = {"auth.json", "credentials.json", "cookies.json", "cookies", "login data",
                "web data", "local state", ".env", ".netrc", "id_rsa", "id_ed25519"}
DENIED_DIRS = {"secrets", "credentials", "auth", "accounts", ".azure", ".aws", ".ssh",
               "browser-profile", "browser-profiles", "work-browser", "__pycache__", ".git"}
CONFIG_FILES = ("console.json", "frontdoor.json", "index-policy.json", "jev-director.json",
                "launch.json", "limits.json", "obsidian-bridge.json", "projects.json",
                "shared-resources.json", "verification.json", "bridge-director.json",
                "bridge-routes.json", "browser.json", "browser-extension.json")
RUNTIME_DIRS = ("recovery-console", "frontdoor", "director-adoption", "telemetry", "requests")
RUNTIME_FILES = ("remote-control.json", "conversation-ui.json", "resource-override.json",
                 "master-queue.json", "execution-guard.json", "execution-guard.sqlite")
SQLITE_SUFFIXES = {".sqlite", ".sqlite3", ".db"}


def plain(value: Path | str) -> Path:
    path = Path(value).absolute()
    for cursor in (path, *path.parents):
        if cursor.is_symlink() or getattr(cursor, "is_junction", lambda: False)():
            raise ValueError("Linked snapshot path refused: " + str(cursor))
    return path.resolve()


def digest(path: Path) -> str:
    result = hashlib.sha256()
    with path.open("rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            result.update(chunk)
    return result.hexdigest()


def _excluded(path: Path) -> bool:
    name = path.name.lower()
    return (name in DENIED_NAMES or name.startswith(".env.")
            or name.endswith((".pem", ".key", ".pfx", ".p12", ".dpapi", ".lock", "-wal", "-shm"))
            or any(part.lower() in DENIED_DIRS for part in path.parts))


def _files(path: Path):
    if not path.exists():
        return
    if _excluded(path):
        return
    path = plain(path)
    if path.is_file():
        yield path
        return
    for folder, dirs, files in os.walk(path, followlinks=False):
        folder = plain(folder)
        kept = []
        for name in sorted(dirs):
            child = folder / name
            if _excluded(child):
                continue
            plain(child)
            kept.append(name)
        dirs[:] = kept
        for name in sorted(files):
            child = folder / name
            if not _excluded(child):
                yield plain(child)


def _read_json(path: Path) -> dict:
    raw = path.read_bytes()
    if len(raw) > 2 * 1024 * 1024:
        raise ValueError("Snapshot configuration exceeds its bound")
    value = json.loads(raw.decode("utf-8-sig"))
    if not isinstance(value, dict):
        raise ValueError("Snapshot configuration is not an object")
    return value


def discover_codex_rollouts(control: Path, project: str) -> list[Path]:
    """Select only a project's bound native thread; never copy global Codex state."""
    control = plain(control)
    if not PROJECT.fullmatch(project):
        raise ValueError("Invalid project identity")
    scope = control / "projects" / project
    descriptor = _read_json(scope / "project-descriptor.json")
    if descriptor.get("id") != project or plain(descriptor["control_root_ref"]) != control:
        raise ValueError("Project descriptor identity mismatch")
    statepath = scope / "runtime/recovery-console/codex-thread.json"
    if not statepath.exists():
        return []
    state = _read_json(statepath)
    if not state.get("thread_id"):
        return []
    thread_id = state["thread_id"]
    if not isinstance(thread_id, str) or not re.fullmatch(r"[a-fA-F0-9-]{36}", thread_id):
        raise ValueError("Invalid project Codex thread identity")
    root = plain(descriptor["root"])
    if state.get("project") != project or plain(state.get("root", "")) != root:
        raise ValueError("Codex thread is not bound to this project's root")
    binding = state.get("account_binding") or {}
    homes = []
    config = scope / "config/codex-accounts.json"
    if not config.exists():
        config = control / "config/codex-accounts.json"
    if config.exists():
        accounts = _read_json(config).get("accounts", {})
        for account in accounts.values():
            if (isinstance(account, dict) and account.get("pool") == binding.get("pool")
                    and account.get("expected_account_id") == binding.get("account_id")
                    and (not account.get("expected_user_id")
                         or account["expected_user_id"] == binding.get("user_id"))):
                homes.append(plain(account["home"]))
        if len(homes) != 1:
            raise ValueError("Codex thread account binding is not unique")
    else:
        homes = [plain(Path.home() / ".codex")]
    found = []
    for home in homes:
        for folder in (home / "sessions", home / "archived_sessions"):
            if not folder.is_dir():
                continue
            for candidate in folder.rglob("*" + thread_id + "*.jsonl"):
                candidate = plain(candidate)
                if not candidate.is_relative_to(folder):
                    raise ValueError("Codex rollout escaped its session directory")
                # Metadata is the first JSONL event. Do not read other threads'
                # contents or a global state.sqlite merely to locate one file.
                with candidate.open("rb") as stream:
                    first = stream.readline(128 * 1024 + 1)
                if len(first) > 128 * 1024:
                    raise ValueError("Codex session metadata exceeds its bound")
                event = json.loads(first.decode("utf-8-sig"))
                metadata = event.get("payload", {})
                if (event.get("type") != "session_meta" or metadata.get("id") != thread_id
                        or plain(metadata.get("cwd", "")) != root):
                    raise ValueError("Codex rollout metadata does not match the project thread/root")
                found.append(candidate)
    return sorted(set(found))


def discover_project(control: Path, project: str) -> list[tuple[str, Path]]:
    """Select explicit continuity namespaces, not arbitrary project documents."""
    if not PROJECT.fullmatch(project) or project in {"trr", "therealreal"}:
        raise ValueError("Invalid or retired project")
    control = plain(control)
    scope = plain(control / "projects" / project)
    descriptor = _read_json(scope / "project-descriptor.json")
    if descriptor.get("id") != project or plain(descriptor["control_root_ref"]) != control:
        raise ValueError("Project descriptor identity mismatch")
    config = plain(descriptor["config_dir"])
    if config != scope / "config":
        raise ValueError("Project configuration escaped its namespace")
    selected = [("scope", scope / name) for name in
                ("project-descriptor.json", "controller-binding.json", "Start-Current-AI.ps1")]
    selected += [("scope", config / name) for name in CONFIG_FILES]
    selected += [("scope", scope / "runtime" / name) for name in (*RUNTIME_DIRS, *RUNTIME_FILES)]
    selected += [("scope", scope / "jev" / name) for name in ("director.sqlite", "routing.sqlite")]
    selected += [("native-codex-conversation", path) for path in discover_codex_rollouts(control, project)]
    continuity = scope / "runtime/recovery-console/continuity.json"
    if continuity.exists():
        cid = _read_json(continuity).get("native_conversation_id")
        if cid is not None:
            if not isinstance(cid, str) or not re.fullmatch(r"[a-fA-F0-9-]{36}", cid):
                raise ValueError("Invalid preserved native conversation identity")
            # The generic transcript export omits some native ERROR steps. Keep
            # this project's original trajectory too, without any account store.
            native = Path.home() / ".gemini/antigravity-cli/conversations" / (cid + ".db")
            selected.append(("native-conversation", native))
    root = plain(descriptor["root"])
    for name in ("AGENTS.md", "HANDOFF.md", "BRIEF.md", "NOW.md", "TASKS.md", "GROUNDED-CONTEXT.md"):
        selected.append(("workspace-context", root / name))
    for name in ("NOW.md", "HANDOFF.md", "TASKS.md", "GROUNDED-CONTEXT.md", "context-history"):
        selected.append(("workspace-context", root / ".ai-control" / name))
    projects = config / "projects.json"
    if projects.exists():
        entry = _read_json(projects).get(project, {})
        if isinstance(entry, dict) and entry.get("memory"):
            memory = plain(entry["memory"])
            if memory.parent != control / "memory":
                raise ValueError("Local memory escaped the control namespace")
            selected.append(("local-memory", memory))
    obsidian = config / "obsidian-bridge.json"
    if obsidian.exists():
        setting = _read_json(obsidian)
        namespace = setting.get("projects", {}).get(project)
        if namespace is not None:
            if not isinstance(namespace, str) or not PROJECT.fullmatch(namespace):
                raise ValueError("Invalid Obsidian namespace")
            vault = plain(setting["vault"])
            selected += [("obsidian", vault / "projects" / namespace),
                         ("obsidian", vault / "handoffs" / (namespace + ".md"))]
    return selected


def snapshot_file(source: Path, destination: Path, *, timeout: float = 20) -> dict:
    source, destination = plain(source), plain(destination)
    if _excluded(source):
        raise ValueError("Auth, lock or sidecar stores are not snapshot inputs")
    destination.parent.mkdir(parents=True, exist_ok=True)
    if destination.exists():
        raise FileExistsError(destination)
    temporary = destination.with_name(destination.name + "." + uuid.uuid4().hex + ".tmp")
    before = source.stat()
    sqlite_input = source.suffix.lower() in SQLITE_SUFFIXES
    source_physical_sha256 = digest(source)
    try:
        if sqlite_input:
            started = time.monotonic()
            def progress(status, remaining, total):
                if time.monotonic() - started > timeout:
                    raise TimeoutError("SQLite snapshot did not finish within its deadline")
            with closing(sqlite3.connect(source.as_uri() + "?mode=ro", uri=True, timeout=1)) as origin:
                with closing(sqlite3.connect(temporary)) as target:
                    origin.backup(target, pages=256, progress=progress, sleep=0.05)
                    if target.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
                        raise ValueError("SQLite backup integrity check failed")
            method = "sqlite-online-backup-readonly-source-including-wal"
        else:
            with source.open("rb") as origin, temporary.open("xb") as target:
                shutil.copyfileobj(origin, target, 1024 * 1024)
                target.flush()
                os.fsync(target.fileno())
            after = source.stat()
            if before.st_size != after.st_size or before.st_mtime_ns != after.st_mtime_ns:
                raise RuntimeError("Context changed while copying; leave it untouched and take a new snapshot")
            if digest(source) != digest(temporary):
                raise RuntimeError("Context snapshot hash mismatch")
            method = "stable-file-copy"
        os.replace(temporary, destination)
    finally:
        temporary.unlink(missing_ok=True)
    return {"source": str(source), "bytes": destination.stat().st_size,
            "sha256": digest(destination), "method": method,
            "source_physical_sha256_at_start": source_physical_sha256,
            "source_mtime_ns_at_start": before.st_mtime_ns}


def snapshot(control: Path, projects: list[str], destination: Path, *,
             extra_context: dict[str, Path] | None = None) -> dict:
    """Create a new evidence directory. extra_context supports explicit Master paths."""
    control, destination = plain(control), plain(destination)
    if destination.is_relative_to(control):
        raise ValueError("Snapshot destination must be outside the live control tree")
    if not projects and not extra_context:
        raise ValueError("No project or explicit continuity scope selected")
    scopes = []
    for project in dict.fromkeys(projects):
        scopes += [(project + "/" + label, path) for label, path in discover_project(control, project)]
    for label, path in (extra_context or {}).items():
        if not PROJECT.fullmatch(label):
            raise ValueError("Invalid explicit context label")
        if _excluded(Path(path)):
            raise ValueError("Auth stores cannot be explicit continuity scopes")
        scopes.append(("extra/" + label, plain(path)))
    inventory = {}
    for label, scope in scopes:
        scope = plain(scope)
        if destination == scope or destination.is_relative_to(scope):
            raise ValueError("Snapshot destination is inside a selected source")
        for path in _files(scope):
            inventory.setdefault(str(path), (label, path))
    destination.mkdir(parents=True, exist_ok=False)
    manifest = {"schema": 1, "kind": "prevention-continuity-snapshot", "control": str(control),
                "projects": list(dict.fromkeys(projects)), "created_utc": datetime.now(timezone.utc).isoformat(),
                "status": "incomplete", "files": [], "providers_called": 0, "business_operations": 0,
                "restores_or_replays": 0, "auth_stores_excluded": True,
                "consistency": "Each file is stable during copy; each SQLite backup includes committed WAL. Not a cross-database transaction."}
    path = destination / "manifest.json"
    try:
        for index, (label, source) in enumerate(inventory.values()):
            relative = Path("files") / label / (f"{index:05d}-" + source.name)
            row = snapshot_file(source, destination / relative)
            row["snapshot"] = relative.as_posix()
            manifest["files"].append(row)
        manifest["status"] = "complete"
    finally:
        path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    verify_snapshot(destination)
    return manifest


def verify_snapshot(destination: Path) -> dict:
    destination = plain(destination)
    manifest = _read_json(destination / "manifest.json")
    if (manifest.get("schema") != 1 or manifest.get("kind") != "prevention-continuity-snapshot"
            or manifest.get("status") != "complete"):
        raise ValueError("Snapshot is not complete")
    seen = set()
    for row in manifest.get("files", []):
        relative = Path(row["snapshot"])
        path = plain(destination / relative)
        if relative.is_absolute() or ".." in relative.parts or not path.is_relative_to(destination):
            raise ValueError("Snapshot entry escaped destination")
        if str(path) in seen or digest(path) != row["sha256"] or path.stat().st_size != row["bytes"]:
            raise ValueError("Snapshot integrity mismatch")
        seen.add(str(path))
    if not seen:
        raise ValueError("Empty snapshot cannot protect context")
    return manifest


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--control", type=Path, default=Path("C:/AI-Control"))
    parser.add_argument("--project", action="append", default=[])
    parser.add_argument("--destination", type=Path, required=True)
    parser.add_argument("--extra-context", action="append", default=[], metavar="LABEL=PATH")
    args = parser.parse_args()
    extra = {}
    for value in args.extra_context:
        label, separator, path = value.partition("=")
        if not separator:
            parser.error("--extra-context must be LABEL=PATH")
        extra[label] = Path(path)
    result = snapshot(args.control, args.project, args.destination, extra_context=extra)
    print(json.dumps({"status": result["status"], "files": len(result["files"]),
                      "manifest": str(args.destination / "manifest.json")}, indent=2))
