"""Register one project remote session from its own validated AGY runtime log.

Callers must supply a unique log for the spawned process. Never pass cli.log or
an old shared timestamp log: concurrent AGY processes can overwrite those logs.
"""
from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
import json
import ntpath
import os
from pathlib import Path
import re
import tempfile
import time
from typing import Iterator
import uuid

# Populated only by the sealed project_launcher after descriptor validation.
PROJECTS = frozenset()
UUID = r"[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}"
REMOTE = UUID + r"-v2"
URL_RE = re.compile(r"https://antigravity\.google\.com/r/" + REMOTE + r"\Z")
PREFIX = r"^[IWEF]\d{4} \d{2}:\d{2}:\d{2}\.\d+\s+\d+ "
PID_RE = re.compile(PREFIX + r"server\.go:\d+\] Starting language server process with pid ([1-9][0-9]*)\s*$", re.M)
WORKSPACE_RE = re.compile(PREFIX + r"server\.go:\d+\] Creating CLI server backend: product=antigravity workspaceDirs=\[([^\]\r\n]+)\] appDataDir=", re.M)
REMOTE_RE = re.compile(PREFIX + r"remote_control_v2\.go:\d+\] \[remote-control-(" + REMOTE + r")\]", re.M)
CONNECTED_RE = re.compile(PREFIX + r"remote_control_v2\.go:\d+\] \[remote-control-(" + REMOTE + r")\] Connection status: Connected\s*$", re.M)
REMOTE_LINE_RE = re.compile(PREFIX + r"remote_control_v2\.go:\d+\] \[remote-control-(" + REMOTE + r")\] (.*)$")
CONVERSATION_RE = re.compile(PREFIX + r"conversation_manager\.go:\d+\] (?:Created|Streaming) conversation (" + UUID + r")\b")


def _workspace(value: str) -> str | None:
    if not isinstance(value, str) or not value or any(ord(c) < 32 for c in value):
        return None
    value = value.replace("/", "\\")
    drive, tail = ntpath.splitdrive(value)
    if len(drive) != 2 or drive[1] != ":" or not drive[0].isalpha() or not tail.startswith("\\"):
        return None
    if any(c in '<>:"|?*' for c in tail):
        return None
    if any(p not in ("", ".", "..") and p.endswith((".", " ")) for p in tail.split("\\")):
        return None
    return ntpath.normpath(value).casefold()


class ConnectionMonitor:
    """Bounded, incremental native-log parser; quiet connections stay connected.

    One poll reads at most 1 MiB, retaining at most one 64 KiB partial line.
    While behind, on unreadable logs, or after log replacement/truncation, the
    caller must publish unknown until current, complete, validated evidence exists.
    """
    MAX_POLL_BYTES = 1024 * 1024
    MAX_LINE_BYTES = 64 * 1024

    def __init__(self, expected_pid: int, expected_workspace: str, expected_conversation: str | None = None):
        if isinstance(expected_pid, bool) or not isinstance(expected_pid, int) or expected_pid <= 0:
            raise ValueError("Expected process ID is invalid")
        self.expected_pid = str(expected_pid)
        self.expected_workspace = _workspace(expected_workspace)
        if self.expected_workspace is None:
            raise ValueError("Expected workspace is invalid")
        if expected_conversation is not None and not re.fullmatch(UUID, expected_conversation):
            raise ValueError("Expected conversation is invalid")
        self.expected_conversation = expected_conversation
        self._identity = None
        self._reset()

    def _reset(self) -> None:
        self.offset = 0
        self._pending = b""
        self._discard_line = False
        self._pids: set[str] = set()
        self._workspaces: set[str | None] = set()
        self._remote_ids: set[str] = set()
        self.conversations: set[str] = set()
        self._state = "starting"
        self._invalid = False

    def _line(self, line: bytes) -> None:
        if self._invalid:
            return  # No reason to accumulate more identities after contamination.
        text = line.decode("utf-8", errors="replace").rstrip("\r")
        match = PID_RE.fullmatch(text)
        if match:
            self._pids.add(match.group(1))
        match = WORKSPACE_RE.match(text)
        if match:
            self._workspaces.add(_workspace(match.group(1)))
        match = CONVERSATION_RE.match(text)
        if match:
            self.conversations.add(match.group(1))
        match = REMOTE_LINE_RE.fullmatch(text)
        if match:
            remote_id, message = match.groups()
            self._remote_ids.add(remote_id)
            if message == "Connection status: Connected":
                self._state = "connected"
            elif (message.startswith("WebChannel OnClose callback triggered")
                  or message.startswith("WebChannel error callback triggered:")
                  or message.startswith("Connection loop exited:")
                  or message.startswith("Connection ended")
                  or re.match(r"Reconnection attempt \d+ failed\. Retrying", message)
                  or re.fullmatch(r"No inbound traffic from server for [0-9hms.]+; assuming dead tunnel and closing", message)
                  or message in {"Connection status: Reconnecting", "Connection status: Connecting"}
                  or message.startswith("Starting V2 remote control connection to:")):
                self._state = "reconnecting"
            elif message == "Connection status: Disconnected":
                self._state = "disconnected"
            elif message.startswith("Connection status:"):
                self._state = "unknown"
        # A conflicting native identity poisons this file generation permanently.
        self._invalid |= (not self._pids <= {self.expected_pid}
                          or not self._workspaces <= {self.expected_workspace}
                          or len(self._remote_ids) > 1 or len(self.conversations) > 1
                          or self.expected_conversation is not None
                          and not self.conversations <= {self.expected_conversation})

    def feed(self, data: bytes) -> None:
        """Process only complete lines; never interpret an oversized line's tail."""
        pieces = data.split(b"\n")
        for index, piece in enumerate(pieces):
            complete = index < len(pieces) - 1
            if not self._discard_line:
                if len(self._pending) + len(piece) > self.MAX_LINE_BYTES:
                    # We cannot classify this line safely. Fail closed until a
                    # later complete native event supplies current state again.
                    self._pending = b""
                    self._discard_line = True
                    self._state = "unknown"
                else:
                    self._pending += piece
            if complete:
                if not self._discard_line:
                    self._line(self._pending)
                self._pending = b""
                self._discard_line = False

    def snapshot(self, *, current: bool = True) -> dict:
        valid = (not self._invalid and self._pids == {self.expected_pid}
                 and self._workspaces == {self.expected_workspace} and len(self._remote_ids) == 1)
        state = self._state if current and valid else "unknown"
        url = "https://antigravity.google.com/r/" + next(iter(self._remote_ids)) if valid else ""
        return {"enabled": state == "connected", "url": url, "connection_status": state}

    def poll(self, path: Path) -> dict:
        """Read only appended bytes. Errors are visible, never a stale TRUE."""
        try:
            with path.open("rb") as source:
                info = os.fstat(source.fileno())
                identity = (info.st_dev, info.st_ino)
                if identity != self._identity or info.st_size < self.offset:
                    self._reset()
                    self._identity = identity
                source.seek(self.offset)
                data = source.read(self.MAX_POLL_BYTES)
                self.offset += len(data)
                self.feed(data)
                current = os.fstat(source.fileno()).st_size == self.offset
            return self.snapshot(current=current)
        except OSError:
            return self.snapshot(current=False)


def parse_connection(text: str, expected_pid: int, expected_workspace: str) -> str | None:
    """Compatibility parser: only the latest valid native state can be connected."""
    if not isinstance(text, str):
        return None
    try:
        monitor = ConnectionMonitor(expected_pid, expected_workspace)
    except ValueError:
        return None
    # Unlike a live file, the supplied string is a complete observation.
    monitor.feed((text + "\n").encode("utf-8"))
    state = monitor.snapshot()
    return state["url"] if state["enabled"] else None


def _uuid(value: object) -> bool:
    if not isinstance(value, str):
        return False
    try:
        parsed = uuid.UUID(value)
        return value in (str(parsed), parsed.hex)
    except (ValueError, AttributeError):
        return False


@contextmanager
def _registry_lock(path: Path, timeout: float = 2.0) -> Iterator[None]:
    """Coordinate all Python writers using a sibling lock held through replace."""
    with path.open("a+b") as handle:
        if handle.seek(0, os.SEEK_END) == 0:
            handle.write(b"\0")
            handle.flush()
        deadline = time.monotonic() + timeout
        locked = False
        while not locked:
            try:
                handle.seek(0)
                if os.name == "nt":
                    import msvcrt
                    msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                locked = True
            except OSError:
                if time.monotonic() >= deadline:
                    raise TimeoutError("Remote registry is busy") from None
                time.sleep(0.025)
        try:
            yield
        finally:
            handle.seek(0)
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def update_session(control_root: str | Path, project: str, record: dict, expected_token: str | None = None) -> bool:
    """Atomic merge, preserving peers; a token mismatch leaves the file unchanged.

    Invalid arguments raise ValueError. Unreadable, malformed, or busy registries
    return False instead of replacing state. Every shared-registry writer must use
    this lock; a PowerShell File.Replace without the lock is not coordinated.
    """
    if project not in PROJECTS:
        raise ValueError("Unknown remote project")
    if not isinstance(record, dict) or not isinstance(record.get("enabled"), bool):
        raise ValueError("A Boolean enabled field is required")
    if not _uuid(record.get("session_token")):
        raise ValueError("A canonical UUID session token is required")
    if expected_token is not None and not _uuid(expected_token):
        raise ValueError("Invalid expected session token")
    remote_url = record.get("url", "")
    if not isinstance(remote_url, str) or (remote_url and not URL_RE.fullmatch(remote_url)):
        raise ValueError("Invalid remote URL")
    pid = record.get("pid")
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
        raise ValueError("A positive child process ID is required")
    unknown_start = (record.get("conversation_id") == "" and record.get("connection_status") == "starting" and not record["enabled"] and not remote_url)
    if not unknown_start and not _uuid(record.get("conversation_id")):
        raise ValueError("A canonical conversation UUID is required")
    outgoing = dict(record)
    outgoing["url"] = remote_url
    outgoing["updated_utc"] = datetime.now(timezone.utc).isoformat()
    # Validate serializability before taking the lock.
    json.dumps(outgoing, allow_nan=False)
    directory = Path(control_root) / "runtime"
    temporary: str | None = None
    try:
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / "remote-control.json"
        with _registry_lock(directory / "remote-control.json.lock"):
            if path.exists():
                state = json.loads(path.read_text(encoding="utf-8-sig"))
                if not isinstance(state, dict) or not isinstance(state.get("sessions"), dict):
                    return False
            else:
                state = {"schema": 1, "sessions": {}}
            existing = state["sessions"].get(project)
            if expected_token is not None and (not isinstance(existing, dict) or existing.get("session_token") != expected_token):
                return False
            state["sessions"][project] = outgoing
            with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", newline="\n", prefix="remote-control-", suffix=".tmp", dir=directory, delete=False) as handle:
                temporary = handle.name
                json.dump(state, handle, ensure_ascii=False, indent=2, allow_nan=False)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, path)
            temporary = None
        return True
    except (OSError, ValueError, TimeoutError):
        return False
    finally:
        if temporary is not None:
            try:
                os.unlink(temporary)
            except OSError:
                pass
