"""Plan-first code-only upgrade for RPMINC, Personal and Station CLIs.

The transaction creates a new sealed runtime release and swaps the private
controller binding. It never reads or writes project memory, Obsidian content,
browser state, credentials, transcripts, queues or provider usage.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import tempfile
import uuid

from provision_project import (ProvisionError, canonical, json_text, kit_files,
                               plain_path, provision_lock, read_json, seal_plan,
                               sha_bytes, sha_file, SLUG, RESERVED)
from runtime_templates import ENTRY, LAUNCHER, STATUSLINE, generated_remote_observer


HERE = Path(__file__).resolve().parent
TARGETS = {"rpminc", "personal", "station", "tcna"}


def _binding_paths(project: str, control: Path) -> tuple[Path, Path, Path]:
    scope = control / "projects" / project
    return scope, scope / "project-descriptor.json", scope / "controller-binding.json"


def _validated_target(project: str, control_root: Path) -> tuple[dict, dict, bytes]:
    if (not isinstance(project, str) or len(project) > 48 or not SLUG.fullmatch(project)
            or project not in TARGETS and project in RESERVED):
        raise ProvisionError("Invalid or retired project identity")
    control = plain_path(control_root)
    scope, descriptor_path, binding_path = _binding_paths(project, control)
    descriptor_raw = descriptor_path.read_bytes()
    descriptor = json.loads(descriptor_raw)
    if (descriptor.get("schema") != 1 or descriptor.get("id") != project
            or plain_path(descriptor["control_root_ref"]) != control
            or plain_path(descriptor["config_dir"]) != scope / "config"
            or plain_path(descriptor["root"]).parent == plain_path(descriptor["root"])):
        raise ProvisionError("Target descriptor is invalid or cross-project")
    binding_raw = binding_path.read_bytes()
    binding = json.loads(binding_raw)
    old_release = plain_path(binding["release_dir"])
    manifest_path = plain_path(binding["manifest_path"])
    if (binding.get("schema") != 1 or binding.get("id") != project
            or old_release.parent != scope / "releases"
            or manifest_path.parent != old_release
            or hashlib.sha256(manifest_path.read_bytes()).hexdigest() != binding.get("manifest_sha256")):
        raise ProvisionError("Current controller binding is not sealed")
    manifest = read_json(manifest_path)
    descriptor_entry = next((row for row in manifest.get('files', [])
                             if row.get('path') == 'project-descriptor.json'), None)
    if (not descriptor_entry or descriptor_entry.get('sha256') != sha_bytes(descriptor_raw)
            or (old_release / 'project-descriptor.json').read_bytes() != descriptor_raw):
        raise ProvisionError("Private and sealed project descriptors do not agree")
    return descriptor, binding, binding_raw


def _text_file(files: list[dict], path: Path, text: str) -> None:
    files.append({"destination": str(path), "text": text,
                  "sha256": sha_bytes(text.encode("utf-8"))})


def make_upgrade_plan(project: str, control_root: Path, *, kit_dir: Path | None = None,
                      plan_id: str | None = None) -> dict:
    """Read-only plan; source and existing functional metadata only."""
    control = plain_path(control_root)
    descriptor, old_binding, old_binding_raw = _validated_target(project, control)
    kit = plain_path(kit_dir or HERE)
    template, code = kit_files(kit)
    plan_id = plan_id or uuid.uuid4().hex
    if not isinstance(plan_id, str) or len(plan_id) != 32 or any(c not in "0123456789abcdef" for c in plan_id):
        raise ProvisionError("Invalid plan ID")
    scope, descriptor_path, binding_path = _binding_paths(project, control)
    release_id = "v3-project-cli-" + plan_id[:12]
    release = scope / "releases" / release_id
    if release.exists():
        # A plan/apply host may pre-create an empty directory skeleton (for
        # ACL inheritance). Files, links and junctions still block the upgrade;
        # every payload file is later opened with exclusive creation.
        if (not release.is_dir() or release.is_symlink()
                or getattr(release, "is_junction", lambda: False)()):
            raise ProvisionError("Upgrade release destination is unsafe")
        for existing in release.rglob("*"):
            if (existing.is_file() or existing.is_symlink()
                    or getattr(existing, "is_junction", lambda: False)()):
                raise ProvisionError("Upgrade release destination is not empty")
    files: list[dict] = []
    for relative, source, digest in code:
        files.append({"destination": str(release / relative), "source": str(source),
                      "sha256": digest})
    # Keep the existing local memory path separate from the Obsidian namespace.
    # Station historically uses memory/station with the ultron-station vault.
    contract = dict(descriptor["integration_contract"])
    projects_file = scope / "config/projects.json"
    if projects_file.is_file():
        memory_path = Path(read_json(projects_file)[project]["memory"])
        if memory_path.parent != control / "memory":
            raise ProvisionError("Existing project memory escaped its private boundary")
        contract["local_memory_namespace"] = memory_path.name
    descriptor_text = json_text({**descriptor, "controller_template_version": template["template_version"],
                                 "integration_contract": contract, "private_release_id": release_id})
    _text_file(files, release / "project-descriptor.json", descriptor_text)
    _text_file(files, release / "project_entry.py", ENTRY)
    _text_file(files, release / "project_launcher.py", LAUNCHER)
    parser_hashes = [digest for relative, _, digest in code
                     if relative == "chat/session-runtime/remote_registry.py"]
    if len(parser_hashes) != 1:
        raise ProvisionError("Exactly one sealed remote parser is required")
    observer = generated_remote_observer(project, Path(descriptor["root"]), scope,
                                         release, parser_hashes[0])
    _text_file(files, release / "statusline/remote_observer.py", observer)
    _text_file(files, release / "statusline/ai_resource_status.py",
               STATUSLINE.replace("__GENERATED_OBSERVER_SHA256__",
                                  repr(sha_bytes(observer.encode("utf-8")))))
    manifest_rows = [{"path": str(Path(item["destination"]).relative_to(release)).replace("\\", "/"),
                      "sha256": item["sha256"]} for item in files]
    manifest = {"schema": 1, "release_id": release_id, "project": project,
                "base_release": template["base_release"],
                "capabilities": ["shared-resource-pool", "bridge", "jev-director",
                                 "programmatic-shadow", "layer-telemetry", "obsidian-context"],
                "context_payloads": [],
                "files": sorted(manifest_rows, key=lambda row: row["path"])}
    manifest_text = json_text(manifest)
    manifest_hash = sha_bytes(manifest_text.encode("utf-8"))
    _text_file(files, release / "release-manifest.json", manifest_text)
    binding = {"schema": 1, "id": project, "release_id": release_id,
               "release_dir": str(release),
               "manifest_path": str(release / "release-manifest.json"),
               "manifest_sha256": manifest_hash, "entry": "project_entry.py",
               "source_relative": "src"}
    policy_path = scope / "config" / "jev-director.json"
    old_policy = policy_path.read_bytes() if policy_path.is_file() else None
    policy = {"schema": 1, "project": project, "enabled": True,
              "authority": "jev", "programmatic_mode": "shadow",
              "automatic_promotion": False,
              "rule": "Jev selects one operational worker; programmatic ranking remains observation only."}
    plan = {"schema": 1, "project": project, "control_root": str(control),
            "plan_id": plan_id, "kit_dir": str(kit),
            "kit_manifest_sha256": sha_file(kit / "kit-manifest.json"),
            "release_dir": str(release), "files": files,
            "binding_path": str(binding_path), "old_binding_sha256": sha_bytes(old_binding_raw),
            "old_binding_text": old_binding_raw.decode("utf-8"), "binding": binding,
            "descriptor_path": str(descriptor_path), "descriptor_text": descriptor_text,
            "old_descriptor_text": descriptor_path.read_bytes().decode("utf-8"),
            "policy_path": str(policy_path),
            "old_policy_sha256": sha_bytes(old_policy) if old_policy is not None else None,
            "old_policy_text": old_policy.decode("utf-8") if old_policy is not None else None,
            "policy": policy, "context_files_read": [], "context_files_written": [],
            "activation_requires_stopped_session": True, "dry_run": True,
            "model_calls": 0, "provider_calls": 0}
    plan["plan_sha256"] = seal_plan(plan)
    return plan


def _atomic_text(path: Path, text: str) -> None:
    path = plain_path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    handle, name = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=path.parent)
    temporary = Path(name)
    try:
        with os.fdopen(handle, "w", encoding="utf-8", newline="\n") as stream:
            stream.write(text)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def _session_stopped(project: str, control: Path) -> bool:
    descriptor = read_json(control / "projects" / project / "project-descriptor.json")
    registry_root = Path(descriptor["integration_contract"]["session_registry_root"])
    if registry_root not in {control, control / "projects" / project}:
        return False
    path = registry_root / "runtime" / "remote-control.json"
    if not path.is_file():
        return True
    try:
        row = read_json(path).get("sessions", {}).get(project, {})
        if not row:
            return True
        if row.get("connection_status") == "stopped" and row.get("enabled") is not True:
            return True
        # Stale tunnel flags are not a live process. Query, never signal, the PID.
        if os.name == "nt" and type(row.get("pid")) is int and row["pid"] > 0:
            import ctypes
            from ctypes import wintypes
            kernel = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
            kernel.OpenProcess.restype = wintypes.HANDLE
            kernel.GetExitCodeProcess.argtypes = (wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD))
            kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
            handle = kernel.OpenProcess(0x1000, False, row["pid"])
            if not handle:
                return ctypes.get_last_error() == 87
            try:
                code = wintypes.DWORD()
                return bool(kernel.GetExitCodeProcess(handle, ctypes.byref(code))) and code.value != 259
            finally:
                kernel.CloseHandle(handle)
        return False
    except Exception:
        return False


def apply_upgrade(plan: dict, *, session_stopped: bool = False) -> dict:
    if plan.get("schema") != 1 or seal_plan(plan) != plan.get("plan_sha256"):
        raise ProvisionError("Upgrade plan seal mismatch")
    if not session_stopped:
        raise ProvisionError("Stop the exact CLI session and pass --session-stopped")
    control = plain_path(plan["control_root"])
    with provision_lock(control):
        expected = make_upgrade_plan(plan["project"], control,
                                     kit_dir=Path(plan["kit_dir"]), plan_id=plan["plan_id"])
        if canonical(expected) != canonical(plan):
            raise ProvisionError("Upgrade plan became stale or was modified")
        if not _session_stopped(plan["project"], control):
            raise ProvisionError("The target session is not observably stopped")
        journal = control / "project-cli-template/runtime/upgrade-receipts" / (plan["plan_id"] + ".json")
        if journal.exists():
            raise ProvisionError("Upgrade plan was already attempted")
        created: list[dict] = []
        receipt = {"schema": 1, "plan_id": plan["plan_id"], "project": plan["project"],
                   "status": "applying", "created": created, "context_changed": False,
                   "started_at": datetime.now(timezone.utc).isoformat()}
        _atomic_text(journal, json_text(receipt))
        try:
            for item in plan["files"]:
                destination = plain_path(item["destination"])
                if destination.exists():
                    raise ProvisionError("Upgrade destination already exists")
                destination.parent.mkdir(parents=True, exist_ok=True)
                data = Path(item["source"]).read_bytes() if "source" in item else item["text"].encode("utf-8")
                if sha_bytes(data) != item["sha256"]:
                    raise ProvisionError("Upgrade source changed during transaction")
                with destination.open("xb") as stream:
                    stream.write(data)
                    stream.flush()
                    os.fsync(stream.fileno())
                created.append({"path": str(destination), "sha256": item["sha256"]})
                _atomic_text(journal, json_text(receipt))
            _atomic_text(Path(plan["policy_path"]), json_text(plan["policy"]))
            _atomic_text(Path(plan["descriptor_path"]), plan["descriptor_text"])
            _atomic_text(Path(plan["binding_path"]), json_text(plan["binding"]))
            receipt.update(status="ready", completed_at=datetime.now(timezone.utc).isoformat(),
                           binding_sha256=sha_bytes(json_text(plan["binding"]).encode("utf-8")),
                           policy_sha256=sha_bytes(json_text(plan["policy"]).encode("utf-8")),
                           descriptor_sha256=sha_file(Path(plan["descriptor_path"])),
                           activation_is_execution_receipt=False)
            _atomic_text(journal, json_text(receipt))
            return receipt
        except Exception:
            _atomic_text(Path(plan["binding_path"]), plan["old_binding_text"])
            _atomic_text(Path(plan["descriptor_path"]), plan["old_descriptor_text"])
            if plan["old_policy_text"] is None:
                Path(plan["policy_path"]).unlink(missing_ok=True)
            else:
                _atomic_text(Path(plan["policy_path"]), plan["old_policy_text"])
            for entry in reversed(created):
                path = Path(entry["path"])
                if path.is_file() and sha_file(path) == entry["sha256"]:
                    path.unlink()
            receipt["status"] = "rolled_back"
            _atomic_text(journal, json_text(receipt))
            raise


def rollback_upgrade(plan: dict, receipt: dict, *, session_stopped: bool = False) -> dict:
    """Restore the prior binding only when installed code and pointers are unchanged."""
    if (not session_stopped or plan.get("schema") != 1
            or seal_plan(plan) != plan.get("plan_sha256")
            or receipt.get("plan_id") != plan.get("plan_id")
            or receipt.get("project") != plan.get("project")):
        raise ProvisionError("Rollback identity, seal or stopped-session proof is missing")
    control = plain_path(plan["control_root"])
    with provision_lock(control):
        if not _session_stopped(plan["project"], control):
            raise ProvisionError("The target session is not observably stopped")
        binding_path, policy_path = Path(plan["binding_path"]), Path(plan["policy_path"])
        if (sha_file(binding_path) != receipt.get("binding_sha256")
                or sha_file(policy_path) != receipt.get("policy_sha256")
                or sha_file(Path(plan["descriptor_path"])) != receipt.get("descriptor_sha256")):
            raise ProvisionError("Installed pointers changed after upgrade; manual review required")
        allowed = {item["destination"]: item["sha256"] for item in plan["files"]}
        if any(allowed.get(entry.get("path")) != entry.get("sha256")
               for entry in receipt.get("created", [])):
            raise ProvisionError("Rollback receipt contains an unowned file")
        _atomic_text(binding_path, plan["old_binding_text"])
        _atomic_text(Path(plan["descriptor_path"]), plan["old_descriptor_text"])
        if plan["old_policy_text"] is None:
            policy_path.unlink(missing_ok=True)
        else:
            _atomic_text(policy_path, plan["old_policy_text"])
        changed = []
        release = plain_path(plan["release_dir"])
        for entry in reversed(receipt.get("created", [])):
            path = plain_path(entry["path"])
            if not path.is_relative_to(release):
                raise ProvisionError("Rollback file escaped the owned release")
            if path.is_file() and sha_file(path) == entry["sha256"]:
                path.unlink()
            elif path.exists():
                changed.append(str(path))
        directories = {Path(entry["path"]).parent for entry in receipt.get("created", [])}
        for directory in sorted(directories, key=lambda item: len(item.parts), reverse=True):
            while directory.is_relative_to(release) and directory != release.parent:
                try:
                    directory.rmdir()
                except OSError:
                    break
                if directory == release:
                    break
                directory = directory.parent
        result = {**receipt, "status": "rolled_back",
                  "rolled_back_at": datetime.now(timezone.utc).isoformat(),
                  "preserved_changed_files": changed}
        journal = control / "project-cli-template/runtime/upgrade-receipts" / (plan["plan_id"] + ".json")
        _atomic_text(journal, json_text(result))
        return result


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project", help="Existing sealed project ID")
    parser.add_argument("--control-root", type=Path, default=Path(r"C:\AI-Control"))
    parser.add_argument("--kit-dir", type=Path)
    parser.add_argument("--save-plan", type=Path)
    parser.add_argument("--apply-plan", type=Path)
    parser.add_argument("--rollback-plan", type=Path)
    parser.add_argument("--receipt", type=Path)
    parser.add_argument("--session-stopped", action="store_true")
    args = parser.parse_args()
    if args.rollback_plan:
        if not args.receipt:
            parser.error("--receipt is required for rollback")
        result = rollback_upgrade(read_json(args.rollback_plan), read_json(args.receipt),
                                  session_stopped=args.session_stopped)
    elif args.apply_plan:
        result = apply_upgrade(read_json(args.apply_plan), session_stopped=args.session_stopped)
    else:
        if not args.project:
            parser.error("--project is required for a dry-run plan")
        result = make_upgrade_plan(args.project, args.control_root, kit_dir=args.kit_dir)
        if args.save_plan:
            _atomic_text(args.save_plan, json_text(result))
    print(json_text(result), end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
