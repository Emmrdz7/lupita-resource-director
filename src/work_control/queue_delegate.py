"""Fresh-process entry point for one already-durable Master queue job."""
from __future__ import annotations

import argparse
import hashlib
import os
from pathlib import Path

from .master_queue import QueueError, _read_manifest


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="work_control.queue_delegate")
    parser.add_argument("--manifest", required=True)
    parser.add_argument("--job-id", required=True)
    parser.add_argument("--task-sha256", required=True)
    parser.add_argument("--project", default="lupita")
    return parser


def main(arguments: list[str] | None = None) -> int:
    args = _parser().parse_args(arguments)
    if os.environ.get("AI_CONTROL_AGENT_ACTIVE") == "1":
        print("QUEUE DELEGATE ERROR: un agente delegado no puede abrir otro ejecutor")
        return 2
    try:
        from .master_runtime import assert_source_running

        assert_source_running()
        manifest = _read_manifest(Path(args.manifest).resolve())
        matches = [job for job in manifest["jobs"] if job["id"] == args.job_id]
        if len(matches) != 1:
            raise QueueError("El trabajo no existe de forma única en el manifiesto")
        job = matches[0]
        if job.get("state") != "running" or job.get("attempts") != 1:
            raise QueueError("El trabajo no está en su único intento durable running")
        task = job["task"]
        digest = hashlib.sha256(task.encode("utf-8")).hexdigest()
        if digest != args.task_sha256 or job.get("task_sha256") != digest:
            raise QueueError("El contenido durable del trabajo cambió antes del envío")
    except Exception as exc:
        print(f"QUEUE DELEGATE ERROR: {exc}")
        return 2

    from .cli import main as director_main

    return director_main(
        [
            "delegate",
            "--project",
            args.project,
            "--task",
            task,
            "--strategy",
            "single",
        ]
    )


if __name__ == "__main__":
    raise SystemExit(main())
