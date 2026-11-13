"""Read-only own-project session observation for an already-running statusline.

Only the registered own PID and its unique owned native log are inspected.
No registry, quota, provider, browser, process or project state is modified.
"""
from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import os
from pathlib import Path
import re
import sys
import types

sys.dont_write_bytecode = True
PROJECT = 'station'
WORKSPACE = 'D:\\LupItA-Work\\LUPITA-STATION'
CONTROL = Path('C:\\AI-Control\\projects\\station')
PARSER_SOURCE = Path('C:\\AI-Control\\projects\\station\\chat\\session-runtime\\remote_registry.py')
PARSER_SHA256 = '9f118e0722825c1c6ba2b0bfb22fecd334362397a5608fb4b3eb233aa7e1caec'
UUID = r"[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}"
URL_RE = re.compile(r"https://antigravity\.google\.com/r/" + UUID + r"-v2\Z")
LOG_RE = re.compile(r"([0-9]{8}T[0-9]{6})-([0-9a-f]{32})\.log\Z")
MAX_LOG_BYTES = 8 * 1024 * 1024


def plain(path: Path, boundary: Path) -> Path:
    path, boundary = Path(path).absolute(), Path(boundary).absolute()
    if not path.is_relative_to(boundary) or path.resolve() != path:
        raise ValueError("outside_or_redirected_log")
    for part in (path, *path.parents):
        if part.is_symlink() or getattr(part, "is_junction", lambda: False)():
            raise ValueError("redirected_log")
    return path


def process_alive(pid: int, started: datetime) -> bool | None:
    """Query one registered Windows PID, checking creation time against reuse."""
    if os.name != "nt":
        return None
    import ctypes
    from ctypes import wintypes
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.GetExitCodeProcess.argtypes = (wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD))
    kernel.GetExitCodeProcess.restype = wintypes.BOOL
    kernel.GetProcessTimes.argtypes = (wintypes.HANDLE,) + (ctypes.POINTER(wintypes.FILETIME),) * 4
    kernel.GetProcessTimes.restype = wintypes.BOOL
    kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
    kernel.CloseHandle.restype = wintypes.BOOL
    handle = kernel.OpenProcess(0x1000, False, pid)  # QUERY_LIMITED_INFORMATION only.
    if not handle:
        return False if ctypes.get_last_error() == 87 else None
    try:
        code = wintypes.DWORD()
        if not kernel.GetExitCodeProcess(handle, ctypes.byref(code)):
            return None
        if code.value != 259:  # STILL_ACTIVE
            return False
        creation, exit_time, kernel_time, user_time = (wintypes.FILETIME() for _ in range(4))
        if not kernel.GetProcessTimes(handle, *(ctypes.byref(x) for x in (creation, exit_time, kernel_time, user_time))):
            return None
        ticks = (creation.dwHighDateTime << 32) | creation.dwLowDateTime
        epoch = ticks / 10_000_000 - 11_644_473_600
        return abs(epoch - started.timestamp()) <= 30
    finally:
        kernel.CloseHandle(handle)


def monitor_factory(control: Path):
    """Load the installed private parser; do not call any registry writer."""
    if Path(control) != CONTROL:
        raise ValueError("unapproved_control_root")
    source = plain(PARSER_SOURCE, CONTROL)
    if source.stat().st_size > 128 * 1024:
        raise ValueError("bounded_parser")
    raw = source.read_bytes()
    if hashlib.sha256(raw).hexdigest() != PARSER_SHA256:
        raise ValueError("private_parser_drift")
    # Compile the verified bytes, preventing a second mutable read by a loader.
    module = types.ModuleType("own_readonly_connection_parser")
    module.__file__ = str(source)
    exec(compile(raw, str(source), "exec"), module.__dict__)
    return module.ConnectionMonitor


def observe_row(record: object, control: Path, *, make_monitor=None,
                alive=process_alive, max_bytes=MAX_LOG_BYTES) -> dict:
    row = dict(record) if isinstance(record, dict) else {}
    saved_url = row.get("url", "")
    saved_url = saved_url if isinstance(saved_url, str) and URL_RE.fullmatch(saved_url) else ""
    result = {**row, "enabled": False, "url": saved_url, "connection_status": "unknown"}
    try:
        if Path(control) != CONTROL:
            raise ValueError("unapproved_control_root")
        pid = row.get("pid")
        conversation = row.get("conversation_id")
        token = row.get("session_token")
        if type(pid) is not int or pid <= 0 or pid > 0xFFFFFFFF:
            raise ValueError("invalid_pid")
        if not isinstance(conversation, str) or not re.fullmatch(UUID, conversation):
            raise ValueError("invalid_conversation")
        if not isinstance(token, str) or not re.fullmatch(r"[0-9a-f]{32}|" + UUID, token):
            raise ValueError("invalid_token")
        started = datetime.fromisoformat(row.get("started_utc", ""))
        if started.tzinfo is None:
            raise ValueError("invalid_start_time")
        directory = CONTROL / "runtime/remote-sessions" / PROJECT
        value = row.get("log_file")
        if not isinstance(value, str):
            raise ValueError("invalid_log")
        path = plain(Path(value), directory)
        name = LOG_RE.fullmatch(path.name)
        if (path.parent != directory or name is None
                or name.group(2) != token.replace("-", "")
                ):
            raise ValueError("unowned_log")
        stamped = datetime.strptime(name.group(1), "%Y%m%dT%H%M%S").replace(tzinfo=timezone.utc)
        if not 0 <= (started.astimezone(timezone.utc)-stamped).total_seconds() <= 60:
            raise ValueError("unowned_log_time")
        if path.stat().st_size > max_bytes:
            raise ValueError("log_exceeds_read_budget")
        live = alive(pid, started)
        if live is False or row.get("connection_status") == "stopped":
            result["connection_status"] = "disconnected"
            result["process_status"] = "stopped"
            return result
        if live is not True:
            raise ValueError("process_liveness_unverified")
        factory = make_monitor if make_monitor is not None else monitor_factory(control)
        monitor = factory(pid, WORKSPACE, conversation)
        polls = max(1, (max_bytes + monitor.MAX_POLL_BYTES - 1) // monitor.MAX_POLL_BYTES)
        state = {"enabled": False, "connection_status": "unknown", "url": ""}
        for _ in range(polls):
            state = monitor.poll(path)
            if monitor.offset == path.stat().st_size:
                break
        else:
            raise ValueError("log_exceeds_read_budget")
        if monitor.conversations != {conversation}:
            raise ValueError("native_conversation_unverified")
        url = state.get("url", "")
        result.update(enabled=state.get("enabled") is True,
                      connection_status=state.get("connection_status", "unknown"),
                      url=url if isinstance(url, str) and URL_RE.fullmatch(url) else saved_url)
        return result
    except Exception:
        return result


def observe_remote(remote: object, project: str | None, control: Path, **options) -> dict:
    """Return an overlay for rendering; peers and the source are left untouched."""
    result = dict(remote) if isinstance(remote, dict) else {}
    if project != PROJECT:
        return result
    rows = result.get("sessions", {})
    rows = dict(rows) if isinstance(rows, dict) else {}
    rows[PROJECT] = observe_row(rows.get(PROJECT), Path(control), **options)
    result["sessions"] = rows
    return result
