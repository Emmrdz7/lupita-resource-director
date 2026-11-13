"""Persistent, at-most-once queue runner for LupItA Master."""
from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
from contextlib import AbstractContextManager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable


MAX_JOBS_PER_START = 4
MAX_MANIFEST_BYTES = 1024 * 1024
TERMINAL_STATES = frozenset({"returned", "completed"})
STOP_STATES = frozenset({"running", "failed", "interrupted"})
KNOWN_STATES = frozenset({"pending", *TERMINAL_STATES, *STOP_STATES})


class QueueError(RuntimeError):
    """The queue is invalid or cannot safely continue."""


@dataclass(frozen=True)
class DirectorProcessResult:
    exit_code: int
    evidence: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class QueueOutcome:
    attempted: int
    returned: int
    failed: int
    reason: str


def _utc_now() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def _inside(path: Path, root: Path) -> bool:
    try:
        path.resolve().relative_to(root.resolve())
        return True
    except ValueError:
        return False


def _redirected(path: Path, root: Path) -> bool:
    current = path
    root = root.resolve()
    while True:
        try:
            if current.is_symlink() or getattr(current, "is_junction", lambda: False)():
                return True
        except OSError:
            return True
        if current == root:
            return False
        if current.parent == current:
            return True
        current = current.parent


def resolve_queue_path(value: str | Path, workspace_root: Path) -> Path:
    workspace = workspace_root.resolve()
    raw = Path(value).expanduser()
    candidate = raw.resolve() if raw.is_absolute() else (Path.cwd() / raw).resolve()
    if not _inside(candidate, workspace):
        raise QueueError("El manifiesto de cola debe permanecer dentro del workspace LupItA")
    if _redirected(candidate, workspace):
        raise QueueError("El manifiesto de cola no puede usar enlaces o junctions")
    if not candidate.is_file():
        raise QueueError(f"No existe el manifiesto de cola: {candidate}")
    try:
        if candidate.stat().st_size > MAX_MANIFEST_BYTES:
            raise QueueError("El manifiesto de cola excede 1 MiB")
    except OSError as exc:
        raise QueueError("No se pudo inspeccionar el manifiesto de cola") from exc
    return candidate


def _validate_manifest(value: Any) -> dict[str, Any]:
    if not isinstance(value, dict) or value.get("schema") != 1:
        raise QueueError("La cola requiere un objeto con schema: 1")
    jobs = value.get("jobs")
    if not isinstance(jobs, list):
        raise QueueError("La cola requiere una lista jobs")
    if len(jobs) > 1000:
        raise QueueError("La cola excede 1000 trabajos")
    seen: set[str] = set()
    for index, job in enumerate(jobs):
        if not isinstance(job, dict):
            raise QueueError(f"jobs[{index}] no es un objeto")
        job_id = job.get("id")
        title = job.get("title")
        task = job.get("task")
        state = job.get("state")
        if (
            not isinstance(job_id, str)
            or not job_id.strip()
            or len(job_id) > 128
            or any(ord(character) < 32 for character in job_id)
        ):
            raise QueueError(f"jobs[{index}].id es inválido")
        if job_id in seen:
            raise QueueError(f"ID de trabajo duplicado: {job_id}")
        seen.add(job_id)
        if not isinstance(title, str) or not title.strip() or len(title) > 500:
            raise QueueError(f"jobs[{index}].title es inválido")
        if not isinstance(task, str) or not task.strip() or len(task) > 32000:
            raise QueueError(f"jobs[{index}].task es inválido")
        if state not in KNOWN_STATES:
            raise QueueError(f"jobs[{index}].state no es reconocido: {state}")
        attempts = job.get("attempts", 0)
        if type(attempts) is not int or attempts < 0:
            raise QueueError(f"jobs[{index}].attempts es inválido")
    return value


def _read_manifest(path: Path) -> dict[str, Any]:
    try:
        if path.stat().st_size > MAX_MANIFEST_BYTES:
            raise QueueError("El manifiesto de cola excede 1 MiB")
        value = json.loads(path.read_text(encoding="utf-8-sig"))
    except QueueError:
        raise
    except (OSError, UnicodeError, ValueError, RecursionError) as exc:
        raise QueueError("No se pudo leer el manifiesto de cola") from exc
    return _validate_manifest(value)


def _atomic_write_json(path: Path, value: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            newline="\n",
            prefix=path.name + ".",
            suffix=".tmp",
            dir=path.parent,
            delete=False,
        ) as stream:
            json.dump(value, stream, ensure_ascii=False, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
            temporary = Path(stream.name)
        os.replace(temporary, path)
        temporary = None
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def _safe_receipt_name(job_id: str) -> str:
    slug = re.sub(r"[^A-Za-z0-9._-]+", "-", job_id).strip(".-")[:48] or "job"
    digest = hashlib.sha256(job_id.encode("utf-8")).hexdigest()[:10]
    return f"{slug}-{digest}.json"


def _ensure_gitlab_excluded(environment: dict[str, str]) -> None:
    excluded = {
        item.strip().lower()
        for item in environment.get("AI_CONTROL_EXCLUDED_POOLS", "").split(",")
        if item.strip()
    }
    excluded.add("gitlab")
    environment["AI_CONTROL_EXCLUDED_POOLS"] = ",".join(sorted(excluded))


def run_director_process(
    job: dict[str, Any],
    *,
    director_root: Path,
    workspace_root: Path,
    queue_path: Path,
    project_id: str = "lupita",
) -> DirectorProcessResult:
    """Run exactly one fresh Director process and stream its human output."""
    environment = os.environ.copy()
    _ensure_gitlab_excluded(environment)
    environment.pop("AI_CONTROL_TASK_CONTEXT_FILE", None)
    environment["AI_CONTROL_QUEUE_JOB_ID"] = str(job["id"])
    source = str((director_root / "src").resolve())
    entries = [item for item in environment.get("PYTHONPATH", "").split(os.pathsep) if item]
    if source not in entries:
        environment["PYTHONPATH"] = os.pathsep.join([source, *entries])
    command = [
        sys.executable,
        "-m",
        "work_control.queue_delegate",
        "--manifest",
        str(queue_path),
        "--job-id",
        str(job["id"]),
        "--task-sha256",
        str(job["task_sha256"]),
        "--project",
        project_id,
    ]
    try:
        process = subprocess.Popen(
            command,
            cwd=str(director_root),
            env=environment,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
        )
    except OSError:
        return DirectorProcessResult(exit_code=127, evidence={})

    result_dir = ""
    outbox_status = ""
    try:
        if process.stdout is not None:
            for line in process.stdout:
                print(line, end="", flush=True)
                stripped = line.strip()
                if stripped.startswith("RESULTS:"):
                    result_dir = stripped.partition(":")[2].strip()
                elif stripped.startswith("OUTBOX:"):
                    outbox_status = stripped.partition(":")[2].strip()
        exit_code = process.wait()
    except KeyboardInterrupt:
        if process.poll() is None:
            try:
                process.terminate()
                process.wait(timeout=5)
            except (OSError, subprocess.TimeoutExpired):
                try:
                    process.kill()
                except OSError:
                    pass
        raise
    finally:
        if process.stdout is not None:
            process.stdout.close()

    evidence: dict[str, str] = {}
    if result_dir:
        try:
            resolved = Path(result_dir).resolve()
            if _inside(resolved, workspace_root):
                evidence.update(
                    result_dir=str(resolved),
                    result_receipt=str(resolved / "result.json"),
                    stdout=str(resolved / "stdout.txt"),
                    stderr=str(resolved / "stderr.txt"),
                )
        except (OSError, ValueError):
            pass
    if outbox_status:
        evidence["outbox_status"] = outbox_status[:80]
    return DirectorProcessResult(exit_code=int(exit_code), evidence=evidence)


class PersistentJobQueue:
    """Validated manifest plus a per-Master-start execution budget."""

    def __init__(
        self,
        path: str | Path,
        *,
        workspace_root: Path,
        director_root: Path,
        project_id: str = "lupita",
        max_jobs: int = MAX_JOBS_PER_START,
        runner: Callable[[dict[str, Any], Path], DirectorProcessResult] | None = None,
        preflight: Callable[[], None] | None = None,
        lock_factory: Callable[[], AbstractContextManager[Any]] | None = None,
        clock: Callable[[], str] = _utc_now,
    ) -> None:
        self.workspace_root = workspace_root.resolve()
        self.director_root = director_root.resolve()
        self.path = resolve_queue_path(path, self.workspace_root)
        _read_manifest(self.path)
        self.project_id = project_id
        self.max_jobs = max(0, min(int(max_jobs), MAX_JOBS_PER_START))
        self.executed_this_start = 0
        self._clock = clock
        self._runner = runner or (
            lambda job, receipt: run_director_process(
                job,
                director_root=self.director_root,
                workspace_root=self.workspace_root,
                queue_path=self.path,
                project_id=self.project_id,
            )
        )
        self._preflight = preflight or self._default_preflight
        self._lock_factory = lock_factory or self._default_lock

    @staticmethod
    def _default_preflight() -> None:
        if os.environ.get("AI_CONTROL_AGENT_ACTIVE") == "1":
            raise QueueError("Un agente delegado no puede continuar la cola de Master")
        from .master_runtime import assert_source_running

        assert_source_running()

    @staticmethod
    def _default_lock() -> AbstractContextManager[Any]:
        from .locks import project_writer_lock

        return project_writer_lock("lupita-master")

    def manifest(self) -> dict[str, Any]:
        return _read_manifest(self.path)

    def status_text(self) -> str:
        manifest = self.manifest()
        jobs = manifest["jobs"]
        counts = {state: 0 for state in KNOWN_STATES}
        for job in jobs:
            counts[job["state"]] += 1
        lines = [
            f"COLA: {self.path}",
            " | ".join(
                [
                    f"pending {counts['pending']}",
                    f"running {counts['running']}",
                    f"returned {counts['returned']}",
                    f"completed {counts['completed']}",
                    f"failed {counts['failed']}",
                    f"interrupted {counts['interrupted']}",
                    f"límite restante {max(0, self.max_jobs - self.executed_this_start)}",
                ]
            ),
        ]
        for job in jobs:
            lines.append(f"  [{job['state']}] {job['id']}: {job['title']}")
        return "\n".join(lines)

    def _inherited_stop_reason(self, manifest: dict[str, Any]) -> str | None:
        for job in manifest["jobs"]:
            if job["state"] == "running":
                return f"running heredado en {job['id']}; no se reenvía"
            if job["state"] in {"failed", "interrupted"}:
                return f"estado {job['state']} heredado en {job['id']}; cola detenida"
            if job["state"] == "pending" and job.get("attempts", 0) > 0:
                return f"{job['id']} ya registra un intento; no se reintenta"
        return None

    def _receipt_path(self, job: dict[str, Any]) -> Path:
        return self.path.parent / "queue-receipts" / _safe_receipt_name(str(job["id"]))

    def _persist_running(
        self,
        manifest: dict[str, Any],
        index: int,
        receipt: Path,
    ) -> dict[str, Any]:
        job = manifest["jobs"][index]
        started_at = self._clock()
        prepared = {
            "schema": 1,
            "job_id": job["id"],
            "title": job["title"],
            "state": "prepared",
            "strategy": "single",
            "project": self.project_id,
            "prepared_at": started_at,
            "verified": False,
        }
        _atomic_write_json(receipt, prepared)
        job.update(
            state="running",
            attempts=job.get("attempts", 0) + 1,
            started_at=started_at,
            strategy="single",
            project=self.project_id,
            task_sha256=hashlib.sha256(job["task"].encode("utf-8")).hexdigest(),
            receipt_path=str(receipt),
            verification="not_verified",
        )
        job.pop("finished_at", None)
        job.pop("exit_code", None)
        job.pop("evidence", None)
        _atomic_write_json(self.path, manifest)
        prepared["state"] = "running"
        _atomic_write_json(receipt, prepared)
        from .master_telemetry import active_correlation, record
        safe_id = active_correlation(str(job["id"]))
        record("queue", "job_running", correlation_id=safe_id,
               job_id=safe_id, status="running", task_sha256=job["task_sha256"])
        return dict(job)

    def _persist_finished(
        self,
        manifest: dict[str, Any],
        index: int,
        receipt: Path,
        *,
        state: str,
        exit_code: int | None,
        evidence: dict[str, str],
        uncertain: bool = False,
    ) -> dict[str, Any]:
        finished_at = self._clock()
        safe_evidence = {
            key: value[:1000]
            for key, value in evidence.items()
            if isinstance(key, str) and isinstance(value, str)
        }
        safe_evidence.setdefault("queue_receipt", str(receipt))
        final_receipt: dict[str, Any] = {
            "schema": 1,
            "job_id": manifest["jobs"][index]["id"],
            "title": manifest["jobs"][index]["title"],
            "state": state,
            "strategy": "single",
            "project": self.project_id,
            "finished_at": finished_at,
            "exit_code": exit_code,
            "verified": False,
            "evidence": safe_evidence,
        }
        if uncertain:
            final_receipt["uncertain"] = True
        # Receipt first: if the manifest write is interrupted, its inherited
        # running state blocks a resend rather than risking duplicate work.
        _atomic_write_json(receipt, final_receipt)
        job = manifest["jobs"][index]
        job.update(
            state=state,
            finished_at=finished_at,
            exit_code=exit_code,
            evidence=safe_evidence,
            verification="not_verified",
        )
        if uncertain:
            job["uncertain"] = True
        else:
            job.pop("uncertain", None)
        _atomic_write_json(self.path, manifest)
        return dict(job)

    def continue_pending(
        self,
        *,
        after_job: Callable[[dict[str, Any], DirectorProcessResult | None], None]
        | None = None,
        output: Callable[[str], Any] = print,
    ) -> QueueOutcome:
        def notify(job: dict[str, Any], result: DirectorProcessResult | None) -> None:
            if after_job is None:
                return
            try:
                after_job(job, result)
            except Exception:
                output("COLA: no se pudo actualizar la vista posterior al trabajo.")

        manifest = self.manifest()
        inherited = self._inherited_stop_reason(manifest)
        if inherited:
            output("COLA DETENIDA: " + inherited)
            return QueueOutcome(0, 0, 0, "inherited_stop")

        attempted = returned = failed = 0
        while self.executed_this_start < self.max_jobs:
            manifest = self.manifest()
            pending_index = next(
                (
                    index
                    for index, job in enumerate(manifest["jobs"])
                    if job["state"] == "pending"
                ),
                None,
            )
            if pending_index is None:
                output("COLA: no quedan trabajos pending.")
                return QueueOutcome(attempted, returned, failed, "complete")
            pending = manifest["jobs"][pending_index]
            output(f"COLA: preparando {pending['id']} — {pending['title']}")
            receipt = self._receipt_path(pending)
            try:
                with self._lock_factory():
                    self._preflight()
                    # Reload under the writer lock so an external status edit
                    # cannot make an already attempted job pending again here.
                    manifest = self.manifest()
                    job = manifest["jobs"][pending_index]
                    if job["id"] != pending["id"] or job["state"] != "pending":
                        raise QueueError("La cola cambió antes del envío; se detuvo")
                    running_job = self._persist_running(manifest, pending_index, receipt)
                    attempted += 1
                    self.executed_this_start += 1
                    output(
                        f"COLA: {running_job['id']} marcado running; "
                        "iniciando un Director nuevo (single, sin reintento)."
                    )
                    try:
                        result = self._runner(running_job, receipt)
                    except KeyboardInterrupt:
                        manifest = self.manifest()
                        interrupted = self._persist_finished(
                            manifest,
                            pending_index,
                            receipt,
                            state="interrupted",
                            exit_code=130,
                            evidence={},
                            uncertain=True,
                        )
                        output(
                            "\nCOLA INTERRUMPIDA: resultado incierto; el trabajo no se reenviará "
                            "automáticamente."
                        )
                        notify(interrupted, None)
                        return QueueOutcome(attempted, returned, failed, "interrupted")
                    except Exception:
                        manifest = self.manifest()
                        interrupted = self._persist_finished(
                            manifest,
                            pending_index,
                            receipt,
                            state="interrupted",
                            exit_code=None,
                            evidence={},
                            uncertain=True,
                        )
                        output(
                            "COLA DETENIDA: el runner falló con resultado incierto; no se reintentará."
                        )
                        notify(interrupted, None)
                        return QueueOutcome(attempted, returned, failed, "runner_error")

                    manifest = self.manifest()
                    final_state = "returned" if result.exit_code == 0 else "failed"
                    finished = self._persist_finished(
                        manifest,
                        pending_index,
                        receipt,
                        state=final_state,
                        exit_code=result.exit_code,
                        evidence=result.evidence,
                    )
                if result.exit_code == 0:
                    returned += 1
                    output(
                        f"COLA: {finished['id']} returned (respuesta recibida; pruebas NO verificadas)."
                    )
                else:
                    failed += 1
                    output(
                        f"COLA DETENIDA: {finished['id']} terminó con código "
                        f"{result.exit_code}; no habrá reintento."
                    )
                notify(finished, result)
                if result.exit_code != 0:
                    return QueueOutcome(attempted, returned, failed, "job_failed")
            except KeyboardInterrupt:
                # The interrupt may land between the atomic running write and
                # process creation. Preserve that uncertainty rather than
                # claiming the pending record was untouched.
                current = self.manifest()
                row = next(
                    (job for job in current["jobs"] if job["id"] == pending["id"]),
                    {},
                )
                if row.get("state") == "running":
                    output(
                        "\nCOLA DETENIDA: quedó running con resultado incierto; "
                        "no se reenviará automáticamente."
                    )
                else:
                    output("\nCOLA DETENIDA antes del envío; el trabajo sigue pending.")
                return QueueOutcome(attempted, returned, failed, "preflight_interrupted")
            except Exception as exc:
                output(f"COLA DETENIDA antes del envío: {exc}")
                return QueueOutcome(attempted, returned, failed, "preflight_error")

        manifest = self.manifest()
        if any(job["state"] == "pending" for job in manifest["jobs"]):
            output(
                f"COLA PAUSADA: límite de {self.max_jobs} trabajos por arranque alcanzado."
            )
            return QueueOutcome(attempted, returned, failed, "startup_limit")
        output("COLA: no quedan trabajos pending.")
        return QueueOutcome(attempted, returned, failed, "complete")
