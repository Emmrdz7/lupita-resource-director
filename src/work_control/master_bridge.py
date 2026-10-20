"""Explicit web advice for Master, with project-private jobs and counters.

The installed Bridge remains the only browser courier.  This adapter reads its
enrolled destinations and uses its single-send/receipt/recovery contract without
writing the shared installation or sending as another client project.
"""
from __future__ import annotations

import copy
import hashlib
import importlib.util
import json
import re
import sqlite3
import sys
import threading
import time
from contextlib import closing
from pathlib import Path
from typing import Any, Callable

from .config import ConfigError, save_json


ADVISORS = {
    "chatgpt-personal": "chatgpt_personal",
    "chatgpt-enterprise-standard": "chatgpt_enterprise_standard",
    "chatgpt-enterprise-premium": "chatgpt_enterprise_premium",
    "deepseek": "deepseek",
}
EXPECTED_EMAILS = {
    "chatgpt-personal": "emmanuel.rod.ar@gmail.com",
    "chatgpt-enterprise-standard": "emmanuel.rod.ar@hotmail.com",
    "chatgpt-enterprise-premium": "emmanuel.rod.ar@gmail.com",
}
_IMPORT_LOCK = threading.RLock()


def _send_text(request: dict[str, Any]) -> str:
    identifier = request['id']
    return (f"WEB_CHAT_REQUEST:{identifier}\n\n{request['prompt']}\n\n"
        'Return the final answer enclosed by a begin marker formed by concatenating BEGIN_WEB_CHAT_RESPONSE: '
        'with this request UUID, and an end marker formed by concatenating END_WEB_CHAT_RESPONSE: '
        'with the same UUID. Put each marker on its own line. Do not echo these instructions or the request marker. '
        f'UUID: {identifier}')


def _visible_prompt_matches(body: str, request: dict[str, Any]) -> bool:
    from .master_bridge_receipts import _visible_lines
    candidates = [line for line, _ in _visible_lines(body) if line.strip().startswith('WEB_CHAT_REQUEST:')]
    return len(candidates) == 1 and ' '.join(candidates[0].split()) == ' '.join(_send_text(request).split())


def _regular(path: Path) -> Path:
    for candidate in (path, *path.parents):
        if candidate.exists() and (candidate.is_symlink() or
                getattr(candidate.lstat(), "st_file_attributes", 0) & 0x400):
            raise ConfigError("Bridge no admite enlaces ni junctions")
    return path


def _json(path: Path, maximum: int = 65536) -> dict[str, Any]:
    _regular(path)
    if not path.is_file() or path.stat().st_size > maximum:
        raise ConfigError(f"Metadatos Bridge no disponibles: {path.name}")
    try:
        value = json.loads(path.read_text(encoding="utf-8-sig"))
    except (ValueError, UnicodeError) as exc:
        raise ConfigError("Metadatos Bridge inválidos") from exc
    if not isinstance(value, dict):
        raise ConfigError("Metadatos Bridge deben ser un objeto")
    return value


def _bridge_root(shared_root: Path) -> Path:
    root = Path(shared_root).absolute()
    return root if root.name == "web-chat-bridge" else root / "web-chat-bridge"


def _paths(workspace: Path, private_root: Path | None = None) -> tuple[Path, Path]:
    workspace = _regular(Path(workspace).absolute()).resolve()
    private = _regular(Path(private_root).absolute() if private_root else
        workspace / "lupita" / ".lupita-state" / "runtime").resolve()
    if not private.is_relative_to(workspace):
        raise ConfigError("El runtime Bridge debe pertenecer al workspace Master")
    return private / "config" / "master-bridge.json", private / "web-chat-bridge" / "runtime"


def _validate_config(config: dict[str, Any], workspace: Path) -> None:
    if config.get("allowed_projects") != ["lupita"] or config.get("workspace_root") != str(workspace.resolve()):
        raise ConfigError("Bridge Master requiere alcance exclusivo lupita")
    targets = config.get("advisors", {})
    if not isinstance(targets, dict) or set(targets) != set(ADVISORS):
        raise ConfigError("Bridge Master requiere sus cuatro destinos exactos")
    for advisor, expected_email in EXPECTED_EMAILS.items():
        if not isinstance(targets[advisor], dict) or targets[advisor].get("expected_email") != expected_email:
            raise ConfigError("La identidad Bridge no coincide con el miembro autorizado")
    binding = config.get("binding", {})
    if (not isinstance(binding, dict) or binding.get("browser_family") != "chrome"
            or binding.get("profile_name") != "Rodrigo Emmanuel"
            or not isinstance(binding.get("extension_instance_id"), str)
            or not binding["extension_instance_id"]):
        raise ConfigError("Bridge Master requiere la extensión Chrome ya vinculada")


def prepare_bridge(workspace_root: Path, shared_root: Path, *, private_root: Path | None = None) -> Path:
    """Enroll only the user's four existing advisors; never reset private state."""
    workspace = Path(workspace_root).resolve()
    config_path, _ = _paths(workspace, private_root)
    if config_path.exists():
        _validate_config(_json(config_path), workspace)
        return config_path
    installed = _json(_bridge_root(shared_root) / "config.json")
    config = {key: copy.deepcopy(installed[key]) for key in
        ("schema", "binding", "max_prompt_chars", "timeout_seconds", "runner_path", "advisors")
        if key in installed}
    config.update(allowed_projects=["lupita"], workspace_root=str(workspace),
                  automatic_routing=False, web_quota="not_reported", retain_debug_trace=False)
    _validate_config(config, workspace)
    save_json(config_path, config)
    return config_path


def _installed_broker(root: Path) -> tuple[Any, Any]:
    """Import verified installed code without creating shared bytecode files."""
    required = ("legacy_hold_resolutions.py", "web_chat_targets.py", "web_chat_bridge.py",
                "web_chat_worker.py", "worker-response.schema.json")
    manifest = _json(root / "manifest.json", 262144)
    entries = manifest.get("files", [])
    hashes = {row.get("path"): row.get("sha256") for row in entries if isinstance(row, dict)}
    for name in required:
        path = _regular(root / name)
        if name not in hashes or not path.is_file() or hashlib.sha256(path.read_bytes()).hexdigest() != hashes[name]:
            raise ConfigError(f"La integridad del Bridge instalado falló: {name}")
    with _IMPORT_LOCK:
        prior_bytecode, prior_path = sys.dont_write_bytecode, list(sys.path)
        sys.dont_write_bytecode = True
        sys.path.insert(0, str(root))
        try:
            loaded = []
            for filename in required[:-1]:
                name = filename.removesuffix(".py")
                module_name = name if name in {"legacy_hold_resolutions", "web_chat_targets"} else "_master_installed_" + name
                existing = sys.modules.get(module_name)
                if existing is not None:
                    existing_path = Path(existing.__file__)
                    if hashlib.sha256(existing_path.read_bytes()).hexdigest() != hashes[filename]:
                        raise ConfigError("Otro módulo Bridge está cargado con código distinto")
                    loaded.append(existing)
                    continue
                spec = importlib.util.spec_from_file_location(module_name, root / filename)
                if spec is None or spec.loader is None:
                    raise ConfigError("No se puede cargar el Bridge instalado")
                module = importlib.util.module_from_spec(spec)
                sys.modules[module_name] = module
                try:
                    spec.loader.exec_module(module)
                except BaseException:
                    sys.modules.pop(module_name, None)
                    raise
                loaded.append(module)
            return loaded[2], loaded[3]
        finally:
            sys.dont_write_bytecode, sys.path[:] = prior_bytecode, prior_path


def _desktop_cua_overrides() -> list[str]:
    """Expose the existing desktop browser transport in a selected Codex home.

    Account homes deliberately do not contain the desktop plugin registry.  The
    courier's auth home remains selected; the MCP child uses the app's already
    installed browser runtime and pipe metadata, read without modification.
    """
    plugin_root = Path.home() / ".codex" / "plugins" / "cache" / "openai-bundled" / "unified-computer-use"
    candidates = list(_regular(plugin_root).glob("*/.mcp.json"))
    if not candidates:
        raise ConfigError("No está disponible el transporte CUA instalado del escritorio")
    spec = _json(max(candidates, key=lambda path: path.stat().st_mtime_ns))
    server = spec.get("mcpServers", {}).get("cua_repl")
    if not isinstance(server, dict) or server.get("enabled") is not True:
        raise ConfigError("El transporte CUA del escritorio no está habilitado")
    command = server.get("command")
    arguments = server.get("args")
    if (not isinstance(command, str) or not isinstance(arguments, list) or len(arguments) != 1
            or not isinstance(arguments[0], str) or not _regular(Path(command)).is_file()
            or not _regular(Path(arguments[0])).is_file()):
        raise ConfigError("El ejecutable CUA instalado no está disponible")
    values = {key: server[key] for key in
        ("command", "args", "enabled", "enabled_tools", "startup_timeout_sec", "env_vars", "omit_tools_from") if key in server}
    js_options = server.get("tools", {}).get("js", {})
    if isinstance(js_options, dict) and "output_token_limit" in js_options:
        limit = js_options["output_token_limit"]
        if type(limit) is not int or not 1000 <= limit <= 100000:
            raise ConfigError("El límite de salida CUA instalado no es válido")
        values["tools.js.output_token_limit"] = limit
    env = server.get("env", {})
    if not isinstance(env, dict) or any(not isinstance(key, str) or not isinstance(value, str)
            for key, value in env.items()):
        raise ConfigError("El entorno CUA instalado no es válido")
    for key, value in env.items():
        if not re.fullmatch(r"(?:NODE_REPL_[A-Z_]+|SKY_CUA_[A-Z_]+|BROWSER_USE_[A-Z_]+|CUA_REPL_[A-Z_]+|CODEX_HOME|CODEX_CLI_PATH)", key):
            raise ConfigError("El entorno CUA requiere revisar un campo no reconocido")
        values["env." + key] = value
    return [item for key, value in values.items() for item in
        ("-c", "mcp_servers.cua_repl." + key + "=" + json.dumps(value, ensure_ascii=False))]


class MasterBridge:
    def __init__(self, workspace_root: Path, shared_root: Path, *, private_root: Path | None = None,
                 courier_home: Path | None = None, courier_model: str | None = None,
                 courier_effort: str | None = None, broker_factory: Callable[..., Any] | None = None):
        self.workspace = Path(workspace_root).resolve()
        self.shared = _bridge_root(shared_root)
        self.config_path, self.runtime = _paths(self.workspace, private_root)
        self.config = _json(self.config_path)
        _validate_config(self.config, self.workspace)
        if self.runtime.is_relative_to(self.shared.resolve()):
            raise ConfigError("El registro Bridge Master debe ser privado")
        self.courier_defaults = (courier_home, courier_model, courier_effort)
        self.call_lock = threading.RLock()
        self.worker = None
        if broker_factory is None:
            broker, worker = _installed_broker(self.shared)
            self.worker = worker
            self.broker = broker.Bridge(self.runtime, self.config, worker=self._courier(*self.courier_defaults))
        else:
            self.broker = broker_factory(self.runtime, self.config)

    def _courier(self, courier_home: Path | None, model: str | None, effort: str | None) -> Callable[..., Any]:
        if model is not None and (not isinstance(model, str) or not re.fullmatch(r"[a-z][a-z0-9._-]{1,80}", model)):
            raise ConfigError("Modelo del mensajero inválido")
        if effort is not None and effort not in {"none", "minimal", "low", "medium", "high", "xhigh", "max", "ultra"}:
            raise ConfigError("Esfuerzo del mensajero inválido")
        account_home = _regular(Path(courier_home).absolute()).resolve() if courier_home is not None else None
        if account_home is not None and (not account_home.is_dir() or not (account_home / "config.toml").is_file()):
            raise ConfigError("El mensajero requiere el CODEX_HOME del pool seleccionado")
        worker = self.worker
        desktop_transport = _desktop_cua_overrides() if account_home is not None else []
        from .master_bridge_runner import run_supervised as supervisor

        def send(request: dict[str, Any], config: dict[str, Any]) -> dict[str, Any]:
            launch: dict[str, Any] = {}
            final_response_observed = False

            def scoped_runner(command: list[str], **options: Any) -> Any:
                nonlocal final_response_observed
                runtime = Path(command[command.index("-C") + 1])
                final = Path(command[command.index("--output-last-message") + 1])
                command = worker.build_argv(command[0], runtime, final,
                    config_file=account_home / "config.toml" if account_home is not None else None)
                overrides = []
                if model is not None:
                    overrides += ["-m", model]
                if effort is not None:
                    overrides += ["-c", "model_reasoning_effort=" + json.dumps(effort)]
                overrides += desktop_transport
                command[-1:-1] = overrides
                if account_home is not None:
                    from .codex_accounts import account_environment
                    options["env"] = account_environment({"home": str(account_home)}, options["env"])
                process = supervisor(command, **options)
                events = worker.parse_events(process.stdout)
                from .master_bridge_diagnostics import operation_diagnostics, tool_failed
                launch.update(operation_diagnostics(events, request.get('target'),
                    getattr(worker, 'account_menu_read', None)))
                for event in events:
                    item = event.get('item', {})
                    if (event.get('type') != 'item.completed' or item.get('type') != 'mcp_tool_call'
                            or item.get('server') != 'cua_repl' or item.get('tool') != 'js'
                            or tool_failed(item)):
                        continue
                    if not worker.full_dom_read(str(item.get('arguments', {}).get('code', ''))):
                        continue
                    body = worker.call_text(item)
                    if (worker.response_from_state(body, request['id']) is not None
                            and worker.terminal_control(body, request['id'])
                            and not worker.generation_active(body)):
                        final_response_observed = True
                        launch['courier_visible_prompt_matches'] = _visible_prompt_matches(body, request)
                runner_metadata = next((event for event in reversed(events)
                    if event.get('type') == 'bridge.runner'), {})
                if runner_metadata:
                    launch['courier_transport'] = runner_metadata.get('transport')
                    launch['courier_model_started'] = runner_metadata.get('model_started')
                    launch['courier_cleanup'] = runner_metadata.get('cleanup')
                    launch['courier_thread_id'] = runner_metadata.get('thread_id')
                    launch['courier_turn_id'] = runner_metadata.get('turn_id')
                    launch['courier_cua_status'] = runner_metadata.get('cua_status')
                    if runner_metadata.get('model_started') is False:
                        launch['courier_pre_browser_error'] = runner_metadata.get('error', 'CUA no disponible antes de ejecutar')
                event_types: dict[str, int] = {}
                item_types: dict[str, int] = {}
                for event in events:
                    event_type = event.get("type")
                    item_type = event.get("item", {}).get("type") if isinstance(event.get("item"), dict) else None
                    if isinstance(event_type, str):
                        event_types[event_type[:80]] = event_types.get(event_type[:80], 0) + 1
                    if isinstance(item_type, str):
                        item_types[item_type[:80]] = item_types.get(item_type[:80], 0) + 1
                launch.update(courier_event_types=event_types, courier_item_types=item_types)
                stderr = process.stderr or ""
                launch["cua_mcp_started"] = bool(re.search(r"mcp:\s*cua_repl\s+starting", stderr))
                launch["cua_mcp_ready"] = bool(re.search(r"mcp:\s*cua_repl\s+ready", stderr))
                # Keep only the courier's structured failure category.  The
                # installed worker removes its temporary final document and
                # otherwise obscures a missing-tool error behind trace rejection.
                try:
                    final_result = _json(final)
                    inner_status = final_result.get("status")
                    if inner_status in {"blocked", "needs_user_auth", "rate_limited", "unknown_effect"}:
                        launch["courier_inner_status"] = inner_status
                        reason = final_result.get("reason")
                        if isinstance(reason, str):
                            reason = " ".join(reason.split())[:300]
                            reason = re.sub(r"(?:sk-[A-Za-z0-9_-]{12,}|gh[pousr]_[A-Za-z0-9]{12,}|eyJ[A-Za-z0-9_.-]{20,})", "[redacted]", reason)
                            reason = re.sub(r"(?i)(password|api[_ -]?key|access[_ -]?token|refresh[_ -]?token|secret)\s*[:=]\s*\S+", r"\1=[redacted]", reason)
                            launch["courier_inner_reason"] = reason
                except (ConfigError, OSError):
                    pass
                if process.returncode:
                    # Return a small classified launch error, never raw logs,
                    # credentials, prompt text or model/browser transcripts.
                    errors = ("Access is denied. (os error 5)", "No prompt provided", "insufficient_quota",
                              "rate limit", "model is not supported", "not authenticated", "unauthorized")
                    launch["courier_launch_error"] = next((error for error in errors if error.casefold() in stderr.casefold()),
                        "Courier failed; stderr withheld")
                return process

            with _IMPORT_LOCK:
                prior_prompt = getattr(worker, 'prompt_for', None)
                prior_max_calls = getattr(worker, 'MAX_CALLS', None)
                prior_menu_gate = getattr(worker, 'completion_for_menu', None)
                prior_response, prior_terminal = getattr(worker, 'response_from_state', None), getattr(worker, 'terminal_control', None)
                prior_account_code, prior_account_read = getattr(worker, 'account_menu_code', None), getattr(worker, 'account_menu_read', None)
                prior_validate = getattr(worker, 'validate_result', None)
                if callable(prior_validate) and callable(getattr(worker, 'trace', None)):
                    def trace_sourced_result(declared, events, actual_request, binding):
                        from .master_bridge_source import normalize_result_source, SourceClaimError
                        observed = worker.trace(events, actual_request, binding)
                        try:
                            normalized, metadata = normalize_result_source(declared, observed, actual_request, binding)
                        except SourceClaimError as exc:
                            launch['courier_source_normalization'] = {'applied': False,
                                'reason': 'conflicting_core_source', 'fields': exc.fields}
                            raise worker.WorkerError('La fuente declarada contradice la identidad observada.',
                                rejection={'guard': 'source_claim_conflict', 'fields': exc.fields}) from exc
                        launch['courier_source_normalization'] = metadata
                        return prior_validate(normalized, events, actual_request, binding)
                    worker.validate_result = trace_sourced_result
                from .master_bridge_menu import account_menu_code, account_menu_read
                if callable(prior_account_code) and callable(prior_account_read):
                    worker.account_menu_code = account_menu_code
                    worker.account_menu_read = lambda code, target: account_menu_read(code, target, prior_account_read)
                if type(prior_max_calls) is int:
                    # The exact own-member/workspace verification and standalone
                    # observation format need up to 40 calls. Deadline, single
                    # fill/send, 12 full observations and all action guards stay.
                    worker.MAX_CALLS = 40
                if callable(prior_prompt):
                    def strict_prompt(*args: Any, **kwargs: Any) -> str:
                        from .master_bridge_diagnostics import account_navigation_prompt
                        return prior_prompt(*args, **kwargs) + account_navigation_prompt(request) + (
                            '\nMASTER TRANSPORT CALL FORMAT: use one standalone operation per js call, except the explicitly permitted Stop-wait plus full AX pair below. '
                            'Creation/getBrowser/getTab already emit their documentation and UI. '
                            'Never wrap them, nameSession, tabs.list, browserId or metadata in nodeRepl.write. '
                            'markDeliverable is its own standalone call. Full DOM reads MUST be exactly '
                            'nodeRepl.write(await chatTab.playwright.domSnapshot()); in their own call; '
                            'never combine a read with creation, selection, clicks or preservation. '
                            'For an already observed named Stop control, its bounded waitFor({state:"hidden",timeoutMs:60000}) '
                            'may be paired ONLY with await chatTab.getAXState({disableDiffing:true}); in that same call. '
                            'Never pair a waitFor with domSnapshot or nodeRepl.write. After the successful Stop-wait/full-AX '
                            'pair, any full DOM snapshot must be a separate exact standalone '
                            'nodeRepl.write(await chatTab.playwright.domSnapshot()); call. '
                            'Copy the short account-receipt code exactly as supplied for the observed menu; do not rewrite, wrap, split or abbreviate it. '
                            'The validator requires zero failed CUA calls. At the FIRST tool error, stop all browser operations; '
                            'do not retry a read, select another tab, repeat typing or sending, or attempt recovery in this run. '
                            'Return blocked with an empty answer if no text input or send was attempted; otherwise return '
                            'unknown_effect with an empty answer. This also applies to DeepSeek and read-only recovery. '
                            'Final output is the schema JSON object without Markdown fences.\n')
                    worker.prompt_for = strict_prompt
                from .master_bridge_receipts import response_from_state, terminal_control
                worker.response_from_state, worker.terminal_control = response_from_state, terminal_control
                if callable(prior_menu_gate):
                    def read_only_menu_gate(*args: Any, **kwargs: Any) -> bool:
                        # Inspection only opens the exact enrolled profile menus.
                        # A partial AX immediately before that read must not hide
                        # the later complete genuine DOM from final validation.
                        # Identity-before-fill, one send, same tab, final fresh
                        # response/account and no-generation gates are unchanged.
                        return prior_menu_gate(*args, **kwargs) or final_response_observed
                    worker.completion_for_menu = read_only_menu_gate
                try:
                    result = worker.run(request, config, runner=scoped_runner)
                finally:
                    if callable(prior_prompt):
                        worker.prompt_for = prior_prompt
                    if type(prior_max_calls) is int:
                        worker.MAX_CALLS = prior_max_calls
                    if callable(prior_menu_gate):
                        worker.completion_for_menu = prior_menu_gate
                    worker.response_from_state, worker.terminal_control = prior_response, prior_terminal
                    if callable(prior_account_code) and callable(prior_account_read):
                        worker.account_menu_code, worker.account_menu_read = prior_account_code, prior_account_read
                    if callable(prior_validate):
                        worker.validate_result = prior_validate
            result.setdefault("diagnostics", {}).update(launch)
            rejection = result['diagnostics'].get('guard_rejection')
            if isinstance(rejection, dict) and isinstance(rejection.get('code_sha256'), str):
                observed = next((item for item in launch.get('courier_operations', [])
                                 if item['code_sha256'] == rejection['code_sha256']), None)
                if observed:
                    rejection['operation'] = observed
            if launch.get('courier_model_started') is False and not launch.get('courier_turn_id'):
                result.update(status='blocked', answer='', reason='El transporte no inició un turno de modelo ni acciones del navegador')
                result.setdefault('evidence', {})['blocked_before_model_turn'] = True
            if model is not None:
                result["diagnostics"]["courier_model"] = model
            if effort is not None:
                result["diagnostics"]["courier_effort"] = effort
            return result

        return send

    def ask(self, advisor: str, prompt: str, *, request_id: str | None = None,
            worker_timeout_seconds: int = 180, deep_think: bool = True,
            courier_home: Path | None = None, courier_model: str | None = None,
            courier_effort: str | None = None) -> dict[str, Any]:
        """One explicit packet, one enrolled advisor, one durable UUID."""
        if advisor not in ADVISORS:
            raise ConfigError("Selecciona un asesor Bridge exacto")
        from .master_telemetry import record as audit
        provider = "deepseek" if advisor == "deepseek" else "chatgpt"
        with self.call_lock:
            original = self.broker.worker
            try:
                if self.worker is not None and any(value is not None for value in (courier_home, courier_model, courier_effort)):
                    chosen = tuple(value if value is not None else default for value, default in
                        zip((courier_home, courier_model, courier_effort), self.courier_defaults))
                    self.broker.worker = self._courier(*chosen)
                request = self.broker.submit("lupita", provider, prompt, advisor=advisor,
                    request_id=request_id, worker_timeout_seconds=worker_timeout_seconds, deep_think=deep_think)
                audit("bridge", "request_registered", correlation_id=request_id or request["id"],
                      request_id=request["id"], advisor=advisor, status="registered")
                started = time.monotonic()
                try:
                    from .master_bridge_holds import scoped_hold_dispositions
                    with scoped_hold_dispositions(self):
                        result = self.broker.run(request["id"])
                except Exception:
                    audit("bridge", "run_uncertain", correlation_id=request_id or request["id"],
                          request_id=request["id"], advisor=advisor, status="unknown_effect",
                          duration_ms=round((time.monotonic() - started) * 1000))
                    raise
                self._observe_send(result)
                evidence = result.get("evidence") if isinstance(result.get("evidence"), dict) else {}
                audit("bridge", "run_finished", correlation_id=request_id or request["id"],
                      request_id=request["id"], advisor=advisor,
                      status=str(result.get("status") or "unknown_effect"),
                      confirmed=evidence.get("verified") is True,
                      send_count=1 if evidence.get("send_verified") is True else 0,
                      response_count=1 if result.get("status") == "completed" and evidence.get("verified") is True else 0,
                      duration_ms=round((time.monotonic() - started) * 1000))
                return result
            finally:
                self.broker.worker = original

    def get(self, request_id: str) -> dict[str, Any]:
        return self.broker.get(request_id)

    def retire_synthetic_account_hold(self, request_id: str, *, payload_hash: str,
                                     reason: str, authorization_evidence: dict) -> dict:
        from .master_bridge_holds import retire_synthetic_hold
        return retire_synthetic_hold(self, request_id, payload_hash=payload_hash,
            reason=reason, authorization_evidence=authorization_evidence)

    def revoke_synthetic_account_hold(self, request_id: str) -> dict:
        from .master_bridge_holds import revoke_synthetic_hold
        return revoke_synthetic_hold(self, request_id)

    def recover_observed_tab(self, request_id: str, tab_id: str) -> dict[str, Any]:
        """Read a tab found in the enrolled browser inventory, never send.

        The hint is not treated as verified source. The native courier must
        independently prove the original received text, UUID response, exact
        account/workspace and origin before this one job can become completed.
        """
        from .master_bridge_receipts import canonical_uuid
        identifier = canonical_uuid(request_id)
        if not isinstance(tab_id, str) or not 1 <= len(tab_id) <= 256 or any(ord(c) < 32 for c in tab_id):
            raise ConfigError('Se requiere el identificador real de una pestaña observada')
        with self.call_lock:
            with self.broker.db() as connection:
                connection.execute('BEGIN IMMEDIATE')
                row = connection.execute('SELECT * FROM jobs WHERE id=?', (identifier,)).fetchone()
                if row is None:
                    raise ConfigError('Solicitud Bridge no encontrada')
                self.broker._check_job_scope(row, verify_target=True)
                if row['status'] == 'completed':
                    return self.broker._row_result(row)
                if row['status'] not in {'unknown_effect', 'pending', 'blocked'}:
                    raise ConfigError('La solicitud no admite recuperación de lectura')
                lease = connection.execute('SELECT * FROM lease WHERE id=1').fetchone()
                if lease and lease['expires_at'] > time.time():
                    raise ConfigError('Otro mensajero usa el navegador')
                request = json.loads(row['request'])
                request['tab_id'] = tab_id
                previous = dict(row)
                connection.execute('DELETE FROM lease WHERE id=1')
                connection.execute('INSERT INTO lease VALUES(1,?,?)', (identifier, time.time() + request['timeout_seconds'] + 30))
                connection.execute("UPDATE jobs SET status='running' WHERE id=?", (identifier,))
            try:
                result = self.broker.worker(request, self.broker.config)
                save_json(_regular(self.runtime / 'read-attempts' / (identifier + '.json')), result)
                evidence = result.get('evidence', {})
                valid = (result.get('status') == 'completed' and evidence.get('verified') is True
                    and evidence.get('read_only_recovery') is True and evidence.get('request_visible') is True
                    and evidence.get('submitted') is not True and evidence.get('send_verified') is not True
                    and result.get('diagnostics', {}).get('courier_visible_prompt_matches') is True)
                if not valid:
                    raise ConfigError('La lectura no confirmó íntegramente el paquete original; no se reenvía')
                result.update(provenance='verified_read_only_courier_recovery', original_transport_status=previous['status'])
                with self.broker.db() as connection:
                    connection.execute('BEGIN IMMEDIATE')
                    key = hashlib.sha256((identifier + (previous['result'] or '')).encode()).hexdigest()[:24]
                    archive = _regular(self.runtime / 'transport-history' / (key + '.json'))
                    if not archive.exists():
                        save_json(archive, {'schema': 1, 'id': identifier, 'status': previous['status'],
                            'payload_hash': previous['payload_hash'], 'result_json': previous['result'], 'updated_at': previous['updated_at']})
                    connection.execute("UPDATE jobs SET status='completed',result=?,updated_at=? WHERE id=?",
                        (json.dumps(result, ensure_ascii=False), result['observed_at'], identifier))
                return self.get(identifier)
            finally:
                with self.broker.db() as connection:
                    connection.execute('DELETE FROM lease WHERE id=1 AND job_id=?', (identifier,))
                    connection.execute("UPDATE jobs SET status=? WHERE id=? AND status='running'", (previous['status'], identifier))

    def recover(self, request_id: str) -> dict[str, Any]:
        """Observe the same verified tab; the installed broker never resends."""
        self._observe_send(self.broker.get(request_id))
        result = self.broker.recover(request_id)
        self._observe_send(result)
        return result

    def observe_same_conversation(self, request_id: str, observation: dict[str, Any]) -> dict[str, Any]:
        """Credit a fresh read-only UI receipt without replacing transport history.

        An exact conversation may be observed in a separate tab when the old
        courier's browser ownership is unavailable. No send or browser takeover
        occurs here, and a verified original send is mandatory.
        """
        from .master_bridge_receipts import build_recovery_receipt, canonical_uuid
        identifier = canonical_uuid(request_id)
        with self.call_lock, self.broker.db() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute("SELECT * FROM jobs WHERE id=?", (identifier,)).fetchone()
            if row is None:
                raise ConfigError("Solicitud Bridge no encontrada")
            self.broker._check_job_scope(row, verify_target=True)
            previous = self.broker._row_result(row)
            if row['status'] == 'completed':
                return previous
            if row['status'] not in {'pending', 'unknown_effect', 'blocked'}:
                raise ConfigError("La solicitud no admite recuperación de lectura")
            lease = connection.execute("SELECT * FROM lease WHERE id=1").fetchone()
            if lease and lease['expires_at'] > time.time():
                raise ConfigError("El navegador tiene un mensajero activo; no se modifica su resultado")
            request = json.loads(row['request'])
            fact = _json(self.runtime / 'send-facts' / (identifier + '.json'))
            receipt = build_recovery_receipt(request_id=identifier, advisor=request['advisor'],
                config=self.config, send_fact=fact, observation=observation)
            # Preserve the transport result byte-for-byte before resolving this
            # one provider answer. The original request and replay hash stay put.
            old_hash = hashlib.sha256((row['result'] or '').encode('utf-8')).hexdigest()
            archive_key = hashlib.sha256((identifier + old_hash).encode('utf-8')).hexdigest()[:24]
            old_path = self.runtime / 'transport-history' / (archive_key + '.json')
            if old_path.exists():
                archived = _json(old_path)
                if archived.get('id') != identifier or archived.get('result_json') != row['result']:
                    raise ConfigError("El archivo histórico coincide con otro resultado; no se sobrescribe")
            else:
                save_json(old_path, {'schema': 1, 'id': identifier, 'status': row['status'],
                    'payload_hash': row['payload_hash'], 'result_json': row['result'],
                    'updated_at': row['updated_at']})
            save_json(self.runtime / 'read-observations' / (identifier + '.json'), receipt)
            receipt['original_transport_status'] = row['status']
            receipt['original_transport_verified'] = previous.get('evidence', {}).get('verified') is True
            connection.execute("UPDATE jobs SET status='completed',result=?,updated_at=? WHERE id=?",
                (json.dumps(receipt, ensure_ascii=False), receipt['observed_at'], identifier))
            connection.execute("DELETE FROM lease WHERE id=1 AND job_id=?", (identifier,))
        return self.get(identifier)

    def confirm_visible_delivery(self, request_id: str, observation: dict[str, Any]) -> dict[str, Any]:
        """Confirm an uncertain delivery from the actual unique received prompt.

        This certifies provider receipt, not the old courier's click trace. The
        complete response and current account checkmark must also validate before
        any send fact is recorded. It never sends, retries or changes identity.
        """
        from .master_bridge_receipts import build_recovery_receipt, canonical_uuid
        identifier = canonical_uuid(request_id)
        with self.call_lock, self.broker.db() as connection:
            row = connection.execute('SELECT * FROM jobs WHERE id=?', (identifier,)).fetchone()
            if row is None:
                raise ConfigError('Solicitud Bridge no encontrada')
            self.broker._check_job_scope(row, verify_target=True)
            request = json.loads(row['request'])
        body = observation.get('body', '')
        # DOM snapshots can flatten the prompt into one visible generic row.
        if not _visible_prompt_matches(body, request):
            raise ConfigError('El mensaje recibido no coincide exactamente con el paquete original')
        fact = {'schema': 1, 'project': 'lupita', 'id': identifier, 'advisor': request['advisor'],
            'send_verified': True, 'source': observation.get('source'),
            'provenance': 'visible_ui_request_observation', 'click_count_verified': False}
        receipt = build_recovery_receipt(request_id=identifier, advisor=request['advisor'],
            config=self.config, send_fact=fact, observation=observation)
        fact['observed_at'] = receipt['observed_at']
        fact_path = _regular(self.runtime / 'send-facts' / (identifier + '.json'))
        if not fact_path.exists():
            save_json(fact_path, fact)
        return self.observe_same_conversation(identifier, observation)

    def _observe_send(self, result: dict[str, Any]) -> None:
        if result.get('project') != 'lupita' or result.get('advisor') not in ADVISORS:
            return
        evidence = result.get('evidence', {})
        if not isinstance(evidence, dict) or evidence.get('send_verified') is not True:
            return
        identifier = result.get('id')
        import uuid
        try:
            if str(uuid.UUID(identifier)) != identifier:
                return
        except (ValueError, TypeError, AttributeError):
            return
        path = _regular(self.runtime / 'send-facts' / (identifier + '.json'))
        if not path.exists():
            save_json(path, {'schema': 1, 'project': 'lupita', 'id': identifier,
                            'advisor': result['advisor'], 'send_verified': True,
                            'observed_at': result.get('observed_at'), 'source': result.get('source')})


def bridge_snapshot(private_root: Path, shared_root: Path, *, now: float | None = None) -> dict[str, Any]:
    """Offline receipt history, not a claim about the current browser session."""
    now = time.time() if now is None else now
    private = _regular(Path(private_root).absolute())
    sources = {key: {"verified": False, "status": "no_verificado",
                    "configured": False, "readiness": "not_configured",
                    "verification_fresh": False, "last_verified_at": None,
                    "live_connection_checked": False} for key in ADVISORS.values()}
    counters = {key: {"requests_submitted": 0, "responses_completed": 0, "requests_attempted": 0}
                for key in ADVISORS.values()}
    try:
        config = _json(private / "config" / "master-bridge.json")
        if config.get("allowed_projects") != ["lupita"]:
            return {}
        _validate_config(config, Path(config.get("workspace_root", "")))
    except (ConfigError, OSError):
        return {}
    targets = config.get("advisors", {})
    allowed = [key for advisor, key in ADVISORS.items() if isinstance(targets.get(advisor), dict)
               and targets[advisor].get("enabled") is True]
    for key in allowed:
        sources[key].update(configured=True, readiness="unverified")
    database = _regular(private / "web-chat-bridge" / "runtime" / "jobs.sqlite")
    ledger_available = database.is_file()
    if database.is_file():
        try:
            if database.stat().st_size > 64 * 1024 * 1024:
                raise ValueError("Registro Bridge demasiado grande")
            with closing(sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True, timeout=0.05)) as conn:
                rows = conn.execute("""SELECT id,json_extract(request,'$.advisor'),status,
                    json_extract(result,'$.evidence.send_verified'),json_extract(result,'$.evidence.verified'),
                    json_extract(result,'$.evidence.account_verified'),json_extract(result,'$.evidence.workspace_verified'),
                    json_extract(result,'$.source.account_email'),json_extract(result,'$.source.workspace_name'),updated_at,
                    json_extract(result,'$.provenance')
                    FROM jobs WHERE json_extract(request,'$.project')='lupita' ORDER BY updated_at""")
                for identifier, advisor, status, sent, verified, account, workspace, email, workspace_name, observed_at, provenance in rows:
                    if advisor not in ADVISORS:
                        continue
                    key = ADVISORS[advisor]
                    completed = status == "completed" and verified == 1
                    counters[key]["requests_attempted"] += int(status != "queued")
                    counters[key]["responses_completed"] += int(completed)
                    fact_path = private / 'web-chat-bridge' / 'runtime' / 'send-facts' / (identifier + '.json')
                    try:
                        fact = _json(fact_path, maximum=4096)
                    except ConfigError:
                        fact = {}
                    known_send = (fact.get('project') == 'lupita' and fact.get('id') == identifier
                                  and fact.get('advisor') == advisor and fact.get('send_verified') is True)
                    counters[key]["requests_submitted"] += int(status != "queued" and (sent == 1 or completed or known_send))
                    try:
                        from datetime import datetime
                        age = now - datetime.fromisoformat(observed_at.replace("Z", "+00:00")).timestamp()
                    except (ValueError, TypeError, AttributeError):
                        age = float("inf")
                    identity = advisor == "deepseek" or (account == 1 and workspace == 1
                        and email == targets.get(advisor, {}).get("expected_email")
                        and workspace_name == targets.get(advisor, {}).get("workspace_name"))
                    fresh = completed and identity and 0 <= age <= 86400
                    previous_verified = sources[key].get("last_verified_at")
                    readiness = ("receipt_fresh" if fresh else "receipt_stale" if completed and identity and age > 86400
                                 else "invalid_receipt_time" if completed and identity
                                 else "identity_unverified" if completed
                                 else "unknown_effect" if status in {"running", "pending", "unknown_effect"}
                                 else "blocked" if status in {"blocked", "needs_user_auth", "rate_limited"}
                                 else "unverified")
                    sources[key] = {"verified": fresh, "identity_connected": fresh,
                        "status": "verified" if completed and identity else status,
                        "configured": key in allowed, "readiness": readiness,
                        "verification_fresh": fresh, "live_connection_checked": False,
                        "receipt_status": status, "receipt_age_seconds": round(age, 3) if age != float("inf") else None,
                        "last_verified_at": observed_at if completed and identity and 0 <= age < float("inf") else previous_verified,
                        "verification_method": provenance or "courier_receipt",
                        "observed_at": observed_at, "quota": {"status": "not_exposed"},
                        "shared_quota_group": targets.get(advisor, {}).get("resource_group")}
        except (sqlite3.Error, OSError, ValueError):
            ledger_available = False
            for counter in counters.values():
                counter.update(requests_submitted=None, responses_completed=None, requests_attempted=None,
                               counter_status="unavailable")
            for source in sources.values():
                source.update(verified=False, identity_connected=False, verification_fresh=False,
                              readiness="ledger_unavailable")
    return {"schema": 1, "sources": sources, "projects": {"lupita": {
        "allowed_sources": allowed, "sources": counters}}, "web_quota_is_codex_quota": False,
        "ledger_available": ledger_available, "live_connection_checked": False}
