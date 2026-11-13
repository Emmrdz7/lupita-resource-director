"""Own-session AGY native hook task handoff; no provider calls in the hook.

Only the current registered conversation's explicit human step may prepare a
task. The conversational model issues the exact installed host dispatcher
through the normal native permission policy. This does not grant permissions
or change the execution worker's sandbox contract.
"""
from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
from functools import wraps
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time
from urllib.parse import unquote, urlsplit

from .meeting_policy import dispatch_text, meeting_control, meeting_requested
from .native_user_request import extract_human_request

VERSION = 1
DISPATCHER_ROUTE = "approved_host_fixed"
MAX_TAIL = 1024 * 1024
MAX_TASK = 8000
MAX_RESULT = 6000
JOB_RE = re.compile(r"^[a-f0-9]{64}$")
PROJECT_RE = re.compile(r"^[a-z][a-z0-9-]{0,47}$")


def _audited_frontdoor(operation, descriptor_index, correlation_index=None):
    def decorate(function):
        @wraps(function)
        def wrapper(*args, **kwargs):
            started = time.monotonic()
            result = function(*args, **kwargs)
            try:
                from .service_telemetry import active_correlation, record, safe_token
                descriptor = args[descriptor_index]
                fallback = args[correlation_index] if correlation_index is not None else None
                state = "unknown"
                if isinstance(result, dict):
                    state = result.get("status") or result.get("state") or result.get("action") or "ready"
                record("frontdoor", "operation_finished",
                       correlation_id=active_correlation(str(fallback) if fallback else None),
                       project=safe_token(descriptor.get("id", "unknown")),
                       operation=operation, status=safe_token(state),
                       duration_ms=round(max(0.0, time.monotonic() - started) * 1000))
            except Exception:
                pass
            return result
        return wrapper
    return decorate
_CANCEL = re.compile(r"^\s*(stop|cancel|cancelar|cancela|detente|deténte|espera|wait|hold on|alto)\b|^\s*para\s*(?:ya|esto|todo|por favor|porfa)?\s*[!.]*$", re.I)
_ACTION = re.compile(r"\b(implement\w*|build\w*|develop\w*|fix\w*|debug\w*|refactor\w*|audit\w*|investig\w*|research\w*|analy[sz]\w*|review\w*|create\w*|configure\w*|optim[iz]\w*|port\w*|implementa\w*|constru\w*|desarroll\w*|arregl\w*|corrig\w*|revis\w*|crea\w*|configur\w*|optimi\w*|analiz\w*|integra\w*|conecta\w*)\b", re.I)
_QUESTION = re.compile(r"^\s*(explain|how|what|why|where|when|who|explica\w*|c[oó]mo|qu[eé]|por qu[eé]|d[oó]nde|cu[aá]ndo|qui[eé]n|cu[aá]l|dime|tell me)\b", re.I)
_SENSITIVE = re.compile(r"(?:\bsk-[A-Za-z0-9_-]{16,}|\bAKIA[A-Z0-9]{16}\b|-----BEGIN [A-Z ]*PRIVATE KEY-----|\beyJ[A-Za-z0-9_-]{12,}\.[A-Za-z0-9_-]{12,}\.[A-Za-z0-9_-]{10,}|(?i:\b(?:password|passwd|token|secret|api[_-]?key)\s*[:=]\s*[\"']?[^\s\"']{6,}))")
_MANUAL = re.compile(r"\b(send\s+(?:an?\s+)?(?:email|message)|env[ií]a\w*\s+(?:un\s+)?(?:correo|mensaje)|purchase|buy\s+credits|pagar|comprar|transfer\s+(?:money|funds)|transferir\s+dinero|invite\s+(?:a\s+)?member|delete\s+(?:my\s+)?account|elimina\w*\s+(?:mi\s+)?cuenta|rm\s+-rf|rmdir\s+/s|format\s+(?:disk|drive)|deploy\s+to\s+production|publish\s+to\s+production)\b", re.I)
_TRANSCRIPT = re.compile(r"\b(?:raw\s+meeting\s+transcript|transcripci[oó]n\s+(?:completa|en vivo)|transcript\s+of\s+(?:the\s+)?meeting)\b|(?:(?:^|\n)\s*\[?\d{1,2}:\d{2}(?::\d{2})?\]?\s+[^\n:]{1,60}:[^\n]*){3,}", re.I)


def _key(value):
    value = str(value)
    if value.lower().startswith("file:"):
        value = unquote(urlsplit(value).path)
        if os.name == "nt" and len(value) > 2 and value[0] == "/" and value[2] == ":":
            value = value[1:]
    return os.path.normcase(str(Path(value).resolve()))


def _stamp(value):
    if not isinstance(value, str):
        raise ValueError("invalid_timestamp")
    d = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if d.tzinfo is None:
        raise ValueError("naive_timestamp")
    return d.timestamp()


def _digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def _atomic(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(path.suffix + "." + str(os.getpid()) + ".tmp")
    data = json.dumps(value, sort_keys=True, ensure_ascii=False) + "\n"
    try:
        temp.write_text(data, encoding="utf-8")
        os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)


@contextmanager
def _lock(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = path.open("a+b")
    locked = False
    try:
        fd.seek(0)
        if not fd.read(1):
            fd.write(b"0"); fd.flush()
        fd.seek(0)
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(fd.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(fd.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        locked = True
    except OSError:
        pass
    try:
        yield locked
    finally:
        fd.close()


def _read(path, default=None):
    try:
        return json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return default


def _unredirected(path, boundary):
    original = Path(path).absolute()
    boundary = Path(boundary).absolute()
    if not original.is_relative_to(boundary):
        raise ValueError("path_outside_scope")
    if not original.resolve().is_relative_to(boundary.resolve()):
        raise ValueError("resolved_path_outside_scope")
    cursor = original
    while True:
        if cursor.is_symlink() or getattr(cursor, "is_junction", lambda: False)():
            raise ValueError("redirected_path")
        if cursor == boundary:
            break
        if cursor.parent == cursor:
            raise ValueError("path_boundary")
        cursor = cursor.parent
    return original


def _scope(descriptor, payload=None, *, home=None, now=None):
    project = descriptor.get("id")
    if not isinstance(project, str) or not PROJECT_RE.fullmatch(project) or project in {"trr", "therealreal"}:
        raise ValueError("project_scope")
    control = Path(descriptor["control_root_ref"]).absolute()
    scope = control / "projects" / project
    _unredirected(scope, control)
    config = _read(scope / "config/frontdoor.json")
    if not isinstance(config, dict) or config.get("schema") != VERSION or config.get("project") != project or config.get("enabled") is not True:
        raise ValueError("frontdoor_not_enabled")
    activation = _stamp(config.get("activated_utc"))
    current = time.time() if now is None else now
    if activation > current + 5:
        raise ValueError("future_activation")
    root = Path(descriptor["root"]).absolute()
    registry_root = Path(descriptor["integration_contract"]["session_registry_root"]).absolute()
    if registry_root not in {control, scope}:
        raise ValueError("registry_scope")
    registry = _unredirected(registry_root / "runtime/remote-control.json", control)
    session = _read(registry, {}).get("sessions", {}).get(project)
    if not isinstance(session, dict) or session.get("connection_status") == "stopped":
        raise ValueError("session_unavailable")
    cid, pid = session.get("conversation_id"), session.get("pid")
    if not isinstance(cid, str) or not re.fullmatch(r"[a-fA-F0-9-]{36}", cid) or type(pid) is not int or pid <= 0:
        raise ValueError("session_identity")
    if payload is not None:
        if payload.get("conversationId") != cid or not any(isinstance(p, str) and _key(p) == _key(root) for p in payload.get("workspacePaths", [])):
            raise ValueError("payload_identity")
    brain = (Path.home() if home is None else Path(home)) / ".gemini/antigravity-cli/brain" / cid
    transcript = brain / ".system_generated/logs/transcript.jsonl"
    if payload is not None:
        got = payload.get("transcriptPath")
        if not isinstance(got, str) or _key(got) not in {_key(transcript), _key(transcript.with_name("transcript_full.jsonl"))}:
            raise ValueError("transcript_identity")
        artifact = payload.get("artifactDirectoryPath")
        if artifact is not None and (not isinstance(artifact, str) or not Path(artifact).resolve().is_relative_to(brain.resolve())):
            raise ValueError("artifact_identity")
        transcript = Path(got).absolute()
    _unredirected(transcript, brain)
    generation = config.get("generation")
    if not isinstance(generation, str) or not re.fullmatch(r"[A-Za-z0-9._-]{1,100}", generation):
        raise ValueError("generation_missing")
    session_key = _digest([project, cid, pid, session.get("started_utc")])
    return {"project": project, "scope": scope, "root": root, "session": session,
            "session_key": session_key, "brain": brain, "transcript": transcript,
            "activation": activation, "generation": generation, "now": current}


def _tail_rows(path):
    with path.open("rb") as f:
        size = f.seek(0, 2)
        offset = max(0, size - MAX_TAIL)
        f.seek(offset)
        data = f.read(MAX_TAIL)
    if offset:
        data = data.split(b"\n", 1)[1] if b"\n" in data else b""
    result = []
    # A partially written final row is not authority; ignore it only when it is
    # the incomplete final line. Malformed interior rows make the read fail.
    for idx, line in enumerate(data.splitlines()):
        if not line.strip():
            continue
        try:
            value = json.loads(line)
        except (ValueError, UnicodeDecodeError):
            if idx == len(data.splitlines()) - 1 and not data.endswith(b"\n"):
                break
            raise ValueError("transcript_malformed")
        if not isinstance(value, dict):
            raise ValueError("transcript_schema")
        result.append(value)
    return result


def latest_human(context, *, require_fresh=False):
    rows = _tail_rows(context["transcript"])
    users = [r for r in rows if r.get("source") == "USER_EXPLICIT" and r.get("type") == "USER_INPUT" and r.get("status") == "DONE"]
    if not users:
        raise ValueError("explicit_human_step_missing")
    row = users[-1]
    step = row.get("step_index")
    if type(step) is not int or step < 0 or _stamp(row.get("created_at")) <= context["activation"]:
        raise ValueError("preactivation_or_invalid_step")
    if row.get("truncated_fields"):
        full = context["transcript"].with_name("transcript_full.jsonl")
        _unredirected(full, context["brain"])
        matches = [r for r in _tail_rows(full) if r.get("step_index") == step and r.get("created_at") == row.get("created_at") and r.get("source") == "USER_EXPLICIT" and r.get("type") == "USER_INPUT" and r.get("status") == "DONE"]
        if len(matches) != 1 or matches[0].get("truncated_fields"):
            raise ValueError("human_step_truncated")
        row = matches[0]
    request = extract_human_request(row.get("content"))
    text = request["text"]
    if not text.strip() or len(text) > MAX_TASK or row.get("media"):
        raise ValueError("human_text_requires_gateway")
    if require_fresh and any(r.get("source") == "MODEL" and type(r.get("step_index")) is int and r["step_index"] > step for r in rows):
        raise ValueError("turn_already_started")
    # Only this explicit row is returned. Model, system and tool-result content
    # cannot become instructions even if they spoof JSON inside their content.
    return {"step_index": step, "created_at": row["created_at"], "text": text,
            "text_sha256": hashlib.sha256(text.encode()).hexdigest(),
            "raw_content_sha256": request["raw_content_sha256"], "envelope": request["envelope"]}


def _durable_web_research_requested(text):
    """Recognize an explicit advisory handoff, never authorize/send it here.

    Conservative false negatives keep the existing dispatcher. Scope, account,
    dossier and send permission are still checked by the separate broker.
    """
    clean = " ".join(text.casefold().translate(str.maketrans("áéíóúüñ", "aeiouun")).split())
    if not re.match(
        r"^(?:(?:ok|okay|por favor|please)[, :]+)?"
        r"(?:(?:quiero|necesito|puedes|podrias|can you|could you|i want you to)\s+(?:que\s+|una?\s+)?)?"
        r"(?:investig\w*|research|consulta\w*|consultes|consultar|ask|pregunta\w*|preguntes|usa|use|utiliza\w*|"
        r"haz(?:me)?\s+(?:una?\s+)?investigacion|realiza\s+(?:una?\s+)?investigacion)\b", clean
    ):
        return False
    # Mentioning/repairing the Bridge is not a request to consult it.
    if not re.search(r"\b(?:con|en|a|al|via|usando|utilizando|usa|use|utiliza|with|using|through|ask)\s+"
                     r"(?:(?:el|the|mi)\s+)?(?:bridge|chatgpt|deepseek)\b", clean):
        return False
    if not re.search(r"\b(?:investig\w*|research|consult\w*|analiz\w*|analy[sz]\w*|compar\w*|evalu\w*|assess\w*|ask|pregunt\w*)\b", clean):
        return False
    urgent = re.sub(r"\b(?:no (?:es |sea )?urgente|no urge|not urgent|not time sensitive|no time sensitive)\b", "", clean)
    if re.search(r"\b(?:urgent\w*|inmediatamente|ahorita|asap|rapido|rapidamente|right now|immediately|en vivo)\b", urgent):
        return False
    # Explicit mixed implementation/execution remains the ordinary task route.
    # Narrow direct negatives are read-only constraints, not mutation requests.
    operations = re.sub(r"\b(?:sin|no|without|do not|don't)\s+(?:modificar|ejecutar|implementar|instalar|desplegar|publicar|cambiar|modify|execute|implement|install|deploy|publish|change)\b", "", clean)
    if re.search(r"\b(?:implement\w*|build\w*|fix\w*|debug\w*|refactor\w*|modific\w*|ejecut\w*|execut\w*|"
                 r"instala\w*|install(?:ing|s)?|desplieg\w*|deploy\w*|publica(?:r|lo|la|los|las|ndo)?|publish\w*|"
                 r"borra\w*|delete\w*|remove\w*|configur\w*|integra\w*|conecta\w*|arregl\w*|corrig\w*|"
                 r"desarroll\w*|constru\w*|cambia\w*|change\w*|edita\w*|edit\w*|crea\w*|create\w*|update\w*|actualiza\w*|"
                 r"compra\w*|paga\w*|purchase\w*|buy|run|launch|restart\w*|reinici\w*|commit|push|merge)\b", operations):
        return False
    return True


def classify(text, infer_mode=None):
    if resource_command(text) is not None:
        return {"kind": "gateway", "reason": "local_resource_menu"}
    if meeting_requested(text) or re.match(r"^\s*meeting mode\b",text,re.I):
        return {"kind": "gateway", "reason": "explicit_live_meeting", "mode": "meeting"}
    if _CANCEL.match(text):
        return {"kind": "cancel", "reason": "human_cancel"}
    if _SENSITIVE.search(text):
        return {"kind": "gateway", "reason": "sensitive_input_requires_gateway"}
    if _MANUAL.search(text):
        return {"kind": "gateway", "reason": "manual_external_or_irreversible_action"}
    if _TRANSCRIPT.search(text):
        return {"kind": "gateway", "reason": "raw_transcript_requires_gateway"}
    # A command naming an existing research UUID is continuation, not new work.
    if re.match(r"^\s*/?(?:bridge-research|web-research(?:\.ps1)?)\s+(?:get|status|collect|archive|commit|confirm-plan)\b", text, re.I):
        return {"kind": "gateway", "reason": "existing_research_continuation"}
    if _durable_web_research_requested(text):
        return {"kind": "delegate", "reason": "jev_managed_web_research", "mode": "plan"}
    mode = infer_mode(text, "auto") if infer_mode is not None else "review"
    if mode in {"browser", "meeting"}:
        return {"kind": "gateway", "reason": "project_browser_or_meeting_route", "mode": mode}
    if re.fullmatch(r"\s*(?:hola|hello|hi|hey|gracias|thanks|thank you|buenos dias|buenas tardes)[!,. \s]*", text, re.I):
        return {"kind": "gateway", "reason": "simple_conversation"}
    return {"kind": "delegate", "reason": "substantial_explicit_human_task", "mode": mode}


def _paths(context, job_id):
    if not JOB_RE.fullmatch(job_id):
        raise ValueError("invalid_job_id")
    folder = context["scope"] / "runtime/frontdoor/jobs"
    _unredirected(folder, context["scope"])
    return folder / (job_id + ".json"), folder / (job_id + ".task.txt"), folder / (job_id + ".lock")


def _job_id(context, human):
    return _digest([context["generation"], context["session_key"], human["step_index"], human["created_at"], human["text_sha256"], human["raw_content_sha256"]])


def _session_lock(context):
    return context["scope"] / "runtime/frontdoor" / ("session-" + context["session_key"] + ".lock")


def _meeting_mode_path(context):
    path = context["scope"] / "runtime/frontdoor" / ("session-" + context["session_key"] + "-" + _digest(context["generation"])[:16] + ".mode.json")
    return _unredirected(path, context["scope"])


def _meeting_identity(context, state):
    return (isinstance(state, dict) and state.get("schema") == VERSION and state.get("project") == context["project"] and state.get("session_key") == context["session_key"] and state.get("generation") == context["generation"] and type(state.get("meeting_active")) is bool and type(state.get("last_human_step")) is int and state["last_human_step"] >= 0 and isinstance(state.get("last_human_sha256"), str) and JOB_RE.fullmatch(state["last_human_sha256"]) is not None)


def is_live_meeting(payload, descriptor, *, home=None, now=None):
    """Read proved own-session mode so native glue can skip slow continuity.

    Only current registered native scope plus explicit-human rows prove mode.
    The query can recover an own-session control without persisting it. It does
    not create state/jobs, call a provider, print, or retrieve durable memory.
    """
    try:
        context = _scope(descriptor, payload, home=home, now=now)
        human = latest_human(context)
        state, _, older = _read_meeting_state(context, human)
        return not older and state["meeting_active"]
    except (OSError, ValueError, TypeError, KeyError):
        return False


def _meeting_state(context, human, previous, rows=()):
    """Pure metadata calculation from already scoped explicit-human evidence."""
    state = dict(previous) if _meeting_identity(context, previous) else None
    if state is None:
        state = {"schema": VERSION, "project": context["project"], "session_key": context["session_key"], "generation": context["generation"], "meeting_active": False}
        # Upgrade recovery is bounded to this registered session's own tail.
        # Never replay work or store background while recovering a mode control.
        for row in rows:
            step = row.get("step_index")
            if (row.get("source") != "USER_EXPLICIT" or row.get("type") != "USER_INPUT" or row.get("status") != "DONE" or row.get("truncated_fields") or row.get("media") or type(step) is not int or step > human["step_index"] or not isinstance(row.get("content"), str)):
                continue
            try:
                if _stamp(row.get("created_at")) <= context["activation"]:
                    continue
            except (TypeError, ValueError):
                continue
            try:
                request = extract_human_request(row["content"])
            except ValueError:
                continue
            control = meeting_control(request["text"])
            if control is not None:
                state.update(meeting_active=control == "start", control_step=step)
    if type(state.get("last_human_step")) is int and human["step_index"] < state["last_human_step"]:
        return state, None, True
    control = meeting_control(human["text"])
    if control is not None:
        state.update(meeting_active=control == "start", control_step=human["step_index"])
    if control is not None or state["meeting_active"]:
        state.update(generation=context["generation"], last_human_step=human["step_index"], last_human_sha256=human["text_sha256"], last_human_raw_content_sha256=human["raw_content_sha256"], updated_utc=datetime.fromtimestamp(context["now"], timezone.utc).isoformat())
    return state, control, False


def _read_meeting_state(context, human):
    previous = _read(_meeting_mode_path(context))
    rows = () if _meeting_identity(context, previous) else _tail_rows(context["transcript"])
    return _meeting_state(context, human, previous, rows)


def _meeting_decision(context, human):
    """Persist only own-session mode metadata; never meeting text or a job."""
    state, control, older = _read_meeting_state(context, human)
    if older:
        return {"kind": "gateway", "reason": "older_human_mode_step"}
    if control is not None or state["meeting_active"]:
        _atomic(_meeting_mode_path(context), state)
    if state["meeting_active"]:
        return {"kind": "gateway", "reason": "own_session_live_meeting", "mode": "meeting"}
    if control == "end" and classify(dispatch_text(human["text"]))["kind"] != "delegate":
        return {"kind": "gateway", "reason": "explicit_meeting_ended"}
    return None


def _cancel_older_prepared(context, human):
    for job_id, job in _active(context):
        if type(job.get("human_step")) is int and job["human_step"] < human["step_index"] and job.get("phase") == "PREPARED":
            meta, task, lock = _paths(context, job_id)
            with _lock(lock) as owned:
                if owned:
                    job.update(phase="CANCELLED", reason="superseded_by_new_explicit_human_turn")
                    _atomic(meta, job); task.unlink(missing_ok=True)


def _job_identity(context, job):
    return (job.get("schema") == VERSION and job.get("project") == context["project"]
            and job.get("session_key") == context["session_key"] and job.get("generation") == context["generation"])


def _command(context, job_id, *, python=None):
    interpreter = str(Path(sys.executable if python is None else python).absolute())
    script = context["scope"] / "chat/session-runtime/project_director_hook.py"
    config = _read(context["scope"] / "config/frontdoor.json", {})
    binding = _read(context["scope"] / "controller-binding.json", {})
    release = Path(binding["release_dir"]).absolute() if isinstance(binding.get("release_dir"), str) else None
    factory_script = release / "project_director_hook.py" if release is not None and release.parent == context["scope"] / "releases" else None
    configured = config.get("native_hook_path")
    if configured is not None:
        candidate = Path(configured).absolute() if isinstance(configured, str) else None
        if candidate is None or candidate not in {script, factory_script}:
            raise ValueError("native_hook_scope")
        script = candidate
    elif factory_script is not None and factory_script.is_file():
        script = factory_script
    _unredirected(script, context["scope"])
    descriptor = context["scope"] / "project-descriptor.json"
    argv = [interpreter, str(script), "--descriptor", str(descriptor), "--event", "execute-job", "--job-id", job_id]
    # CommandLine goes through the native Windows shell. Never interpolate a
    # human task, URL, packet body, provider or configurable command.
    if any(re.search(r'["&|<>%^!\r\n]', a) for a in argv):
        raise ValueError("shell_unsafe_fixed_path")
    return subprocess.list2cmdline(argv)


def _research_gateway_steps(context, descriptor):
    """Current own-session reminder; no rule reload assumption or execution."""
    project = context["project"]
    control = context["scope"].parent.parent
    config = control / "web-chat-bridge" / (project + ".json")
    helper = control / "web-chat-bridge/web-research.ps1"
    namespace = descriptor["integration_contract"]["memory_namespace"]
    message = (
        "An earlier durable-research gateway handoff already exists for this exact human turn. "
        "Do not convert it to a new Jev task, submit a new UUID, send, commit or approve a plan automatically. "
        "Inspect only this project's existing research status/get result and collect an already sent request "
        "by its recorded UUID. Use " + str(helper) + " --config " + str(config) + ". "
        "Project: " + project + "; Work-Memory namespace: " + str(namespace) + ". "
        "If no existing UUID can be established, report that fact and wait for a new explicit human task. "
        "New substantial research requests go through the managed Jev director; this reminder does not "
        "authorize replay of the historical gateway turn."
    )
    return {"injectSteps": [{"ephemeralMessage": message}]}


def resource_command(text):
    match = re.fullmatch(r"\s*/?command(?:\s+(menu|manual|tree|status|list|auto|worker:auto|(?:pool|model|bridge):[A-Za-z0-9_.:/-]{1,160}))?\s*", text)
    return (match.group(1) or 'menu') if match else None


def _resource_menu_steps(context, text):
    """Run the real local UI through the usual native tool permission path."""
    project = context["project"]
    wrapper = context["scope"] / ("work-rpm.ps1" if project == "rpminc" else "work-" + project + ".ps1")
    _unredirected(wrapper, context["scope"])
    action = resource_command(text)
    if action is None:
        raise ValueError("not_an_exact_resource_command")
    argv = ["powershell.exe", "-NoProfile", "-File", str(wrapper), "command", "--project", project, action]
    if any(re.search(r'["&|<>%^!\r\n]', arg) for arg in argv):
        raise ValueError("shell_unsafe_menu_path")
    return {"injectSteps": [
        {"ephemeralMessage": "The user requested the actual local resource selector. The fixed tool opens its window, lists real choices, or applies only the exact explicit option. Show its actual result. Do not invent choices, delegate this command, reinterpret the requested option or invoke the command again. No provider call is needed. This changes future routing constraints only, not this conversation's native gateway model."},
        {"toolCall": {"name": "run_command", "args": {"CommandLine": subprocess.list2cmdline(argv),
            "Cwd": str(context["root"]), "WaitMsBeforeAsync": 1000}}}
    ]}


@_audited_frontdoor("prepare", 2)
def prepare(payload, event, descriptor, *, infer_mode=None, home=None, now=None):
    if event != "pre-invocation" or not isinstance(payload, dict):
        return {}
    try:
        context = _scope(descriptor, payload, home=home, now=now)
        with _lock(_session_lock(context)) as owned:
            if not owned:
                return {"injectSteps": [{"ephemeralMessage": "The resource director is still executing the previous explicit human turn. Do not launch concurrent duplicate work. A new cancellation or scope change must be handled through the current task's actual status; do not claim that running effects were undone."}]}
            return _prepare_locked(payload, event, descriptor, infer_mode=infer_mode, home=home, now=now)
    except (OSError, ValueError, TypeError, KeyError):
        return {}


def _prepare_locked(payload, event, descriptor, *, infer_mode=None, home=None, now=None):
    """Return supported native hook output. No child or provider is launched."""
    if event != "pre-invocation" or not isinstance(payload, dict):
        return {}
    try:
        context = _scope(descriptor, payload, home=home, now=now)
        human = latest_human(context)
        _cancel_older_prepared(context, human)
        menu_requested = classify(human["text"]).get("reason") == "local_resource_menu"
        meeting = None if menu_requested else _meeting_decision(context, human)
        if meeting is not None:
            return {}  # Live fragments never create job, task, or worker state.
        job_id = _job_id(context, human)
        meta, task, lock = _paths(context, job_id)
        with _lock(lock) as owned:
            if not owned:
                return {}  # Concurrent hook/worker owns this exact step.
            job = _read(meta)
            if isinstance(job, dict):
                if not _job_identity(context, job):
                    raise ValueError("job_identity")
                if (job.get("phase") == "GATEWAY" and job.get("reason") == "durable_web_research"
                        and job.get("human_step") == human["step_index"]
                        and job.get("human_sha256") == human["text_sha256"]
                        and classify(dispatch_text(human["text"]), infer_mode).get("reason") == "jev_managed_web_research"):
                    return _research_gateway_steps(context, descriptor)
                # Prepared means a tool was already injected. Do not reinject
                # after ambiguous transport; a model sees the pending job only.
                return {"injectSteps": [{"ephemeralMessage": "A resource-director handoff already exists for this human turn. Do not launch a second worker or repeat effects. Summarize its existing tool result or report the exact pending/blocking state."}]} if job.get("phase") in {"PREPARED", "RUNNING", "UNKNOWN_EFFECT", "PENDING"} else {}
            decision = classify(dispatch_text(human["text"]), infer_mode)
            if decision["kind"] != "delegate":
                if decision["reason"] == "local_resource_menu":
                    latest_human(context, require_fresh=True)
                _atomic(meta, {"schema": VERSION, "project": context["project"], "session_key": context["session_key"], "generation": context["generation"], "human_step": human["step_index"], "human_created_at": human["created_at"], "human_sha256": human["text_sha256"], "phase": "GATEWAY", "reason": decision["reason"], "updated_utc": datetime.fromtimestamp(context["now"], timezone.utc).isoformat()})
                if decision["reason"] == "local_resource_menu":
                    return _resource_menu_steps(context, human["text"])
                if decision["reason"] == "durable_web_research":
                    return _research_gateway_steps(context, descriptor)
                return {}
            latest_human(context, require_fresh=True)
            if type(payload.get("initialNumSteps")) is not int or payload["initialNumSteps"] <= human["step_index"]:
                raise ValueError("turn_position_unproven")
            command = _command(context, job_id)
            task.parent.mkdir(parents=True, exist_ok=True)
            # Task text is ephemeral, own-project only, and never included in
            # metadata/audit. It is deleted on terminal state or uncertain crash.
            with task.open("x", encoding="utf-8", newline="") as f:
                f.write(human["text"])
            job = {"schema": VERSION, "project": context["project"], "session_key": context["session_key"], "generation": context["generation"], "human_step": human["step_index"], "human_created_at": human["created_at"], "human_sha256": human["text_sha256"], "human_raw_content_sha256": human["raw_content_sha256"], "human_envelope": human["envelope"], "phase": "PREPARED", "managed_research": decision.get("reason") == "jev_managed_web_research", "injection_prepared": True, "injection_is_execution_receipt": False, "dispatcher_route": DISPATCHER_ROUTE, "command_sha256": hashlib.sha256(command.encode()).hexdigest(), "updated_utc": datetime.fromtimestamp(context["now"], timezone.utc).isoformat()}
            try:
                _atomic(meta, job)
            except BaseException:
                task.unlink(missing_ok=True)
                raise
            return {"injectSteps": [
                {"ephemeralMessage": "This explicit human task is automatically handed to the resource director. Give an immediate concise acknowledgement; the injected tool also prints acknowledgement before starting. Do not duplicate implementation or browser work. After the existing tool completes, summarize its verified result and real blockers only. Outgoing messages and MFA remain manual."},
                {"toolCall": {"name": "run_command", "args": {"CommandLine": command, "Cwd": str(context["root"]), "WaitMsBeforeAsync": 1000, "BypassSandbox": True}}}
            ]}
    except (OSError, ValueError, TypeError, KeyError):
        return {}  # Missing authority never creates an automatic task.


def _active(context):
    folder = context["scope"] / "runtime/frontdoor/jobs"
    if not folder.exists():
        return []
    jobs = []
    for path in folder.glob("*.json"):
        job = _read(path)
        if isinstance(job, dict) and _job_identity(context, job) and job.get("phase") in {"PREPARED", "RUNNING", "UNKNOWN_EFFECT"}:
            jobs.append((path.stem, job))
    return jobs


def pre_tool(payload, descriptor, *, home=None, now=None):
    """Deny duplicate model mutations while a native injected task owns work.

This function returns no permission grants, no allow decisions and no argument
overwrites. Browser/MFA remain the separately bound existing gateway route.
"""
    try:
        context = _scope(descriptor, payload, home=home, now=now)
        call = payload.get("toolCall", {})
        name, args = call.get("name"), call.get("args", {})
        jobs = _active(context)
        if not jobs or not isinstance(name, str) or not isinstance(args, dict):
            return {}
        # The injected fixed command is allowed to face the normal native
        # permission policy. This hook does not grant or bypass that policy.
        if name == "run_command":
            line = args.get("CommandLine")
            for job_id, job in jobs:
                if isinstance(line, str) and hashlib.sha256(line.encode()).hexdigest() == job.get("command_sha256") and _key(args.get("Cwd", "")) == _key(context["root"]):
                    return {}
        if name in {"command_status", "view_file", "list_dir", "find_by_name", "grep_search"} or name.startswith("browser_"):
            return {}
        if name in {"run_command", "edit_file", "write_to_file", "replace_file_content", "multi_replace_file_content", "delete_file"}:
            return {"decision": "deny", "reason": "An automatic resource-director task already owns this human turn. Do not launch duplicate work or repeat uncertain effects; use its existing result/status. Browser actions retain the separately configured profile."}
        return {}
    except (OSError, ValueError, TypeError, KeyError):
        return {}


def _compact_metrics(metrics):
    safe = {k: metrics[k] for k in ("request_id", "packet_id", "project", "state", "exit_code", "observed_at", "worker_tokens_status", "savings_proven") if k in metrics and isinstance(metrics[k], (str, int, bool, type(None)))}
    phases = metrics.get("phase_times", metrics.get("phase_durations_ms", {}))
    if isinstance(phases, dict):
        safe["phase_times"] = {str(k): v for k, v in phases.items() if re.fullmatch(r"[a-z_]{1,80}", str(k)) and type(v) in (int, float) and 0 <= v < 10000000}
    tokens = metrics.get("worker_tokens")
    safe["worker_tokens"] = {str(k): v for k, v in tokens.items() if re.fullmatch(r"[a-z_]{1,80}", str(k)) and type(v) is int and v >= 0} if isinstance(tokens, dict) else None
    bridge = metrics.get("bridge", {})
    if isinstance(bridge, dict):
        safe["bridge"] = {k: bridge[k] for k in ("status", "reason", "request_id", "selected_advisor", "provider", "actual_web_model", "elapsed_seconds", "cache_hit", "web_quota_remaining", "web_quota_status", "savings_proven") if k in bridge and isinstance(bridge[k], (str, int, float, bool, type(None)))}
        usage = bridge.get("courier_usage")
        if isinstance(usage, dict):
            safe["bridge"]["courier_usage"] = {str(k): v for k, v in usage.items() if re.fullmatch(r"[a-z_]{1,80}", str(k)) and type(v) is int and v >= 0}
    result = metrics.get("result", {})
    if isinstance(result, dict):
        safe["result"] = {k: result[k] for k in ("final_response_sha256", "final_response_chars", "verification_status", "verification_id", "contract_hash") if k in result and isinstance(result[k], (str, int, bool, type(None)))}
        checks = result.get("checks", [])
        if isinstance(checks, list):
            safe["result"]["checks"] = [{"id": str(c.get("id", ""))[:100], "passed": c.get("passed") is True} for c in checks[:100] if isinstance(c, dict)]
    return safe


def _compact_result(completed):
    value = None
    try:
        value = json.loads(completed.stdout or "")
    except (ValueError, TypeError):
        pass
    if isinstance(value, dict):
        # Do not feed packet/context, stderr, raw output or a transcript back to
        # the gateway. Only the worker's redacted final answer and real receipt.
        if value.get("strategy") == "two-stage":
            value = value.get("executor_result", {})
        receipt = value.get("verification", value.get("verification_receipt", {}))
        receipt = receipt if isinstance(receipt, dict) else {}
        safe_receipt = {key: receipt[key] for key in ("status", "passed", "reason", "checks_passed", "checks_failed", "acceptance_contract_hash") if key in receipt and isinstance(receipt[key], (str, int, bool, type(None)))}
        metrics = value.get("metrics", {})
        metrics = metrics if isinstance(metrics, dict) else {}
        selection = metrics.get("execution_resource", metrics.get("resource", value.get("resource_selection", value.get("selected", {}))))
        selection = selection if isinstance(selection, dict) else {}
        selected = {key: str(selection[key])[:200] for key in ("agent", "model", "effort", "pool", "profile", "account_pool_id") if isinstance(selection.get(key), str)}
        phase_times = metrics.get("phase_times", {})
        wall_seconds = phase_times.get("request_wall_seconds") if isinstance(phase_times, dict) else None
        accounted_seconds = phase_times.get("accounted_phase_seconds") if isinstance(phase_times, dict) else None
        explicit_elapsed = value.get("elapsed_ms")
        if type(wall_seconds) in (int, float) and 0 <= wall_seconds < 10000000:
            elapsed, elapsed_basis = 1000 * wall_seconds, "request_wall"
        elif type(accounted_seconds) in (int, float) and 0 <= accounted_seconds < 10000000:
            elapsed, elapsed_basis = 1000 * accounted_seconds, "accounted_partial"
        elif type(explicit_elapsed) in (int, float) and 0 <= explicit_elapsed < 10000000000:
            elapsed, elapsed_basis = explicit_elapsed, "legacy_explicit"
        else:
            elapsed, elapsed_basis = None, "unknown"
        return {"final_text": str(value.get("final_text", ""))[:MAX_RESULT],
                "state": value.get("state", "UNKNOWN_EFFECT"), "exit_code": completed.returncode,
                "packet_id": value.get("packet_id"), "result_dir": value.get("result_dir"), "verification": safe_receipt,
                "resource_selection": selected, "elapsed_ms": elapsed, "elapsed_basis": elapsed_basis,
                "metrics": _compact_metrics(metrics),
                "response_is_verified": str(value.get("state")) == "VERIFIED"}
    return {"final_text": "", "state": "FAILED" if completed.returncode else "NEEDS_REVIEW",
            "exit_code": completed.returncode, "reason": "director_output_requires_inspection", "response_is_verified": False}


def _execution_preflight(context, job_id):
    """Read-only stale-command gate before any private runtime write/lock."""
    meta, _, _ = _paths(context, job_id)
    job = _read(meta)
    if not isinstance(job, dict) or not _job_identity(context, job):
        raise ValueError("job_identity")
    if job.get("dispatcher_route") != DISPATCHER_ROUTE:
        return {"phase": "BLOCKED", "replayed": False, "reason": "legacy_prepared_transport_requires_new_user_task"}
    if job.get("command_sha256") != hashlib.sha256(_command(context, job_id).encode()).hexdigest():
        return {"phase": "BLOCKED", "replayed": False, "reason": "fixed_dispatcher_command_sha256_mismatch"}
    if job.get("phase") not in {"PREPARED", "RUNNING"}:
        return {"phase": job.get("phase"), "replayed": False, "reason": job.get("reason", "already_consumed")}
    if not isinstance(job.get("human_raw_content_sha256"), str) or not JOB_RE.fullmatch(job["human_raw_content_sha256"]):
        return {"phase": "BLOCKED", "replayed": False, "reason": "native_user_envelope_receipt_requires_new_user_task"}
    human = latest_human(context)
    if (_job_id(context, human) != job_id or human["text_sha256"] != job.get("human_sha256") or human["raw_content_sha256"] != job.get("human_raw_content_sha256")):
        return {"phase": "BLOCKED", "replayed": False, "reason": "obsolete_prepared_task_requires_new_user_turn"}
    return None


@_audited_frontdoor("execute_job", 0, 1)
def execute_job(descriptor, job_id, *, home=None, now=None, runner=None, emit=None):
    context = _scope(descriptor, home=home, now=now)
    blocked = _execution_preflight(context, job_id)
    if blocked is not None:
        return blocked
    with _lock(_session_lock(context)) as owned:
        if not owned:
            return {"phase": "PENDING", "reason": "own_session_task_in_flight", "replayed": False}
        return _execute_locked(descriptor, job_id, home=home, now=now, runner=runner, emit=emit)


def _execute_locked(descriptor, job_id, *, home=None, now=None, runner=None, emit=None):
    """Execute at most once, under an OS lock held across the child lifetime."""
    emit = print if emit is None else emit
    context = _scope(descriptor, home=home, now=now)
    meta, task, lock = _paths(context, job_id)
    with _lock(lock) as owned:
        if not owned:
            return {"phase": "PENDING", "reason": "same_step_execution_in_flight", "replayed": False}
        job = _read(meta)
        if not isinstance(job, dict) or not _job_identity(context, job):
            raise ValueError("job_identity")
        if job.get("phase") != "PREPARED":
            if job.get("phase") == "RUNNING":
                # Acquiring this lock proves the original worker is no longer
                # holding it, but does not prove it made no external effects.
                job.update(phase="UNKNOWN_EFFECT", reason="previous_worker_ended_without_receipt")
                _atomic(meta, job)
                task.unlink(missing_ok=True)
            return {"phase": job.get("phase"), "replayed": False, "reason": job.get("reason", "already_consumed")}
        if job.get("dispatcher_route") != DISPATCHER_ROUTE:
            # A previous sandboxed preparation is not a new host execution
            # authorization. Keep it unchanged and do not replay its task.
            return {"phase": "BLOCKED", "replayed": False,
                    "reason": "legacy_prepared_transport_requires_new_user_task"}
        if job.get("command_sha256") != hashlib.sha256(_command(context, job_id).encode()).hexdigest():
            return {"phase": "BLOCKED", "replayed": False,
                    "reason": "fixed_dispatcher_command_sha256_mismatch"}
        human = latest_human(context)
        if (_job_id(context, human) != job_id or human["text_sha256"] != job.get("human_sha256") or human["raw_content_sha256"] != job.get("human_raw_content_sha256") or not task.is_file() or hashlib.sha256(task.read_bytes()).hexdigest() != human["text_sha256"]):
            job.update(phase="CANCELLED", reason="new_human_turn_or_task_changed")
            _atomic(meta, job); task.unlink(missing_ok=True)
            return {"phase": "CANCELLED", "replayed": False}
        meeting_state, _, older = _read_meeting_state(context, human)
        if not older and meeting_state["meeting_active"]:
            # A late model-issued directive cannot dispatch a live fragment.
            # Identity, route and current human hashes were proven above;
            # this cancellation affects only that own PREPARED job.
            job.update(phase="CANCELLED", reason="own_session_live_meeting")
            _atomic(meta, job); task.unlink(missing_ok=True)
            return {"phase": "CANCELLED", "replayed": False,
                    "reason": "own_session_live_meeting"}
        wrapper = context["scope"] / ("work-rpm.ps1" if context["project"] == "rpminc" else "work-" + context["project"] + ".ps1")
        argv = ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(wrapper), "--json", "delegate", "--project", context["project"], "--task-file", str(task), "--request-id", job_id, "--mode", "plan" if job.get("managed_research") is True else "auto", "--complexity", "auto", "--strategy", "auto", "--timeout-seconds", "1200"]
        job.update(phase="RUNNING", started_utc=datetime.now(timezone.utc).isoformat(), worker_pid=os.getpid())
        _atomic(meta, job)
        emit("OK, working on it.\n", flush=True)
        env = os.environ.copy()
        env["AI_CONTROL_FRONTDOOR_JOB"] = job_id
        env["AI_CONTROL_FRONTDOOR_PROJECT"] = context["project"]
        # No browser capability/authentication overrides and no provider choice.
        try:
            completed = (runner or _run_visible)(argv, cwd=context["root"], env=env, stdin=subprocess.DEVNULL,
                                                   capture_output=True, text=True, timeout=1250)
            result = _compact_result(completed)
            phase = ("PENDING" if result["state"] == "PENDING_RESEARCH" else
                     "UNKNOWN_EFFECT" if result["state"] in {"UNKNOWN_EFFECT", "RUNNING"} else
                     "COMPLETED" if completed.returncode == 0 else "FAILED")
            job.update(phase=phase, result_state=result["state"], exit_code=completed.returncode,
                       result_dir=result.get("result_dir"), response_is_verified=result["response_is_verified"],
                       packet_id=result.get("packet_id"), resource_selection=result.get("resource_selection", {}), elapsed_ms=result.get("elapsed_ms"), elapsed_basis=result.get("elapsed_basis", "unknown"), verification=result.get("verification", {}), metrics=result.get("metrics", {}),
                       finished_utc=datetime.now(timezone.utc).isoformat())
            _atomic(meta, job)
            return {"job_id": job_id, "phase": phase, "replayed": False, **result}
        except BaseException:
            job.update(phase="UNKNOWN_EFFECT", reason="worker_interrupted_or_transport_uncertain", finished_utc=datetime.now(timezone.utc).isoformat())
            _atomic(meta, job)
            raise
        finally:
            task.unlink(missing_ok=True)


def status(descriptor):
    """Metadata-only adoption coverage, never proof that the live hook loaded."""
    scope = Path(descriptor["control_root_ref"]) / "projects" / descriptor["id"]
    config = _read(scope / "config/frontdoor.json", {})
    result = {"configured": config.get("enabled") is True, "transport": "native_preinvocation_model_mediated_fixed_command", "dispatcher_route": DISPATCHER_ROUTE, "automatic_interception_is_execution_receipt": False}
    counts = {}
    for path in (scope / "runtime/frontdoor/jobs").glob("*.json"):
        job = _read(path, {})
        if job.get("project") == descriptor["id"] and job.get("generation") == config.get("generation"):
            key = str(job.get("phase", "UNKNOWN"))
            counts[key] = counts.get(key, 0) + 1
    result["observed_jobs"] = counts
    return result


def _run_visible(argv, *, cwd, env, stdin, capture_output, text, timeout):
    import tempfile,threading
    with tempfile.TemporaryFile() as output:
        child_env=dict(env or os.environ, PYTHONUTF8='1', PYTHONIOENCODING='utf-8')
        child=subprocess.Popen(argv,cwd=cwd,env=child_env,stdin=stdin,stdout=output,stderr=subprocess.PIPE)
        chunks=[]
        def drain():
            for raw in iter(child.stderr.readline,b''):
                line=raw.decode('utf-8',errors='replace');chunks.append(line)
                print(line,end='',file=sys.stderr,flush=True)
        reader=threading.Thread(target=drain,daemon=True);reader.start()
        try: child.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            child.kill();child.wait();raise
        finally: reader.join(timeout=3)
        output.seek(0);stdout=output.read().decode('utf-8',errors='replace')
        return subprocess.CompletedProcess(argv,child.returncode,stdout,''.join(chunks)[-65536:])
