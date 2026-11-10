"""Native DevTools research lifecycle, with durable send intent and own receipts.

Browser access is provided by an explicitly enrolled, persistent local service.
Nothing in this module borrows a desktop session or manufactures CUA evidence.
"""
from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import tempfile
import time
from uuid import UUID

TRANSPORT = "chrome-devtools-mcp"
SUPPORTED_ADVISORS = {"chatgpt-personal", "deepseek"}
SUPPORTED_MODES = {"chatgpt": {"chat", "pro", "deep-research"}, "deepseek": {"chat"}}


def enabled_mode(request, config):
    mode = request.get("requested_mode", "chat")
    configured = config.get("devtools", {}).get("enabled_modes", {})
    allowed = configured.get(request.get("provider"), ["chat"]) if isinstance(configured, dict) else []
    return mode in SUPPORTED_MODES.get(request.get("provider"), set()) and isinstance(allowed, list) and mode in allowed


class NativeWorkerError(ValueError):
    pass


def now():
    return datetime.now(timezone.utc).isoformat()


def digest(value):
    data = value.encode("utf-8") if isinstance(value, str) else json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(data).hexdigest()


def _atomic(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    handle, name = tempfile.mkstemp(prefix=".native-", dir=path.parent)
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as stream:
            json.dump(value, stream, ensure_ascii=False)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(name, path)
    finally:
        Path(name).unlink(missing_ok=True)


def _exclusive(path, value):
    with path.open("x", encoding="utf-8") as stream:
        json.dump(value, stream, ensure_ascii=False)
        stream.flush()
        os.fsync(stream.fileno())


class _PhaseLock:
    """OS-released provider lock spans the full phase, not individual MCP calls."""
    def __init__(self, path):
        self.fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            if os.fstat(self.fd).st_size == 0:
                os.write(self.fd, b"0")
            os.lseek(self.fd, 0, os.SEEK_SET)
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(self.fd, msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(self.fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            os.close(self.fd)
            self.fd = None
            raise NativeWorkerError("El asesor está ejecutando otra fase; no se inició ninguna acción")

    def close(self):
        if self.fd is not None:
            os.close(self.fd)
            self.fd = None


def _runtime(config):
    root = Path(config.get("runtime_dir", Path(__file__).parent / "runtime")) / "devtools-worker"
    for parent in (root, *root.parents):
        if parent.exists() and (parent.is_symlink() or getattr(parent.lstat(), "st_file_attributes", 0) & 0x400):
            raise NativeWorkerError("El runtime DevTools no admite enlaces ni junctions")
    root.mkdir(parents=True, exist_ok=True)
    return root


def _state_path(request, config):
    if str(UUID(request["id"])) != request["id"]:
        raise NativeWorkerError("UUID no canónico")
    return _runtime(config) / (request["id"] + ".state.json")


def contract(request):
    return digest({key: request.get(key, "chat" if key == "requested_mode" else None)
                   for key in ("id", "project", "provider", "advisor", "target", "prompt", "deep_think", "requested_mode")})


def send_text(request):
    if request["provider"] == "deepseek":
        # Official keyboard.type maps literal newlines to Enter. A one-line
        # JSON envelope preserves the complete brief without any submit keys.
        envelope = {"role": "Advisory researcher: analysis and recommendations only. Do not execute code, operate connected apps, send messages, change accounts, or modify external data. Use only this explicit brief; do not retrieve private connected data. Public web research is allowed.",
                    "brief": request["prompt"], "request_uuid": request["id"],
                    "response_format": "Return the final answer with actual newline separators. Form the first line by concatenating BEGIN_WEB_CHAT_RESPONSE: with request_uuid, and the last line by concatenating END_WEB_CHAT_RESPONSE: with request_uuid. Do not echo this JSON or the request marker."}
        return "WEB_CHAT_REQUEST:" + request["id"] + " " + json.dumps(envelope, ensure_ascii=False, separators=(",", ":"))
    allowed_tools=("You may use the selected Deep Research tool and its public-web search and reading tools to research the explicit objective. "
                   "Do not operate private connected apps or access private sources; do not execute code, send messages, change accounts or modify external data. "
                   if request.get('requested_mode')=='deep-research' else
                   "Do not execute code, operate connected apps, send messages, change accounts, or modify external data. ")
    return (f"WEB_CHAT_REQUEST:{request['id']}\n\n"
            "You are an advisory researcher. Return analysis and recommendations only. "+allowed_tools+
            "Use only this explicit brief; do not retrieve private connected data. Public web research is allowed.\n\n"
            f"{request['prompt']}\n\n"
            "Return the final answer enclosed by a begin marker formed by concatenating BEGIN_WEB_CHAT_RESPONSE: with this request UUID, "
            "and an end marker formed by concatenating END_WEB_CHAT_RESPONSE: with the same UUID. "
            f"Put each marker on its own line. Do not echo these instructions or the request marker. UUID: {request['id']}")


def load_resume(request, config):
    path = _state_path(request, config)
    if not path.exists():
        return None
    value = json.loads(path.read_text(encoding="utf-8"))
    if value.get("contract_hash") != contract(request) or value.get("transport") != TRANSPORT:
        raise NativeWorkerError("La referencia DevTools pertenece a otro contrato")
    return value.get("resume")


def source_matches(source, config):
    """Preliminary metadata match; the broker separately validates real receipts."""
    native = config.get("devtools", {})
    return (isinstance(source, dict) and source.get("provider") == TRANSPORT
            and source.get("browser_family") == "chrome"
            and source.get("profile_name") == config.get("binding", {}).get("profile_name")
            and isinstance(source.get('transport_session_id'),str) and bool(source['transport_session_id'])
            and (bool(native.get('profile_binding_id')) or source.get("transport_session_id") == native.get("session_id"))
            and (not native.get('profile_binding_id') or source.get('profile_binding_id')==native['profile_binding_id'])
            and source.get("profile_evidence_sha256") == native.get("profile_evidence_sha256")
            and bool(re.fullmatch(r"[a-f0-9]{64}", str(native.get("profile_evidence_sha256", "")))))


def same_source_context(current,previous,config):
    if current==previous:
        return True
    native=config.get('devtools',{})
    binding=native.get('profile_binding_id')
    if (not binding or not isinstance(current,dict) or not isinstance(previous,dict)
            or current.get('profile_binding_id')!=binding or previous.get('profile_binding_id')!=binding
            or not source_matches(current,config)):
        return False
    omitted={'transport_session_id','tab_id'}
    return {k:v for k,v in current.items() if k not in omitted}=={k:v for k,v in previous.items() if k not in omitted}


def _record_reconnection(state,current):
    previous=state.get('current_source') or state.get('last',{}).get('source') or state['source']
    if previous!=current:
        state.setdefault('transport_history',[]).append({'at':now(),'previous_source':previous,'current_source':current})
    state['current_source']=current
    state['resume'].update(thread_id=current['transport_session_id'],tab_id=current['tab_id'],url=current['url'])


def _base(request, phase):
    return {"id": request.get("id"), "project": request.get("project"), "provider": request.get("provider"),
            "advisor": request.get("advisor"), "requested_mode": request.get("requested_mode", "chat"), "phase": phase, "status": "blocked", "answer": "", "source": None,
            "observed_at": now(), "usage": None, "evidence": {"verified": False, "send_verified": False,
                "request_id": request.get("id"), "requested_mode": request.get("requested_mode", "chat")}}


def _receipt(request, state, phase, observation):
    result = _base(request, phase)
    evidence = dict(state.get("evidence", {}))
    evidence.update(observation.get("evidence", {}))
    evidence.update(request_id=request["id"], requested_mode=request.get("requested_mode", "chat"))
    if request.get("requested_mode", "chat") != "chat" and phase != "send" and state.get("preparation_proof"):
        evidence["mode_preparation_proof"] = state["preparation_proof"]
    result.update(status=observation["status"], answer=observation.get("answer", ""),
                  reason=observation.get("reason", ""), source=observation.get("source", state.get("source")),
                  evidence=evidence, resume=state["resume"], tab_id=state["resume"]["tab_id"])
    if observation["status"] == "prepared":
        result["pending_action"] = {"kind": "commit_prepared_request", "preparation_sha256": state["resume"]["preparation_sha256"]}
    elif observation.get("pending_action"):
        result["pending_action"] = observation["pending_action"]
    return result


def run(request, config, *, phase="send", driver_factory=None):
    """Prepare, commit once, or observe an enrolled native request.

    A driver owns real UI parsing and records raw protocol messages. Its outputs
    are verified here against the exact bound destination and complete composer.
    Tests inject a fake driver; production uses the separately enrolled service.
    """
    started, result, driver, state, send_intent, phase_lock = time.monotonic(), _base(request, phase), None, None, False, None
    try:
        from research_worker import validate_input
        configured_timeout = config.get("timeout_seconds", 180)
        if type(configured_timeout) is not int or not 30 <= configured_timeout <= 600:
            raise NativeWorkerError("El límite del cliente nativo no es válido")
        # The client may allow longer short-advice turns; each research phase
        # still obeys its existing <=180s contract without expanding a budget.
        config = {**config, "timeout_seconds": min(configured_timeout, 180)}
        request, _ = validate_input(request, config)
        if request["id"] in config.get("devtools", {}).get("blocked_request_ids", []):
            raise NativeWorkerError("La solicitud histórica incierta está retenida; nunca se reenvía")
        if request["advisor"] not in SUPPORTED_ADVISORS or not enabled_mode(request, config):
            raise NativeWorkerError("El modo solicitado no está habilitado y verificado para este proveedor; no se sustituye")
        if phase not in {"send", "commit", "observe", "confirm_plan"}:
            raise NativeWorkerError("Fase DevTools no admitida")
        if phase == "send" and (request.get("tab_id") is not None or request.get("resume")):
            raise NativeWorkerError("No se migra ni reenvía una solicitud previa de otro transporte")
        path, root = _state_path(request, config), _runtime(config)
        phase_lock = _PhaseLock(root / (request["provider"] + ".phase.lock"))
        key, payload = contract(request), send_text(request)
        anchor = root / (request["provider"] + ".owner.json")
        if path.exists():
            state = json.loads(path.read_text(encoding="utf-8"))
            if state.get("contract_hash") != key:
                raise NativeWorkerError("El UUID ya tiene otro contexto")
            payload = state.get("wire_payload", payload)
        if phase == "send":
            if state is not None:
                result = state.get("last_result") or (_receipt(request, state, phase, state.get("last", {"status": "unknown_effect", "reason": "Preparación previa; no se repite"})) if state.get("resume") else result | {"status": "unknown_effect", "reason": "La preparación ya fue intentada; no se repite"})
                return result
            try:
                _exclusive(anchor, {"id": request["id"], "contract_hash": key})
            except FileExistsError:
                owner = json.loads(anchor.read_text(encoding="utf-8"))
                if owner.get("id") != request["id"]:
                    raise NativeWorkerError("El asesor conserva una solicitud pendiente; recupérala antes de iniciar otra")
            state = {"schema": 1, "transport": TRANSPORT, "contract_hash": key, "created_at": now(), "status": "preparing", "wire_payload": payload}
            _exclusive(path, state)
        elif not state or not state.get("resume"):
            raise NativeWorkerError("No hay preparación/pestaña durable; no se envía")
        if state.get("last", {}).get("status") == "completed":
            result = state.get("last_result") or _receipt(request, state, phase, state["last"])
            return result
        commit_path = root / (request["id"] + ".commit-intent.json")
        plan_path = root / (request["id"] + ".plan-intent.json")
        if phase == "commit":
            confirmation = request.get("preparation_confirmation", {})
            if confirmation.get("preparation_sha256") != state["resume"].get("preparation_sha256"):
                raise NativeWorkerError("La confirmación no corresponde a esta preparación")
            if commit_path.exists():
                phase = "observe"  # A retry can only read; never repeat the click.
        if phase == "confirm_plan":
            confirmation = request.get("plan_confirmation", {})
            plan = state.get("research_plan")
            if (request.get("requested_mode") != "deep-research" or not commit_path.exists()
                    or not isinstance(plan, dict) or confirmation.get("plan_sha256") != plan.get("plan_sha256")
                    or confirmation.get("request_payload_hash") != state.get("broker_payload_hash")):
                raise NativeWorkerError("La confirmación no corresponde al plan y dossier conservados")
            if plan_path.exists():
                phase = "observe"  # Never click Start research twice, including an uncertain first click.
        if driver_factory is None:
            from devtools_browser import BrowserDriver
            driver_factory = BrowserDriver
        driver = driver_factory(config, request)
        if phase == "send":
            prepared = driver.prepare(payload)
            source = prepared["source"]
            if (not source_matches(source, config) or source.get("advisor") != request["advisor"]
                    or source.get("account_email") != request["target"].get("expected_email")
                    or source.get("workspace_name") != request["target"].get("workspace_name")
                    or prepared.get("account_verified") is not True or prepared.get("mode_verified") is not True
                    or (request.get("requested_mode", "chat") != "chat" and prepared.get("selected_mode") != request["requested_mode"])
                    or prepared.get("composer_text") != payload):
                raise NativeWorkerError("La preparación no verifica perfil, cuenta, modo y texto completo")
            prep_hash = digest({"contract_hash": key, "source": source, "payload_sha256": digest(payload), "evidence_sha256": prepared["evidence_sha256"]})
            state.update(source=source, prepared_evidence_sha256=prepared["evidence_sha256"],
                         evidence={"prepared": True, "preparation_verified": True, "context_match": True,
                             "verified": False, "send_verified": False, "fill_count": 1, "send_count": 0,
                             "mode_verified": True, "profile_verified": True, "account_verified": True,
                             "actual_ui_mode": source.get("actual_ui_mode"), "mode_verification_basis": prepared.get("mode_verification_basis"),
                             "deep_think_observed": prepared.get("deep_think_observed"),
                             "selected_mode": prepared.get("selected_mode"), "mode_selection": prepared.get("mode_selection"),
                             "expected_payload_sha256": digest(payload), "observed_payload_sha256": digest(payload)},
                         resume={"thread_id": source["transport_session_id"], "tab_id": source["tab_id"], "url": source["url"],
                             "contract_hash": key, "prepared": True, "context_match": True, "mode_verified": True,
                             "submission_observed": False, "submission_attempt_verified": False, "preparation_sha256": prep_hash})
            observation = {"status": "prepared", "answer": "", "source": source}
        elif phase == "commit":
            checked = driver.check_prepared(state, payload)
            if (checked.get("composer_text") != payload or checked.get("account_verified") is not True
                    or checked.get("mode_verified") is not True or not same_source_context(checked.get("source"),state["source"],config)):
                raise NativeWorkerError("La cuenta, pestaña, modo o texto cambiaron antes del envío")
            _record_reconnection(state,checked['source'])
            _exclusive(commit_path, {"contract_hash": key, "preparation_sha256": state["resume"]["preparation_sha256"], "created_at": now()})
            send_intent = True
            state["broker_payload_hash"] = request["preparation_confirmation"]["request_payload_hash"]
            state["resume"]["submission_attempt_verified"] = True
            _atomic(path, state)
            observation = driver.commit(state, payload)
        elif phase == "confirm_plan":
            checked = driver.check_plan(state, payload)
            plan = state["research_plan"]
            if (checked.get("plan") != plan or checked.get("account_verified") is not True
                    or checked.get("mode_verified") is not True or checked.get("context_match") is not True
                    or not source_matches(checked.get("source"), config)):
                raise NativeWorkerError("El plan, contexto o cuenta cambiaron antes de iniciar la investigación")
            _exclusive(plan_path, {"contract_hash": key, "plan_sha256": plan["plan_sha256"],
                                  "broker_payload_hash": state["broker_payload_hash"], "created_at": now()})
            send_intent = True
            state["resume"]["research_start_attempted"] = True
            _atomic(path, state)
            observation = driver.confirm_plan(state, payload)
        else:
            if not commit_path.exists():
                result = state.get("last_result") or _receipt(request, state, phase, state["last"])
                return result
            send_intent = True
            if hasattr(driver,'check_resume'):
                current=driver.check_resume(state,payload)
                if current is not None:
                    _record_reconnection(state,current)
                    _atomic(path,state)
            observation = driver.observe(state, payload)
        if observation["status"] not in {"prepared", "pending", "action_required", "completed", "unknown_effect", "needs_user_auth", "blocked", "rate_limited"}:
            raise NativeWorkerError("Estado nativo inválido")
        if observation.get("pending_action"):
            plan = observation["pending_action"]
            if (request.get("requested_mode") != "deep-research" or observation["status"] != "action_required"
                    or set(plan) != {"kind", "plan_sha256", "plan_text", "control_name"}
                    or plan.get("kind") != "confirm_research_plan" or not isinstance(plan.get("plan_text"), str)
                    or not 30 <= len(plan["plan_text"]) <= 32000 or digest(plan["plan_text"]) != plan["plan_sha256"]
                    or observation.get("evidence", {}).get("context_match") is not True
                    or observation.get("evidence", {}).get("plan_observed") is not True):
                raise NativeWorkerError("El plan no acredita su texto completo y el contexto de esta investigación")
            state["research_plan"] = plan
        if observation["status"] == "completed":
            observed = observation.get("evidence", {})
            if (not observation.get("answer", "").strip() or observed.get("verified") is not True
                    or observed.get("context_match") is not True or observed.get("send_verified") is not True
                    or not source_matches(observation.get("source"), config)):
                raise NativeWorkerError("La respuesta nativa carece de prueba terminal completa")
        if observation.get("evidence", {}).get("send_verified") is True:
            state["resume"]["submission_observed"] = True
            if source_matches(observation.get('source'),config):
                _record_reconnection(state,observation['source'])
        state.update(status=observation["status"], last=observation)
        _atomic(path, state)
        result = _receipt(request, state, phase, observation)
        if observation["status"] == "completed":
            owner = json.loads(anchor.read_text(encoding="utf-8"))
            if owner.get("id") == request["id"]:
                anchor.unlink()
    except (ValueError, OSError, RuntimeError, KeyError, TypeError) as exc:
        result.update(status="unknown_effect" if send_intent else "blocked", reason=str(exc)[:500])
        if state and state.get("resume"):
            result.update(source=state.get("source"), resume=state["resume"], tab_id=state["resume"]["tab_id"])
        elif state and phase == "send" and (driver is None or getattr(driver, "effect_started", True) is False):
            # Construction only lists pages. The driver marks the first fill
            # BEFORE calling it, so this branch proves no prompt was typed/sent.
            state.update(status="blocked_before_prompt", last=result)
            _atomic(path, state)
            if anchor.exists() and json.loads(anchor.read_text(encoding="utf-8")).get("id") == request["id"]:
                anchor.unlink()
            result["evidence"]["blocked_before_prompt"] = True
    finally:
        if driver is not None:
            try:
                if hasattr(driver, "finish"):
                    receipt = driver.finish(result)
                    result.setdefault("diagnostics", {})["native_transport"] = receipt
                    result.setdefault("evidence", {})["native_receipt_sha256"] = receipt["receipt_sha256"]
                    if state is not None:
                        if phase == "send" and result.get("status") == "prepared":
                            state["preparation_proof"] = receipt
                        state["last_result"] = result
                        _atomic(path, state)
                driver.close()
            except (ValueError, OSError, RuntimeError):
                result.setdefault("diagnostics", {})["native_receipt_write_failed"] = True
        result["elapsed_seconds"] = round(time.monotonic() - started, 3)
        if phase_lock is not None:
            phase_lock.close()
    return result


def run_chat(request, config, *, driver_factory=None):
    """Short advice uses the same two-phase durable machine in one broker call."""
    scoped = {**config, "timeout_seconds": min(180, config.get("timeout_seconds", 180))}
    packet = {**request, "requested_mode": "chat", "timeout_seconds": min(180, request.get("timeout_seconds", scoped["timeout_seconds"]))}
    if packet.get("tab_id"):
        return run(packet, scoped, phase="observe", driver_factory=driver_factory)
    prepared = run(packet, scoped, phase="send", driver_factory=driver_factory)
    if prepared["status"] != "prepared":
        return prepared
    packet["preparation_confirmation"] = {"preparation_sha256": prepared["pending_action"]["preparation_sha256"],
                                           "request_payload_hash": contract(packet)}
    return run(packet, scoped, phase="commit", driver_factory=driver_factory)


def abandon_before_send(request_id, config, *, expected_receipt_sha256, reason):
    """Explicitly retire one blocked preparation with positive no-send evidence.

    Never called by automatic routing. Historical state, jobs, and wire receipts
    stay untouched; only a verified owner reservation is released.
    """
    from devtools_receipts import validate_native_receipt
    from devtools_browser import composer_value, nodes_with_role, page_url, text
    identifier = str(UUID(request_id))
    if identifier != request_id or not reason.strip():
        raise NativeWorkerError("Se requiere UUID y motivo explícito")
    root = _runtime(config)
    state_path = root / (identifier + ".state.json")
    state = json.loads(state_path.read_text(encoding="utf-8"))
    result = state.get("last_result", {})
    provider = result.get("provider")
    if provider not in {"chatgpt", "deepseek"}:
        raise NativeWorkerError("Proveedor histórico no verificado")
    guard = _PhaseLock(root / (provider + ".phase.lock"))
    try:
        state = json.loads(state_path.read_text(encoding="utf-8"))
        result = state.get("last_result", {})
        diagnostic = result.get("diagnostics", {}).get("native_transport", {})
        if (result.get("status") != "blocked" or result.get("phase") != "commit"
                or state.get("transport") != TRANSPORT
                or state.get("resume", {}).get("prepared") is not True
                or state["resume"].get("submission_attempt_verified") is not False
                or state["resume"].get("submission_observed") is not False
                or (root / (identifier + ".commit-intent.json")).exists()
                or diagnostic.get("receipt_sha256") != expected_receipt_sha256
                or result.get("evidence", {}).get("phase_send_count") != 0
                or result.get("evidence", {}).get("phase_fill_count") != 0):
            raise NativeWorkerError("No existe prueba de commit bloqueado antes del envío")
        runtime = Path(config["runtime_dir"]).absolute()
        if not validate_native_receipt(result, config, bridge_root=runtime.parent.parent):
            raise NativeWorkerError("El recibo original no supera la verificación íntegra")
        receipt_path = Path(diagnostic["receipt_path"])
        bundle = json.loads(receipt_path.read_text(encoding="utf-8"))
        observations = []
        allowed_click_names = {config["devtools"]["anchors"][provider].get("display_name"), "Configuración", "Perfil"}
        current_body = ""
        for record in bundle["records"]:
            call = json.loads(record["request_json"])
            if call.get("method") != "tools/call":
                continue
            name, args = call["params"]["name"], call["params"].get("arguments", {})
            if name == "take_snapshot":
                current_body = text(json.loads(record["response_json"])["result"])
                observations.append(current_body)
            elif name == "click":
                uid = args.get("uid")
                known = re.search(r'^[ \t]*uid=' + re.escape(str(uid)) + r' (?:\w+ )?"([^"\n]+)"', current_body, re.M)
                if known is None or known.group(1) not in allowed_click_names:
                    raise NativeWorkerError("Un clic histórico no se limita a verificar el perfil")
            elif name == "press_key" and args.get("key") != "Escape":
                raise NativeWorkerError("La evidencia contiene una tecla que pudo enviar")
            elif name == "evaluate_script":
                from devtools_transport import DEEP_THINK_FUNCTION
                if args.get("function") != DEEP_THINK_FUNCTION:
                    raise NativeWorkerError("La evaluación histórica no es la lectura de DeepThink")
            elif name not in {"list_pages", "evaluate_script", "press_key"}:
                raise NativeWorkerError("La fase contiene una operación no demostrada como lectura/perfil")
        if not observations:
            raise NativeWorkerError("Falta observación final de la página")
        final = observations[-1]
        boxes = nodes_with_role(final, "textbox")
        if len(boxes) != 1 or composer_value(final, boxes[0][0]) not in ("", "\n"):
            raise NativeWorkerError("El compositor no quedó vacío; se conserva su dueño")
        from urllib.parse import urlsplit
        if urlsplit(page_url(final)).path not in ("", "/"):
            raise NativeWorkerError("La página contiene una conversación; no se abandona")
        owner_path = root / (provider + ".owner.json")
        owner = json.loads(owner_path.read_text(encoding="utf-8"))
        if owner != {"id": identifier, "contract_hash": state["contract_hash"]}:
            raise NativeWorkerError("La reserva pertenece a otra solicitud")
        event = {"schema": 1, "event": "abandoned_before_send", "id": identifier, "provider": provider,
                 "contract_hash": state["contract_hash"], "receipt_sha256": expected_receipt_sha256,
                 "state_sha256": hashlib.sha256(state_path.read_bytes()).hexdigest(), "reason": reason,
                 "observed_at": now(), "web_sends": 0, "historical_files_changed": False}
        event_path = root / (identifier + ".abandoned-before-send.json")
        _exclusive(event_path, event)
        owner_path.unlink()
        return {**event, "event_path": str(event_path), "owner_released": True}
    finally:
        guard.close()
