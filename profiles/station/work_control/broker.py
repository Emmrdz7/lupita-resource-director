"""Loopback, capability-authenticated browser mediation for one task.

No config writes, self-approval, shell, cookies, or arbitrary network proxying.
Tokens exist in memory only, never in command.json or task/event logs.
"""
from __future__ import annotations

import json
import copy
import os
import secrets
import threading
import time
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Iterator
from urllib.error import HTTPError
from urllib.parse import urlparse
from urllib.request import Request, ProxyHandler, build_opener

from .authority import controller_scope
from .config import ConfigError, normalize_project

READ_COMMANDS = {"browser-status", "browser-tabs", "browser-snapshot", "browser-find"}
ALLOWED_COMMANDS = READ_COMMANDS | {"browser-act"}


def _dispatch(scope: dict[str, Any], payload: dict[str, Any]) -> dict[str, Any]:
    from . import browser_control as b
    if set(payload) - {"command", "project", "arguments"}:
        raise ConfigError("Unknown broker request field")
    project = normalize_project(str(payload.get("project", "")))
    if project != scope["project"]:
        raise ConfigError("Cross-project broker request rejected")
    command = payload.get("command")
    if command not in ALLOWED_COMMANDS:
        raise ConfigError("Broker operation is not granted")
    args = payload.get("arguments", {})
    if not isinstance(args, dict):
        raise ConfigError("Broker arguments must be an object")
    if scope.get("revoked") or scope.get("state") != "RUNNING" or float(scope["expires_at"]) <= time.time():
        raise ConfigError("Task capability has expired")
    with controller_scope(scope):
        if command == "browser-status":
            if args: raise ConfigError("Unexpected status arguments")
            return b.browser_status(project)
        if command == "browser-tabs":
            if set(args) - {"max_chars"}: raise ConfigError("Unexpected tabs arguments")
            return b.browser_tabs(project, **args)
        if command == "browser-snapshot":
            if set(args) - {"max_chars"}: raise ConfigError("Unexpected snapshot arguments")
            return b.browser_snapshot(project, **args)
        if command == "browser-find":
            if set(args) - {"text", "max_chars"}: raise ConfigError("Unexpected find arguments")
            return b.browser_find(project, **args)
        if scope.get("mode") != "browser":
            raise ConfigError("This task did not grant browser interaction")
        if set(args) - {"action", "target", "value", "url", "tab", "max_chars"}:
            raise ConfigError("Unexpected action arguments")
        return b.browser_action(project, **args)


@contextmanager
def task_broker(packet: Any, timeout: int) -> Iterator[dict[str, str]]:
    from .browser_control import load_browser
    config = load_browser()
    record = config.get("projects", {}).get(packet.project, {})
    capability = secrets.token_urlsafe(40)
    revoked = threading.Event()
    serial = threading.Lock()
    scope = {
        "task_id": packet.packet_id, "packet_id": packet.packet_id,
        "project": packet.project, "root": packet.root, "mode": packet.mode,
        "session": record.get("session"), "state": "RUNNING",
        "approval_mode": packet.route.get("approval_mode", "normal"),
        "expires_at": time.time() + max(1, min(timeout + 30, 86400)),
        "allowed_origins": list(record.get("allowed_origins", [])),
        "noncommunication_origins": list(record.get("noncommunication_origins", [])),
        "staging_fields": copy.deepcopy(record.get("staging_fields", [])),
        "business_controls": copy.deepcopy(record.get("business_controls", [])),
    }

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args: Any) -> None:
            pass

        def do_POST(self) -> None:
            status = 200
            try:
                # Drain a bounded request body before returning a denial. On
                # Windows closing a socket with unread bytes can reset it and
                # hide the denial response from the client.
                self.connection.settimeout(5)
                length = int(self.headers.get("Content-Length", "0"))
                if not 0 < length <= 65536:
                    raise ConfigError("Invalid broker request size")
                raw_body = self.rfile.read(length)
                if len(raw_body) != length:
                    raise ConfigError("Incomplete broker request")
                if self.path != "/v1/browser" or revoked.is_set():
                    raise ConfigError("Task broker is unavailable")
                supplied = self.headers.get("Authorization", "")
                if not secrets.compare_digest(supplied, "Bearer " + capability):
                    raise ConfigError("Invalid task capability")
                if self.headers.get("Origin"):
                    raise ConfigError("Browser-origin requests are not accepted")
                payload = json.loads(raw_body)
                if not isinstance(payload, dict): raise ConfigError("Invalid request")
                with serial:
                    # Authentication before waiting is insufficient: a queued
                    # request may outlive the capability and controller task.
                    if revoked.is_set():
                        raise ConfigError("Task capability was revoked")
                    result = _dispatch(scope, payload)
                response = {"ok": True, "result": result}
            except (ConfigError, ValueError, TypeError) as exc:
                status, response = 403, {"ok": False, "error": str(exc)}
            except Exception:
                status, response = 500, {"ok": False, "error": "Browser operation failed; inspect controller evidence."}
            data = json.dumps(response, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    server.block_on_close = False
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield {"AI_CONTROL_BROKER_URL": f"http://127.0.0.1:{server.server_port}/v1/browser",
               "AI_CONTROL_BROKER_TOKEN": capability}
    finally:
        revoked.set()
        scope["revoked"] = True
        # Revocation prevents new/queued requests, but cannot undo an operation
        # already in flight. Never let that operation block task closure forever.
        uncertain = []
        acquired = serial.acquire(timeout=2)
        if acquired:
            serial.release()
        else:
            uncertain.append("own_broker_operation_still_in_flight")
        shutdown = threading.Thread(target=server.shutdown, daemon=True)
        shutdown.start()
        shutdown.join(timeout=1)
        if shutdown.is_alive():
            uncertain.append("own_broker_shutdown_unconfirmed")
        server.server_close()
        thread.join(timeout=1)
        if thread.is_alive():
            uncertain.append("own_broker_listener_exit_unconfirmed")
        if uncertain:
            raise ConfigError("Task capability revoked; in-flight effects remain uncertain: " + ",".join(uncertain))


def forward_browser(command: str, project: str, arguments: dict[str, Any]) -> dict[str, Any]:
    url = os.environ.get("AI_CONTROL_BROKER_URL", "")
    token = os.environ.get("AI_CONTROL_BROKER_TOKEN", "")
    parsed = urlparse(url)
    if parsed.scheme != "http" or parsed.hostname != "127.0.0.1" or parsed.path != "/v1/browser" or not token:
        raise ConfigError("No valid controller broker is attached to this task")
    request = Request(url, method="POST", data=json.dumps({"command": command,
        "project": project, "arguments": arguments}).encode("utf-8"),
        headers={"Content-Type": "application/json", "Authorization": "Bearer " + token})
    try:
        with build_opener(ProxyHandler({})).open(request, timeout=60) as response:
            payload = json.load(response)
    except HTTPError as exc:
        try: detail = json.load(exc).get("error", "Broker denied operation")
        except Exception: detail = "Broker denied operation"
        raise ConfigError(detail) from exc
    if not payload.get("ok"): raise ConfigError("Broker failed")
    return payload["result"]
