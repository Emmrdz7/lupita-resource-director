"""Keep an AGY conversation on its console; isolate logs and register its URL."""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
import msvcrt
import os
from pathlib import Path
import shutil
import signal
import sqlite3
import subprocess
import sys
import threading
import uuid

from remote_registry import ConnectionMonitor, update_session
from stderr_filter import StderrFilter

# Populated only by the sealed project_launcher after descriptor validation.
ROOTS: dict[str, Path] = {}


def verify_conversation(conversation: str, root: Path) -> None:
    if str(uuid.UUID(conversation)) != conversation:
        raise ValueError("Invalid conversation identifier")
    database = Path.home() / ".gemini/antigravity-cli/conversation_summaries.db"
    with sqlite3.connect(database.as_uri() + "?mode=ro", uri=True, timeout=2) as connection:
        row = connection.execute("SELECT workspace_uris, killed FROM conversation_summaries WHERE conversation_id=?", (conversation,)).fetchone()
    if not row or row[1] or root.as_uri().casefold() not in [str(value).casefold().rstrip("/") for value in json.loads(row[0])]:
        raise ValueError("Conversation does not belong to this project or is unavailable")
    if not (database.parent / "conversations" / (conversation + ".db")).is_file():
        raise ValueError("Saved conversation is unavailable")


def main() -> int:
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
        guard.seek(0)
        if guard.read(1) == b"":
            guard.write(b"0")
            guard.flush()
        guard.seek(0)
        try:
            msvcrt.locking(guard.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError:
            print("This project's terminal is already open. Use its existing window.", file=sys.stderr)
            return 2
        return run(args, root, runtime)


def run(args, root: Path, runtime: Path) -> int:
    conversation = args.conversation
    if not conversation:
        try:
            previous = json.loads((args.control_root / "runtime/remote-control.json").read_text(encoding="utf-8-sig"))
            conversation = previous.get("sessions", {}).get(args.project, {}).get("conversation_id", "")
        except (OSError, ValueError):
            pass
    if conversation:
        verify_conversation(conversation, root)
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
    if not update_session(args.control_root, args.project, record):
        child.terminate()
        child.wait(timeout=5)
        raise RuntimeError("Cannot register this terminal; saved registry was preserved")
    filter_instance = StderrFilter()

    def drain_stderr() -> None:
        console_available = True
        def forward(data: bytes) -> None:
            nonlocal console_available
            if data and console_available:
                try:
                    sys.stderr.buffer.write(data)
                    sys.stderr.buffer.flush()
                except OSError:
                    console_available = False
        raw = None
        try:
            raw = stderr_log.open("ab", buffering=0)
        except OSError:
            forward(b"[launcher] Diagnostic log unavailable; terminal remains active.\n")
        try:
            while True:
                data = os.read(child.stderr.fileno(), 4096)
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
                    # Without a durable raw log, nothing may be hidden. Release
                    # a buffered partial diagnostic before passing all bytes on.
                    forward(filter_instance.finish())
                    forward(data)
                else:
                    forward(filter_instance.feed(data))
        finally:
            forward(filter_instance.finish())
            if raw is not None:
                raw.close()

    def register_url() -> None:
        monitor = ConnectionMonitor(child.pid, str(root), record["conversation_id"] or None)
        last_state = None
        while not stop.wait(0.5):
            try:
                state = monitor.poll(log)
                if not record["conversation_id"]:
                    if len(monitor.conversations) == 1:
                        candidate = next(iter(monitor.conversations))
                        verify_conversation(candidate, root)
                        record["conversation_id"] = candidate
                if not record["conversation_id"]:
                    continue
                # Preserve this session's already validated link during outages.
                state["url"] = state["url"] or record["url"]
                fingerprint = (state["enabled"], state["url"], state["connection_status"], record["conversation_id"])
                if fingerprint != last_state:
                    changed = {**record, **state}
                    if update_session(args.control_root, args.project, changed, expected_token=token):
                        record.update(state)
                        last_state = fingerprint
            except (OSError, ValueError, sqlite3.Error):
                continue

    stream_thread = threading.Thread(target=drain_stderr, daemon=True)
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
