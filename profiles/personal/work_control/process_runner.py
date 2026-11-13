"""Own-child supervision with durable redacted streams before task completion.

Durable files are optional and must be supervisor-owned, fresh paired paths.
Meeting/raw-transcript retention policy must disable them at the caller.
"""
from __future__ import annotations
import codecs
import math
import os
from pathlib import Path
import re
import signal
import subprocess
import threading
import time
from typing import Any

from .security import redact_secrets

MAX_PENDING = 128 * 1024
MAX_CAPTURE = 8 * 1024 * 1024
_PRIVATE_BEGIN = re.compile(r'-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----', re.I)
_PRIVATE_END = re.compile(r'-----END (?:RSA |EC |OPENSSH )?PRIVATE KEY-----', re.I)


def _plain_new(path):
    path = Path(path).absolute()
    if not path.parent.is_dir():
        raise ValueError('Supervisor evidence directory must exist')
    for ancestor in (path, *path.parents):
        if ancestor.is_symlink() or getattr(os.path, 'isjunction', lambda _: False)(ancestor):
            raise ValueError('Supervisor evidence path cannot be redirected')
    if path.exists():
        raise ValueError('Refusing to overwrite existing streaming evidence')
    return path


class _Sink:
    def __init__(self, path=None):
        self.path = _plain_new(path) if path is not None else None
        self.file = self.path.open('xb', buffering=0) if self.path is not None else None
        self.parts = []
        self.bytes = 0
        self.pending = ''
        self.private = ''
        self.private_overflow = False
        self.discard_pending_line = False
        self.truncated = False
        self.decoder = codecs.getincrementaldecoder('utf-8')('replace')
        self.error = None

    def _write(self, text):
        clean = redact_secrets(text)[0]
        encoded = clean.encode('utf-8')
        if self.bytes + len(encoded) > MAX_CAPTURE:
            self.truncated = True
            return
        if self.file is not None:
            self.file.write(encoded)
        self.parts.append(clean)
        self.bytes += len(encoded)

    def _line(self, text):
        if self.private or self.private_overflow or _PRIVATE_BEGIN.search(text):
            self.private += text
            if len(self.private) > MAX_PENDING:
                self.private = '[REDACTED_PRIVATE_KEY]\n'
                self.private_overflow = True
            if _PRIVATE_END.search(text):
                self._write('[REDACTED_PRIVATE_KEY]\n' if self.private_overflow else self.private)
                self.private = ''
                self.private_overflow = False
            return
        if len(text) > MAX_PENDING:
            self._write('[OVERSIZED_OUTPUT_EVENT_WITHHELD]\n')
            self.truncated = True
            return
        self._write(text)

    def feed(self, data, final=False):
        decoded = self.decoder.decode(data, final=final)
        if self.discard_pending_line:
            if '\n' not in decoded:
                return
            decoded = decoded.split('\n', 1)[1]
            self.discard_pending_line = False
        self.pending += decoded
        while '\n' in self.pending:
            line, self.pending = self.pending.split('\n', 1)
            if line.endswith('\r'):
                line = line[:-1]
            self._line(line + '\n')
        if len(self.pending) > MAX_PENDING:
            # Withhold an oversized incomplete event instead of leaking a
            # split credential or accumulating unlimited worker output.
            self.pending = ''
            self.discard_pending_line = True
            self._write('[OVERSIZED_INCOMPLETE_OUTPUT_WITHHELD]\n')
            self.truncated = True
        if final:
            if self.pending:
                self._line(self.pending)
                self.pending = ''
            if self.private or self.private_overflow:
                self._write('[REDACTED_UNCLOSED_PRIVATE_KEY]\n')
                self.private = ''
                self.private_overflow = False

    def text(self):
        return ''.join(self.parts)

    def close(self):
        if self.file is not None:
            self.file.close()
            self.file = None


def _reader(stream, sink):
    try:
        while True:
            chunk = stream.read1(4096)
            if not chunk:
                sink.feed(b'', final=True)
                return
            sink.feed(chunk)
    except BaseException as exc:
        sink.error = type(exc).__name__
    finally:
        try: stream.close()
        except OSError: pass


def _input(stream, text):
    try:
        if text is not None:
            stream.write(text.encode('utf-8'))
            stream.flush()
    except (OSError, BrokenPipeError):
        pass
    finally:
        try: stream.close()
        except OSError: pass


def _terminate_owned(process):
    errors = []
    tree_confirmed = False
    try:
        if os.name == 'nt':
            killed = subprocess.run(['taskkill.exe', '/PID', str(process.pid), '/T', '/F'],
                capture_output=True, timeout=8, check=False,
                creationflags=subprocess.CREATE_NO_WINDOW)
            tree_confirmed = killed.returncode == 0
            if not tree_confirmed:
                errors.append('owned_process_tree_termination_unconfirmed')
        else:
            try:
                os.killpg(process.pid, signal.SIGKILL)
                tree_confirmed = True
            except ProcessLookupError:
                tree_confirmed = True
    except Exception as exc:
        errors.append('owned_process_tree_cleanup:' + type(exc).__name__)
    try:
        if process.poll() is None:
            process.kill()
        process.wait(timeout=2)
    except Exception as exc:
        errors.append('owned_parent_cleanup:' + type(exc).__name__)
    return {'owner_pid': process.pid, 'parent_terminated': process.poll() is not None,
            'owned_tree_termination_confirmed': tree_confirmed, 'cleanup_errors': errors}


def run_supervised(command: list[str], *, cwd: str, env: dict[str, str],
                   stdin_text: str | None, timeout: int,
                   stdout_path=None, stderr_path=None) -> subprocess.CompletedProcess[str]:
    if type(timeout) not in (int, float) or not math.isfinite(timeout) or not 0 < timeout <= 1200:
        raise ValueError('Invalid bounded child deadline')
    if (stdout_path is None) != (stderr_path is None):
        raise ValueError('Streaming evidence paths must be paired')
    if stdout_path is not None and Path(stdout_path).absolute().parent != Path(stderr_path).absolute().parent:
        raise ValueError('Paired evidence must have the same supervisor directory')
    out = _Sink(stdout_path)
    try:
        err = _Sink(stderr_path)
    except BaseException:
        out.close()
        raise
    process = None
    readers = []
    interruption = None
    termination = None
    options: dict[str, Any] = {}
    if os.name == 'nt':
        options['creationflags'] = subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP
    else:
        options['start_new_session'] = True
    try:
        process = subprocess.Popen(command, cwd=cwd, env=env, stdin=subprocess.PIPE,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, **options)
        for stream, sink in ((process.stdout, out), (process.stderr, err)):
            thread = threading.Thread(target=_reader, args=(stream, sink), daemon=True)
            thread.start()
            readers.append(thread)
        writer = threading.Thread(target=_input, args=(process.stdin, stdin_text), daemon=True)
        writer.start()
        try:
            process.wait(timeout=timeout)
        except (subprocess.TimeoutExpired, KeyboardInterrupt) as exc:
            interruption = exc
            termination = _terminate_owned(process)
        for reader in readers:
            reader.join(timeout=2)
        if any(reader.is_alive() for reader in readers):
            # A leaked descendant-held pipe must not add an unbounded wait.
            termination = termination or _terminate_owned(process)
            termination['cleanup_errors'].append('owned_output_pipe_drain_unconfirmed')
            interruption = interruption or subprocess.TimeoutExpired(command, timeout)
        if out.error or err.error:
            interruption = interruption or subprocess.TimeoutExpired(command, timeout)
            termination = termination or _terminate_owned(process)
            termination['cleanup_errors'].append('owned_stream_capture_failed')
        stdout, stderr = out.text(), err.text()
        evidence = {'stdout_path': str(out.path) if out.path else None,
                    'stderr_path': str(err.path) if err.path else None,
                    'stdout_bytes': out.bytes, 'stderr_bytes': err.bytes,
                    'truncated': out.truncated or err.truncated,
                    'stream_redacted_before_persistence': True,
                    'termination': termination}
        if interruption is not None:
            interruption.stdout = stdout
            interruption.stderr = stderr
            interruption.evidence = evidence
            if isinstance(interruption, KeyboardInterrupt):
                raise interruption
            result = subprocess.TimeoutExpired(command, timeout, output=stdout, stderr=stderr)
            result.evidence = evidence
            raise result from interruption
        result = subprocess.CompletedProcess(command, process.returncode, stdout, stderr)
        result.evidence = evidence
        return result
    except BaseException:
        if process is not None and process.poll() is None:
            _terminate_owned(process)
        raise
    finally:
        # Never close a sink while its reader is still writing. A daemon reader
        # with an escaped pipe cannot block supervisor finalization.
        for index, sink in enumerate((out, err)):
            if index >= len(readers) or not readers[index].is_alive():
                sink.close()
