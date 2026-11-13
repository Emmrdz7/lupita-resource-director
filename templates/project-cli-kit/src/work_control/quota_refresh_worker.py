"""Bounded isolated read-only quota collectors, with owned process-tree cleanup."""
from __future__ import annotations

import ctypes
import json
import os
from pathlib import Path
import queue
import signal
import subprocess
import sys
import threading
import time
from typing import Any


class _WindowsJob:
    def __init__(self):
        from ctypes import wintypes as w
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        class Basic(ctypes.Structure):
            _fields_ = [("process_time", ctypes.c_longlong), ("job_time", ctypes.c_longlong),
                        ("flags", w.DWORD), ("min_working", ctypes.c_size_t),
                        ("max_working", ctypes.c_size_t), ("active", w.DWORD),
                        ("affinity", ctypes.c_size_t), ("priority", w.DWORD), ("scheduling", w.DWORD)]
        class IO(ctypes.Structure):
            _fields_ = [(name, ctypes.c_ulonglong) for name in ("read_ops", "write_ops", "other_ops", "read_bytes", "write_bytes", "other_bytes")]
        class Extended(ctypes.Structure):
            _fields_ = [("basic", Basic), ("io", IO), ("process_memory", ctypes.c_size_t),
                        ("job_memory", ctypes.c_size_t), ("peak_process", ctypes.c_size_t), ("peak_job", ctypes.c_size_t)]
        kernel.CreateJobObjectW.argtypes = [ctypes.c_void_p, w.LPCWSTR]
        kernel.CreateJobObjectW.restype = w.HANDLE
        kernel.SetInformationJobObject.argtypes = [w.HANDLE, ctypes.c_int, ctypes.c_void_p, w.DWORD]
        kernel.SetInformationJobObject.restype = w.BOOL
        kernel.AssignProcessToJobObject.argtypes = [w.HANDLE, w.HANDLE]
        kernel.AssignProcessToJobObject.restype = w.BOOL
        kernel.CloseHandle.argtypes = [w.HANDLE]
        kernel.CloseHandle.restype = w.BOOL
        self.kernel = kernel
        self.handle = kernel.CreateJobObjectW(None, None)
        if not self.handle:
            raise OSError("Cannot establish quota worker ownership")
        info = Extended()
        info.basic.flags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        if not kernel.SetInformationJobObject(self.handle, 9, ctypes.byref(info), ctypes.sizeof(info)):
            self.close()
            raise OSError("Cannot configure quota worker ownership")

    def attach_and_resume(self, process):
        from ctypes import wintypes as w
        if not self.kernel.AssignProcessToJobObject(self.handle, w.HANDLE(int(process._handle))):
            raise OSError("Cannot contain quota worker process tree")
        class ThreadEntry(ctypes.Structure):
            _fields_ = [("size", w.DWORD), ("usage", w.DWORD), ("thread_id", w.DWORD),
                        ("owner_pid", w.DWORD), ("priority", w.LONG), ("delta", w.LONG), ("flags", w.DWORD)]
        kernel = self.kernel
        kernel.CreateToolhelp32Snapshot.argtypes = [w.DWORD, w.DWORD]
        kernel.CreateToolhelp32Snapshot.restype = w.HANDLE
        kernel.Thread32First.argtypes = [w.HANDLE, ctypes.POINTER(ThreadEntry)]
        kernel.Thread32First.restype = w.BOOL
        kernel.Thread32Next.argtypes = [w.HANDLE, ctypes.POINTER(ThreadEntry)]
        kernel.Thread32Next.restype = w.BOOL
        kernel.OpenThread.argtypes = [w.DWORD, w.BOOL, w.DWORD]
        kernel.OpenThread.restype = w.HANDLE
        kernel.ResumeThread.argtypes = [w.HANDLE]
        kernel.ResumeThread.restype = w.DWORD
        snapshot = kernel.CreateToolhelp32Snapshot(0x4, 0)  # TH32CS_SNAPTHREAD
        if not snapshot or int(snapshot) == ctypes.c_void_p(-1).value:
            raise OSError("Cannot resume owned quota worker")
        entry = ThreadEntry(size=ctypes.sizeof(ThreadEntry))
        resumed = False
        try:
            found = kernel.Thread32First(snapshot, ctypes.byref(entry))
            while found:
                if entry.owner_pid == process.pid:
                    handle = kernel.OpenThread(0x2, False, entry.thread_id)  # THREAD_SUSPEND_RESUME
                    if handle:
                        try:
                            resumed = kernel.ResumeThread(handle) != 0xFFFFFFFF
                        finally:
                            kernel.CloseHandle(handle)
                    break
                found = kernel.Thread32Next(snapshot, ctypes.byref(entry))
        finally:
            kernel.CloseHandle(snapshot)
        if not resumed:
            raise OSError("Cannot resume owned quota worker")

    def close(self):
        if self.handle:
            self.kernel.CloseHandle(self.handle)
            self.handle = None


def collect_queries(queries: list[dict[str, Any]], *, budget_seconds: float = 8.0) -> dict[str, dict[str, Any]]:
    """Concurrent collectors cannot write caches or survive their owning job."""
    budget = max(0.3, min(float(budget_seconds), 30.0))
    deadline = time.monotonic() + max(0.1, budget - 0.35)
    messages: queue.Queue = queue.Queue()
    workers = []
    results = {}
    def drain(key, process, request):
        try:
            out, _ = process.communicate(json.dumps(request), timeout=max(0.05, deadline - time.monotonic()))
            if process.returncode or len(out) > 500000:
                raise ValueError("unavailable")
            value = json.loads(out)
            if not isinstance(value, dict) or value.get("ok") is not True:
                raise ValueError("unavailable")
            messages.put((key, value))
        except Exception:
            messages.put((key, {"ok": False, "category": "timeout_or_unavailable"}))
    try:
        for query in queries:
            key = query["key"]
            if time.monotonic() >= deadline:
                results[key] = {"ok": False, "category": "refresh_deadline_exceeded"}
                continue
            job = None
            process = None
            try:
                options = {}
                if os.name == "nt":
                    job = _WindowsJob()
                    # The interpreter cannot create a descendant before its
                    # job ownership is attached: resume only after assignment.
                    options["creationflags"] = subprocess.CREATE_NO_WINDOW | 0x4
                else:
                    options["start_new_session"] = True
                environment = os.environ.copy()
                environment["PYTHONDONTWRITEBYTECODE"] = "1"
                environment["PYTHONPATH"] = str(Path(__file__).resolve().parents[1])
                command = query.get("command") or [sys.executable, "-B", str(Path(__file__))]
                process = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL, text=True, encoding="utf-8", errors="strict",
                    env=environment, **options)
                if job:
                    job.attach_and_resume(process)
                workers.append((key, process, job))
                threading.Thread(target=drain, args=(key, process, query["request"]), daemon=True).start()
            except Exception:
                if job:
                    job.close()
                if process:
                    try: process.kill()
                    except OSError: pass
                    try: process.wait(timeout=0.05)
                    except subprocess.TimeoutExpired: pass
                results[key] = {"ok": False, "category": "worker_unavailable"}
        while len(results) < len(queries) and time.monotonic() < deadline:
            try:
                key, value = messages.get(timeout=max(0.01, min(0.1, deadline - time.monotonic())))
                results[key] = value
            except queue.Empty:
                pass
    finally:
        for key, process, job in workers:
            if job:
                job.close()  # Kills only this collector's descendants.
            else:
                try: os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError: pass
            try:
                process.wait(timeout=0.05)
            except subprocess.TimeoutExpired:
                try: process.kill()
                except OSError: pass
            results.setdefault(key, {"ok": False, "category": "refresh_deadline_exceeded"})
    return results


def main():
    sys.dont_write_bytecode = True
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    try:
        from work_control import resource_balancer as balancer
        request = json.loads(sys.stdin.read(500000))
        data = request["usage"]
        if not isinstance(data, dict):
            raise ValueError("invalid_request")
        kind = request["kind"]
        if kind == "antigravity":
            result = balancer._refresh_antigravity(data)
        elif kind == "codex":
            # One total app-server protocol budget, independently per account.
            original = balancer._codex_app_server_snapshot
            requested_budget = request.get("protocol_budget_seconds", 6.0)
            protocol_budget = max(0.1, min(float(requested_budget), 24.0))
            balancer._codex_app_server_snapshot = lambda **kw: original(timeout=protocol_budget, **kw)
            result = balancer._refresh_codex_account(data, request["account"])
        elif kind == "gitlab":
            result = balancer._refresh_gitlab(data)
        else:
            raise ValueError("invalid_request")
        output = {"ok": True, "data": {"result": result, "pools": data.get("pools", {})}}
    except Exception:
        output = {"ok": False, "category": "collector_unavailable"}
    sys.stdout.write(json.dumps(output, ensure_ascii=False, allow_nan=False))


if __name__ == "__main__":
    main()
