"""Bounded client for the separately authorized Chrome DevTools MCP transport.

This module neither grants browser access nor certifies a browser/account identity.
The trusted enrollment caller must obtain explicit access approval and independently
verify the intended Chrome profile before permitting *any* browser tool (including
list_pages). autoConnect and a running Chrome process are not identity evidence.

initialize/tools/list are metadata-only. Every tool receipt retains the real MCP
request/result, identifies this transport honestly, and never impersonates CUA.
No browser connection is made on import. No retry or durable send policy is here;
the broker must reserve its UUID before actions and recover uncertainty by reading.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import queue
import re
import subprocess
import threading
import time
from typing import Any
from urllib.parse import urlsplit
import uuid


PROVIDER = "chrome-devtools-mcp"
PROTOCOL = "2024-11-05"
SERVER_NAME = "chrome_devtools"
TOOLS = frozenset({"list_pages", "take_snapshot", "click", "fill", "type_text", "press_key", "evaluate_script"})
DEEP_THINK_FUNCTION = '(el) => el.parentElement.getAttribute("aria-pressed")'
ORIGINS = frozenset({"https://chatgpt.com", "https://chat.deepseek.com"})
MAX_LINE = 2 * 1024 * 1024
MAX_RPC_BYTES = 64 * 1024 * 1024


def _json(value: Any) -> bytes:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")


def _hash(value: Any) -> str:
    return hashlib.sha256(_json(value)).hexdigest()


def observed_page_urls(text: str, page_id: int) -> list[str]:
    """Accept the two observed official page-list formats, never title URLs."""
    prefix=r'^'+re.escape(str(page_id))+r': '
    result=[]
    for line in text.splitlines():
        bare=re.fullmatch(prefix+r'(https://\S+?)(?: \[selected\])?$',line)
        titled=re.fullmatch(prefix+r'.+ \((https://\S+)\)(?: \[selected\])?$',line) if bare is None else None
        match=bare or titled
        if match:
            result.append(match.group(1))
    return result


class TransportError(RuntimeError):
    """A bounded transport failure; uncertain actions must not be retried."""


@dataclass(frozen=True)
class ProfileEnrollment:
    """Trusted caller's prerequisite, not proof produced by this MCP client.

    proof_sha256 identifies separately preserved profile verification evidence.
    approval_reference identifies the explicit new-access authorization. A caller
    must not manufacture either from an expected profile name or autoConnect.
    """
    profile_name: str
    approval_reference: str
    proof_sha256: str
    verified_at: str
    browser_access_approved: bool = False
    allowed_page_urls: tuple[str, ...] = ()

    def validate(self, expected_profile: str) -> None:
        try:
            observed = datetime.fromisoformat(self.verified_at.replace("Z", "+00:00"))
            age = (datetime.now(timezone.utc) - observed).total_seconds()
        except (ValueError, TypeError, AttributeError) as exc:
            raise TransportError("Missing independently verified profile enrollment") from exc
        if (self.browser_access_approved is not True or self.profile_name != expected_profile
                or not self.approval_reference.strip() or len(self.approval_reference) > 1000
                or not re.fullmatch("[a-f0-9]{64}", self.proof_sha256) or not 0 <= age <= 900
                or not self.allowed_page_urls or any(not isinstance(u, str) or len(u) > 3000 for u in self.allowed_page_urls)):
            raise TransportError("Explicit browser approval and fresh exact-profile enrollment are required")


@dataclass(frozen=True)
class ProtocolReceipt:
    """Actual correlated wire messages; a successful tool is not a successful send."""
    session_id: str
    request_json: str
    response_json: str
    observed_at: str
    elapsed_seconds: float
    profile_evidence_sha256: str | None

    @property
    def request(self) -> dict:
        return json.loads(self.request_json)

    @property
    def response(self) -> dict:
        return json.loads(self.response_json)

    @property
    def result(self) -> dict:
        return self.response.get("result", {})

    def metadata(self) -> dict:
        """Safe default logging; payloads can contain private page text/prompts."""
        return {"schema": 1, "transport": PROVIDER, "session_id": self.session_id,
                "rpc_id": self.request["id"], "method": self.request["method"],
                "tool": self.request.get("params", {}).get("name"),
                "request_sha256": hashlib.sha256(self.request_json.encode()).hexdigest(),
                "response_sha256": hashlib.sha256(self.response_json.encode()).hexdigest(),
                "observed_at": self.observed_at, "elapsed_seconds": self.elapsed_seconds,
                "profile_evidence_sha256": self.profile_evidence_sha256,
                "rpc_error": "error" in self.response,
                "tool_error": self.result.get("isError") is True}


class StdioMCP:
    """Own only the MCP child. Closing never kills the user's Chrome process."""

    def __init__(self, argv: list[str], *, cwd: str | Path, env: dict[str, str] | None = None,
                 expected_profile: str, enrollment: ProfileEnrollment | None = None,
                 expected_version: str = "1.12.0"):
        if not argv or any(not isinstance(v, str) or not v or "\x00" in v for v in argv):
            raise ValueError("An explicit executable argument array is required")
        if not isinstance(expected_profile, str) or not expected_profile.strip():
            raise ValueError("An exact expected profile is required")
        if enrollment is not None:
            enrollment.validate(expected_profile)
        self.expected_profile, self.enrollment = expected_profile, enrollment
        self.expected_version = expected_version
        self.session_id = str(uuid.uuid4())
        self._lock = threading.Lock()
        self._messages: queue.Queue = queue.Queue(maxsize=64)
        self._closed = False
        self._initialized = False
        self._tools: dict[str, dict] = {}
        self._next_id = 0
        self._last_inventory: ProtocolReceipt | None = None
        self._inventory_at = 0.0
        self._page_grants: dict[int, str] = {}
        self._authorized_once: set[int] = set()
        self._snapshots: dict[int, tuple[ProtocolReceipt, float]] = {}
        self.last_receipt: ProtocolReceipt | None = None
        self.stderr_excerpt = bytearray()
        options = {"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {"start_new_session": True}
        self.process = subprocess.Popen(argv, cwd=str(cwd), env=env, stdin=subprocess.PIPE,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, bufsize=0, **options)
        self._readers = [threading.Thread(target=self._stdout, daemon=True), threading.Thread(target=self._stderr, daemon=True)]
        for reader in self._readers:
            reader.start()

    def _put(self, value: Any) -> bool:
        try:
            self._messages.put(value, timeout=0.1)
            return True
        except queue.Full:
            # A flood must never grow memory or block the reader indefinitely.
            try:
                self._messages.get_nowait()
                self._messages.put_nowait(TransportError("MCP notification buffer overflow"))
            except queue.Empty:
                pass
            return False

    def _stdout(self) -> None:
        try:
            while not self._closed:
                line = self.process.stdout.readline(MAX_LINE + 1)
                if not line:
                    break
                if len(line) > MAX_LINE:
                    raise TransportError("MCP output exceeded its bound")
                try:
                    message = json.loads(line.decode("utf-8"))
                except (ValueError, UnicodeError) as exc:
                    raise TransportError("MCP stdout contained invalid JSON") from exc
                if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
                    raise TransportError("Invalid MCP JSON-RPC envelope")
                if not self._put(message):
                    return
        except (OSError, ValueError, TransportError) as exc:
            self._put(exc if isinstance(exc, TransportError) else TransportError("MCP output closed"))
            return
        self._put(TransportError("MCP process closed its output"))

    def _stderr(self) -> None:
        try:
            while not self._closed:
                part = self.process.stderr.read(4096)
                if not part:
                    break
                remaining = 16384 - len(self.stderr_excerpt)
                if remaining > 0:
                    self.stderr_excerpt.extend(part[:remaining])
        except (OSError, ValueError):
            pass

    def _send(self, message: dict, timeout: float = 10) -> None:
        data = _json(message) + b"\n"
        if len(data) > MAX_LINE:
            raise TransportError("MCP request exceeded its bound")
        if self._closed:
            raise TransportError("MCP client is closed")
        outcome: queue.Queue = queue.Queue(maxsize=1)
        def write():
            try:
                rest = memoryview(data)
                while rest:
                    count = self.process.stdin.write(rest)
                    if not count:
                        raise OSError("Closed input")
                    rest = rest[count:]
                outcome.put(None)
            except (OSError, ValueError) as exc:
                outcome.put(exc)
        threading.Thread(target=write, daemon=True).start()
        try:
            result = outcome.get(timeout=timeout)
        except queue.Empty as exc:
            self.close()
            raise TimeoutError("MCP input timed out; effect is uncertain, no retry") from exc
        if result is not None:
            self.close()
            raise TransportError("MCP input is unavailable") from result

    def _rpc(self, method: str, params: dict, timeout: float) -> ProtocolReceipt:
        if type(timeout) not in (int, float) or not 0 < timeout <= 60:
            raise ValueError("MCP timeout must be within 60 seconds")
        with self._lock:
            self._next_id += 1
            request = {"jsonrpc": "2.0", "id": self._next_id, "method": method, "params": params}
            started = time.monotonic()
            received_bytes = 0
            self._send(request, timeout)
            try:
                while True:
                    left = timeout - (time.monotonic() - started)
                    if left <= 0:
                        raise TimeoutError("MCP call timed out; effect is uncertain, no retry")
                    try:
                        reply = self._messages.get(timeout=left)
                    except queue.Empty as exc:
                        raise TimeoutError("MCP call timed out; effect is uncertain, no retry") from exc
                    if isinstance(reply, Exception):
                        raise reply
                    received_bytes += len(_json(reply))
                    if received_bytes > MAX_RPC_BYTES:
                        raise TransportError("MCP response stream exceeded its per-call bound")
                    if "method" in reply:
                        if "id" in reply:
                            # No sampling, roots, credential prompts, or automatic approval.
                            self._send({"jsonrpc": "2.0", "id": reply["id"], "error": {
                                "code": -32601, "message": "Client requests are not supported"}})
                        continue
                    if type(reply.get("id")) is not int or reply["id"] != request["id"]:
                        raise TransportError("Uncorrelated MCP response")
                    if ("result" in reply) == ("error" in reply):
                        raise TransportError("Invalid MCP result/error envelope")
                    if not isinstance(reply.get("result", reply.get("error")), dict):
                        raise TransportError("MCP response payload must be an object")
                    receipt = ProtocolReceipt(self.session_id, _json(request).decode(), _json(reply).decode(),
                        datetime.now(timezone.utc).isoformat(), round(time.monotonic()-started, 6),
                        self.enrollment.proof_sha256 if self.enrollment else None)
                    self.last_receipt = receipt
                    if "error" in reply:
                        raise TransportError("MCP returned a protocol error; inspect the actual receipt")
                    return receipt
            except (TransportError, TimeoutError, OSError, ValueError):
                try:
                    self._send({"jsonrpc": "2.0", "method": "notifications/cancelled",
                                "params": {"requestId": request["id"], "reason": "Bounded client stopped"}})
                except (TransportError, OSError):
                    pass
                self.close()
                raise

    def initialize(self, *, timeout: float = 15) -> ProtocolReceipt:
        if self._initialized:
            raise TransportError("MCP client already initialized")
        receipt = self._rpc("initialize", {"protocolVersion": PROTOCOL, "capabilities": {},
            "clientInfo": {"name": "lupita-devtools-transport", "version": "1.0.0"}}, timeout)
        result = receipt.result
        server = result.get("serverInfo", {})
        if (result.get("protocolVersion") != PROTOCOL or server.get("name") != SERVER_NAME
                or server.get("version") != self.expected_version
                or not isinstance(result.get("capabilities", {}).get("tools"), dict)):
            self.close()
            raise TransportError("Unexpected MCP server identity, version or protocol")
        self._send({"jsonrpc": "2.0", "method": "notifications/initialized"})
        self._initialized = True
        return receipt

    def list_tools(self, *, timeout: float = 15) -> tuple[list[dict], ProtocolReceipt]:
        if not self._initialized:
            raise TransportError("Initialize the MCP client first")
        receipt = self._rpc("tools/list", {}, timeout)
        rows = receipt.result.get("tools")
        if not isinstance(rows, list) or len(rows) > 256 or receipt.result.get("nextCursor"):
            raise TransportError("Invalid or paginated tool registry")
        selected = {}
        for row in rows:
            if not isinstance(row, dict) or not isinstance(row.get("name"), str):
                raise TransportError("Invalid MCP tool definition")
            name = row["name"]
            if name not in TOOLS:
                continue
            if name in selected or not isinstance(row.get("inputSchema"), dict):
                raise TransportError("Ambiguous MCP tool definition")
            selected[name] = row
        self._tools = selected
        return list(selected.values()), receipt

    def authorize_page(self, page_id: int, inventory: ProtocolReceipt) -> str:
        """Grant only an exact advisor page observed by this client, never a guess."""
        if (inventory is not self._last_inventory or inventory.session_id != self.session_id
                or time.monotonic() - self._inventory_at > 60 or type(page_id) is not int):
            raise TransportError("A fresh own list_pages receipt is required")
        text = "\n".join(b.get("text", "") for b in inventory.result.get("content", []) if b.get("type") == "text")
        urls = observed_page_urls(text,page_id)
        if len(urls) != 1:
            raise TransportError("Page ID was not uniquely observed")
        parsed = urlsplit(urls[0])
        origin = parsed.scheme + "://" + parsed.netloc
        if origin not in ORIGINS or parsed.username or parsed.password:
            raise TransportError("Page is outside the two enrolled advisor origins")
        if page_id not in self._authorized_once and urls[0] not in self.enrollment.allowed_page_urls:
            raise TransportError("Page is not an independently verified personal-profile anchor")
        if page_id in self._authorized_once:
            previous = urlsplit(self._page_grants[page_id])
            if previous.scheme + "://" + previous.netloc != origin:
                raise TransportError("Approved page changed advisor origin")
        self._page_grants[page_id] = urls[0]
        self._authorized_once.add(page_id)
        return urls[0]

    def call_tool(self, name: str, arguments: dict, *, timeout: float = 20) -> ProtocolReceipt:
        if self.enrollment is None:
            raise TransportError("Browser tools require explicit approved profile enrollment")
        # Enrollment was checked before this owned MCP session began. It is not
        # a reusable grant for a new process; only preverified anchor page IDs
        # can continue as their same-session conversation URLs change.
        if not self._initialized or name not in TOOLS or name not in self._tools:
            raise TransportError("Tool is not in the initialized restricted allowlist")
        self._validate_arguments(name, arguments)
        receipt = self._rpc("tools/call", {"name": name, "arguments": arguments}, timeout)
        result = receipt.result
        if (not isinstance(result.get("content"), list)
                or any(not isinstance(b, dict) or b.get("type") != "text" or not isinstance(b.get("text"), str)
                       for b in result["content"])):
            self.close()
            raise TransportError("Unexpected tool content; actual receipt retained")
        if result.get("isError") is True:
            raise TransportError("MCP tool failed; effect is uncertain, no retry")
        if name == "list_pages":
            self._last_inventory, self._inventory_at = receipt, time.monotonic()
        elif name == "take_snapshot":
            self._snapshots[arguments['pageId']] = (receipt, time.monotonic())
        elif name in {'click','fill','type_text','press_key'}:
            self._snapshots.pop(arguments['pageId'], None)
        return receipt

    def read_deep_think(self, page_id: int, uid: str, *, timeout: float = 20) -> ProtocolReceipt:
        """Read only the rendered toggle's aria-pressed via its observed UID."""
        return self.call_tool('evaluate_script', {'pageId':page_id,'function':DEEP_THINK_FUNCTION,
            'args':[uid]}, timeout=timeout)

    def _validate_arguments(self, name: str, args: dict) -> None:
        if not isinstance(args, dict):
            raise TransportError("Tool arguments must be an object")
        allowed = {"list_pages": set(), "take_snapshot": {"pageId", "verbose"},
            "click": {"pageId", "uid", "includeSnapshot"}, "fill": {"pageId", "uid", "value", "includeSnapshot"},
            "type_text": {"pageId", "text"}, "press_key": {"pageId", "key", "includeSnapshot"},
            "evaluate_script": {"pageId", "function", "args"}}[name]
        if set(args) - allowed:
            raise TransportError("Tool arguments include a forbidden capability")
        if name == "list_pages":
            return
        page_id = args.get("pageId")
        if (type(page_id) is not int or page_id not in self._page_grants
                or time.monotonic() - self._inventory_at > 60):
            raise TransportError("Target page lacks a fresh advisor-origin grant")
        # Re-observe the exact allowed page in the current inventory. A different
        # profile on the same origin cannot acquire a grant by origin alone.
        self.authorize_page(page_id, self._last_inventory)
        if name == 'evaluate_script':
            arguments=args.get('args')
            if (urlsplit(self._page_grants[page_id]).hostname != 'chat.deepseek.com'
                    or args.get('function') != DEEP_THINK_FUNCTION or not isinstance(arguments,list)
                    or len(arguments)!=1 or not isinstance(arguments[0],str)):
                raise TransportError('Only the exact visible DeepThink toggle read is permitted')
            snapshot, observed = self._snapshots.get(page_id, (None, 0))
            if snapshot is None or time.monotonic()-observed > 60:
                raise TransportError('DeepThink read requires a fresh actual page snapshot')
            body='\n'.join(block['text'] for block in snapshot.result['content'])
            pattern=r'^\s*uid='+re.escape(arguments[0])+r' (?:(?:StaticText|generic|button) )?"(?:Pensamiento Profundo|DeepThink)"(?:\s.*)?$'
            if len(re.findall(pattern,body,re.M))!=1:
                raise TransportError('DeepThink UID is not grounded in the visible toggle')
        for flag in ("verbose", "includeSnapshot"):
            if flag in args and type(args[flag]) is not bool:
                raise TransportError("Invalid boolean argument")
        if name in {"click", "fill"} and (not isinstance(args.get("uid"), str)
                or not re.fullmatch(r"[0-9]+_[0-9]+", args["uid"])):
            raise TransportError("An observed snapshot UID is required")
        field = "value" if name == "fill" else "text" if name == "type_text" else None
        if field and (not isinstance(args.get(field), str) or len(args[field].encode("utf-8")) > 240000 or "\x00" in args[field]):
            raise TransportError("Invalid bounded text argument")
        if name == "press_key" and args.get("key") not in {"Enter", "Escape", "Tab"}:
            raise TransportError("Only explicit Enter/Escape/Tab actions are allowed")

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        # Stop the owned child first, unblocking a stalled stdin writer. Never
        # terminate the user's browser or any process selected by name.
        for action in (None, self.process.terminate, self.process.kill):
            try:
                if action and self.process.poll() is None:
                    action()
                self.process.wait(timeout=1)
                break
            except (OSError, subprocess.TimeoutExpired):
                continue
        for pipe in (self.process.stdin, self.process.stdout, self.process.stderr):
            try:
                pipe.close()
            except (OSError, ValueError):
                pass

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()
