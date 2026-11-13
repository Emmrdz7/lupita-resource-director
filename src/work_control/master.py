from __future__ import annotations

import argparse
import hashlib
import json
import os
import queue as queue_module
import sys
import threading
import time
import uuid
from pathlib import Path


def _paths() -> tuple[Path, Path, Path]:
    director_root = Path(__file__).resolve().parents[2]
    workspace_root = director_root.parent
    control_root = Path(os.environ.get("AI_CONTROL_CONFIG_SOURCE_ROOT") or os.environ.get("AI_CONTROL_ROOT", r"C:\AI-Control")).expanduser()
    return director_root, workspace_root, control_root


def _configure_environment() -> tuple[Path, Path, Path]:
    director_root, workspace_root, control_root = _paths()
    os.environ["LUPITA_WORKSPACE"] = str(workspace_root)
    from .master_runtime import prepare_runtime
    prepare_runtime(workspace_root, control_root)
    os.environ["AI_CONTROL_MASTER_AUDIT_ROOT"] = str(
        workspace_root / "lupita" / ".lupita-state" / "runtime" / "runtime" / "telemetry"
    )
    from .master_telemetry import initialize
    initialize()
    os.environ["AI_CONTROL_SOURCE_ROOT"] = str(director_root / "src")
    os.environ["AI_CONTROL_PROJECTS_OVERLAY"] = str(
        director_root / "config" / "master-projects.template.json"
    )
    os.environ["AI_CONTROL_MEMORY_ROOT"] = str(
        workspace_root / "lupita" / ".lupita-state" / "memory"
    )
    # Startup is local-only. The Director refreshes quotas only when a route is
    # requested, so it can select against current limits before actual work.
    # GitLab Duo was deliberately removed from the user's active pool for now.
    # Keep this exclusion local to the Master process; do not rewrite shared routing.
    excluded = {
        item.strip().lower()
        for item in os.environ.get("AI_CONTROL_EXCLUDED_POOLS", "").split(",")
        if item.strip()
    }
    excluded.add("gitlab")
    os.environ["AI_CONTROL_EXCLUDED_POOLS"] = ",".join(sorted(excluded))
    source_root = str(director_root / "src")
    current_pythonpath = os.environ.get("PYTHONPATH", "")
    entries = [entry for entry in current_pythonpath.split(os.pathsep) if entry]
    if source_root not in entries:
        os.environ["PYTHONPATH"] = os.pathsep.join([source_root, *entries])
    if source_root not in sys.path:
        sys.path.insert(0, source_root)
    return director_root, workspace_root, control_root


def _prepare_project() -> tuple[str, Path, Path]:
    from .config import get_project, project_memory_dir, project_root
    from .indexer import index_status, rebuild_index
    from .memory import ensure_memory

    project_id, _ = get_project("lupita")
    root = project_root(project_id)
    if not root.exists():
        raise RuntimeError(f"LupItA workspace does not exist: {root}")
    memory = ensure_memory(project_id)
    brief = memory / "BRIEF.md"
    current = brief.read_text(encoding="utf-8", errors="replace")
    if "Not populated yet." in current:
        brief.write_text(
            "# Project Brief\n\n"
            "## Purpose\n\n"
            "Maintain the LupItA developer workspace through one natural-language "
            "Master CLI in Visual Studio.\n\n"
            "## Stable architecture\n\n"
            "- Resource Director is the only component that selects AI resources.\n"
            "- Worker and Station are separate products and repositories.\n"
            "- The Master CLI sends submitted tasks to the Director; it does not "
            "keep a competing provider selector.\n\n"
            "## Project scope\n\n"
            "Workspace root contains the LupItA solution and its four local "
            "repositories. Do not import TRR or RPMINC project memory, browser "
            "profiles, credentials, or active sessions.\n\n"
            "## Context sources\n\n"
            "Start with docs/MODULE-MAP.md and docs/MASTER-CLI-HANDOFF.md, then "
            "inspect only files needed for the user's task.\n",
            encoding="utf-8",
        )
    index = index_status(project_id)
    if not index.get("exists") or int(index.get("documents", 0)) == 0:
        print("Preparando índice local de código y documentación (sin llamadas a IA)...")
        result = rebuild_index(project_id)
        print(
            f"Índice listo: {result['indexed_files']} archivos, "
            f"{result['indexed_chunks']} fragmentos; "
            f"{result['redactions']} secretos redactados."
        )
    return project_id, root, project_memory_dir(project_id)


def _read_handoff(workspace_root: Path, max_chars: int = 3600) -> str:
    path = workspace_root / "lupita" / "docs" / "MASTER-CLI-HANDOFF.md"
    if not path.is_file():
        return ""
    content = path.read_text(encoding="utf-8-sig", errors="replace").strip()
    if len(content) > max_chars:
        content = content[: max_chars - 1].rstrip() + "…"
    return content


def _call_director(arguments: list[str]) -> int:
    from .cli import main as director_main

    return director_main(arguments)


def _parse_arguments(arguments: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="master_cli.py",
        description="LupItA Master: prompt local y cola persistente del Director.",
    )
    parser.add_argument(
        "--queue",
        metavar="JSON",
        help="cargar y continuar un manifiesto schema 1; máximo cuatro trabajos por arranque",
    )
    return parser.parse_args(sys.argv[1:] if arguments is None else arguments)


def _help() -> None:
    print(
        "Escribe tu solicitud normalmente y el Director elegirá la ruta del pool.\n"
        "Comandos disponibles:\n"
        "  /help             mostrar esta ayuda\n"
        "  /command          abrir selector local de bolsa/modelo y Bridge\n"
        "  /command list     listar opciones reales (también remoto)\n"
        "  /command <opción> aplicar opción exacta; auto devuelve el control a Jev\n"
        "  /usage            mostrar el panel desde caché, sin sondear proveedores\n"
        "  /refresh          actualizar cuotas reales; no invoca modelos\n"
        "  /queue            mostrar estados de la cola cargada\n"
        "  /continue         ejecutar pendientes (también: continúa con los pendientes)\n"
        "  /route <tarea>    consultar la ruta sugerida (puede consultar cuotas y Jev)\n"
        "  /status           mostrar repositorios y límites de esta instalación\n"
        "  /health           diagnostico integrado local, sin consultas a modelos\n"
        "  /health live      comprobar Obsidian y transporte Bridge sin turnos de IA\n"
        "  /progress         mostrar actividad y avance por etapas de la cola\n"
        "  /requests         mostrar solicitudes conservadas y su resultado\n"
        "  /logs [capa|ID]   eventos recientes por capa o solicitud\n"
        "  /remote           URL remota de esta sesión Master\n"
        "  /bridge personal/pro|personal/deep-research|deepseek/chat <consulta> asesoría nativa\n"
        "  /bridge-get <UUID>             ver respuesta conservada; sin proveedores\n"
        "  /research status|collect <UUID> revisar/recoger investigación nativa existente\n"
        "  /research confirm-plan <UUID> <SHA256> iniciar únicamente el plan revisado\n"
        "  /reindex          actualizar el índice local del workspace\n"
        "  /resume           agregar la nota de continuidad a la siguiente tarea\n"
        "  /quit             salir\n\n"
        "GitLab Duo está excluido. Con automatic_routing activo, Jev decide si usar "
        "una asesoria Bridge antes del trabajador local; no se reenvian resultados inciertos.\n"
        "Al iniciar no se consume una solicitud de IA. Cada texto normal que envíes "
        "se entrega al Director como una tarea LupItA. El panel se imprime en el "
        "prompt; no es un footer de refresco constante."
    )


def main(arguments: list[str] | None = None) -> int:
    for stream in (sys.stdin, sys.stdout):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None:
            try:
                reconfigure(encoding="utf-8", errors="replace")
            except (OSError, ValueError):
                pass
    args = _parse_arguments(arguments)
    try:
        if os.environ.get("AI_CONTROL_AGENT_ACTIVE") == "1":
            raise RuntimeError("Un agente delegado no puede iniciar otro Master recursivamente")
        director_root, workspace_root, control_root = _configure_environment()
        project_id, project_root, memory_root = _prepare_project()
    except Exception as exc:
        print(f"MASTER SETUP ERROR: {exc}")
        print("Revisa que C:\\AI-Control y el archivo de configuración local existan.")
        return 2

    handoff_pending = True
    handoff_text = _read_handoff(workspace_root)
    from .master_requests import RequestHistory
    from .master_memory import MasterMemory
    from .master_telemetry import active_correlation, record, recent, pool_snapshot, LAYERS
    history = RequestHistory(workspace_root)
    record("master", "started", status="ready")
    memory = MasterMemory(Path(os.environ['AI_CONTROL_ROOT']))
    from .master_bridge import prepare_bridge, MasterBridge
    prepare_bridge(workspace_root, control_root)
    bridge = MasterBridge(workspace_root, control_root)
    inbox = queue_module.Queue()
    from .master_remote import RemoteControl
    remote = RemoteControl(workspace_root, Path(os.environ['AI_CONTROL_ROOT']), inbox)
    sys.stdout = remote.capture(sys.stdout)
    remote_url = remote.start()
    record("remote", "startup", status="ready" if remote_url else "unavailable", available=bool(remote_url))
    if remote_url:
        print(f'Acceso remoto de esta Master: {remote_url}')
    print("LupItA Master CLI")
    print(f"Workspace: {project_root}")
    print(f"Pool configurado en: {control_root} (lectura) | proyecto: {project_id}")
    print(f"Estado de Master: {os.environ['AI_CONTROL_ROOT']}")
    print(f"Memoria local: {memory_root}")
    print("Estado inicial: sin consultas a proveedores; GitLab Duo excluido; escribe una tarea o /help.")
    print("Continuidad de esta conversación: se adjuntará a tu primera tarea.")
    if memory.configured:
        initial_memory = memory.retrieve()
        print('Memoria de proyecto leída desde Obsidian.' if initial_memory.get('available') else
              'La memoria conservada sigue disponible; Obsidian no confirmó la lectura inicial.')

    from .master_panel import render_pool_panel

    def show_panel() -> None:
        render_pool_panel(workspace_root, control_root)

    def after_queue_job(job: dict[str, object], result: object | None) -> None:
        safe_job_id = active_correlation(str(job.get("id") or "unknown"))
        record("queue", "job_finished", correlation_id=safe_job_id,
               job_id=safe_job_id, status=str(job.get("state") or "unknown"),
               exit_code=job.get("exit_code") if type(job.get("exit_code")) is int else None)
        if job.get("state") == "returned":
            try:
                from .router import infer_mode

                if infer_mode(str(job.get("task") or "")) == "build":
                    from .indexer import rebuild_index

                    print("Actualizando el índice local tras el trabajo returned...")
                    refreshed = rebuild_index(project_id)
                    print(
                        f"Índice actualizado: {refreshed['indexed_files']} archivos, "
                        f"{refreshed['indexed_chunks']} fragmentos."
                    )
            except Exception as exc:
                print(f"Índice local no actualizado: {exc}")
        show_panel()

    show_panel()

    queue = None
    # A normal desktop launch restores continuity without spending a model turn
    # or blocking the conversation before the user can type. Explicit --queue
    # preserves the existing unattended execution contract.
    default_queue = workspace_root / "lupita" / ".lupita-state" / "master-queue.json"
    queue_path = args.queue or (str(default_queue) if default_queue.is_file() else None)
    if queue_path:
        try:
            from .master_queue import PersistentJobQueue

            queue = PersistentJobQueue(
                queue_path,
                workspace_root=workspace_root,
                director_root=director_root,
                project_id=project_id,
            )
            print(queue.status_text())
            if args.queue:
                queue.continue_pending(after_job=after_queue_job)
            else:
                print("Pendientes recuperados. Escribe 'continúa con los pendientes' para ejecutarlos.")
        except Exception as exc:
            print(f"COLA NO CARGADA: {exc}")
        if args.queue:
            show_panel()

    def terminal_input():
        while True:
            try:
                typed = input('\nLupItA> ').strip()
                inbox.put(('terminal', typed))
                if typed.lower() in {'/quit', '/exit', 'salir'}:
                    return
            except (EOFError, KeyboardInterrupt):
                inbox.put(('terminal', '/quit'))
                return
    threading.Thread(target=terminal_input, daemon=True).start()
    while True:
        try:
            origin, raw = inbox.get()
            remote_delivery = origin.split(':', 1)[1] if origin.startswith('remote:') else None
            if origin.startswith('remote:'):
                from .config import save_json
                delivery = origin.split(':', 1)[1]
                save_json(Path(os.environ['AI_CONTROL_ROOT']) / 'runtime' / 'remote-inbox' / (delivery + '.json'),
                          {'id': delivery, 'task': raw, 'state': 'received_by_master'})
                record("remote", "input_received", correlation_id=delivery, status="received")
        except KeyboardInterrupt:
            remote.close()
            record("remote", "stopped", status="closed")
            record("master", "stopped", reason_code="keyboard_interrupt")
            print("\nMaster CLI cerrada.")
            return 0
        if not raw:
            continue
        lowered = raw.lower()
        if lowered in {"/quit", "/exit", "salir"}:
            remote.close()
            record("remote", "stopped", status="closed")
            record("master", "stopped", reason_code="owner_exit")
            print("Master CLI cerrada.")
            return 0
        if lowered in {"/help", "ayuda"}:
            _help()
            continue
        if lowered == '/command' or lowered.startswith('/command '):
            from .resource_menu import command
            try:
                action = raw.split(' ', 1)[1].strip() if ' ' in raw else ('list' if origin.startswith('remote:') else 'manual')
                output = command(project_id, action)
                remote.result = json.dumps(output, ensure_ascii=False)
                print(remote.result)
            except Exception as exc:
                print(f'Selector de recursos: {exc}')
            continue
        if lowered == "/usage":
            show_panel()
            continue
        if lowered == '/refresh':
            from .resource_balancer import refresh_usage
            print('Actualizando cuotas de las cuentas existentes, sin consultas a modelos...')
            try:
                pool_snapshot(refresh_usage(force=True)["usage"], source="manual_refresh")
                memory.retrieve()
            except Exception as exc:
                print(f'Actualización parcial: {exc}')
            show_panel()
            continue
        if lowered == '/remote':
            if remote.server is None:
                remote.start()
            print(f'Remote Control: {remote.url or "sin URL; revisa Tailscale"}')
            continue
        if lowered.startswith('/research '):
            try:
                parts=raw.split()
                if len(parts) not in {3,4}:
                    raise ValueError('Uso: /research status|collect <UUID> o /research confirm-plan <UUID> <SHA256>')
                from .master_orchestration import resume_advice
                output=resume_advice(workspace_root,parts[2],parts[1],plan_sha256=parts[3] if len(parts)==4 else None)
                remote.result=json.dumps(output,ensure_ascii=False,default=str)
                print(remote.result)
            except Exception as exc:
                print(f'Investigación conservada sin reenvío: {exc}')
            continue
        if lowered.startswith('/bridge-get '):
            try:
                identity=raw.split(' ', 1)[1].strip()
                from .config import control_root as runtime_control_root
                native_receipt=runtime_control_root()/'runtime/advisory'/(str(uuid.UUID(identity))+'.json')
                if native_receipt.is_file() and json.loads(native_receipt.read_text(encoding='utf-8')).get('transport')=='chrome-devtools-mcp':
                    from .master_orchestration import resume_advice
                    output=resume_advice(workspace_root,identity,'status')
                else:
                    output = bridge.get(identity)
                remote.result = json.dumps(output, ensure_ascii=False, default=str)
                print(remote.result)
            except Exception as exc:
                print(f'No se pudo leer la respuesta conservada: {exc}')
            continue
        if lowered.startswith('/bridge '):
            parts = raw.split(' ', 2)
            if len(parts) != 3:
                print('Uso: /bridge personal/pro|personal/deep-research|deepseek/chat <consulta>')
                continue
            from .master_intent import resolve_master_task
            intent = resolve_master_task(parts[2], history, project_root=workspace_root,
                                         runtime_root=Path(os.environ['AI_CONTROL_ROOT']))
            request = history.accept(raw)
            request = history.bind_intent(request, intent)
            record("master", "request_accepted", correlation_id=request['id'],
                   request_id=request['id'], task_sha256=request['task_sha256'], mode="bridge")
            if remote_delivery:
                record("remote", "input_bound", correlation_id=request['id'],
                       delivery_id=remote_delivery, request_id=request['id'])
            if intent['status'] == 'needs_clarification':
                print(intent['question'])
                remote.result = intent['question']
                continue
            os.environ['AI_CONTROL_WORKFLOW_ID'] = request['workflow_id']
            try:
                from .master_orchestration import manual_advice
                from .execution_guard import require_dispatch
                require_dispatch(project_id, request['workflow_id'])
                own_context=memory.retrieve().get('context','') if memory.configured else ''
                output = manual_advice(workspace_root,parts[1],intent['resolved_task'],request_id=request['id'],context=own_context)
                remote.result = json.dumps(output, ensure_ascii=False, default=str)
                print(remote.result)
                exit_code = 0 if output.get('status') == 'completed' else 2
                history.finish(request, exit_code)
                record("master", "request_finished", correlation_id=request['id'], request_id=request['id'],
                       exit_code=exit_code, verification="not_verified")
                if memory.configured:
                    stored = memory.record_request(request['id'], exit_code, str(history.root / (request['id'] + '.json')))
                    print('MEMORIA: recibo Bridge guardado en Obsidian.' if stored.get('available') else
                          'MEMORIA: recibo Bridge conservado localmente; Obsidian no confirmó la escritura.')
            except Exception as exc:
                history.finish(request, 2)
                record("master", "request_finished", correlation_id=request['id'], request_id=request['id'],
                       exit_code=2, reason_code="bridge_exception", verification="not_verified")
                print(f'Bridge detenido: {exc}')
            finally:
                os.environ.pop('AI_CONTROL_WORKFLOW_ID', None)
            show_panel()
            continue
        if lowered == "/queue":
            if queue is None:
                print("No hay una cola cargada. Inicia Master con --queue <json>.")
            else:
                try:
                    print(queue.status_text())
                except Exception as exc:
                    print(f"COLA: no se pudo leer el estado: {exc}")
            continue
        if lowered in {"/continue", "continua con los pendientes", "continúa con los pendientes",
                       "sigue con los pendientes", "continua los pendientes", "continúa los pendientes"}:
            if queue is None:
                print("No hay una cola cargada. Inicia Master con --queue <json>.")
            else:
                try:
                    queue.continue_pending(after_job=after_queue_job)
                except Exception as exc:
                    print(f"COLA DETENIDA: {exc}")
                show_panel()
            continue
        if lowered == "/status":
            from .master_status import render_status
            render_status(workspace_root)
            continue
        if lowered == "/progress":
            from .master_progress import render, snapshot
            print(render(snapshot(workspace_root)))
            continue
        if lowered == "/requests":
            for request in history.recent(10):
                print(f"{request['id'][:8]} | {request['state']} | {request['task'][:160]}")
            print(f"Historial conservado: {history.root}")
            continue
        if lowered == "/logs" or lowered.startswith("/logs "):
            parts = raw.split()
            if len(parts) > 2:
                print("Uso: /logs [capa|ID de solicitud]")
                continue
            try:
                selector = parts[1] if len(parts) == 2 else None
                layer = selector.lower() if selector and selector.lower() in LAYERS else None
                correlation = selector if selector and layer is None else None
                for event in reversed(recent(limit=20, layer=layer, correlation_id=correlation)):
                    print(json.dumps(event, ensure_ascii=False, sort_keys=True))
                print(f"Registro unificado: {os.environ['AI_CONTROL_MASTER_AUDIT_ROOT']}\\master-events.sqlite")
            except Exception as exc:
                print(f"LOGS: no se pudo leer el registro: {type(exc).__name__}")
            continue
        if lowered == "/resume":
            if handoff_text:
                handoff_pending = True
                print("La nota de continuidad se agregará a la siguiente tarea.")
            else:
                print("No se encontró docs/MASTER-CLI-HANDOFF.md.")
            continue
        if lowered == "/reindex":
            from .indexer import rebuild_index

            print("Actualizando el índice local; no usa el pool de IA.")
            result = rebuild_index(project_id)
            print(
                f"Índice listo: {result['indexed_files']} archivos, "
                f"{result['indexed_chunks']} fragmentos."
            )
            continue
        if lowered in {"/health", "/health live"}:
            from .master_health import render_health
            try:
                render_health(workspace_root, control_root, probe=lowered.endswith(' live'))
            except Exception as exc:
                print(f'DIAGNOSTICO: {type(exc).__name__}; no se declaro saludable el sistema.')
            continue
        if lowered.startswith("/route "):
            task = raw[7:].strip()
            if not task:
                print("Uso: /route <descripción de la tarea>")
                continue
            from .master_intent import resolve_master_task
            intent = resolve_master_task(task, history, project_root=workspace_root,
                                         runtime_root=Path(os.environ['AI_CONTROL_ROOT']))
            if intent['status'] == 'needs_clarification':
                print(intent['question'])
                remote.result = intent['question']
                continue
            task = intent['resolved_task']
            print("Consultando la selección del Director; no ejecuta la tarea.")
            route_id = uuid.uuid4().hex
            os.environ['AI_CONTROL_MASTER_REQUEST_ID'] = route_id
            os.environ['AI_CONTROL_WORKFLOW_ID'] = intent.get('workflow_id') or route_id
            record("master", "route_requested", correlation_id=route_id,
                   request_id=route_id, task_sha256=hashlib.sha256(task.encode()).hexdigest())
            if remote_delivery:
                record("remote", "input_bound", correlation_id=route_id,
                       delivery_id=remote_delivery, request_id=route_id)
            try:
                from .execution_guard import require_dispatch
                require_dispatch(project_id, os.environ['AI_CONTROL_WORKFLOW_ID'])
                code = _call_director(
                    ["route", "--project", project_id, "--task", task, "--action", "ask"]
                )
                record("master", "route_finished", correlation_id=route_id, request_id=route_id,
                       exit_code=code)
            except Exception as exc:
                record("master", "route_finished", correlation_id=route_id, request_id=route_id,
                       exit_code=2, reason_code="route_exception")
                print(f"No se pudo consultar la ruta: {exc}")
            finally:
                os.environ.pop('AI_CONTROL_MASTER_REQUEST_ID', None)
                os.environ.pop('AI_CONTROL_WORKFLOW_ID', None)
            continue
        if raw.startswith("/"):
            print("Comando desconocido. Escribe /help.")
            continue

        from .master_intent import resolve_master_task
        intent = resolve_master_task(raw, history, project_root=workspace_root,
                                     runtime_root=Path(os.environ['AI_CONTROL_ROOT']))
        request = history.accept(raw)
        request = history.bind_intent(request, intent)
        record("master", "request_accepted", correlation_id=request['id'],
               request_id=request['id'], task_sha256=request['task_sha256'], mode="delegate")
        if remote_delivery:
            record("remote", "input_bound", correlation_id=request['id'],
                   delivery_id=remote_delivery, request_id=request['id'])
        print(f"Solicitud conservada: {request['id'][:8]}")
        if intent['status'] == 'needs_clarification':
            print(intent['question'])
            remote.result = intent['question']
            record('master', 'intent_needs_clarification', correlation_id=request['id'],
                   request_id=request['id'], reason_code='unresolved_followup')
            continue
        task = intent['resolved_task']
        print("Recibido. Enviando la tarea LupItA al Director para selección y ejecución.")
        os.environ['AI_CONTROL_MASTER_REQUEST_ID'] = request['id']
        os.environ['AI_CONTROL_WORKFLOW_ID'] = request['workflow_id']
        started = time.monotonic()
        try:
            from .master_runtime import assert_source_running
            from .locks import project_writer_lock
            from .execution_guard import require_dispatch
            assert_source_running()
            require_dispatch(project_id, request['workflow_id'])
            # General handoff remains separate; a short follow-up must include
            # its exact selected proposal BEFORE resource classification.
            # One delegated process returns to this prompt with captured output.
            if handoff_text:
                os.environ["AI_CONTROL_TASK_CONTEXT_FILE"] = str(
                    workspace_root / "lupita" / "docs" / "MASTER-CLI-HANDOFF.md"
                )
            with project_writer_lock("lupita-master"):
                result = _call_director([
                    "delegate", "--project", project_id, "--task", task,
                    "--strategy", "single",
                ])
        except KeyboardInterrupt:
            print("\nEjecución interrumpida; vuelve al prompt cuando estés listo.")
            result = 130
        except Exception as exc:
            print(f"MASTER: {exc}")
            result = 2
        finally:
            os.environ.pop("AI_CONTROL_TASK_CONTEXT_FILE", None)
            os.environ.pop('AI_CONTROL_MASTER_REQUEST_ID', None)
            os.environ.pop('AI_CONTROL_WORKFLOW_ID', None)
        history.finish(request, result)
        record("master", "request_finished", correlation_id=request['id'], request_id=request['id'],
               exit_code=result, duration_ms=round((time.monotonic()-started)*1000),
               verification="not_verified")
        remote.result = f"Solicitud {request['id'][:8]}: salida {result}. Consulta la evidencia; verificación pendiente."
        if memory.configured:
            stored = memory.record_request(request['id'], result, str(history.root / (request['id'] + '.json')))
            if stored.get('phase') != 'delivered':
                print('Obsidian: checkpoint no confirmado; solicitud y evidencia local conservadas.')
        if handoff_pending and result == 0:
            handoff_pending = False
        if result == 0:
            from .router import infer_mode

            if infer_mode(task) == "build":
                from .indexer import rebuild_index

                print("Actualizando el índice después de la respuesta del trabajador...")
                refreshed = rebuild_index(project_id)
                print(
                    f"Índice actualizado: {refreshed['indexed_files']} archivos, "
                    f"{refreshed['indexed_chunks']} fragmentos."
                )
        if result:
            print(f"Director terminó con código {result}; revisa la evidencia y el estado indicado.")
        show_panel()


if __name__ == "__main__":
    raise SystemExit(main())
