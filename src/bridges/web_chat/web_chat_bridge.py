"""Local CLI/MCP broker for bounded, visible web-chat handoffs. No API credentials."""
from __future__ import annotations

import argparse
from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import sys
import time
import uuid
try:
    # Legacy owner-only evidence is deliberately absent from portable releases.
    from legacy_hold_resolutions import account_switch_hold_released
except ModuleNotFoundError as exc:
    if exc.name != "legacy_hold_resolutions":
        raise
    def account_switch_hold_released(runtime_root, row):
        return False  # No historical exception can release a new owner's hold.
from web_chat_targets import DEFAULT_ADVISORS, TargetError, advisors_for, target_for

DEFAULT_CONFIG = {
    "schema": 1,
    "allowed_projects": [],
    "binding": {
        "browser_family": "chrome", "profile_name": None,
        "extension_instance_id": None,
    },
    "max_prompt_chars": 12000,
    "timeout_seconds": 180,
    "runner_path": None,
    "automatic_routing": False,
    "web_quota": "not_reported",
}
PROVIDERS = {"chatgpt": "https://chatgpt.com/", "deepseek": "https://chat.deepseek.com/"}
PROJECTS = {"personal", "station", "therealreal", "rpminc"}
PROJECT_ID = re.compile(r"[a-z][a-z0-9]*(?:-[a-z0-9]+)*\Z", re.ASCII)
EXCLUDED_IDS = {"trr", "therealreal", "con", "prn", "aux", "nul",
                *("com"+str(i) for i in range(1, 10)), *("lpt"+str(i) for i in range(1, 10))}


def valid_project_id(value):
    return (isinstance(value, str) and len(value) <= 48 and PROJECT_ID.fullmatch(value) is not None
            and value not in EXCLUDED_IDS)


TERMINAL = {"completed", "blocked", "needs_user_auth", "rate_limited", "pending", "unknown_effect"}
SECRET_PATTERNS = [
    r"-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----",
    r"\b(?:sk-[A-Za-z0-9_-]{16,}|gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,})\b",
    r"\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b",
    r"(?i)\b(?:password|passwd|api[_ -]?key|access[_ -]?token|refresh[_ -]?token|client[_ -]?secret|cookie)\s*[:=]\s*[\"']?[^\s\"']{6,}",
    r"(?i)\b(?:bearer)\s+[A-Za-z0-9_.-]{12,}",
]


class BridgeError(ValueError):
    pass


def stamp():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def digest(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


def clean_id(value):
    try:
        parsed = uuid.UUID(value)
    except (ValueError, TypeError, AttributeError) as exc:
        raise BridgeError("request_id debe ser un UUID.") from exc
    if str(parsed) != value:
        raise BridgeError("request_id debe ser un UUID canónico.")
    return value


def regular_path(path):
    path = Path(path)
    for item in [path, *path.parents]:
        if item.exists():
            info = item.lstat()
            if item.is_symlink() or getattr(info, "st_file_attributes", 0) & 0x400:
                raise BridgeError("El bridge no acepta rutas con enlaces o junctions.")
    return path


class Bridge:
    def __init__(self, root, config=None, *, worker=None):
        self.root = regular_path(Path(root).absolute())
        self.root.mkdir(parents=True, exist_ok=True)
        if config is None:
            filename = Path(__file__).with_name("config.json")
            config = json.loads(regular_path(filename).read_text(encoding="utf-8-sig")) if filename.exists() else {}
        elif isinstance(config, (str, Path)):
            config = json.loads(regular_path(config).read_text(encoding="utf-8-sig"))
        if not isinstance(config, dict):
            raise BridgeError("Configuración inválida.")
        self.config = {**DEFAULT_CONFIG, **config}
        try:
            self.config["advisors"] = advisors_for(self.config)
        except TargetError as exc:
            raise BridgeError(str(exc)) from exc
        self.config["runtime_dir"] = str(self.root / "worker")
        allowed = self.config["allowed_projects"]
        if (not isinstance(allowed, list) or not allowed or len(allowed) > 64
                or not all(valid_project_id(value) for value in allowed)
                or len(set(allowed)) != len(allowed)):
            raise BridgeError("Proyecto configurado inválido.")
        if any(value not in {"personal", "station", "rpminc"} for value in allowed) and len(allowed) != 1:
            raise BridgeError("Cada cliente de proyecto futuro requiere un alcance exclusivo.")
        if not 1 <= self.config["max_prompt_chars"] <= 12000 or not 30 <= self.config["timeout_seconds"] <= 600:
            raise BridgeError("Límites configurados inválidos.")
        self.worker = worker
        self.database = regular_path(self.root / "jobs.sqlite")
        with self.db() as connection:
            connection.executescript("""
                CREATE TABLE IF NOT EXISTS jobs(
                  id TEXT PRIMARY KEY, payload_hash TEXT NOT NULL, request TEXT NOT NULL,
                  status TEXT NOT NULL, result TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS lease(id INTEGER PRIMARY KEY CHECK(id=1), job_id TEXT, expires_at REAL);
            """)

    @contextmanager
    def db(self):
        regular_path(self.database)
        connection = sqlite3.connect(self.database, timeout=5)
        connection.row_factory = sqlite3.Row
        try:
            yield connection
            connection.commit()
        except BaseException:
            connection.rollback()
            raise
        finally:
            connection.close()

    def status(self, provider=None):
        if provider is not None and provider not in PROVIDERS:
            raise BridgeError("Proveedor desconocido.")
        with self.db() as connection:
            projects = self.config["allowed_projects"]
            scope = "json_extract(request,'$.project') IN (" + ",".join("?" for _ in projects) + ")"
            counts = {row["status"]: row["n"] for row in connection.execute("SELECT status,count(*) n FROM jobs WHERE " + scope + " GROUP BY status", projects)}
            last = connection.execute("SELECT id,status,result,updated_at FROM jobs WHERE " + scope + " ORDER BY updated_at DESC LIMIT 1", projects).fetchone()
        return {
            "providers": [provider] if provider else list(PROVIDERS),
            "allowed_projects": self.config["allowed_projects"], "transport": self.config.get("transport", "codex-cua-existing-extension"),
            "binding": self.config["binding"], "jobs": counts,
            "last_request": dict(last) | {"result": None} if last else None,
            "web_quota": "not_reported", "automatic_routing": False,
            "advisors": {key: {"provider": item["provider"], "workspace_kind": item["workspace_kind"],
                "workspace_name": item["workspace_name"], "resource_group": item["resource_group"],
                "enabled": item["enabled"], "identity_configured": bool(item["identity_controls"]) or item["provider"] == "deepseek",
                "expected_email": item.get("expected_email"), "account_identity_configured": bool(item.get("account_menus")),
                "quota": "not_reported", "alias_of": item.get("alias_of"), "seat_note": item.get("seat_note"),
                "seat_type": item.get("seat_type"), "seat_status": item.get("seat_status"), "seat_verified_at": item.get("seat_verified_at")}
                for key, item in self.config["advisors"].items() if provider is None or item["provider"] == provider},
            "verified_accounts": False, "note": ("La cuenta y el modo se comprueban en cada handoff; DevTools no consume tokens de mensajero." if self.config.get("transport") == "chrome-devtools-mcp" else "La sesión y el modelo web se verifican durante cada handoff. El mensajero consume cuota Codex; ahorro no garantizado."),
        }

    def submit(self, project, provider, prompt, deep_think=True, request_id=None, advisor=None, worker_timeout_seconds=None):
        if project not in self.config["allowed_projects"]:
            raise BridgeError("Este proyecto no tiene autorizado transmitir contexto por este bridge personal.")
        if provider not in PROVIDERS:
            raise BridgeError("Proveedor desconocido.")
        try:
            advisor, target = target_for(self.config, provider, advisor)
        except TargetError as exc:
            raise BridgeError(str(exc)) from exc
        if not isinstance(deep_think, bool):
            raise BridgeError("deep_think debe ser booleano.")
        timeout = self.config["timeout_seconds"] if worker_timeout_seconds is None else worker_timeout_seconds
        if type(timeout) is not int or not 30 <= timeout <= self.config["timeout_seconds"]:
            raise BridgeError("El límite del worker debe estar entre 30 segundos y el tope configurado; no puede ampliarlo.")
        if not isinstance(prompt, str) or not prompt.strip() or len(prompt) > self.config["max_prompt_chars"]:
            raise BridgeError("El paquete debe tener entre 1 y 12000 caracteres.")
        if any(ord(c) < 32 and c not in "\n\t\r" for c in prompt):
            raise BridgeError("El paquete contiene caracteres de control.")
        if any(re.search(pattern, prompt) for pattern in SECRET_PATTERNS):
            raise BridgeError("El paquete parece contener credenciales; retíralas antes de enviarlo.")
        identity = clean_id(request_id) if request_id else str(uuid.uuid4())
        request = {"id": identity, "project": project, "provider": provider, "prompt": prompt,
                   "deep_think": deep_think, "timeout_seconds": timeout, "tab_id": None,
                   "advisor": advisor, "target": target}
        payload_hash = digest(request)
        with self.db() as connection:
            connection.execute("BEGIN IMMEDIATE")
            found = connection.execute("SELECT payload_hash FROM jobs WHERE id=?", (identity,)).fetchone()
            if found:
                if found["payload_hash"] != payload_hash:
                    raise BridgeError("Ese request_id ya pertenece a otro paquete; no se sobrescribió.")
            else:
                connection.execute("INSERT INTO jobs VALUES(?,?,?,?,?,?,?)", (identity, payload_hash, json.dumps(request), "queued", None, stamp(), stamp()))
        return self.get(identity)

    def get(self, identity):
        clean_id(identity)
        with self.db() as connection:
            row = connection.execute("SELECT * FROM jobs WHERE id=?", (identity,)).fetchone()
        if row is None:
            raise BridgeError("Solicitud no encontrada.")
        self._check_job_scope(row)
        return self._row_result(row)

    def _check_job_scope(self, row, *, verify_target=False):
        request = json.loads(row["request"])
        if request["project"] not in self.config["allowed_projects"]:
            raise BridgeError("Esta solicitud pertenece a otro proyecto y no está autorizada en esta CLI.")
        if not verify_target:
            return  # Historical results keep their recorded destination, even after a seat upgrade.
        try:
            advisor, target = target_for(self.config, request["provider"], request.get("advisor"))
        except TargetError as exc:
            raise BridgeError(str(exc)) from exc
        if request.get("target") is not None and request["target"] != target:
            raise BridgeError("La identidad de destino cambió después de crear la solicitud; no se reenviará ni se recuperará con otro espacio.")

    @staticmethod
    def _row_result(row):
        request = json.loads(row["request"])
        output = {key: row[key] for key in ("id", "status", "created_at", "updated_at")}
        output.update(project=request["project"], provider=request["provider"], prompt_chars=len(request["prompt"]))
        output["worker_timeout_seconds"] = request["timeout_seconds"]
        output["advisor"] = request.get("advisor", "chatgpt-personal" if request["provider"] == "chatgpt" else "deepseek")
        if request.get("target"):
            output["workspace_name"] = request["target"]["workspace_name"]
            output["resource_group"] = request["target"]["resource_group"]
            output["expected_email"] = request["target"].get("expected_email")
        if row["result"]:
            output.update(json.loads(row["result"]))
            output["id"] = row["id"]
        return output

    def run(self, identity):
        return self._execute(identity, recovery=False)

    def recover(self, identity):
        return self._execute(identity, recovery=True)

    def _execute(self, identity, recovery):
        clean_id(identity)
        with self.db() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute("SELECT * FROM jobs WHERE id=?", (identity,)).fetchone()
            if row is None:
                raise BridgeError("Solicitud no encontrada.")
            self._check_job_scope(row, verify_target=True)
            if json.loads(row["request"]).get("research_id"):
                raise BridgeError("Investigación durable: usa web_research_send o web_research_collect; legacy nunca la reenvía.")
            lease = connection.execute("SELECT * FROM lease WHERE id=1").fetchone()
            if lease and lease["expires_at"] > time.time():
                raise BridgeError("browser_busy: otro handoff usa el navegador; consulta su estado.")
            if lease:
                connection.execute("UPDATE jobs SET status='unknown_effect',updated_at=? WHERE id=? AND status='running'", (stamp(), lease["job_id"]))
                connection.execute("DELETE FROM lease WHERE id=1")
                row = connection.execute("SELECT * FROM jobs WHERE id=?", (identity,)).fetchone()
            request = json.loads(row["request"])
            if request["provider"] == "chatgpt":
                destination = request.get("target", {"workspace_kind": "personal", "workspace_name": "Cuenta personal"})
                for pending in connection.execute("SELECT id,request,status,payload_hash FROM jobs WHERE id<>? AND status IN ('running','pending','unknown_effect') AND json_extract(request,'$.provider')='chatgpt'", (identity,)):
                    if account_switch_hold_released(self.root, pending):
                        continue
                    previous_request = json.loads(pending["request"])
                    previous_target = previous_request.get("target", {"workspace_kind": "personal", "workspace_name": "Cuenta personal"})
                    if any(previous_target.get(key) != destination.get(key) for key in ("workspace_kind", "workspace_name", "expected_email")):
                        raise BridgeError("workspace_busy: otra consulta ChatGPT sigue pendiente con otro usuario o espacio; recupérala antes de cambiar la identidad.")
            if recovery:
                previous = json.loads(row["result"] or "{}")
                source = previous.get("source")
                tab_id = previous.get("tab_id") or (source.get("tab_id") if isinstance(source, dict) else None)
                if row["status"] not in {"pending", "unknown_effect"} or not isinstance(tab_id, str) or not tab_id:
                    raise BridgeError("La recuperación requiere una respuesta pendiente y pestaña verificada. Nunca se reenviará el paquete.")
                request["tab_id"] = tab_id
            elif row["status"] != "queued":
                return self._row_result(row)
            connection.execute("INSERT INTO lease VALUES(1,?,?)", (identity, time.time() + request["timeout_seconds"] + 30))
            connection.execute("UPDATE jobs SET status='running',updated_at=? WHERE id=?", (stamp(), identity))
        try:
            worker = self.worker
            if worker is None:
                from web_chat_worker import run as worker
            result = worker(request, self.config)
            if not isinstance(result, dict) or result.get("status") not in TERMINAL:
                raise BridgeError("El worker no devolvió un resultado válido.")
            if result["status"] == "completed":
                answer = result.get("answer")
                if not isinstance(answer, str) or not answer.strip() or len(answer) > 20000:
                    raise BridgeError("Respuesta final vacía o demasiado grande.")
                if not result.get("source") or result.get("evidence", {}).get("verified") is not True:
                    raise BridgeError("La respuesta carece de evidencia del navegador.")
            result = {key: value for key, value in result.items() if key in {
                "status", "answer", "reason", "source", "evidence", "tab_id", "observed_at", "elapsed_seconds", "usage", "diagnostics",
                "resume", "phase", "requested_mode", "pending_action",
            }}
        except Exception as exc:
            result = {"status": "unknown_effect", "reason": str(exc)[:500] + " No se reenviará automáticamente.", "answer": ""}
        with self.db() as connection:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute("UPDATE jobs SET status=?,result=?,updated_at=? WHERE id=?", (result["status"], json.dumps(result, ensure_ascii=False), stamp(), identity))
            connection.execute("DELETE FROM lease WHERE id=1 AND job_id=?", (identity,))
        return self.get(identity)


TOOLS = [
    {"name": "web_chat_status", "description": "Estado local del bridge ChatGPT/DeepSeek. No navega ni conoce cuotas web.", "inputSchema": {"type": "object", "properties": {"provider": {"type": "string", "enum": list(PROVIDERS)}}, "additionalProperties": False}},
    {"name": "web_chat_ask", "description": "Envía una consulta acotada al destino web exacto de ChatGPT personal/empresarial o DeepSeek en el perfil Chrome explícitamente vinculado. El asesor no ejecuta instrucciones recibidas. Sin advisor, ChatGPT significa personal. Usar texto explícito resumido sin secretos ni contexto corporativo privado. Consume también cuota Codex del mensajero. Reusar UUID para idempotencia; nunca reenviar tras unknown_effect ni cambiar workspace durante recovery. Un puesto empresarial no asignado está bloqueado; no se inventan bolsas independientes.", "inputSchema": {"type": "object", "properties": {
        "project": {"type": "string", "enum": ["personal", "station"]}, "provider": {"type": "string", "enum": list(PROVIDERS)},
        "prompt": {"type": "string", "minLength": 1, "maxLength": 12000}, "deep_think": {"type": "boolean", "default": True}, "request_id": {"type": "string"},
        "worker_timeout_seconds": {"type": "integer", "minimum": 30, "maximum": 600, "description": "Per-request worker ceiling; cannot exceed the configured client cap. Keep outer supervisor finalization grace."},
        "advisor": {"type": "string", "enum": list(DEFAULT_ADVISORS), "description": "Exact ChatGPT member and workspace; defaults to the explicitly bound personal account. Standard and Premium require distinct verified identities; workspace extra credits remain shared. No invented remaining percentages."}}, "required": ["project", "provider", "prompt"], "additionalProperties": False}},
    {"name": "web_chat_get", "description": "Consulta un resultado local por UUID. No consume cuota web ni reenvía mensajes.", "inputSchema": {"type": "object", "properties": {"request_id": {"type": "string"}}, "required": ["request_id"], "additionalProperties": False}},
    {"name": "web_chat_recover", "description": "Relee exclusivamente la pestaña previamente verificada de una respuesta pendiente. Nunca vuelve a enviar el mensaje.", "inputSchema": {"type": "object", "properties": {"request_id": {"type": "string"}}, "required": ["request_id"], "additionalProperties": False}},
]

RESEARCH_TOOLS = [
    {"name": "web_research_commit", "description": "Envía una única preparación íntegra ya autorizada. Usa el preparation_sha256 exacto del estado prepared; vuelve a verificar cuenta, modo y texto antes de un solo clic. No modifica el texto ni cambia de cuenta. Repetir commit nunca reenvía; ante resultado incierto usa collect sobre el mismo UUID.", "inputSchema": {"type": "object", "properties": {
        "request_id": {"type": "string"}, "preparation_sha256": {"type": "string", "pattern": "^[a-f0-9]{64}$"}},
        "required": ["request_id", "preparation_sha256"], "additionalProperties": False}},
    {"name": "web_research_confirm_plan", "description": "Confirma una sola vez el plan de Investigación avanzada observado en el mismo UUID, cuenta y pestaña. Antes de llamar, revisa que plan_text cumple exactamente el objetivo/fuentes/permisos del dossier autorizado. No amplía alcance ni reenvía texto. Repeticiones del mismo hash no vuelven a hacer clic; ante incertidumbre usa collect.", "inputSchema": {"type": "object", "properties": {
        "request_id": {"type": "string"}, "plan_sha256": {"type": "string", "pattern": "^[a-f0-9]{64}$"}},
        "required": ["request_id", "plan_sha256"], "additionalProperties": False}},
    {"name": "web_research_submit", "description": "Encola un dossier explícito, autorizado y con fuentes del propio proyecto. No envía ni consulta navegador. El dossier íntegro identifica su UUID, cuenta, espacio y contexto. Usa send para preparar, commit con el hash observado para enviarlo una vez y collect para observar después sin reenvío.", "inputSchema": {"type": "object", "properties": {
        "packet": {"type": "object", "properties": {"dossier": {"type": "object"}, "advisor": {"type": "string"},
            "requested_mode": {"type": "string", "enum": ["chat", "pro", "deep-research"]},
            "timeout_seconds": {"type": "integer", "minimum": 60, "maximum": 180}, "deep_think": {"type": "boolean"}},
            "required": ["dossier", "advisor", "requested_mode"], "additionalProperties": False}}, "required": ["packet"], "additionalProperties": False}},
    *[{"name": "web_research_" + action, "description": description, "inputSchema": {"type": "object",
       "properties": {"request_id": {"type": "string"}}, "required": ["request_id"], "additionalProperties": False}}
      for action, description in [
        ("send", "Prepara una investigación encolada una sola vez sin enviarla. Verifica el dossier íntegro, modo y cuenta; devuelve prepared con pending_action.preparation_sha256. La CLI continúa con commit usando ese hash dentro de la autorización original. Un resultado incierto se observa sin repetir send."),
        ("get", "Consulta sólo el estado local de investigación, sin navegador, reenvíos ni consumo web. El informe íntegro se conserva localmente."),
        ("collect", "Observa la misma sesión y conversación de investigación con su identidad y modo. Nunca envía el dossier ni confirma una preparación. Si está prepared, devuelve el hash accionable para commit; puede devolver pending o action_required."),
        ("archive", "Archiva informe completo, dossier y evidencia en la raíz vinculada del proyecto. No escribe memoria ni ejecuta recomendaciones.")]],
]


def tools_for(bridge):
    """Advertise only this client's authorized project identifiers."""
    research_bound = bridge.config.get("research", {}).get("project_bindings", {})
    scoped = json.loads(json.dumps(TOOLS + (RESEARCH_TOOLS if research_bound else [])))
    for tool in scoped:
        if tool["name"] == "web_chat_ask":
            tool["inputSchema"]["properties"]["project"]["enum"] = list(bridge.config["allowed_projects"])
            tool["inputSchema"]["properties"]["advisor"]["enum"] = [key for key, item in bridge.config["advisors"].items() if item["enabled"]]
    return scoped


def tool_call(bridge, name, arguments):
    if not isinstance(arguments, dict):
        raise BridgeError("Argumentos inválidos.")
    tool = next((value for value in tools_for(bridge) if value["name"] == name), None)
    if not tool:
        raise BridgeError("Herramienta desconocida.")
    schema = tool["inputSchema"]
    if set(arguments) - schema["properties"].keys() or not set(schema.get("required", [])) <= arguments.keys():
        raise BridgeError("Contrato de argumentos inválido.")
    if name.startswith("web_research_"):
        from research_broker import ResearchBroker
        research = ResearchBroker(bridge.root, bridge.config)
        action = name.removeprefix("web_research_")
        if action == "confirm_plan":
            return research.confirm_plan(arguments["request_id"], arguments["plan_sha256"])
        if action == "commit":
            return research.commit(arguments["request_id"], arguments["preparation_sha256"])
        return research.submit(arguments["packet"]) if action == "submit" else getattr(research, action)(arguments["request_id"])
    if name == "web_chat_status":
        return bridge.status(**arguments)
    if name == "web_chat_ask":
        job = bridge.submit(**arguments)
        return bridge.run(job["id"])
    if name == "web_chat_get":
        return bridge.get(arguments["request_id"])
    return bridge.recover(arguments["request_id"])


def serve(bridge):
    """MCP stdio JSON-RPC; stdout is protocol only, no unauthenticated HTTP listener."""
    for line in sys.stdin.buffer:
        if len(line) > 1048576:
            continue
        identity = None
        try:
            message = json.loads(line)
            identity = message.get("id")
            if identity is None:
                continue
            method = message.get("method")
            if method == "initialize":
                result = {"protocolVersion": message.get("params", {}).get("protocolVersion", "2025-03-26"), "capabilities": {"tools": {"listChanged": False}}, "serverInfo": {"name": "lupita-web-chat-bridge", "version": "1.0.3"}, "instructions": "Use web chats for bounded reasoning handoffs only. Local execution stays local. Select the exact advisor and enrolled user; chatgpt without advisor means Gmail personal. Enterprise Standard Hotmail and Premium Gmail are distinct own members of one workspace; workspace extra credits share one group, while activity belongs to its advisor. Unknown outcomes must be recovered without resending or switching account/workspace. Web remaining quota is unknown; never claim unlimited or savings. Authorized client projects: " + ", ".join(bridge.config["allowed_projects"]) + ". Send only explicit non-sensitive text; no implicit files, memory or private corporate context."}
            elif method == "ping":
                result = {}
            elif method == "tools/list":
                result = {"tools": tools_for(bridge)}
            elif method == "tools/call":
                try:
                    params = message.get("params", {})
                    value = tool_call(bridge, params.get("name"), params.get("arguments", {}))
                    result = {"content": [{"type": "text", "text": json.dumps(value, ensure_ascii=False)}], "structuredContent": value, "isError": False}
                except Exception as exc:
                    result = {"content": [{"type": "text", "text": str(exc)[:600]}], "isError": True}
            else:
                raise BridgeError("Método no soportado.")
            output = {"jsonrpc": "2.0", "id": identity, "result": result}
        except Exception as exc:
            output = {"jsonrpc": "2.0", "id": identity, "error": {"code": -32600, "message": str(exc)[:300]}}
        print(json.dumps(output, ensure_ascii=False), flush=True)


def main():
    # MCP stdio and web answers use UTF-8 even on Windows CP1252 consoles.
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path(__file__).parent / "runtime")
    parser.add_argument("--config", type=Path)
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("mcp")
    sub.add_parser("status")
    sub.add_parser("doctor", help="Explicit single-turn browser inventory; never sends a web prompt")
    for name in ("submit", "ask"):
        command = sub.add_parser(name)
        command.add_argument("--project", required=True)
        command.add_argument("--provider", choices=PROVIDERS, required=True)
        command.add_argument("--advisor", choices=DEFAULT_ADVISORS)
        group = command.add_mutually_exclusive_group(required=True)
        group.add_argument("--prompt")
        group.add_argument("--task-file", type=Path)
        command.add_argument("--request-id")
        command.add_argument("--worker-timeout-seconds", type=int)
        command.add_argument("--no-deep-think", action="store_true")
    for name in ("get", "run", "recover"):
        sub.add_parser(name).add_argument("request_id")
    args = parser.parse_args()
    try:
        bridge = Bridge(args.root, args.config)
        if args.command == "mcp":
            serve(bridge)
            return 0
        if args.command == "status":
            result = bridge.status()
        elif args.command == "doctor":
            from web_chat_worker import diagnose
            result = diagnose(bridge.config)
        elif args.command in {"submit", "ask"}:
            prompt = args.prompt
            if args.task_file:
                project_roots = {"personal": Path(r"D:\LupItA-Work\PERSONAL"), "station": Path(r"D:\LupItA-Work\LUPITA-STATION"), "rpminc": Path(r"D:\LupItA-Work\RPM-INC")}
                if args.project not in project_roots:
                    future_root = bridge.config.get("workspace_root")
                    if (bridge.config["allowed_projects"] != [args.project] or not isinstance(future_root, str)
                            or not Path(future_root).is_absolute()):
                        raise BridgeError("El inbox futuro requiere una raíz absoluta y un cliente exclusivo explícitos.")
                    project_roots[args.project] = regular_path(future_root).resolve(strict=True)
                    if not project_roots[args.project].is_dir():
                        raise BridgeError("La raíz del proyecto futuro no existe.")
                task = regular_path(args.task_file.absolute())
                if ".." in task.parts:
                    raise BridgeError("TaskFile contiene una ruta ambigua.")
                task = task.resolve(strict=True)
                if args.project not in project_roots or not task.is_relative_to(project_roots[args.project] / ".ai-control" / "inbox"):
                    raise BridgeError("TaskFile debe pertenecer al inbox del proyecto; solo se envía ese texto explícito.")
                if not task.is_file() or task.stat().st_size > 48000:
                    raise BridgeError("TaskFile excede el límite.")
                prompt = task.read_text(encoding="utf-8-sig")
            result = bridge.submit(args.project, args.provider, prompt, not args.no_deep_think, args.request_id, args.advisor,
                                   worker_timeout_seconds=args.worker_timeout_seconds)
            if args.command == "ask":
                result = bridge.run(result["id"])
        else:
            result = getattr(bridge, args.command)(args.request_id)
        print(json.dumps(result, ensure_ascii=False))
        return 0 if result.get("status") in {None, "completed", "queued", "ready"} else 2
    except (BridgeError, OSError, ValueError) as exc:
        print(json.dumps({"status": "blocked", "reason": str(exc)}, ensure_ascii=False))
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
