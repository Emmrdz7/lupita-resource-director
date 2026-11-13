"""Keep an AGY conversation on its console; isolate logs and register its URL."""
from __future__ import annotations

import argparse
from contextlib import closing
from datetime import datetime, timezone
import json
import msvcrt
import os
from pathlib import Path
import re
import shutil
import signal
import sqlite3
import subprocess
import sys
import threading
import uuid

from remote_registry import ConnectionMonitor, update_session
from stderr_filter import StderrFilter

ROOTS = {}  # Set by the sealed project launcher entry.


def drain_stderr(source, stderr_log: Path, forward, filter_instance: StderrFilter) -> None:
    """Filter only bytes successfully copied to this session's diagnostic log."""
    raw = None
    try:
        raw = stderr_log.open("ab", buffering=0)
    except OSError:
        forward(b"[launcher] Diagnostic log unavailable; terminal remains active.\n")
    try:
        while True:
            data = os.read(source.fileno(), 4096)
            if not data:
                break
            if raw is not None:
                try:
                    if raw.write(data) != len(data):
                        raise OSError("Incomplete diagnostic log write")
                except OSError:
                    try:
                        raw.close()
                    except OSError:
                        pass
                    raw = None
                    forward(b"[launcher] Diagnostic log write failed; terminal remains active.\n")
            if raw is None:
                # Release any incomplete candidate before forwarding the current
                # bytes. After a logging failure, nothing else may be suppressed.
                forward(filter_instance.finish())
                forward(data)
            else:
                forward(filter_instance.feed(data))
    finally:
        forward(filter_instance.finish())
        if raw is not None:
            try:
                raw.close()
            except OSError:
                forward(b"[launcher] Diagnostic log close failed.\n")


def connection_record(record: dict, state: dict) -> dict:
    """Keep the session's validated link while publishing its current state."""
    return {**record, "enabled": state["enabled"],
            "url": state["url"] or record["url"],
            "connection_status": state["connection_status"]}


def verify_conversation(conversation: str, root: Path) -> None:
    if str(uuid.UUID(conversation)) != conversation:
        raise ValueError("Invalid conversation identifier")
    database = Path.home() / ".gemini/antigravity-cli/conversation_summaries.db"
    with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True, timeout=2)) as connection:
        row = connection.execute("SELECT workspace_uris, killed FROM conversation_summaries WHERE conversation_id=?", (conversation,)).fetchone()
    if not row or row[1]:
        raise ValueError("Conversation does not belong to this project or is unavailable")
    try:
        workspaces = json.loads(row[0])
    except (TypeError, ValueError):
        raise ValueError("Saved conversation has no valid workspace metadata") from None
    if (not isinstance(workspaces, list)
            or not all(isinstance(value, str) for value in workspaces)
            or root.as_uri().casefold().rstrip("/") not in
            [value.casefold().rstrip("/") for value in workspaces]):
        raise ValueError("Conversation does not belong to this project or is unavailable")
    if not (database.parent / "conversations" / (conversation + ".db")).is_file():
        raise ValueError("Saved conversation is unavailable")


def verify_fresh_conversation(conversation: str, root: Path, monitor: ConnectionMonitor,
                              state: dict, log: Path, pid: int) -> str:
    """Bind a just-created empty session from its own current native evidence.

    AGY does not populate summary workspace_uris until the first message. This
    exception is unavailable to --conversation/resume and never accepts a
    conflicting or missing summary, foreign workspace, dead row or missing DB.
    """
    expected = ConnectionMonitor(pid, str(root))
    if (monitor.expected_pid != expected.expected_pid
            or monitor.expected_workspace != expected.expected_workspace
            or monitor.expected_conversation is not None
            or monitor.conversations != {conversation}
            or monitor.offset != log.stat().st_size
            or state != monitor.snapshot()
            or state.get("connection_status") not in {"connected", "reconnecting", "disconnected"}
            or not state.get("url")):
        raise ValueError("Fresh conversation native binding is unavailable")
    if str(uuid.UUID(conversation)) != conversation:
        raise ValueError("Invalid conversation identifier")
    database = Path.home() / ".gemini/antigravity-cli/conversation_summaries.db"
    with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True, timeout=2)) as connection:
        row = connection.execute("SELECT workspace_uris, killed FROM conversation_summaries WHERE conversation_id=?", (conversation,)).fetchone()
    if not row or row[1] or not (database.parent / "conversations" / (conversation + ".db")).is_file():
        raise ValueError("Fresh conversation database is unavailable")
    if row[0] == "":
        return "native_fresh_log"
    verify_conversation(conversation, root)
    return "workspace_database"


def native_conversation_proof(record: dict) -> dict:
    """Keep verified conversation ownership separate from a process attempt.

    Legacy records used the current process log as their only proof. Carry that
    evidence forward, never the unverified log of a subsequent failed startup.
    Callers must validate this proof before storing or using it.
    """
    if not isinstance(record, dict):
        raise ValueError("Saved native conversation binding is unavailable")
    proof = record.get("conversation_proof", record)
    if (not isinstance(proof, dict)
            or proof.get("conversation_id") != record.get("conversation_id")):
        raise ValueError("Saved native proof belongs to a different conversation")
    return {key: proof.get(key) for key in (
        "conversation_binding", "conversation_id", "session_token", "pid",
        "log_file", "started_utc")}


def verify_registered_fresh_conversation(conversation: str, root: Path,
                                         runtime: Path, record: dict) -> None:
    """Resume only an own previously registered empty native conversation."""
    if (not isinstance(record, dict) or record.get("conversation_binding") != "native_fresh_log"
            or record.get("conversation_id") != conversation
            or str(uuid.UUID(conversation)) != conversation):
        raise ValueError("Saved native conversation binding is unavailable")
    record = native_conversation_proof(record)
    if record.get("conversation_binding") != "native_fresh_log":
        raise ValueError("Saved native conversation proof is unavailable")
    token, pid = record.get("session_token"), record.get("pid")
    if (not isinstance(token, str) or not re.fullmatch(r"[0-9a-f]{32}", token)
            or type(pid) is not int or not 0 < pid <= 0xFFFFFFFF):
        raise ValueError("Saved native session identity is invalid")
    runtime = runtime.absolute()
    if not isinstance(record.get("log_file"), str):
        raise ValueError("Saved native conversation log is unavailable")
    log = Path(record["log_file"]).absolute()
    if log.parent != runtime or log.resolve() != log or runtime.resolve() != runtime:
        raise ValueError("Saved native log is outside this session")
    for path in (log, *log.parents):
        if path.is_symlink() or getattr(path, "is_junction", lambda: False)():
            raise ValueError("Redirected native session log refused")
    matched = re.fullmatch(r"([0-9]{8}T[0-9]{6})-" + token + r"\.log", log.name)
    if matched is None:
        raise ValueError("Saved native log/session token mismatch")
    if not isinstance(record.get("started_utc"), str):
        raise ValueError("Saved native session time is invalid")
    started = datetime.fromisoformat(record["started_utc"])
    stamped = datetime.strptime(matched.group(1), "%Y%m%dT%H%M%S").replace(tzinfo=timezone.utc)
    if started.tzinfo is None or not 0 <= (started.astimezone(timezone.utc) - stamped).total_seconds() <= 60:
        raise ValueError("Saved native log/session time mismatch")
    try:
        if log.stat().st_size > 8 * 1024 * 1024:
            raise ValueError("Saved native log exceeds verification budget")
        monitor = ConnectionMonitor(pid, str(root), conversation)
        for _ in range(8):
            state = monitor.poll(log)
            if monitor.offset == log.stat().st_size:
                break
        else:
            raise ValueError("Saved native log could not be fully verified")
    except OSError:
        raise ValueError("Saved conversation evidence is unavailable; history was preserved. "
                         "Restore its verified session binding before resuming.") from None
    if (monitor.conversations != {conversation} or not state.get("url")
            or state.get("connection_status") not in {"connected", "reconnecting", "disconnected"}):
        raise ValueError("Saved native log does not prove this project/conversation")
    database = Path.home() / ".gemini/antigravity-cli/conversation_summaries.db"
    with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True, timeout=2)) as connection:
        row = connection.execute("SELECT workspace_uris, killed FROM conversation_summaries WHERE conversation_id=?", (conversation,)).fetchone()
    if not row or row[0] != "" or row[1] or not (database.parent / "conversations" / (conversation + ".db")).is_file():
        raise ValueError("Only an existing empty active conversation can use native resume")


def main() -> int:
    # Sealed project entries import main(), so handling errors only in this
    # module's __main__ block leaves the desktop launcher with a traceback.
    try:
        return _main()
    except (OSError, ValueError, RuntimeError, sqlite3.Error) as error:
        print(f"Terminal launcher: {error}", file=sys.stderr)
        return 2


def acquire_launcher_lock(guard) -> bool:
    """Lock byte zero without reading a byte another launcher already owns.

    Windows allows locks beyond EOF, so an empty new lock file needs no writes.
    Check the native error to distinguish real contention from access failures.
    Closing the guard releases this process's lock.
    """
    import ctypes
    from ctypes import wintypes

    class Overlapped(ctypes.Structure):
        _fields_ = [("Internal", ctypes.c_size_t), ("InternalHigh", ctypes.c_size_t),
                    ("Offset", wintypes.DWORD), ("OffsetHigh", wintypes.DWORD),
                    ("hEvent", wintypes.HANDLE)]

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.LockFileEx.argtypes = (wintypes.HANDLE, wintypes.DWORD, wintypes.DWORD,
                                 wintypes.DWORD, wintypes.DWORD,
                                 ctypes.POINTER(Overlapped))
    kernel.LockFileEx.restype = wintypes.BOOL
    offset = Overlapped()
    # LOCKFILE_FAIL_IMMEDIATELY | LOCKFILE_EXCLUSIVE_LOCK; byte range [0, 1).
    if kernel.LockFileEx(msvcrt.get_osfhandle(guard.fileno()), 3, 0, 1, 0,
                         ctypes.byref(offset)):
        return True
    error = ctypes.get_last_error()
    if error == 33:  # ERROR_LOCK_VIOLATION, not generic permission denied.
        return False
    raise ctypes.WinError(error)


def _main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--project", choices=ROOTS, required=True)
    parser.add_argument("--conversation", default="")
    parser.add_argument("--control-root", type=Path, required=True)
    args = parser.parse_args()
    root = ROOTS[args.project]
    control = args.control_root
    runtime = control / "runtime" / "remote-sessions" / args.project
    runtime.mkdir(parents=True, exist_ok=True)
    # The lock remains open for the full lifetime; two launchers cannot share a project.
    with (runtime / "launcher.lock").open("a+b") as guard:
        if not acquire_launcher_lock(guard):
            print("This project's terminal is already open or starting. Use its existing window.",
                  file=sys.stderr)
            return 0
        return run(args, root, runtime)


def run(args, root: Path, runtime: Path) -> int:
    conversation = args.conversation
    previous_record = {}
    native_resume = False
    # The explicitly requested UUID can reuse only its exact saved native
    # binding too. Loading that proof must not depend on choosing the UUID by
    # default; the verifier below still rejects a different project or UUID.
    try:
        previous = json.loads((args.control_root / "runtime/remote-control.json").read_text(encoding="utf-8-sig"))
        previous_record = previous.get("sessions", {}).get(args.project, {})
    except (OSError, ValueError):
        pass
    if not conversation:
        conversation = previous_record.get("conversation_id", "")
    if conversation:
        try:
            verify_conversation(conversation, root)
        except ValueError:
            verify_registered_fresh_conversation(conversation, root, runtime, previous_record)
            native_resume = True
    executable = shutil.which("agy")
    if not executable:
        raise RuntimeError("Antigravity CLI is unavailable")
    token = uuid.uuid4().hex
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S")
    log = runtime / f"{stamp}-{token}.log"
    stderr_log = runtime / f"{stamp}-{token}.stderr.log"
    command = [executable, "--model", "gemini-3.8-flash-low", "--effort", "low", "--mode", "accept-edits", "--sandbox", "--remote-control", "--log-file", str(log)]
    if conversation:
        command += ["--conversation", conversation]
    # Inheriting stdin/stdout preserves terminal detection, keyboard, color and resize.
    child = subprocess.Popen(command, cwd=root, stdin=None, stdout=None, stderr=subprocess.PIPE, bufsize=0)
    signal.signal(signal.SIGINT, lambda *_: None)  # The child receives console Ctrl+C directly.
    stop = threading.Event()
    record = {"enabled": False, "url": "", "session_token": token, "pid": child.pid,
              "conversation_id": conversation, "connection_status": "starting",
              "started_utc": datetime.now(timezone.utc).isoformat(), "log_file": str(log)}
    if native_resume:
        record["conversation_binding"] = "native_fresh_log"
        record["conversation_proof"] = native_conversation_proof(previous_record)
    if not update_session(args.control_root, args.project, record):
        child.terminate()
        child.wait(timeout=5)
        raise RuntimeError("Cannot register this terminal; saved registry was preserved")
    filter_instance = StderrFilter()

    def stream_stderr() -> None:
        console_available = True
        def forward(data: bytes) -> None:
            nonlocal console_available
            if data and console_available:
                try:
                    sys.stderr.buffer.write(data)
                    sys.stderr.buffer.flush()
                except OSError:
                    console_available = False
        drain_stderr(child.stderr, stderr_log, forward, filter_instance)

    def register_url() -> None:
        monitor = ConnectionMonitor(child.pid, str(root), record["conversation_id"] or None)
        last_state = None
        while not stop.wait(0.5):
            try:
                state = monitor.poll(log)
                if not record["conversation_id"]:
                    if len(monitor.conversations) == 1:
                        candidate = next(iter(monitor.conversations))
                        record["conversation_binding"] = verify_fresh_conversation(
                            candidate, root, monitor, state, log, child.pid)
                        record["conversation_id"] = candidate
                        if record["conversation_binding"] == "native_fresh_log":
                            record["conversation_proof"] = native_conversation_proof(record)
                if not record["conversation_id"]:
                    continue
                changed = connection_record(record, state)
                fingerprint = (changed["enabled"], changed["url"], changed["connection_status"], changed["conversation_id"])
                if fingerprint != last_state:
                    if update_session(args.control_root, args.project, changed, expected_token=token):
                        record.update(changed)
                        last_state = fingerprint
            except (OSError, ValueError, sqlite3.Error):
                continue

    stream_thread = threading.Thread(target=stream_stderr, daemon=True)
    registry_thread = threading.Thread(target=register_url, daemon=True)
    stream_thread.start()
    registry_thread.start()
    code = child.wait()
    stop.set()
    registry_thread.join(timeout=3)
    stream_thread.join(timeout=3)
    if record["conversation_id"]:
        update_session(args.control_root, args.project, {**record, "enabled": False, "connection_status": "stopped", "exit_code": code, "suppressed_cancellations": filter_instance.suppressed_count}, expected_token=token)
    return code


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (OSError, ValueError, RuntimeError) as error:
        print(f"Terminal launcher: {error}", file=sys.stderr)
        raise SystemExit(2)
