"""Foreground command containment inside the native command/exec sandbox.

Windows child processes are assigned to a non-breakaway Job Object BEFORE they
run. Closing the job kills descendants, including children started as detached
processes. This is process containment, not inspection of every shell statement
or cancellation of operations already accepted by external services.
"""
from __future__ import annotations

import argparse
import base64
import ctypes
import hashlib
from ctypes import wintypes
import os
from pathlib import Path
import subprocess
import sys


def powershell_script(command: str) -> str:
    return """$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
if ($PSVersionTable.PSVersion -lt [version]'7.4') {
    [Console]::Error.WriteLine('The controlled executor requires PowerShell 7.4 or newer.')
    exit 125
}
$PSNativeCommandUseErrorActionPreference = $true
$global:LASTEXITCODE = 0
try {
    & {
""" + command + """
    }
    if (-not $?) { exit 1 }
    exit 0
} catch {
    [Console]::Error.WriteLine($_.ToString())
    $nativeExit = $_.Exception.ExitCode
    if ($nativeExit -is [int] -and $nativeExit -ne 0) { exit $nativeExit }
    exit 1
}
"""


def run_contained(command: str, powershell: str, timeout_seconds: int, *, script_file=None) -> int:
    if os.name != "nt":
        raise RuntimeError("Windows process containment is unavailable on this platform; command was not started")
    if not 1 <= timeout_seconds <= 120:
        raise ValueError("Invalid controlled command timeout")
    executable = Path(powershell).resolve()
    if executable.name.lower() != "pwsh.exe" or not executable.is_file():
        raise ValueError("Verified PowerShell 7 executable is required")
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)

    class STARTUPINFO(ctypes.Structure):
        _fields_ = [("cb", wintypes.DWORD), ("lpReserved", wintypes.LPWSTR),
                    ("lpDesktop", wintypes.LPWSTR), ("lpTitle", wintypes.LPWSTR),
                    ("dwX", wintypes.DWORD), ("dwY", wintypes.DWORD),
                    ("dwXSize", wintypes.DWORD), ("dwYSize", wintypes.DWORD),
                    ("dwXCountChars", wintypes.DWORD), ("dwYCountChars", wintypes.DWORD),
                    ("dwFillAttribute", wintypes.DWORD), ("dwFlags", wintypes.DWORD),
                    ("wShowWindow", wintypes.WORD), ("cbReserved2", wintypes.WORD),
                    ("lpReserved2", ctypes.POINTER(ctypes.c_byte)),
                    ("hStdInput", wintypes.HANDLE), ("hStdOutput", wintypes.HANDLE),
                    ("hStdError", wintypes.HANDLE)]

    class PROCESSINFO(ctypes.Structure):
        _fields_ = [("hProcess", wintypes.HANDLE), ("hThread", wintypes.HANDLE),
                    ("dwProcessId", wintypes.DWORD), ("dwThreadId", wintypes.DWORD)]

    class BASIC_LIMIT(ctypes.Structure):
        _fields_ = [("PerProcessUserTimeLimit", ctypes.c_longlong),
                    ("PerJobUserTimeLimit", ctypes.c_longlong), ("LimitFlags", wintypes.DWORD),
                    ("MinimumWorkingSetSize", ctypes.c_size_t), ("MaximumWorkingSetSize", ctypes.c_size_t),
                    ("ActiveProcessLimit", wintypes.DWORD), ("Affinity", ctypes.c_size_t),
                    ("PriorityClass", wintypes.DWORD), ("SchedulingClass", wintypes.DWORD)]

    class IO_COUNTERS(ctypes.Structure):
        _fields_ = [(name, ctypes.c_ulonglong) for name in (
            "ReadOperationCount", "WriteOperationCount", "OtherOperationCount",
            "ReadTransferCount", "WriteTransferCount", "OtherTransferCount")]

    class EXTENDED_LIMIT(ctypes.Structure):
        _fields_ = [("BasicLimitInformation", BASIC_LIMIT), ("IoInfo", IO_COUNTERS),
                    ("ProcessMemoryLimit", ctypes.c_size_t), ("JobMemoryLimit", ctypes.c_size_t),
                    ("PeakProcessMemoryUsed", ctypes.c_size_t), ("PeakJobMemoryUsed", ctypes.c_size_t)]

    class SECURITY_ATTRIBUTES(ctypes.Structure):
        _fields_ = [("nLength", wintypes.DWORD), ("lpSecurityDescriptor", wintypes.LPVOID),
                    ("bInheritHandle", wintypes.BOOL)]

    signatures = {
        "CreateJobObjectW": ([wintypes.LPVOID, wintypes.LPCWSTR], wintypes.HANDLE),
        "SetInformationJobObject": ([wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD], wintypes.BOOL),
        "AssignProcessToJobObject": ([wintypes.HANDLE, wintypes.HANDLE], wintypes.BOOL),
        "TerminateJobObject": ([wintypes.HANDLE, wintypes.UINT], wintypes.BOOL),
        "TerminateProcess": ([wintypes.HANDLE, wintypes.UINT], wintypes.BOOL),
        "CloseHandle": ([wintypes.HANDLE], wintypes.BOOL),
        "GetStdHandle": ([wintypes.DWORD], wintypes.HANDLE),
        "SetHandleInformation": ([wintypes.HANDLE, wintypes.DWORD, wintypes.DWORD], wintypes.BOOL),
        "CreateFileW": ([wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                          ctypes.POINTER(SECURITY_ATTRIBUTES), wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE], wintypes.HANDLE),
        "CreateProcessW": ([wintypes.LPCWSTR, wintypes.LPWSTR, wintypes.LPVOID, wintypes.LPVOID,
                             wintypes.BOOL, wintypes.DWORD, wintypes.LPVOID, wintypes.LPCWSTR,
                             ctypes.POINTER(STARTUPINFO), ctypes.POINTER(PROCESSINFO)], wintypes.BOOL),
        "ResumeThread": ([wintypes.HANDLE], wintypes.DWORD),
        "WaitForSingleObject": ([wintypes.HANDLE, wintypes.DWORD], wintypes.DWORD),
        "GetExitCodeProcess": ([wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)], wintypes.BOOL),
    }
    for name, (arguments, result) in signatures.items():
        function = getattr(kernel, name); function.argtypes = arguments; function.restype = result

    def checked(ok):
        if not ok:
            raise ctypes.WinError(ctypes.get_last_error())
        return ok

    job = checked(kernel.CreateJobObjectW(None, None))
    info = PROCESSINFO(); stdin_handle = None; assigned = False
    try:
        limits = EXTENDED_LIMIT()
        # KILL_ON_JOB_CLOSE; intentionally no BREAKAWAY_OK or SILENT_BREAKAWAY_OK.
        limits.BasicLimitInformation.LimitFlags = 0x2000
        checked(kernel.SetInformationJobObject(job, 9, ctypes.byref(limits), ctypes.sizeof(limits)))
        attributes = SECURITY_ATTRIBUTES(ctypes.sizeof(SECURITY_ATTRIBUTES), None, True)
        stdin_handle = kernel.CreateFileW("NUL", 0x80000000, 3, ctypes.byref(attributes), 3, 0, None)
        if stdin_handle == ctypes.c_void_p(-1).value:
            raise ctypes.WinError(ctypes.get_last_error())
        startup = STARTUPINFO(); startup.cb = ctypes.sizeof(startup); startup.dwFlags = 0x100
        startup.hStdInput = stdin_handle
        startup.hStdOutput = kernel.GetStdHandle(wintypes.DWORD(-11))
        startup.hStdError = kernel.GetStdHandle(wintypes.DWORD(-12))
        for handle in (startup.hStdOutput, startup.hStdError):
            checked(kernel.SetHandleInformation(handle, 1, 1))
        if script_file is None:
            script = base64.b64encode(powershell_script(command).encode("utf-16-le")).decode("ascii")
            arguments = ["-EncodedCommand", script]
        else:
            arguments = ["-File", str(script_file)]
        argv = subprocess.list2cmdline([str(executable), "-NoProfile", "-NonInteractive", *arguments])
        # CREATE_SUSPENDED and CREATE_NO_WINDOW. Never execute before containment.
        checked(kernel.CreateProcessW(str(executable), ctypes.create_unicode_buffer(argv), None, None,
                                      True, 0x4 | 0x08000000, None, None, ctypes.byref(startup), ctypes.byref(info)))
        checked(kernel.AssignProcessToJobObject(job, info.hProcess)); assigned = True
        if kernel.ResumeThread(info.hThread) == 0xFFFFFFFF:
            raise ctypes.WinError(ctypes.get_last_error())
        result = kernel.WaitForSingleObject(info.hProcess, timeout_seconds * 1000)
        if result == 258:
            checked(kernel.TerminateJobObject(job, 124))
            kernel.WaitForSingleObject(info.hProcess, 5000)
            print("Controlled command timed out; its process tree was terminated. External effects remain unverified.", file=sys.stderr)
            return 124
        if result != 0:
            raise ctypes.WinError(ctypes.get_last_error())
        code = wintypes.DWORD(); checked(kernel.GetExitCodeProcess(info.hProcess, ctypes.byref(code)))
        return code.value if code.value < 2**31 else code.value - 2**32
    finally:
        if info.hProcess and not assigned:
            # Failure to assign a nested job must never degrade to uncontained execution.
            kernel.TerminateProcess(info.hProcess, 125)
        kernel.CloseHandle(job)  # also terminates any descendants left by a completed shell
        if info.hThread: kernel.CloseHandle(info.hThread)
        if info.hProcess: kernel.CloseHandle(info.hProcess)
        if stdin_handle and stdin_handle != ctypes.c_void_p(-1).value: kernel.CloseHandle(stdin_handle)


def main(argv=None):
    parser = argparse.ArgumentParser()
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--command-base64")
    source.add_argument("--script-file")
    parser.add_argument("--script-sha256")
    parser.add_argument("--powershell", required=True)
    parser.add_argument("--timeout-seconds", required=True, type=int)
    args = parser.parse_args(argv)
    try:
        if args.script_file:
            script_path = Path(args.script_file)
            if script_path.is_symlink() or not script_path.is_file() or script_path.stat().st_size > 256 * 1024:
                raise ValueError("Invalid controlled command script")
            if hashlib.sha256(script_path.read_bytes()).hexdigest() != args.script_sha256:
                raise ValueError("Controlled command script changed before execution")
            return run_contained("", args.powershell, args.timeout_seconds, script_file=script_path)
        command = base64.b64decode(args.command_base64, validate=True).decode("utf-8")
        if not 0 < len(command) <= 32000:
            raise ValueError("Invalid command size")
        return run_contained(command, args.powershell, args.timeout_seconds)
    except Exception as error:
        print("Controlled command did not complete: " + str(error), file=sys.stderr)
        return 125


if __name__ == "__main__":
    raise SystemExit(main())
