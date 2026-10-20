"""A memory-only process deadline, including owned descendant cleanup.

The general worker supervisor allows long cleanup for uncertain business tasks.
Memory needs a short total read budget; closing an owned Windows job avoids a
second taskkill process and never touches a CLI, browser, or another MCP worker.
"""
import os
import signal
import subprocess
import time


def run_bounded(command, *, cwd, env, stdin_text, timeout, background=False):
    start = time.monotonic()
    budget = max(0.2, min(float(timeout), 6.0 if background is True else 2.7))
    deadline = start + budget
    process = job = None
    try:
        options = {}
        if os.name == 'nt':
            from .quota_refresh_worker import _WindowsJob
            job = _WindowsJob()
            # Attach ownership while suspended; no child can escape the job.
            options['creationflags'] = subprocess.CREATE_NO_WINDOW | 0x4
        else:
            options['start_new_session'] = True
        process = subprocess.Popen(command, cwd=cwd, env=env, stdin=subprocess.PIPE,
                                   stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                   text=True, encoding='utf-8', errors='replace', **options)
        if job:
            job.attach_and_resume(process)
        stdout, _ = process.communicate(stdin_text, timeout=max(0.01, deadline - time.monotonic() - 0.1))
        return subprocess.CompletedProcess(command, process.returncode, stdout, '')
    finally:
        if job:
            job.close()
        elif process:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        if process:
            try:
                process.wait(timeout=max(0.01, min(0.1, deadline - time.monotonic())))
            except subprocess.TimeoutExpired:
                try:
                    process.kill()
                except OSError:
                    pass
            for stream in (process.stdin, process.stdout):
                if stream:
                    try:
                        stream.close()
                    except OSError:
                        pass
