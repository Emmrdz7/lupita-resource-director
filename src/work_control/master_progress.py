"""Read-only live view. Percentages are execution milestones, never time guesses."""
from __future__ import annotations

import argparse
import ctypes
import hashlib
import json
import os
import sys
import time
from datetime import datetime
from pathlib import Path


def read(path: Path) -> dict:
    try:
        if path.stat().st_size > 8 * 1024 * 1024:
            return {}
        value = json.loads(path.read_text(encoding="utf-8-sig"))
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError):
        return {}


def bar(percent: int) -> str:
    percent = max(0, min(100, int(percent)))
    cells = percent // 5
    return "[" + "#" * cells + "-" * (20 - cells) + f"] {percent:3d}%"


def alive(pid: int) -> bool | None:
    if os.name != "nt":
        try:
            os.kill(pid, 0)
            return True
        except ProcessLookupError:
            return False
        except PermissionError:
            return None
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenProcess.restype = ctypes.c_void_p
    kernel.OpenProcess.argtypes = (ctypes.c_ulong, ctypes.c_int, ctypes.c_ulong)
    kernel.GetExitCodeProcess.argtypes = (ctypes.c_void_p, ctypes.POINTER(ctypes.c_ulong))
    kernel.CloseHandle.argtypes = (ctypes.c_void_p,)
    handle = kernel.OpenProcess(0x1000, False, pid)
    if not handle:
        return False if ctypes.get_last_error() == 87 else None
    try:
        code = ctypes.c_ulong()
        return code.value == 259 if kernel.GetExitCodeProcess(handle, ctypes.byref(code)) else None
    finally:
        kernel.CloseHandle(handle)


def safe_text(value, limit=150):
    return "".join(c for c in str(value) if c.isprintable())[:limit]


def snapshot(workspace: Path) -> dict:
    state = workspace / "lupita" / ".lupita-state"
    runtime = state / "runtime"
    jobs = read(state / "master-queue.json").get("jobs", [])
    job = next((j for j in jobs if j.get("state") == "running"), None)
    done = sum(j.get("state") in {"returned", "completed"} for j in jobs)
    requests = []
    for path in sorted((state / 'master-requests').glob('*.json'), key=lambda p: p.stat().st_mtime, reverse=True)[:10]:
        request = read(path)
        if request.get('created_at'):
            requests.append({**request, 'title': request.get('task', 'Solicitud Master'),
                             'started_at': request['created_at'],
                             'state': {'accepted': 'running', 'returned_not_verified': 'returned', 'stopped': 'failed'}.get(request.get('state'), 'failed')})
    request_running = next((r for r in requests if r['state'] == 'running'), None)
    if job is None and request_running:
        job = request_running
    if job is None:
        finished = [j for j in [*jobs, *requests] if j.get("started_at") and j.get("state") in {"returned", "completed", "failed", "interrupted"}]
        job = max(finished, key=lambda j: j.get("finished_at", j["started_at"]), default=None)
    if job is None:
        stopped = next((j for j in jobs if j.get("state") in {"failed", "interrupted"}), None)
        return {"title": stopped.get("title") if stopped else "Esperando instrucciones",
                "status": "DETENIDA" if stopped else "EN ESPERA",
                "percent": None, "completed": done, "total": len(jobs),
                "activity": "Consulta la terminal Master para continuar o revisar el resultado."}
    start = datetime.fromisoformat(job["started_at"]).timestamp()
    result_dir = None
    route = {}
    # Exact task hash: a new unrelated query cannot steal this job's progress.
    packets = runtime / "packets" / "lupita"
    for path in sorted(packets.glob("*.json"), key=lambda p: p.stat().st_mtime, reverse=True)[:30]:
        metadata = read(path)
        candidate = metadata.get("route", {}).get("selected", {})
        digest = hashlib.sha256(str(candidate.get("task_text", "")).encode()).hexdigest()
        if digest == job.get("task_sha256") and path.stat().st_mtime >= start - 2:
            route = candidate
            result_dir = runtime / "results" / "lupita" / metadata["packet_id"]
            break
    progress = read(result_dir / "progress.json") if result_dir else {}
    result = read(result_dir / "result.json") if result_dir else {}
    binding = read(state / "master-transfer" / "current-process.json")
    pid = progress.get("pid") or (binding.get("pid") if binding.get("job_id") == job["id"] else None)
    living = alive(pid) if type(pid) is int else None
    percent = int(progress.get("percent", 20 if route else 10))
    status = "PROCESO ACTIVO" if living is True else "SIN CONFIRMAR" if living is None else "PROCESO TERMINADO"
    activity = progress.get("activity") or "Trabajador iniciado; esta ejecución anterior retiene el detalle hasta terminar."
    code = result.get("exit_code", job.get("exit_code"))
    if job.get("state") in {"failed", "interrupted"} or (type(code) is int and code != 0):
        status = "DETENIDA — TIEMPO LÍMITE (124)" if code == 124 else f"DETENIDA — {job.get('state')} (salida {code})"
        percent = min(percent, 85)
        activity = "Hay respuesta guardada, pero el proceso no cerró correctamente; no se reenvía automáticamente." if result.get("final_text") else "Ejecución detenida; revisar evidencia antes de continuar."
    elif type(code) is int and code == 0 and (result or job.get("state") in {"returned", "completed"}):
        status, percent = "ENTREGA RECIBIDA", 100
        activity = "Resultado registrado; esto no acredita pruebas independientes."
    elif living is False:
        activity = "El proceso terminó; esperando recibo antes de afirmar éxito."
    finish = datetime.fromisoformat(job["finished_at"]).timestamp() if job.get("finished_at") else time.time()
    return {"title": job["title"], "status": status, "percent": percent,
            "completed": done, "total": len(jobs), "elapsed": max(0, int(finish - start)),
            "pool": route.get("pool", "seleccionando"), "model": route.get("model", "pendiente"),
            "effort": route.get("effort", ""), "pid": pid, "activity": activity,
            "events": progress.get("events", 0), "last_event_at": progress.get("last_event_at"),
            "result_dir": str(result_dir or "")}


def render(data: dict) -> str:
    percent = data.get("percent")
    lines = ["LUPITA MASTER — ESTADO EN VIVO", "",
             safe_text(data["title"]), f"Estado: {data['status']}",
             (bar(percent) if percent is not None else "Sin tarea en ejecución"),
             "Avance por etapas del ciclo de ejecución; no porcentaje de código terminado.",
             "", f"Recurso: {data.get('pool', '-')} | {data.get('model', '-')} ({data.get('effort', '-')})",
             f"Desde inicio: {data.get('elapsed', 0)//3600:02d}:{data.get('elapsed', 0)//60%60:02d}:{data.get('elapsed', 0)%60:02d} (incluye suspensión) | PID: {data.get('pid', '-')}",
             "Última actividad: " + safe_text(data.get("activity", ""), 220),
             f"Eventos recibidos: {data.get('events', 0)}",
             f"Cola: {data['completed']}/{data['total']} entregas recibidas (no verificación de calidad)",
             "Evidencia: " + safe_text(data.get("result_dir") or "Sin recibo todavía", 400),
             "", "Se actualiza cada 2 segundos. Cerrar este monitor NO detiene la Master."]
    return "\n".join(lines)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--once", action="store_true")
    args = parser.parse_args()
    workspace = Path(__file__).resolve().parents[3]
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    try:
        while True:
            data = snapshot(workspace)
            if sys.stdout.isatty() and not args.once:
                print("\033[2J\033[H", end="")
            print(render(data), flush=True)
            if args.once:
                return 0
            time.sleep(2)
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
