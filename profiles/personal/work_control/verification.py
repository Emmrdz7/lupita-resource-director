"""Independent, bounded acceptance checks selected BEFORE worker execution.

No arbitrary executable commands are accepted from worker output. Command
checks are configured by the controller and run through the Windows sandbox.
Absent semantic checks means NEEDS_REVIEW, never an invented verification.
"""
from __future__ import annotations
import json
import copy
import os
import shutil
import subprocess
import sys
import time
import uuid
from pathlib import Path
from typing import Any

from .config import ConfigError, config_dir, control_root, is_within, load_json, safe_relative_path
from .process_runner import run_supervised
from .task_store import digest
from . import acceptance as acceptance_rules


def verification_contract(project: str, root: Path, mode: str,
                          requested: list[str] | None = None, *,
                          acceptance_file: str | Path | None = None,
                          task: str | None = None) -> dict[str, Any]:
    root = Path(root).absolute()
    acceptance_rules.plain_project_path(root, ".")
    path = config_dir() / "verification.json"
    if path.exists():
        if path.is_symlink() or path.stat().st_size > 4*1024*1024:
            raise ConfigError("Controller acceptance policy must be a bounded plain file")
        raw_policy = path.read_bytes()
        config = acceptance_rules.parse_json(raw_policy)
        if not isinstance(config, dict):
            raise ConfigError("Controller acceptance policy must be an object")
        policy_source = {"path": str(path), "sha256": acceptance_rules.sha(raw_policy)}
    else:
        config, policy_source = {}, None
    project_config = config.get("projects", {}).get(project, {})
    checks = project_config.get("checks", [])
    if not isinstance(checks, list): raise ConfigError("Verification checks must be a list")
    named = {}
    for check in checks:
        prepared = acceptance_rules.validate_check(check, configured=True)
        if prepared["id"] in named:
            raise ConfigError("Configured acceptance check ids must be unique")
        named[prepared["id"]] = prepared
    selected = list(project_config.get("default_checks", []))
    if not all(isinstance(name, str) for name in selected):
        raise ConfigError("Configured default checks must be ids")
    if requested:
        if not isinstance(requested, list) or not all(isinstance(name, str) for name in requested):
            raise ConfigError("Requested acceptance checks must be ids")
        selected = list(dict.fromkeys(selected + requested))
    extra, explicit, declaration_sources = acceptance_rules.declarations(project, root,
        acceptance_file=acceptance_file, task=task)
    selected = list(dict.fromkeys(selected + explicit))
    unknown = set(selected) - named.keys()
    if unknown: raise ConfigError("Unknown controller verification check: " + ", ".join(sorted(unknown)))
    captured = copy.deepcopy([named[name] for name in selected])
    all_ids = {check["id"] for check in captured}
    for check in extra:
        if check["id"] in all_ids:
            raise ConfigError("Explicit acceptance check ids conflict with captured checks")
        captured.append(check)
        all_ids.add(check["id"])
    if len(captured) > acceptance_rules.MAX_CHECKS:
        raise ConfigError("Too many predeclared acceptance checks")
    for check in captured:
        if check.get("kind") != "command":
            if check.get("source", "file") == "file":
                acceptance_rules.plain_project_path(root, check["path"])
            continue
        argv = check.get("argv", [])
        cwd = acceptance_rules.plain_project_path(root, check.get("cwd", "."))
        if not cwd.is_dir():
            raise ConfigError("Configured verifier working directory is missing")
        sources = check.get("verifier_paths", [])
        if not isinstance(sources, list) or not all(isinstance(item,str) and item for item in sources):
            raise ConfigError("verifier_paths must name the controller-selected verifier files/directories")
        sources = list(sources)
        if not sources and isinstance(argv, list):
            # Backward-compatible discovery captures the first explicit local
            # verifier argument only. Additional arguments can be the program
            # under construction and must remain editable by the worker.
            for arg in argv[1:]:
                if not isinstance(arg,str) or arg.startswith("-"):
                    continue
                candidate = Path(arg)
                candidate = candidate if candidate.is_absolute() else root / candidate
                if candidate.exists() and is_within(candidate.resolve(), root.resolve()):
                    sources.append(str(candidate.relative_to(root)))
                    break
        sources = list(dict.fromkeys(sources))
        if not sources:
            raise ConfigError("Command checks require verifier_paths or explicit local verifier arguments; implicit mutable test discovery cannot certify work")
        check["verifier_paths"] = sources
        check["verifier_hashes"] = _verifier_snapshot(root, sources)
    contract = {"version":2, "project":project, "root":str(root), "mode":mode,
            "checks":captured, "acceptance_sources":declaration_sources, "policy_source":policy_source,
            "policy_hash": digest(json.dumps(config, sort_keys=True)),
            "timeout_seconds":min(max(int(config.get("timeout_seconds",180)),1),600),
            "requires_review":mode in {"critical", "browser"}}
    acceptance_rules.verify_sources(contract, root)
    return acceptance_rules.seal_contract(contract)


def _verifier_snapshot(root: Path, sources: list[str]) -> dict[str, Any]:
    """Capture verifier code before launch, including directory membership.

    Program source under test is intentionally not pinned. Configured verifier
    sources must include every mutable local test/script and its helpers.
    """
    result: dict[str, Any] = {}
    files_seen, bytes_seen = 0, 0
    for source in sources:
        original = root / source
        path = acceptance_rules.plain_project_path(root, source)
        if original.is_symlink() or getattr(os.path, "isjunction", lambda _: False)(original):
            raise ConfigError("Verifier sources cannot be symlinks or junctions")
        if not path.exists():
            raise ConfigError("Predeclared verifier source is missing")
        paths = [path]
        if path.is_dir():
            paths = []
            for base, directories, files in os.walk(path, followlinks=False):
                for name in directories + files:
                    item = Path(base) / name
                    if item.is_symlink() or getattr(os.path, "isjunction", lambda _: False)(item):
                        raise ConfigError("Verifier source tree contains a symlink or junction")
                paths.extend(Path(base) / name for name in files)
        hashes = {}
        for item in sorted(paths):
            files_seen += 1
            size = item.stat().st_size
            bytes_seen += size
            if files_seen > 5000 or size > 4*1024*1024 or bytes_seen > 16*1024*1024:
                raise ConfigError("Verifier evidence exceeds bounded capture limits")
            hashes[str(item.relative_to(root.resolve()))] = digest(item.read_bytes())
        if not hashes:
            raise ConfigError("Verifier source contains no files")
        result[source] = {"resolved": str(path), "hashes": hashes}
    return result


def _clean_environment() -> dict[str, str]:
    # Do not give test scripts task capabilities or inherited provider secrets.
    keep = {"PATH","SYSTEMROOT","WINDIR","COMSPEC","PATHEXT","TEMP","TMP",
            "USERPROFILE","LOCALAPPDATA","APPDATA","PROGRAMFILES","PROGRAMFILES(X86)",
            "PROGRAMDATA","HOMEDRIVE","HOMEPATH","NUMBER_OF_PROCESSORS"}
    # Public Windows package identity is runtime metadata, not an account token.
    keep.add("CODEX_WINDOWS_SANDBOX_PACKAGE_FAMILY")
    env = {k:v for k,v in os.environ.items() if k.upper() in keep}
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["CI"] = "1"
    return env


def _sandbox_command(cwd: Path, argv: list[str], *, runtime=None, native_backend=None):
    codex = str(runtime) if runtime else shutil.which("codex.exe") or shutil.which("codex.cmd") or shutil.which("codex")
    if not codex:
        raise ConfigError("Deterministic command verification requires the configured sandbox runtime")
    if runtime and (Path(codex).name.lower() != "codex.exe" or not Path(codex).is_absolute() or not Path(codex).is_file()
                    or Path(codex).is_symlink() or getattr(Path(codex), "is_junction", lambda: False)()):
        raise ConfigError("Controller-selected sandbox runtime must be an existing plain absolute file")
    if native_backend not in {None, "elevated", "unelevated"}:
        raise ConfigError("Unsupported native Windows sandbox backend")
    command = [codex, "sandbox", "-P", ":workspace", "-C", str(cwd), "--include-managed-config"]
    if native_backend:
        command += ["-c", "windows.sandbox=" + json.dumps(native_backend)]
    if os.name == "nt" and str(codex).lower().endswith(".ps1"):
        command = ["powershell.exe", "-NoProfile", "-File"] + command
    return command + ["--"] + argv


def bind_sandbox_runtime(contract: dict, runtime, native_backend=None) -> dict:
    """Bind controller-owned checks to the same selected runtime as the worker."""
    if contract.get("version") == 2:
        if not acceptance_rules.contract_matches(contract):
            raise ConfigError("Cannot bind a modified acceptance contract")
        acceptance_rules.verify_sources(contract, Path(contract["root"]))
    _sandbox_command(Path.cwd(), [], runtime=runtime, native_backend=native_backend)
    bound = copy.deepcopy(contract)
    for check in bound.get("checks", []):
        if isinstance(check, dict) and check.get("kind") == "command":
            check["sandbox_runtime"] = str(runtime)
            check["native_backend"] = native_backend
    return acceptance_rules.seal_contract(bound) if bound.get("version") == 2 else bound


def preflight_codex_sandbox(root: Path, *, runtime=None, native_backend=None, timeout=2.7) -> dict:
    """Fixed zero-token startup/write check; never invokes a model or verifier code.

    A failure blocks billable work; a success proves only this scoped sentinel.
    It does not certify networking, full OS isolation, or a completed task.
    """
    from .memory_transport_runner import run_bounded
    started = time.monotonic()
    result = {"available": False, "reason": "native_sandbox_preflight_unavailable",
              "runtime": None, "native_backend": native_backend if native_backend in {"elevated", "unelevated"} else None,
              "deadline_seconds": 2.7, "model_calls": 0,
              "scope": "fixed workspace sentinel; not task acceptance or full isolation proof"}
    sentinel = None
    nonce = uuid.uuid4().hex
    try:
        cwd = Path(root).absolute()
        if cwd.resolve() != cwd or not cwd.is_dir():
            raise ConfigError("Sandbox preflight root must be an existing plain absolute directory")
        for ancestor in (cwd, *cwd.parents):
            if ancestor.is_symlink() or getattr(ancestor, "is_junction", lambda: False)():
                raise ConfigError("Linked sandbox preflight root refused")
        sentinel = cwd / (".ai-control-sandbox-canary-" + nonce + ".txt")
        # The filename and contents are controller-generated literals. No user
        # task/arguments/credentials are placed in this command.
        code = "from pathlib import Path;p=Path.cwd()/" + repr(sentinel.name) + ";p.open('x',encoding='utf-8').write(" + repr(nonce) + ")"
        command = _sandbox_command(cwd, [sys.executable, "-I", "-B", "-c", code],
                                   runtime=runtime, native_backend=native_backend)
        result["runtime"] = command[0]
        result["deadline_seconds"] = max(0.2, min(float(timeout), 2.7))
        completed = run_bounded(command, cwd=str(cwd), env=_clean_environment(),
                                stdin_text=None, timeout=result["deadline_seconds"])
        matched = (sentinel.is_file() and not sentinel.is_symlink() and sentinel.stat().st_size == len(nonce)
                   and sentinel.read_text(encoding="utf-8") == nonce)
        result.update(available=completed.returncode == 0 and matched,
                      reason="native_sandbox_preflight_passed" if completed.returncode == 0 and matched else "native_sandbox_startup_or_write_unavailable",
                      exit_code=completed.returncode)
    except subprocess.TimeoutExpired:
        result["reason"] = "native_sandbox_startup_timeout"
    except (OSError, ValueError, TypeError, ConfigError):
        pass  # No inherited stderr, auth details, or caller text enters metadata.
    finally:
        if sentinel:
            try:
                if (not sentinel.is_symlink() and sentinel.is_file() and sentinel.stat().st_size == len(nonce)
                        and sentinel.read_text(encoding="utf-8") == nonce):
                    sentinel.unlink()  # Only this owned UUID marker, never an existing file.
            except OSError:
                pass
        result["elapsed_ms"] = round((time.monotonic() - started) * 1000, 3)
    return result


def _command_check(root: Path, check: dict[str, Any], timeout: int) -> dict[str, Any]:
    argv = check.get("argv")
    if not isinstance(argv,list) or not argv or not all(isinstance(x,str) and x for x in argv):
        raise ConfigError("Invalid verification command")
    sources = check.get("verifier_paths")
    expected_hashes = check.get("verifier_hashes")
    if not isinstance(sources,list) or not sources or not isinstance(expected_hashes,dict) or not expected_hashes:
        raise ConfigError("Command verifier was not captured before worker execution")
    if _verifier_snapshot(root, sources) != expected_hashes:
        raise ConfigError("Verifier changed after the acceptance contract was captured")
    cwd = acceptance_rules.plain_project_path(root, check.get("cwd", "."))
    # :workspace enforces write confinement. Read/network limitations are exposed
    # by the host isolation check, never represented as stronger guarantees.
    command = _sandbox_command(cwd, argv, runtime=check.get("sandbox_runtime"), native_backend=check.get("native_backend"))
    completed = run_supervised(command,cwd=str(cwd),env=_clean_environment(),
                               stdin_text=None,timeout=timeout)
    if _verifier_snapshot(root, sources) != expected_hashes:
        raise ConfigError("Verifier changed during independent verification")
    # Only hashes and a bounded redacted excerpt are retained.
    from .security import redact_secrets
    combined = (completed.stdout or "") + "\n" + (completed.stderr or "")
    return {"id":check["id"],"passed":completed.returncode==0,
            "exit_code":completed.returncode,"output_hash":digest(combined),
            "excerpt":redact_secrets(combined)[0][-2500:]}


def verify_result(packet: Any, *, exit_code: int, final_text: str) -> dict[str, Any]:
    receipt: dict[str, Any] = {"id":uuid.uuid4().hex,"status":"needs_review",
        "checks":[],"artifact_hashes":{},"reason":"No independent acceptance checks were configured"}
    if exit_code:
        receipt.update(status="failed",reason=f"Worker failed with exit code {exit_code}")
        return receipt
    if not final_text.strip():
        receipt.update(status="failed",reason="Worker returned no usable response")
        return receipt
    contract = getattr(packet,"verification",None) or {}
    root = Path(packet.root).absolute()
    frozen_contract = False
    if contract.get("version") == 2:
        try:
            if (not acceptance_rules.contract_matches(contract)
                or contract.get("project") != getattr(packet, "project", None)
                or contract.get("root") != str(root)
                or contract.get("mode") != packet.mode):
                raise ConfigError("Acceptance contract changed after capture or belongs to another task scope")
            acceptance_rules.verify_sources(contract, root)
            frozen_contract = True
        except (ConfigError, OSError, ValueError, TypeError):
            receipt.update(status="failed",reason="Acceptance contract or its protected source changed after capture")
            return receipt
    elif contract.get("version") not in {None, 1}:
        receipt.update(status="failed",reason="Unsupported acceptance contract version")
        return receipt
    checks = contract.get("checks",[])
    if not checks and packet.mode in {"meeting","review","plan"}:
        receipt.update(status="response_ready",reason="Response available; factual accuracy has not been independently certified")
        return receipt
    if len(checks)>12: raise ConfigError("Too many acceptance checks")
    for check in checks:
        try:
            kind = check.get("kind")
            if kind == "command":
                result = _command_check(root,check,int(contract.get("timeout_seconds",180)))
            elif kind in acceptance_rules.KINDS - {"command"}:
                result, artifact = acceptance_rules.content_check(root, check, final_text)
                if artifact:
                    receipt["artifact_hashes"][artifact[0]] = artifact[1]
            else:
                raise ConfigError("Unsupported controller acceptance check")
        except Exception as exc:
            from .security import redact_secrets
            result={"id":check.get("id","unknown") if isinstance(check,dict) else "unknown",
                    "passed":False,"error":redact_secrets(str(exc))[0][:1000]}
        receipt["checks"].append(result)
    if checks and all(c["passed"] for c in receipt["checks"]):
        semantic = any(c.get("acceptance_criterion") and c.get("kind") != "file_exists" for c in checks)
        if semantic and frozen_contract and not contract.get("requires_review") and packet.mode not in {"critical", "browser"}:
            receipt.update(status="passed",reason="All predeclared acceptance checks passed")
        else:
            receipt["reason"]="Mechanical checks passed; independent review of the business result remains required"
    elif checks:
        receipt.update(status="failed",reason="One or more acceptance checks failed")
    if frozen_contract:
        try:
            acceptance_rules.verify_sources(contract, root)
        except (ConfigError, OSError, ValueError, TypeError):
            receipt.update(status="failed",reason="Protected acceptance source changed during independent verification")
    if getattr(packet,"outbox_path",None):
        outbox=Path(packet.outbox_path).resolve()
        if is_within(outbox,root/".ai-control"/"outbox") and outbox.is_file() and outbox.stat().st_size<=65536:
            receipt["artifact_hashes"][str(outbox)]=digest(outbox.read_bytes())
    return receipt
