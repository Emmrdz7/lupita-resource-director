"""Stage a tested console and atomically activate one idle project launcher.

Controller code is separately sealed by project-cli-kit/upgrade_existing.py.
This module never rewrites context, restores history, launches a session, or
executes provider/business commands. Rollback changes only launcher/config.
"""
from __future__ import annotations

import argparse
import base64
from contextlib import ExitStack, contextmanager
from datetime import datetime, timezone
import hashlib
import importlib
import importlib.util
import json
import os
from pathlib import Path
import sys
import uuid

try:
    from snapshot_prevention_state import plain, digest, verify_snapshot, PROJECT
except ImportError:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from snapshot_prevention_state import plain, digest, verify_snapshot, PROJECT


FILES = ("project_console.py", "console_input.py", "console_display.py", "console_live.py", "project_agent.py",
         "codex_conversation.py", "agy_conversation.py", "console_session.py", "guarded_tools.py", "guarded_media.py", "guarded_command.py", "guarded_worker.py")
OPTIONAL_FILES = ("local_supervisor.py", "native_gateway_hook.py", "native_gateway_launcher.py")


def _json(value):
    return (json.dumps(value, sort_keys=True, ensure_ascii=False, indent=2) + "\n").encode("utf-8")


def _sha(data):
    return hashlib.sha256(data).hexdigest()


def _seal(plan):
    return _sha(_json({key: value for key, value in plan.items() if key != "plan_sha256"}))


def _atomic(path, data):
    path = plain(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + "." + uuid.uuid4().hex + ".tmp")
    try:
        with temporary.open("xb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def _load(path):
    return json.loads(plain(path).read_text(encoding="utf-8-sig"))


@contextmanager
def _lock(path):
    path = plain(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+b") as stream:
        try:
            stream.seek(0)
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as error:
            raise RuntimeError("Project is active or locked; stage only and activate after it closes") from error
        try:
            yield
        finally:
            stream.seek(0)
            if os.name == "nt":
                msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(stream.fileno(), fcntl.LOCK_UN)


class _IdleLease:
    def __init__(self, control, project):
        self.control, self.project, self.active = control, project, False

    def require(self, control, project):
        if not self.active or self.control != plain(control) or self.project != project:
            raise RuntimeError("Activation requires a held project idle lock")


@contextmanager
def idle_guard(control, project):
    control = plain(control)
    scope = control / "projects" / project
    paths = [scope / "runtime/recovery-console/console.lock",
             scope / "runtime/remote-sessions" / project / "launcher.lock",
             control / "runtime/remote-sessions" / project / "launcher.lock",
             scope / "runtime/prevention-deployment.lock"]
    with ExitStack() as stack:
        for path in sorted(paths):
            stack.enter_context(_lock(path))
        lease = _IdleLease(control, project)
        lease.active = True
        try:
            yield lease
        finally:
            lease.active = False


def _controller(control, project):
    if not isinstance(project, str) or not PROJECT.fullmatch(project) or project in {"trr", "therealreal"}:
        raise ValueError("Invalid or retired project")
    control = plain(control)
    scope = control / "projects" / project
    descriptor = _load(scope / "project-descriptor.json")
    if (descriptor.get("id") != project or plain(descriptor["control_root_ref"]) != control
            or plain(descriptor["config_dir"]) != scope / "config"):
        raise ValueError("Project identity mismatch")
    binding = _load(scope / "controller-binding.json")
    release = plain(binding["release_dir"])
    manifest_path = plain(binding["manifest_path"])
    if (release.parent != scope / "releases" or manifest_path != release / "release-manifest.json"
            or digest(manifest_path) != binding["manifest_sha256"]):
        raise ValueError("Controller binding integrity mismatch")
    for row in _load(manifest_path)["files"]:
        path = plain(release / row["path"])
        if not path.is_relative_to(release) or digest(path) != row["sha256"]:
            raise ValueError("Controller payload integrity mismatch")
    if (release / "project-descriptor.json").read_bytes() != (scope / "project-descriptor.json").read_bytes():
        raise ValueError("Controller descriptor mismatch")
    return descriptor, scope, release


def verify_host(host):
    host = plain(host)
    manifest = _load(host / "manifest.json")
    if manifest.get("schema") != 1 or manifest.get("kind") != "prevention-console-host":
        raise ValueError("Invalid console manifest")
    if not set(FILES).issubset(manifest["files"]):
        raise ValueError("Required console module is missing")
    for name, sha256 in manifest["files"].items():
        if Path(name).name != name or not name.endswith(".py") or digest(plain(host / name)) != sha256:
            raise ValueError("Console module integrity mismatch")
    if manifest.get("tests") != "passed":
        raise ValueError("Console was not staged from a passed build")
    return manifest


def _source_module(repo, name):
    """Load only this checkout's reviewed runtime without ambient module reuse."""
    source = plain(repo) / "src/work_control"
    package = "_release_readiness_" + _sha(str(source).encode())[:16]
    if package not in sys.modules:
        spec = importlib.util.spec_from_file_location(package, source / "__init__.py",
                                                     submodule_search_locations=[str(source)])
        module = importlib.util.module_from_spec(spec)
        sys.modules[package] = module
        spec.loader.exec_module(module)
    return importlib.import_module(package + "." + name)


def verify_agy_reentry(repo, control, host):
    """Read-only activation evidence; never refresh a catalog or enable a pool.

    Code staging remains independent from provider availability. A caller that
    intends to expose AGY must additionally require this certificate/cached-model
    check, while the runtime independently rechecks the same authority per turn.
    """
    repo, control, host = map(plain, (repo, control, host))
    verify_host(host)
    gate = _source_module(repo, "agy_controlled")
    models = _source_module(repo, "agy_models")
    accepted = gate.require_adapter_ready(root=control)
    if digest(host / "agy_conversation.py") != accepted["adapter_sha256"]:
        raise ValueError("Staged AGY adapter differs from the certified revision")
    catalog = models.load_catalog(cached_only=True, root=control)
    available = {row["id"]: row for row in catalog}
    eligible = accepted.get("eligible_models", accepted["models"])
    if not set(eligible).issubset(available):
        raise ValueError("Certified AGY model is absent from the current local catalog")
    for model in eligible:
        row = available[model]
        selected = {"agent": "agy", "model": model, "pool": row["pool"]}
        gate.require_adapter_ready(selected, root=control)
        models.model_arguments(model, row.get("effort"))
    return {"adapter": accepted["adapter"], "adapter_sha256": accepted["adapter_sha256"],
            "runtime_sha256": accepted["runtime_sha256"],
            "acceptance_sha256": accepted["acceptance_sha256"],
            "eligible_models": list(eligible),
            "catalog_sha256": digest(control / "runtime/agy-models.json"),
            "catalog_cached_only": True, "provider_calls": 0,
            "pool_flags_changed": False, "suspensions_cleared": False}


def build_host(repo, control, test_receipt, *, files=None):
    """Require the existing module CI receipt to match exact current source."""
    repo, control, test_receipt = plain(repo), plain(control), plain(test_receipt)
    specification = importlib.util.spec_from_file_location("_prevention_module_ci", repo / "scripts/module_ci.py")
    ci = importlib.util.module_from_spec(specification)
    specification.loader.exec_module(ci)
    receipt = _load(test_receipt)
    identity = ci.source_digest(repo)
    if (receipt.get("tests") != "passed" or receipt.get("source_sha256") != identity
            or digest(test_receipt.parent / "tests.log") != receipt.get("test_log_sha256")):
        raise ValueError("Passed CI receipt does not match current source/test log")
    if files is None:
        files = FILES + tuple(name for name in OPTIONAL_FILES if (repo / "scripts" / name).exists())
    if not set(FILES).issubset(files) or len(set(files)) != len(files):
        raise ValueError("Console module set is incomplete or duplicated")
    payload = {}
    for name in files:
        if Path(name).name != name or not name.endswith(".py"):
            raise ValueError("Unsafe console module name")
        payload[name] = plain(repo / "scripts" / name).read_bytes()
    if ci.source_digest(repo) != identity:
        raise ValueError("Source changed during staging")
    digests = {name: _sha(data) for name, data in payload.items()}
    host = plain(control / "project-console" / _sha(_json(digests))[:16])
    if host.exists():
        existing = verify_host(host)
        if existing["files"] != digests:
            raise ValueError("Existing host has conflicting contents")
        return host
    host.mkdir(parents=True, exist_ok=False)
    for name, data in payload.items():
        with (host / name).open("xb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
    _atomic(host / "manifest.json", _json({"schema": 1, "kind": "prevention-console-host",
             "files": digests, "tests": "passed", "source_sha256": identity,
             "test_receipt_sha256": digest(test_receipt), "history_payloads": [],
             "providers_called": 0, "business_operations": 0}))
    verify_host(host)
    return host


def _launcher(descriptor, host, manifest, control):
    quote = lambda value: str(value).replace("'", "''")
    checks = "\n".join("if ((Get-FileHash -LiteralPath '" + quote(host / name)
        + "' -Algorithm SHA256).Hash.ToLowerInvariant() -ne '" + sha256
        + "') { throw 'Console module integrity mismatch: " + name + "' }"
        for name, sha256 in manifest["files"].items())
    text = f"""#Requires -Version 5.1
[CmdletBinding()]
param([Parameter(ValueFromRemainingArguments=$true)][string[]]$ControllerArgs)
$ErrorActionPreference = 'Stop'
$env:PYTHONUTF8 = '1'
$env:PYTHONIOENCODING = 'utf-8'
$env:AI_CONTROL_DISABLE_RESOURCE_REFRESH = '1'
$Host.UI.RawUI.WindowTitle = 'LupItA {descriptor['id'].upper()} | Jev'
Set-Location -LiteralPath '{quote(descriptor['root'])}'
{checks}
& '{quote(sys.executable)}' -B '{quote(host / 'project_console.py')}' --project {descriptor['id']} --control '{quote(control)}' @ControllerArgs
exit $LASTEXITCODE
"""
    return text.encode("utf-8-sig")


def prepare_activation(control, project, host, snapshot, evidence):
    control, host, snapshot, evidence = map(plain, (control, host, snapshot, evidence))
    descriptor, scope, release = _controller(control, project)
    manifest = verify_host(host)
    backup = verify_snapshot(snapshot)
    if host.parent != control / "project-console":
        raise ValueError("Console host escaped the control root")
    if backup["control"] != str(control) or project not in backup["projects"]:
        raise ValueError("Snapshot does not cover this project/control")
    if evidence.is_relative_to(scope) or evidence.is_relative_to(host):
        raise ValueError("Deployment evidence must be outside the live project and release")
    launch, config = scope / "Start-Current-AI.ps1", scope / "config/console.json"
    old_launch = launch.read_bytes()
    old_config = config.read_bytes() if config.exists() else None
    settings = json.loads(old_config.decode("utf-8-sig")) if old_config is not None else {"schema": 1}
    settings.update(backend="conversation", host_manifest=str(host / "manifest.json"))
    new_config = _json(settings)
    new_launch = _launcher(descriptor, host, manifest, control)
    encode = lambda data: base64.b64encode(data).decode("ascii") if data is not None else None
    plan = {"schema": 1, "kind": "prevention-console-activation", "project": project,
            "control": str(control), "host": str(host), "snapshot": str(snapshot),
            "snapshot_sha256": digest(snapshot / "manifest.json"), "evidence": str(evidence),
            "old_launcher": encode(old_launch), "old_config": encode(old_config),
            "new_launcher": encode(new_launch), "new_config": encode(new_config),
            "old_launcher_sha256": _sha(old_launch),
            "old_config_sha256": _sha(old_config) if old_config is not None else None,
            "new_launcher_sha256": _sha(new_launch), "new_config_sha256": _sha(new_config),
            "descriptor_sha256": digest(scope / "project-descriptor.json"),
            "binding_sha256": digest(scope / "controller-binding.json"),
            "host_manifest_sha256": digest(host / "manifest.json"),
            "context_writes": [], "provider_calls": 0, "automatic_replays": 0,
            "activation_requires_idle": True}
    plan["plan_sha256"] = _seal(plan)
    return plan


def _validate(plan):
    if (plan.get("schema") != 1 or plan.get("kind") != "prevention-console-activation"
            or _seal(plan) != plan.get("plan_sha256")):
        raise ValueError("Activation plan seal mismatch")
    control = plain(plan["control"])
    descriptor, scope, release = _controller(control, plan["project"])
    if (digest(scope / "project-descriptor.json") != plan["descriptor_sha256"]
            or digest(scope / "controller-binding.json") != plan["binding_sha256"]):
        raise ValueError("Controller changed after activation plan; prepare a new plan")
    host, snapshot = plain(plan["host"]), plain(plan["snapshot"])
    if host.parent != control / "project-console" or digest(host / "manifest.json") != plan["host_manifest_sha256"]:
        raise ValueError("Host changed after activation plan")
    manifest = verify_host(host)
    if digest(snapshot / "manifest.json") != plan["snapshot_sha256"]:
        raise ValueError("Snapshot changed after activation plan")
    backup = verify_snapshot(snapshot)
    if backup["control"] != str(control) or plan["project"] not in backup["projects"]:
        raise ValueError("Snapshot identity mismatch")
    # A JSON hash is an integrity check, not a signature. Reconstruct all newly
    # executable content instead of trusting a caller who can recompute a seal.
    for field in ("old_launcher", "new_launcher", "new_config"):
        if not isinstance(plan.get(field), str) or len(plan[field]) > 1024 * 1024:
            raise ValueError("Invalid activation payload")
        if _sha(base64.b64decode(plan[field], validate=True)) != plan[field + "_sha256"]:
            raise ValueError("Activation payload hash mismatch")
    old_config = plan["old_config"]
    if old_config is not None:
        if not isinstance(old_config, str) or len(old_config) > 1024 * 1024:
            raise ValueError("Invalid previous configuration payload")
        old_config = base64.b64decode(old_config, validate=True)
        if _sha(old_config) != plan["old_config_sha256"]:
            raise ValueError("Previous configuration hash mismatch")
    elif plan["old_config_sha256"] is not None:
        raise ValueError("Previous configuration absence mismatch")
    settings = json.loads(old_config.decode("utf-8-sig")) if old_config is not None else {"schema": 1}
    settings.update(backend="conversation", host_manifest=str(host / "manifest.json"))
    if (base64.b64decode(plan["new_launcher"], validate=True) != _launcher(descriptor, host, manifest, control)
            or base64.b64decode(plan["new_config"], validate=True) != _json(settings)):
        raise ValueError("Activation content differs from verified host/configuration")
    return control, scope


def _current_hash(path):
    return digest(plain(path)) if path.exists() else None


def _restore_config(path, encoded):
    if encoded is None:
        plain(path).unlink(missing_ok=True)
    else:
        _atomic(path, base64.b64decode(encoded, validate=True))


def _apply_activation_locked(plan, lease):
    control, scope = _validate(plan)
    lease.require(control, plan["project"])
    evidence = plain(plan["evidence"])
    if evidence.is_relative_to(scope) or evidence.is_relative_to(plain(plan["host"])):
        raise ValueError("Unsafe evidence destination")
    launcher, config = scope / "Start-Current-AI.ps1", scope / "config/console.json"
    if (_current_hash(launcher) != plan["old_launcher_sha256"]
            or _current_hash(config) != plan["old_config_sha256"]):
        raise ValueError("Activation plan is stale; current launcher/config changed")
    evidence.mkdir(parents=True, exist_ok=False)
    _atomic(evidence / "plan.json", _json(plan))
    receipt = {"schema": 1, "project": plan["project"], "plan_sha256": plan["plan_sha256"],
               "status": "applying", "context_writes": [], "providers_called": 0,
               "sessions_terminated": 0, "automatic_replays": 0}
    _atomic(evidence / "activation.json", _json(receipt))
    try:
        # The stable launcher is the final commit point. The caller holds the
        # console lock throughout controller, configuration and host changes.
        _atomic(config, base64.b64decode(plan["new_config"], validate=True))
        _atomic(launcher, base64.b64decode(plan["new_launcher"], validate=True))
        receipt.update(status="activated", completed_utc=datetime.now(timezone.utc).isoformat(),
                       launcher_sha256=digest(launcher), config_sha256=digest(config),
                       activation_is_execution_receipt=False)
        _atomic(evidence / "activation.json", _json(receipt))
    except Exception:
        _atomic(launcher, base64.b64decode(plan["old_launcher"], validate=True))
        _restore_config(config, plan["old_config"])
        receipt["status"] = "rolled_back"
        _atomic(evidence / "activation.json", _json(receipt))
        raise
    return receipt


def apply_activation(plan):
    control, _ = _validate(plan)
    with idle_guard(control, plan["project"]) as lease:
        return _apply_activation_locked(plan, lease)


def _rollback_activation_locked(plan, receipt, lease):
    control, scope = _validate(plan)
    lease.require(control, plan["project"])
    if (receipt.get("project") != plan["project"] or receipt.get("plan_sha256") != plan["plan_sha256"]
            or receipt.get("status") != "activated"):
        raise ValueError("Rollback receipt does not match this activation")
    launcher, config = scope / "Start-Current-AI.ps1", scope / "config/console.json"
    if (_current_hash(launcher) != plan["new_launcher_sha256"]
            or _current_hash(config) != plan["new_config_sha256"]):
        raise ValueError("Newer launcher/config exists; refusing to overwrite it")
    _atomic(launcher, base64.b64decode(plan["old_launcher"], validate=True))
    _restore_config(config, plan["old_config"])
    result = {**receipt, "status": "rolled_back", "rolled_back_utc": datetime.now(timezone.utc).isoformat(),
              "history_restored": False, "host_removed": False}
    _atomic(plain(plan["evidence"]) / "activation.json", _json(result))
    return result


def rollback_activation(plan, receipt):
    control, _ = _validate(plan)
    with idle_guard(control, plan["project"]) as lease:
        return _rollback_activation_locked(plan, receipt, lease)


def _upgrade_module():
    """Only import the trusted repository upgrader, never code from a plan."""
    kit = Path(__file__).resolve().parents[1] / "templates/project-cli-kit"
    sys.path.insert(0, str(kit))
    try:
        spec = importlib.util.spec_from_file_location("_prevention_upgrade", kit / "upgrade_existing.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module
    finally:
        sys.path.pop(0)


def activate_release(upgrade_plan, host, snapshot, evidence, *, supplemental_snapshots=()):
    """Activate controller and host under one idle lock, rolling both back on failure.

    The controller plan is validated by the existing sealed-code upgrader. The
    console plan must be constructed *after* that binding changes, inside the
    same lock, so a new CLI cannot start between the two commit points.
    """
    control = plain(upgrade_plan["control_root"])
    project = upgrade_plan["project"]
    host, snapshot, evidence = map(plain, (host, snapshot, evidence))
    _controller(control, project)
    verify_host(host)
    backup = verify_snapshot(snapshot)
    if backup["control"] != str(control) or project not in backup["projects"]:
        raise ValueError("Snapshot does not cover this project/control")
    if host.parent != control / "project-console" or evidence.is_relative_to(control):
        raise ValueError("Unsafe host/evidence boundary")
    supplements = []
    for extra in supplemental_snapshots:
        extra = plain(extra)
        extra_manifest = verify_snapshot(extra)
        if extra_manifest["control"] != str(control):
            raise ValueError("Supplemental snapshot belongs to another control root")
        supplements.append({"path": str(extra), "manifest_sha256": digest(extra / "manifest.json"),
                            "files": len(extra_manifest["files"]), "status": "verified"})
    upgrade = _upgrade_module()
    with idle_guard(control, project) as lease:
        evidence.mkdir(parents=True, exist_ok=False)
        _atomic(evidence / "controller-plan.json", _json(upgrade_plan))
        _atomic(evidence / "supplemental-snapshots.json", _json(supplements))
        receipt = {"schema": 1, "kind": "prevention-combined-activation", "project": project,
                   "control": str(control), "status": "applying", "context_writes": [],
                   "providers_called": 0, "automatic_replays": 0, "sessions_terminated": 0}
        receipt["supplemental_snapshots"] = supplements
        _atomic(evidence / "release-activation.json", _json(receipt))
        controller_receipt = console_receipt = console_plan = None
        try:
            controller_receipt = upgrade.apply_upgrade(upgrade_plan, session_stopped=True)
            _atomic(evidence / "controller-receipt.json", _json(controller_receipt))
            console_plan = prepare_activation(control, project, host, snapshot, evidence / "console")
            console_receipt = _apply_activation_locked(console_plan, lease)
            receipt.update(status="activated", controller=controller_receipt, console=console_receipt,
                           completed_utc=datetime.now(timezone.utc).isoformat(),
                           activation_is_execution_receipt=False)
            _atomic(evidence / "release-activation.json", _json(receipt))
            return receipt
        except Exception as error:
            # No snapshot restore: messages arriving after backup remain intact.
            failures = []
            if console_receipt is not None:
                try:
                    _rollback_activation_locked(console_plan, console_receipt, lease)
                except Exception as rollback_error:
                    failures.append("console: " + str(rollback_error))
            if controller_receipt is not None and not failures:
                try:
                    upgrade.rollback_upgrade(upgrade_plan, controller_receipt, session_stopped=True)
                except Exception as rollback_error:
                    failures.append("controller: " + str(rollback_error))
            receipt.update(status="rollback_failed" if failures else "rolled_back",
                           error=str(error), rollback_errors=failures)
            _atomic(evidence / "release-activation.json", _json(receipt))
            raise


def rollback_release(evidence):
    """Roll back this deployment's code/config pointers, preserving newer history."""
    evidence = plain(evidence)
    plan = _load(evidence / "controller-plan.json")
    controller_receipt = _load(evidence / "controller-receipt.json")
    combined = _load(evidence / "release-activation.json")
    console_plan = _load(evidence / "console/plan.json")
    console_receipt = _load(evidence / "console/activation.json")
    control, project = plain(plan["control_root"]), plan["project"]
    if (combined.get("kind") != "prevention-combined-activation" or combined.get("status") != "activated"
            or combined.get("project") != project or combined.get("control") != str(control)
            or console_plan.get("project") != project or console_plan.get("control") != str(control)
            or plain(console_plan["evidence"]) != evidence / "console"
            or combined.get("controller") != controller_receipt or combined.get("console") != console_receipt):
        raise ValueError("Combined rollback evidence does not match this deployment")
    upgrade = _upgrade_module()
    with idle_guard(control, project) as lease:
        _rollback_activation_locked(console_plan, console_receipt, lease)
        try:
            upgrade.rollback_upgrade(plan, controller_receipt, session_stopped=True)
        except Exception as error:
            combined.update(status="rollback_failed", error=str(error))
            _atomic(evidence / "release-activation.json", _json(combined))
            raise
        combined.update(status="rolled_back", history_restored=False,
                        rolled_back_utc=datetime.now(timezone.utc).isoformat())
        _atomic(evidence / "release-activation.json", _json(combined))
    return combined


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--control", type=Path, default=Path("C:/AI-Control"))
    parser.add_argument("--repo", type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument("--test-receipt", type=Path)
    parser.add_argument("--project")
    parser.add_argument("--host", type=Path)
    parser.add_argument("--snapshot", type=Path)
    parser.add_argument("--supplemental-snapshot", type=Path, action="append", default=[])
    parser.add_argument("--evidence", type=Path)
    parser.add_argument("--save-plan", type=Path)
    parser.add_argument("--apply-plan", type=Path)
    parser.add_argument("--rollback-plan", type=Path)
    parser.add_argument("--upgrade-plan", type=Path)
    parser.add_argument("--rollback-release", type=Path)
    parser.add_argument("--receipt", type=Path)
    args = parser.parse_args()
    if args.upgrade_plan:
        if not all((args.host, args.snapshot, args.evidence)):
            parser.error("--upgrade-plan requires --host --snapshot --evidence")
        result = activate_release(_load(args.upgrade_plan), args.host, args.snapshot, args.evidence,
                                  supplemental_snapshots=args.supplemental_snapshot)
    elif args.rollback_release:
        result = rollback_release(args.rollback_release)
    elif args.apply_plan:
        result = apply_activation(_load(args.apply_plan))
    elif args.rollback_plan:
        if not args.receipt:
            parser.error("--receipt is required for rollback")
        result = rollback_activation(_load(args.rollback_plan), _load(args.receipt))
    elif args.test_receipt:
        result = {"host": str(build_host(args.repo, args.control, args.test_receipt))}
    else:
        if not all((args.project, args.host, args.snapshot, args.evidence, args.save_plan)):
            parser.error("Planning requires --project --host --snapshot --evidence --save-plan")
        result = prepare_activation(args.control, args.project, args.host, args.snapshot, args.evidence)
        _atomic(args.save_plan, _json(result))
        result = {"plan": str(args.save_plan), "plan_sha256": result["plan_sha256"], "activated": False}
    print(json.dumps(result, indent=2))
