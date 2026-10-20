"""Incremental subprocess evidence and milestone progress, no model calls."""
from __future__ import annotations

import json
import os
import queue
import signal
import subprocess
import threading
import time
from pathlib import Path

from .master_progress import bar


class Milestones:
    def __init__(self):
        self.percent = 20
        self.events = 0
        self.activity = "Trabajador iniciado; esperando actividad"
        self.last_event_at = None
        self.terminal_at = None

    def accept(self, line):
        try:
            event = json.loads(line)
        except (ValueError, TypeError):
            return
        if not isinstance(event, dict):
            return
        self.events += 1
        self.last_event_at = time.time()
        kind = event.get("type")
        item = event.get("item") if isinstance(event.get("item"), dict) else {}
        item_kind = item.get("type")
        if kind in {"thread.started", "turn.started"}:
            self.activity = "Sesión del trabajador iniciada"
        elif item_kind == "command_execution":
            self.percent = max(self.percent, 35)
            self.activity = "Comando terminado" if kind == "item.completed" else "Ejecutando una herramienta local"
            command = str(item.get("command", "")).lower()
            if any(marker in command for marker in ("unittest", "pytest", "npm test", "dotnet test")):
                self.activity = "Comando de pruebas terminado" if kind == "item.completed" else "Ejecutando pruebas"
            elif any(marker in command for marker in ("get-content", "rg ", "cat ")):
                self.activity = "Inspección de archivos terminada" if kind == "item.completed" else "Inspeccionando archivos"
            if item.get("exit_code") is not None:
                self.activity += f" (salida {item['exit_code']})"
        elif item_kind == "file_change":
            self.percent = max(self.percent, 55)
            count = len(item.get("changes", [])) if isinstance(item.get("changes"), list) else 0
            self.activity = f"Cambio de archivos reportado ({count} archivos); falta validación"
        elif item_kind == "agent_message":
            self.activity = "Mensaje del trabajador recibido"
        elif kind == "turn.completed":
            self.percent = max(self.percent, 85)
            self.activity = "Respuesta del modelo recibida; esperando cierre y recibo"
            self.terminal_at = time.monotonic()
        elif kind in {"error", "turn.failed"}:
            self.activity = "El proveedor reportó un error; esperando código de salida"


def _stop(process):
    if process.poll() is not None:
        return
    if os.name == "nt":
        try:
            subprocess.run(["taskkill.exe", "/PID", str(process.pid), "/T", "/F"],
                           capture_output=True, timeout=4, creationflags=subprocess.CREATE_NO_WINDOW)
        except (OSError, subprocess.TimeoutExpired):
            process.kill()
    else:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    try:
        process.wait(timeout=4)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait(timeout=4)


def run_capture(command, *, cwd, env, input, timeout, stdout_path, stderr_path, progress_path, close_grace=12):
    started = time.monotonic()
    progress_path = Path(progress_path)
    progress = Milestones()
    events = queue.Queue()
    options = {"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {"start_new_session": True}
    process = subprocess.Popen(command, cwd=cwd, env=env, stdin=subprocess.PIPE,
                               stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                               encoding="utf-8", errors="replace", bufsize=1, **options)

    def pump(stream, name):
        try:
            for line in stream:
                events.put((name, line))
        finally:
            events.put((name, None))
            stream.close()

    def feed():
        try:
            process.stdin.write(input or "")
            process.stdin.close()
        except (BrokenPipeError, OSError, ValueError):
            pass

    for stream, name in ((process.stdout, "stdout"), (process.stderr, "stderr")):
        threading.Thread(target=pump, args=(stream, name), daemon=True).start()
    threading.Thread(target=feed, daemon=True).start()
    pieces = {"stdout": [], "stderr": []}
    ended = set()
    last_publish = -10.0
    state = "running"
    exit_code = None
    exit_seen_at = None

    def publish():
        payload = {"pid": process.pid, "state": state, "percent": progress.percent,
                   "events": progress.events, "activity": progress.activity,
                   "last_event_at": progress.last_event_at, "elapsed": round(time.monotonic()-started, 1)}
        temporary = progress_path.with_suffix(".tmp")
        temporary.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        temporary.replace(progress_path)
        print(f"PROGRESO {bar(progress.percent)} | {state} | {payload['elapsed']:.0f}s | {progress.activity}", flush=True)

    with Path(stdout_path).open("w", encoding="utf-8") as out, Path(stderr_path).open("w", encoding="utf-8") as err:
        files = {"stdout": out, "stderr": err}
        try:
            while len(ended) < 2 or process.poll() is None:
                now = time.monotonic()
                if now-started >= timeout:
                    state, exit_code = "timeout", 124
                    progress.activity = "Tiempo límite; se detiene el trabajador propio, sin reintento"
                    _stop(process)
                    break
                if progress.terminal_at is not None and now-progress.terminal_at >= close_grace and process.poll() is None:
                    state, exit_code = "response_received_close_timeout", 124
                    progress.activity = "Respuesta recibida; el trabajador no cerró. Evidencia preservada, cierre del árbol propio sin reintento."
                    _stop(process)
                    break
                try:
                    name, line = events.get(timeout=.2)
                    if line is None:
                        ended.add(name)
                    else:
                        pieces[name].append(line)
                        files[name].write(line)
                        files[name].flush()
                        if name == "stdout":
                            progress.accept(line)
                except queue.Empty:
                    pass
                if now-last_publish >= 2:
                    publish()
                    last_publish = now
                if process.poll() is not None:
                    exit_seen_at = exit_seen_at or now
                    if now-exit_seen_at > 4 and len(ended) < 2:
                        state, exit_code = "incomplete_stream", 124
                        progress.activity = "El proceso terminó pero quedaron canales abiertos; resultado incierto"
                        break
            if exit_code is None:
                exit_code = process.wait(timeout=4)
                state = "returned" if exit_code == 0 else "failed"
                # 100 belongs to the final result/queue receipt, never a token event.
                progress.percent = max(progress.percent, 90) if exit_code == 0 else progress.percent
                progress.activity = "Proceso terminado; guardando recibo" if exit_code == 0 else f"Trabajador falló con salida {exit_code}"
        except KeyboardInterrupt:
            state = "interrupted"
            progress.activity = "Interrumpido por el usuario; resultado incierto"
            _stop(process)
            publish()
            raise
        except Exception:
            state = "runner_error"
            progress.activity = "Falló la captura; se conserva evidencia y se cierra el árbol propio"
            _stop(process)
            raise
        finally:
            # Drain output already read without waiting forever for inherited pipes.
            while True:
                try:
                    name, line = events.get_nowait()
                except queue.Empty:
                    break
                if line is not None:
                    pieces[name].append(line)
                    files[name].write(line)
            publish()
    return subprocess.CompletedProcess(command, exit_code, "".join(pieces["stdout"]), "".join(pieces["stderr"]))
