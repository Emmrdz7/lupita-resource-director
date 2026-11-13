"""Private app-server courier with owned turn cancellation and MCP cleanup.

Only documented Codex app-server requests are used.  A fresh stdio server owns
one ephemeral thread; no daemon attachment, hook trust changes, or browser
protocols are involved.  Actual app-server items are translated to the installed
Bridge's CLI event vocabulary without changing tool arguments/results.
"""
from __future__ import annotations

import copy
import json
import os
import queue
import subprocess
import threading
import time
from pathlib import Path
from typing import Any, Callable


class CourierError(RuntimeError):
    pass


def command_spec(command: list[str], default_cwd: str | None = None) -> dict[str, Any]:
    if len(command) < 2 or command[1] != "exec":
        raise CourierError("Expected the installed Bridge exec command")
    values: dict[str, Any] = {"executable": command[0], "overrides": [], "ephemeral": "--ephemeral" in command}
    if default_cwd:
        values["cwd"] = default_cwd
    flags = {"-C": "cwd", "-m": "model", "--output-schema": "schema", "--output-last-message": "final"}
    index = 2
    if len(command) > 3 and command[2] == "resume":
        from uuid import UUID
        try:
            if str(UUID(command[3])) != command[3]: raise ValueError
        except (ValueError, TypeError, AttributeError) as exc:
            raise CourierError("Research resume requires its exact recorded thread UUID") from exc
        values["resume"] = command[3]
        index = 4
    while index < len(command):
        token = command[index]
        if token == "-c":
            index += 1
            values["overrides"].extend(["-c", command[index]])
            if command[index].startswith("model_reasoning_effort="):
                try:
                    values["effort"] = json.loads(command[index].split("=", 1)[1])
                except ValueError:
                    raise CourierError("Invalid courier effort override")
        elif token in flags:
            index += 1
            values[flags[token]] = command[index]
        elif token in {"-s", "--sandbox"}:
            index += 1
            if command[index] != "read-only":
                raise CourierError("The courier must retain read-only sandbox")
        elif token == "--color":
            index += 1
        elif token not in {"--ephemeral", "--skip-git-repo-check", "--json", "-"}:
            raise CourierError("Unsupported courier command option")
        index += 1
    if not all(name in values for name in ("cwd", "schema", "final")):
        raise CourierError("Incomplete installed courier command")
    values["argv"] = [values["executable"], "app-server", "--listen", "stdio://", *values["overrides"]]
    return values


class StdioClient:
    def __init__(self, argv: list[str], *, cwd: str, env: dict[str, str]):
        options: dict[str, Any] = {}
        if os.name == "nt":
            options["creationflags"] = subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP
        else:
            options["start_new_session"] = True
        self.process = subprocess.Popen(argv, cwd=cwd, env=env, stdin=subprocess.PIPE,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="replace", **options)
        self.messages: queue.Queue[Any] = queue.Queue(maxsize=4096)
        self.errors: list[str] = []
        self.responses: dict[int, Any] = {}
        self.next_id = 0
        self.on_notification: Callable[[dict[str, Any]], None] = lambda message: None
        threading.Thread(target=self._stdout, daemon=True).start()
        threading.Thread(target=self._stderr, daemon=True).start()

    def _stdout(self) -> None:
        total = 0
        for line in self.process.stdout:
            total += len(line)
            if len(line) > 4 * 1024 * 1024 or total > 16 * 1024 * 1024:
                self.messages.put(CourierError("Courier protocol exceeded its bounded output"))
                break
            try:
                message = json.loads(line)
            except ValueError:
                continue
            if isinstance(message, dict):
                self.messages.put(message)
        self.messages.put(CourierError("Courier app-server closed its output"))

    def _stderr(self) -> None:
        size = 0
        for line in self.process.stderr:
            if size < 65536:
                self.errors.append(line[:65536-size])
                size += len(line)

    def _send(self, message: dict[str, Any]) -> None:
        self.process.stdin.write(json.dumps(message, ensure_ascii=False) + "\n")
        self.process.stdin.flush()

    def notify(self, method: str, params: dict[str, Any] | None = None) -> None:
        self._send({"method": method, **({"params": params} if params is not None else {})})

    def receive(self, deadline: float) -> None:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("Courier deadline reached")
        try:
            message = self.messages.get(timeout=remaining)
        except queue.Empty as exc:
            raise TimeoutError("Courier deadline reached") from exc
        if isinstance(message, Exception):
            raise message
        if "id" in message and "method" not in message:
            self.responses[message["id"]] = message
        elif "id" in message:
            # Never auto-approve an unexpected permission/login interaction.
            if message.get("method") == "mcpServer/elicitation/request":
                self._send({"id": message["id"], "result": {"action": "decline"}})
            else:
                self._send({"id": message["id"], "error": {"code": -32601, "message": "Interactive request unsupported by bounded courier"}})
        else:
            self.on_notification(message)

    def call(self, method: str, params: dict[str, Any], deadline: float) -> dict[str, Any]:
        self.next_id += 1
        identity = self.next_id
        self._send({"id": identity, "method": method, "params": params})
        while identity not in self.responses:
            self.receive(deadline)
        reply = self.responses.pop(identity)
        if "error" in reply:
            error = reply["error"]
            raise CourierError(str(error.get("message", "App-server request failed"))[:350] if isinstance(error, dict) else "App-server request failed")
        result = reply.get("result")
        if not isinstance(result, dict):
            raise CourierError("App-server returned an invalid result")
        return result

    def close(self) -> None:
        try:
            self.process.stdin.close()
            self.process.wait(timeout=3)
        except (OSError, subprocess.TimeoutExpired):
            self.process.terminate()
            try:
                self.process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                # Only the process created by this client is terminated.
                if os.name == "nt":
                    subprocess.run(["taskkill.exe", "/PID", str(self.process.pid), "/T", "/F"],
                        capture_output=True, timeout=5, creationflags=subprocess.CREATE_NO_WINDOW, check=False)
                else:
                    import signal
                    os.killpg(self.process.pid, signal.SIGKILL)
                self.process.kill()


class EventTrace:
    def __init__(self) -> None:
        self.thread_id: str | None = None
        self.turn_id: str | None = None
        self.events: list[dict[str, Any]] = []
        self.final_text: str | None = None
        self.completed = False
        self.turn_status: str | None = None
        self.usage: dict[str, int] | None = None
        self.model_phase = True
        self.pending_items: list[dict[str, Any]] = []

    def notification(self, message: dict[str, Any]) -> None:
        method, params = message.get("method"), message.get("params", {})
        if not isinstance(params, dict):
            return
        if method == "thread/tokenUsage/updated":
            if params.get("threadId") != self.thread_id or params.get("turnId") != self.turn_id:
                raise CourierError("Token usage belongs to another courier thread or turn")
            last = params.get("tokenUsage", {}).get("last")
            if not isinstance(last, dict):
                raise CourierError("Invalid reported token usage")
            names = {"inputTokens": "input_tokens", "outputTokens": "output_tokens", "cachedInputTokens": "cached_input_tokens"}
            actual = {dest: last[source] for source, dest in names.items()
                      if type(last.get(source)) is int and last[source] >= 0}
            if actual:
                self.usage = actual
                for event in self.events:
                    if event.get("type") == "turn.completed":
                        event["usage"] = copy.deepcopy(actual)
            return
        if not self.model_phase:
            return
        if method == "turn/started":
            turn = params.get("turn", {})
            if params.get("threadId") != self.thread_id or not isinstance(turn.get("id"), str):
                raise CourierError("Turn start does not match the owned courier")
            self.bind_turn(turn["id"])
        elif method in {"item/started", "item/completed"}:
            if self.thread_id is None or self.turn_id is None:
                self.pending_items.append(copy.deepcopy(message))
                return
            if params.get("threadId") != self.thread_id or params.get("turnId") != self.turn_id:
                raise CourierError("An event belongs to another courier thread or turn")
            item = params.get("item")
            if not isinstance(item, dict) or not isinstance(item.get("type"), str):
                raise CourierError("Invalid app-server item")
            kind = item["type"]
            if kind == "userMessage":
                return
            mapped = {"agentMessage": "agent_message", "mcpToolCall": "mcp_tool_call", "reasoning": "reasoning"}
            translated = copy.deepcopy(item)
            translated["type"] = mapped.get(kind, kind)
            if kind == "mcpToolCall":
                if not all(name in item for name in ("id", "server", "tool", "arguments", "status")):
                    raise CourierError("Incomplete actual MCP tool event")
                translated["status"] = "in_progress" if item["status"] == "inProgress" else item["status"]
            if method == "item/completed" and kind == "agentMessage" and item.get("phase") in (None, "final_answer"):
                self.final_text = item.get("text") if isinstance(item.get("text"), str) else None
            self.events.append({"type": "item.started" if method == "item/started" else "item.completed", "item": translated})
        elif method == "turn/completed":
            turn = params.get("turn", {})
            if params.get("threadId") != self.thread_id or turn.get("id") != self.turn_id:
                raise CourierError("Turn completion does not match the owned courier")
            self.completed, self.turn_status = True, turn.get("status")
            self.events.append({"type": "turn.completed" if self.turn_status == "completed" else "turn.failed",
                **({"usage": copy.deepcopy(self.usage)} if self.usage is not None else {})})

    def bind_turn(self, turn_id: str) -> None:
        if self.turn_id is not None:
            if self.turn_id != turn_id:
                raise CourierError("App-server changed the owned turn identity")
            return
        self.turn_id = turn_id
        self.events.append({"type": "turn.started", "turn_id": turn_id})
        queued, self.pending_items = self.pending_items, []
        for message in queued:
            self.notification(message)


def _initialize(client: Any, deadline: float) -> None:
    client.call("initialize", {"clientInfo": {"name": "lupita_master_courier", "version": "1"},
        "capabilities": {"experimentalApi": True}}, deadline)
    client.notify("initialized")


def _await_cua(client: Any, thread_id: str, deadline: float) -> dict[str, Any]:
    """Require the actual owned thread's operational tool catalog."""
    while True:
        inventory = client.call("mcpServerStatus/list", {"threadId": thread_id,
            "detail": "toolsAndAuthOnly", "limit": 100}, deadline)
        server = next((row for row in inventory.get("data", [])
            if isinstance(row, dict) and row.get("name") == "cua_repl"), None)
        if server is None or server.get("runtimeStatus") in {"failed", "disabled", "cancelled", "authenticationRequired"}:
            raise CourierError("The owned thread has no operational cua_repl MCP server")
        if server.get("runtimeStatus") == "connected":
            tools = server.get("tools", {})
            if not isinstance(tools, dict) or not all(any(name == needed or name.endswith("__" + needed) for name in tools)
                    for needed in ("js", "turn_ended")):
                raise CourierError("The owned CUA catalog lacks js or turn_ended")
            return server
        if time.monotonic() >= deadline:
            raise TimeoutError("CUA startup exceeded courier deadline")
        time.sleep(min(0.2, max(0, deadline-time.monotonic())))


def metadata_probe(argv: list[str], *, cwd: str, env: dict[str, str], timeout: int = 20,
                   client_factory: Callable[..., Any] = StdioClient) -> dict[str, Any]:
    """Handshake/config inventory only. Never starts a thread, turn or browser."""
    client = client_factory(argv, cwd=cwd, env=env)
    deadline = time.monotonic() + timeout
    try:
        _initialize(client, deadline)
        result = client.call("mcpServerStatus/list", {"detail": "toolsAndAuthOnly", "limit": 100}, deadline)
        return {"initialized": True, "servers": [{"name": row.get("name"), "runtimeStatus": row.get("runtimeStatus"),
            "tools": sorted(row.get("tools", {})), "toolsError": row.get("toolsError")}
            for row in result.get("data", []) if isinstance(row, dict)]}
    finally:
        client.close()


def thread_metadata_probe(argv: list[str], *, cwd: str, env: dict[str, str], model: str | None = None,
                          timeout: int = 25, client_factory: Callable[..., Any] = StdioClient) -> dict[str, Any]:
    """Check one fresh ephemeral thread's MCP readiness; never starts a model turn or calls a tool."""
    client = client_factory(argv, cwd=cwd, env=env)
    deadline = time.monotonic() + timeout
    result: dict[str, Any] = {"initialized": False, "model_started": False, "browser_called": False}
    try:
        _initialize(client, deadline)
        result["initialized"] = True
        started = client.call("thread/start", {"cwd": cwd, "ephemeral": True,
            "approvalPolicy": "never", "sandbox": "read-only", **({"model": model} if model else {})}, deadline)
        thread_id = started.get("thread", {}).get("id")
        if not isinstance(thread_id, str) or not thread_id:
            raise CourierError("App-server did not identify its created thread")
        result["thread_id"] = thread_id
        server = _await_cua(client, thread_id, deadline)
        result.update(cua_status=server["runtimeStatus"], cua_tools=sorted(server["tools"]),
            tools_error=server.get("toolsError"))
    except (CourierError, OSError, TimeoutError) as exc:
        result["error"] = str(exc)[:350]
    finally:
        client.close()
    return result


def browser_inventory_probe(argv: list[str], *, cwd: str, env: dict[str, str], binding: dict,
                            timeout: int = 25, client_factory: Callable[..., Any] = StdioClient) -> dict[str, Any]:
    """One official read-only getState, no model turn, tab selection or send.

    Permissions are enforced by the same installed descriptor and owned thread.
    Only a derived health classification and proof hash leave this function.
    """
    import hashlib
    import re
    from datetime import datetime, timezone
    client = client_factory(argv, cwd=cwd, env=env)
    deadline = time.monotonic()+timeout
    result = {'schema':1,'status':'unknown','observed_at':datetime.now(timezone.utc).isoformat(),
        'evidence_source':'cua_get_state','model_started':False,'browser_action_attempted':False}
    try:
        _initialize(client,deadline)
        started = client.call('thread/start',{'cwd':cwd,'ephemeral':True,'approvalPolicy':'never','sandbox':'read-only'},deadline)
        identity = started.get('thread',{}).get('id')
        if not isinstance(identity,str) or not identity:
            raise CourierError('No owned inventory thread was returned')
        _await_cua(client,identity,deadline)
        observed = client.call('mcpServer/tool/call',{'threadId':identity,'server':'cua_repl','tool':'js',
            'arguments':{'code':'await cua.getState();','title':'Bridge browser availability, read only'}},deadline)
        if observed.get('isError') is True:
            raise CourierError('Read-only browser inventory failed')
        raw=json.dumps(observed,ensure_ascii=False,sort_keys=True)
        result['proof_sha256']=hashlib.sha256(raw.encode('utf-8')).hexdigest()
        objects=[]
        if isinstance(observed.get('structuredContent'),dict):objects.append(observed['structuredContent'])
        decoder=json.JSONDecoder()
        for block in observed.get('content',[]):
            if not isinstance(block,dict) or block.get('type')!='text':continue
            text=block.get('text','')
            for match in re.finditer(r'[\[{]',text):
                try: value,_=decoder.raw_decode(text[match.start():])
                except (ValueError,TypeError):continue
                if isinstance(value,dict):objects.append(value)
        matches=set()
        for obj in objects:
            errors=obj.get('errors',[])
            if isinstance(errors,list) and any('cannot verify browser access without the current turn' in str(x).casefold() for x in errors):
                result['status']='current_turn_required'
                return result
            if isinstance(errors,list) and any('local browser use is disabled' in str(x).casefold() for x in errors):
                result['status']='browser_access_disabled'
                return result
            for browser in obj.get('browsers',[]) if isinstance(obj.get('browsers'),list) else []:
                if (isinstance(browser,dict) and browser.get('type')=='extension' and browser.get('family')=='chrome'
                    and browser.get('metadata',{}).get('extensionInstanceId')==binding.get('extension_instance_id')
                    and browser.get('profileName') in (None,binding.get('profile_name')) and isinstance(browser.get('id'),str)):
                    matches.add(browser['id'])
        result['status']='ready' if len(matches)==1 else 'profile_unavailable'
    except (CourierError,OSError,TimeoutError,ValueError) as exc:
        result['reason_code']='inventory_probe_failed'
    finally:
        client.close()
    return result


def run_supervised(command: list[str], *, cwd: str, env: dict[str, str], stdin_text: str | None,
                   timeout: int, client_factory: Callable[..., Any] = StdioClient,
                   on_event: Callable[[list[dict[str, Any]]], None] | None = None) -> subprocess.CompletedProcess[str]:
    spec = command_spec(command, cwd)
    if not stdin_text:
        raise CourierError("The courier requires one explicit bounded prompt")
    schema_path = Path(spec["schema"])
    if not schema_path.is_file() or schema_path.stat().st_size > 65536:
        raise CourierError("Courier output schema unavailable")
    schema = json.loads(schema_path.read_text(encoding="utf-8-sig"))
    client = client_factory(spec["argv"], cwd=cwd, env=env)
    trace = EventTrace()
    def notification(message):
        trace.notification(message)
        if on_event is not None:
            on_event(trace.events)
    client.on_notification = notification
    deadline = time.monotonic() + timeout
    metadata: dict[str, Any] = {"transport": "private-app-server", "model_started": False, "cleanup": "not_needed"}
    code, timed_out = 1, False
    try:
        _initialize(client, deadline)
        params = {"cwd": spec["cwd"], "approvalPolicy": "never", "sandbox": "read-only",
            **({"model": spec["model"]} if spec.get("model") else {})}
        if spec.get("resume"):
            params["threadId"] = spec["resume"]
            started = client.call("thread/resume", params, deadline)
        else:
            params["ephemeral"] = spec["ephemeral"]
            started = client.call("thread/start", params, deadline)
        thread = started.get("thread", {})
        if not isinstance(thread.get("id"), str) or not thread["id"]:
            raise CourierError("App-server did not identify its created thread")
        if spec.get("resume") and thread["id"] != spec["resume"]:
            raise CourierError("App-server resumed another research thread")
        trace.thread_id = thread["id"]
        metadata["thread_id"] = trace.thread_id
        trace.events.append({"type": "thread.started", "thread_id": trace.thread_id})
        if on_event is not None:
            on_event(trace.events)
        # A real per-thread catalog is checked before any paid model turn.
        server = _await_cua(client, trace.thread_id, deadline)
        metadata.update(cua_status="connected", cua_tools=sorted(server["tools"]))
        params: dict[str, Any] = {"threadId": trace.thread_id, "input": [{"type": "text", "text": stdin_text}],
            "outputSchema": schema, "approvalPolicy": "never", "sandboxPolicy": {"type": "readOnly"}}
        if spec.get("model"):
            params["model"] = spec["model"]
        if spec.get("effort"):
            params["effort"] = spec["effort"]
        metadata["model_started"] = True  # Outcome may be uncertain once turn/start is sent.
        response = client.call("turn/start", params, deadline)
        turn_id = response.get("turn", {}).get("id")
        if not isinstance(turn_id, str) or not turn_id:
            raise CourierError("App-server did not identify its created turn")
        trace.bind_turn(turn_id)
        metadata["turn_id"] = turn_id
        while not trace.completed:
            client.receive(deadline)
        code = 0 if trace.turn_status == "completed" else 1
        if code == 0 and isinstance(trace.final_text, str):
            Path(spec["final"]).write_text(trace.final_text, encoding="utf-8")
    except TimeoutError:
        timed_out, code = True, 124
        metadata["deadline_reached"] = True
    except (CourierError, OSError, ValueError) as exc:
        metadata["error"] = str(exc)[:350]
    finally:
        # Only IDs returned by this client's own thread/start and turn/start
        # can be interrupted/cleaned. No caller-supplied or guessed owner IDs.
        if trace.thread_id and trace.turn_id:
            metadata.update(thread_id=trace.thread_id, turn_id=trace.turn_id)
            needs_interrupt = not trace.completed
            if not trace.completed:
                try:
                    client.call("turn/interrupt", {"threadId": trace.thread_id, "turnId": trace.turn_id}, time.monotonic()+4)
                    metadata["interrupt"] = "acknowledged"
                    stop_deadline = time.monotonic()+4
                    while not trace.completed:
                        client.receive(stop_deadline)
                except (CourierError, OSError, TimeoutError) as exc:
                    metadata["interrupt"] = "unconfirmed"
                    metadata["interrupt_error"] = str(exc)[:200]
            trace.model_phase = False
            try:
                result = client.call("mcpServer/tool/call", {"threadId": trace.thread_id, "server": "cua_repl",
                    "tool": "turn_ended", "arguments": {"hook_event_name": "Interrupt" if timed_out or needs_interrupt else "Stop",
                    "session_id": trace.thread_id, "turn_id": trace.turn_id}}, time.monotonic()+6)
                metadata["cleanup"] = "acknowledged" if result.get("isError") is not True else "rejected"
            except (CourierError, OSError, TimeoutError) as exc:
                metadata["cleanup"], metadata["cleanup_error"] = "unconfirmed", str(exc)[:200]
        client.close()
    if trace.usage is not None:
        metadata["reported_usage"] = trace.usage
    if trace.turn_status is not None:
        metadata["turn_status"] = trace.turn_status
    trace.events.append({"type": "bridge.runner", **metadata})
    stdout = "\n".join(json.dumps(event, ensure_ascii=False) for event in trace.events) + "\n"
    return subprocess.CompletedProcess(command, code, stdout, "".join(client.errors))
