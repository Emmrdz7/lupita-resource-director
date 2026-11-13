"""Isolated, resumable AGY ACP transport; execution belongs to owned MCP.

No credential copy, IDE impersonation, native CLI fallback, or prompt replay.
Permission rules and absent native execution tools enforce the boundary; event
notifications are diagnostics and cancellation, not a pre-execution gate.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import queue
import re
import subprocess
import threading
import time
import uuid

from codex_conversation import (Client as _Client, Conversation as _Conversation,
                                TransportError, RequestTimeout, UnknownTurn,
                                ApprovalRequired, RPCError, _stamp)

OWNED_TOOL = 'mcp_lupita_guarded_run_command'
NATIVE_DENIES = ['read_file(*)', 'write_file(*)', 'command(*)',
                 'read_url(*)', 'execute_url(*)', 'download_url(*)', 'unsandboxed(*)']
TERMINAL = {'completed', 'failed', 'interrupted', 'cancelled', 'rejected'}


class _WindowsRuntimeLease:
    """Keep the verified executable unchanged until its owned process is closed."""
    def __init__(self, path):
        if os.name != 'nt':
            raise TransportError('The controlled runtime lease is certified for Windows only')
        import ctypes
        from ctypes import wintypes
        candidate = Path(path)
        if not candidate.is_absolute() or candidate.is_symlink() or candidate.resolve() != candidate.absolute():
            raise ValueError('Runtime lease requires an absolute, unredirected executable')
        self.kernel = ctypes.WinDLL('kernel32', use_last_error=True)
        self.kernel.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
            wintypes.LPVOID, wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
        self.kernel.CreateFileW.restype = wintypes.HANDLE
        self.kernel.CloseHandle.argtypes = [wintypes.HANDLE]
        self.kernel.CloseHandle.restype = wintypes.BOOL
        # GENERIC_READ, FILE_SHARE_READ only, OPEN_EXISTING: other readers and
        # process creation remain possible; writes, rename and deletion do not.
        handle = self.kernel.CreateFileW(str(candidate), 0x80000000, 1, None, 3, 0x80, None)
        if handle == ctypes.c_void_p(-1).value:
            raise ctypes.WinError(ctypes.get_last_error())
        self.handle = handle

    def close(self):
        if self.handle is not None:
            self.kernel.CloseHandle(self.handle); self.handle = None


class _WindowsJob:
    """Own the ACP process tree before its primary thread can execute."""
    def __init__(self):
        if os.name != 'nt':
            raise TransportError('This controlled ACP process containment is certified for Windows only')
        import ctypes
        from ctypes import wintypes
        self.ctypes = ctypes; self.wintypes = wintypes
        self.kernel = ctypes.WinDLL('kernel32', use_last_error=True); self.handle = None

        class Basic(ctypes.Structure):
            _fields_ = [('PerProcessUserTimeLimit', ctypes.c_longlong), ('PerJobUserTimeLimit', ctypes.c_longlong),
                ('LimitFlags', wintypes.DWORD), ('MinimumWorkingSetSize', ctypes.c_size_t),
                ('MaximumWorkingSetSize', ctypes.c_size_t), ('ActiveProcessLimit', wintypes.DWORD),
                ('Affinity', ctypes.c_size_t), ('PriorityClass', wintypes.DWORD), ('SchedulingClass', wintypes.DWORD)]

        class IO(ctypes.Structure):
            _fields_ = [(name, ctypes.c_ulonglong) for name in ('ReadOperationCount', 'WriteOperationCount',
                'OtherOperationCount', 'ReadTransferCount', 'WriteTransferCount', 'OtherTransferCount')]

        class Extended(ctypes.Structure):
            _fields_ = [('BasicLimitInformation', Basic), ('IoInfo', IO), ('ProcessMemoryLimit', ctypes.c_size_t),
                ('JobMemoryLimit', ctypes.c_size_t), ('PeakProcessMemoryUsed', ctypes.c_size_t),
                ('PeakJobMemoryUsed', ctypes.c_size_t)]

        class ThreadEntry(ctypes.Structure):
            _fields_ = [('dwSize', wintypes.DWORD), ('cntUsage', wintypes.DWORD), ('th32ThreadID', wintypes.DWORD),
                ('th32OwnerProcessID', wintypes.DWORD), ('tpBasePri', wintypes.LONG),
                ('tpDeltaPri', wintypes.LONG), ('dwFlags', wintypes.DWORD)]

        self.ThreadEntry = ThreadEntry
        signatures = {
            'CreateJobObjectW': ([wintypes.LPVOID, wintypes.LPCWSTR], wintypes.HANDLE),
            'SetInformationJobObject': ([wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD], wintypes.BOOL),
            'AssignProcessToJobObject': ([wintypes.HANDLE, wintypes.HANDLE], wintypes.BOOL),
            'CloseHandle': ([wintypes.HANDLE], wintypes.BOOL),
            'CreateToolhelp32Snapshot': ([wintypes.DWORD, wintypes.DWORD], wintypes.HANDLE),
            'Thread32First': ([wintypes.HANDLE, ctypes.POINTER(ThreadEntry)], wintypes.BOOL),
            'Thread32Next': ([wintypes.HANDLE, ctypes.POINTER(ThreadEntry)], wintypes.BOOL),
            'OpenThread': ([wintypes.DWORD, wintypes.BOOL, wintypes.DWORD], wintypes.HANDLE),
            'ResumeThread': ([wintypes.HANDLE], wintypes.DWORD),
        }
        for name, (arguments, result) in signatures.items():
            function = getattr(self.kernel, name); function.argtypes = arguments; function.restype = result
        self.handle = self.kernel.CreateJobObjectW(None, None)
        if not self.handle:
            raise ctypes.WinError(ctypes.get_last_error())
        limits = Extended(); limits.BasicLimitInformation.LimitFlags = 0x2000
        if not self.kernel.SetInformationJobObject(self.handle, 9, ctypes.byref(limits), ctypes.sizeof(limits)):
            self.close(); raise ctypes.WinError(ctypes.get_last_error())

    def attach_and_resume(self, process):
        ctypes = self.ctypes; kernel = self.kernel
        if not kernel.AssignProcessToJobObject(self.handle, int(process._handle)):
            raise ctypes.WinError(ctypes.get_last_error())
        snapshot = kernel.CreateToolhelp32Snapshot(4, 0)
        if snapshot == ctypes.c_void_p(-1).value:
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            entry = self.ThreadEntry(); entry.dwSize = ctypes.sizeof(entry)
            ids = []; present = kernel.Thread32First(snapshot, ctypes.byref(entry))
            while present:
                if entry.th32OwnerProcessID == process.pid:
                    ids.append(entry.th32ThreadID)
                present = kernel.Thread32Next(snapshot, ctypes.byref(entry))
            if len(ids) != 1:
                raise TransportError('Suspended ACP process did not have exactly one primary thread')
            thread = kernel.OpenThread(2, False, ids[0])
            if not thread:
                raise ctypes.WinError(ctypes.get_last_error())
            try:
                if kernel.ResumeThread(thread) == 0xffffffff:
                    raise ctypes.WinError(ctypes.get_last_error())
            finally:
                kernel.CloseHandle(thread)
        finally:
            kernel.CloseHandle(snapshot)

    def close(self):
        if self.handle is not None:
            self.kernel.CloseHandle(self.handle); self.handle = None


def _digest(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def _write(path, value):
    path = Path(path); path.parent.mkdir(parents=True, exist_ok=True)
    if path.is_symlink() or path.resolve() != path.absolute():
        raise ValueError('Isolated configuration must not be redirected')
    temporary = path.with_name(path.name + '.' + uuid.uuid4().hex + '.tmp')
    try:
        with temporary.open('x', encoding='utf-8', newline='\n') as stream:
            stream.write(value); stream.flush(); os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def _gate(module_loader):
    if module_loader is not None:
        return module_loader('agy_controlled').require_adapter_ready
    from work_control.agy_controlled import require_adapter_ready
    return require_adapter_ready


def owned_command(runtime, isolation_dir, guard_context, logdir, *, module_loader=None):
    """Build a certified invocation, without contacting AGY or changing live config."""
    context_path = Path(guard_context).resolve()
    if context_path.stat().st_size > 131072:
        raise ValueError('Guard context too large')
    context = json.loads(context_path.read_text(encoding='utf-8-sig'))
    acceptance = _gate(module_loader)(context.get('selected'), root=context['control_root'])
    if (_digest(__file__) != acceptance['adapter_sha256']
            or Path(runtime).resolve() != Path(acceptance['runtime_path']).resolve()):
        raise ValueError('Running adapter/runtime differs from certified revision')
    email = acceptance.get('account_email')
    if not isinstance(email, str) or not re.fullmatch(r'[^\s@]+@[^\s@]+\.[^\s@]+', email):
        raise ValueError('Certified AGY account identity missing')
    isolation = Path(isolation_dir).absolute()
    if isolation.is_symlink() or isolation.resolve() != isolation:
        raise ValueError('Isolation directory must not be redirected')
    workspace = isolation / 'workspace'
    workspace.mkdir(parents=True, exist_ok=True)
    gemini = isolation / 'gemini'
    config = gemini / 'config'
    settings = gemini / 'antigravity-cli' / 'settings.json'
    logs = Path(logdir).absolute(); logs.mkdir(parents=True, exist_ok=True)
    agent = ('---\nname: lupita-controlled\ndescription: Controlled LupItA worker.\n'
             'tools: []\nmainAgent: true\nsubagent: false\ninheritMcp: true\n'
             'inheritCustomizations: false\nexcludeDefaultComponents: true\ncommandExecutionPolicy: off\n---\n'
             '# System Prompt\nAll project reads, edits, and execution use the owned '
             'lupita_guarded run_command tool. The real project and context are supplied '
             'in the user task. Never use native commands, file tools, browser tools, '
             'delegation, or resource tools. Stop after any tool error or pending result. '
             'Do not repeat a prior task or claim completion without evidence.\n')
    _write(workspace / '.agents/agents/lupita-controlled.md', agent)
    _write(config / 'config.json', json.dumps({'plugins': {'swarm': {'enabled': False}}}))
    executor = Path(__file__).with_name('guarded_tools.py').resolve()
    if not executor.is_file():
        raise ValueError('Owned tool executor is missing')
    _write(config / 'mcp_config.json', json.dumps({'mcpServers': {'lupita_guarded': {
        'command': os.fspath(Path(os.sys.executable).resolve()),
        'args': ['-B', str(executor), '--context', str(context_path)],
        'enabledTools': ['run_command'],
        'tools': {'run_command': {'eager': True, 'background': 'off'}},
        'timeoutSeconds': 150}}}, indent=2))
    _write(settings, json.dumps({'toolPermission': 'request-review',
        'disableSlashCommands': True, 'allowNonWorkspaceAccess': False,
        'permissions': {'allow': ['mcp(lupita_guarded/run_command)'], 'deny': NATIVE_DENIES},
        'statusLine': {'command': ''}, 'title': {'command': ''}}, indent=2))
    manifest = {'schema': 1, 'account_email': email, 'models': acceptance['models'],
                'adapter_sha256': acceptance['adapter_sha256'],
                'runtime_sha256': acceptance['runtime_sha256'], 'guard_context': str(context_path),
                'files': {str(path): _digest(path) for path in
                          (workspace / '.agents/agents/lupita-controlled.md',
                           config / 'config.json', config / 'mcp_config.json', settings)}}
    _write(isolation / 'owned-acp.json', json.dumps(manifest, indent=2))
    return [str(Path(runtime).resolve()), 'acp', '--include-default-customizations=false',
            '--gemini-dir', str(gemini), '--app-data-dir', 'antigravity-cli',
            '--agent', 'lupita-controlled', '--log-file', str(logs / ('acp-' + uuid.uuid4().hex + '.log')),
            '--disable-telemetry']


class Client(_Client):
    def __init__(self, command, cwd, env, logdir, *, module_loader=None):
        # The language server never discovers the real project's customizations.
        try:
            gemini = Path(command[command.index('--gemini-dir') + 1]).resolve()
            self.isolation = gemini.parent
            self.acp_log = Path(command[command.index('--log-file') + 1])
        except (ValueError, IndexError, TypeError) as exc:
            raise ValueError('AGY requires an owned isolated invocation') from exc
        self.manifest_path = self.isolation / 'owned-acp.json'
        self.manifest = json.loads(self.manifest_path.read_text(encoding='utf-8'))
        self._module_loader = module_loader
        self._verify_contract()
        self.expected_email = self.manifest['account_email'].casefold()
        self.allowed_models = tuple(self.manifest['models'])
        self.session_cwd = self.isolation / 'workspace'
        self._seen_log_identity = None
        self._job = None
        self._runtime_lease = None
        super().__init__(command, self.session_cwd, env, logdir)

    def _verify_contract(self):
        if self.manifest.get('schema') != 1 or _digest(__file__) != self.manifest.get('adapter_sha256'):
            raise ValueError('AGY adapter contract changed')
        context = json.loads(Path(self.manifest['guard_context']).read_text(encoding='utf-8-sig'))
        acceptance = _gate(self._module_loader)(context.get('selected'), root=context['control_root'])
        if any(self.manifest.get(key) != acceptance.get(key) for key in
               ('adapter_sha256', 'runtime_sha256', 'account_email', 'models')):
            raise ValueError('AGY acceptance and invocation differ')
        for path, digest in self.manifest.get('files', {}).items():
            candidate = Path(path)
            if (not candidate.is_relative_to(self.isolation) or candidate.is_symlink()
                    or candidate.resolve() != candidate.absolute() or _digest(candidate) != digest):
                raise ValueError('AGY isolation settings changed')
        if len(self.manifest.get('files', {})) != 4:
            raise ValueError('Incomplete AGY isolation manifest')

    def _send(self, value):
        super()._send(dict(jsonrpc='2.0', **value))

    def request(self, method, params, timeout=30):
        try:
            return super().request(method, params, timeout)
        except RPCError as error:
            error.provider = 'agy'
            error.source = 'authenticated-acp-jsonrpc-error'
            error.method = method
            raise

    def start(self):
        if self.process is not None:
            raise TransportError('Client already started')
        try:
            # Acquire before hashing and keep it through process-tree shutdown,
            # so an updater cannot replace the binary between check and launch.
            self._runtime_lease = _WindowsRuntimeLease(self.command[0])
            self._verify_contract()
            expected = [self.command[0], 'acp', '--include-default-customizations=false',
                        '--gemini-dir', str(self.isolation / 'gemini'), '--app-data-dir', 'antigravity-cli',
                        '--agent', 'lupita-controlled', '--log-file', str(self.acp_log), '--disable-telemetry']
            if self.command != expected:
                raise ValueError('Unexpected AGY invocation options')
            if _digest(self.command[0]) != self.manifest['runtime_sha256']:
                raise ValueError('AGY runtime changed')
            self.logdir.mkdir(parents=True, exist_ok=True)
            self._stderr = (self.logdir / ('acp-' + uuid.uuid4().hex + '.stderr.log')).open('xb')
            self._job = _WindowsJob()
            self.process = subprocess.Popen(self.command, cwd=self.cwd, env=self.env,
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=self._stderr,
                creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0) | 0x4, bufsize=0)
            self._job.attach_and_resume(self.process)
            self._reader_thread = threading.Thread(target=self._read, daemon=True)
            self._reader_thread.start()
            self.info = self.request('initialize', {'protocolVersion': 1,
                'clientCapabilities': {'fs': {'readTextFile': False, 'writeTextFile': False}, 'terminal': False},
                'clientInfo': {'name': 'lupita', 'title': 'LupItA', 'version': '3.5.0'}}, timeout=30)
            if self.info.get('protocolVersion') != 1:
                raise TransportError('Unsupported ACP version')
            return self
        except BaseException:
            self.close(); raise

    def close(self):
        # Give ACP a bounded graceful exit, then close only its non-breakaway job.
        try:
            self._closing = True
            if self.process is not None:
                try:
                    self.process.stdin.close()
                except (OSError, ValueError):
                    pass
                try:
                    self.process.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    pass
            if self._job is not None:
                self._job.close(); self._job = None
            super().close()
        finally:
            if self._runtime_lease is not None:
                self._runtime_lease.close(); self._runtime_lease = None

    def verify_identity(self):
        """Use the native isolated auth receipt, never token contents or model text."""
        self._verify_contract()
        if not self.acp_log.is_file() or self.acp_log.stat().st_size > 32 * 1024 * 1024:
            raise TransportError('AGY account could not be verified')
        text = self.acp_log.read_text(encoding='utf-8', errors='replace')
        identities = re.findall(r'applyAuthResult: email=([^\s,]+),? authMethod=([a-z-]+)', text)
        if not identities:
            raise TransportError('AGY auth receipt is missing; no prompt sent')
        email, kind = identities[-1]
        if email.rstrip(',').casefold() != self.expected_email or kind != 'consumer':
            raise TransportError('AGY signed-in account differs from certified personal account')
        self._seen_log_identity = email.rstrip(',').casefold()

    def reject_request(self, event):
        if event.get('method') == 'session/request_permission':
            self.respond(event['id'], {'outcome': {'outcome': 'cancelled'}})
        else:
            self._send({'id': event['id'], 'error': {'code': -32601,
                        'message': 'Only the owned MCP executor is permitted'}})


class Conversation(_Conversation):
    def __init__(self, client, project, root, statepath, account_binding=None):
        super().__init__(client, project, root, statepath, account_binding)
        previous = self.state.get('transport')
        if previous not in (None, 'acp-owned-mcp-v1'):
            raise ValueError('Conversation transport mismatch')
        if previous is None and self.thread_id:
            raise ValueError('Cannot reinterpret a different provider conversation as AGY')
        self.state['transport'] = 'acp-owned-mcp-v1'
        self.available_models = set()
        self._active_response = None
        self.instructions = ''

    def ensure_thread(self, startparams, resumeparams=None):
        params = dict(resumeparams or {}) if self.thread_id else dict(startparams)
        instructions = params.get('developerInstructions', '')
        if not isinstance(instructions, str) or len(instructions) > 131072:
            raise ValueError('Invalid application instructions')
        self.instructions = instructions
        if params.get('cwd') and str(Path(params['cwd']).resolve()) != self.root:
            raise ValueError('Project root mismatch')
        old = self.state.get('pending_turn') or {}
        if old.get('phase') in {'reserved', 'running', 'unknown', 'interrupt_requested'}:
            raise UnknownTurn('Prior AGY turn is unresolved; it will not be resubmitted')
        acp = {'cwd': str(self.client.session_cwd), 'mcpServers': []}
        if self.instructions:
            acp['_meta'] = {'antigravity': {'systemPrompt': {'append': self.instructions}}}
        if self.thread_id:
            acp['sessionId'] = self.thread_id
            result = self.client.request('session/load', acp, timeout=30)
            if result.get('sessionId', self.thread_id) != self.thread_id:
                raise ValueError('ACP resumed a different session')
        else:
            if self.state.get('thread_start_unknown'):
                raise UnknownTurn('Prior AGY session creation is uncertain')
            self.state['thread_start_unknown'] = True; self._save()
            try:
                result = self.client.request('session/new', acp, timeout=30)
            except RPCError:
                self.state['thread_start_unknown'] = False; self._save(); raise
            identity = result.get('sessionId')
            if not isinstance(identity, str) or not identity:
                raise TransportError('ACP did not return a session identity')
            self.thread_id = identity
        self.client.verify_identity()
        self.available_models = {item['modelId'] for item in result.get('models', {}).get('availableModels', [])
                                 if isinstance(item, dict) and isinstance(item.get('modelId'), str)}
        self.state.update(thread_id=self.thread_id, thread_start_unknown=False)
        self._save()
        # session/load emits historical updates; they are not a new execution.
        while True:
            event = self.client.next_event(timeout=0)
            if event is None:
                break
            if 'id' in event and 'method' in event:
                self.client.reject_request(event)
                raise ApprovalRequired('Unexpected server request during AGY session initialization')
        return self.thread_id

    def interrupt_and_confirm(self, timeout=5):
        pending = self.state.get('pending_turn') or {}
        if pending.get('phase') in TERMINAL:
            return True
        if not self.thread_id or self._active_response is None:
            return False
        try:
            self.client.notify('session/cancel', {'sessionId': self.thread_id})
            response = self._active_response.get(timeout=max(.01, timeout))
            if isinstance(response, BaseException):
                raise response
            reason = response.get('stopReason')
            if reason in {'cancelled', 'end_turn'}:
                pending.update(phase='interrupted' if reason == 'cancelled' else 'completed', finished_utc=_stamp())
                self._save(); return True
        except Exception:
            pass
        pending.update(phase='unknown', finished_utc=_stamp()); self._save(); return False

    def _turn(self, params, eventcallback, approvalcallback, timeout, cancel, dispatch_guard=None):
        if not self.thread_id:
            raise ValueError('Bind an AGY session first')
        old = self.state.get('pending_turn') or {}
        if old.get('phase') in {'reserved', 'running', 'unknown', 'interrupt_requested'}:
            raise UnknownTurn('Prior AGY turn has unresolved effects')
        if params.get('cwd') and str(Path(params['cwd']).resolve()) != self.root:
            raise ValueError('AGY turn root mismatch')
        model = params.get('model')
        if model not in self.client.allowed_models or model not in self.available_models:
            raise ValueError('AGY model is not both certified and currently advertised')
        prompt = params.get('input')
        if (not isinstance(prompt, list) or not prompt
                or any(not isinstance(item, dict) or item.get('type') != 'text'
                       or not isinstance(item.get('text'), str) for item in prompt)):
            raise ValueError('AGY controlled transport currently accepts explicit text context only')
        if timeout <= 0:
            raise RequestTimeout('Turn deadline elapsed')
        self.client.verify_identity()
        if dispatch_guard:
            dispatch_guard()
        selected = self.client.request('session/set_model', {'sessionId': self.thread_id, 'modelId': model}, timeout=15)
        # The request is a model-setting operation, never a model invocation.
        if not isinstance(selected, dict):
            raise TransportError('ACP model selection was not acknowledged')
        request_id = params.get('clientUserMessageId') or uuid.uuid4().hex
        if not isinstance(request_id, str) or not request_id:
            raise ValueError('Invalid request identity')
        receipt = self.path.parent / 'agy-turns' / (hashlib.sha256(request_id.encode()).hexdigest() + '.json')
        if receipt.exists():
            raise UnknownTurn('This request was already reserved; no resubmission')
        pending = {'request_id': request_id, 'turn_id': request_id, 'phase': 'reserved',
                   'created_utc': _stamp(), 'params_sha256': hashlib.sha256(json.dumps(params, sort_keys=True).encode()).hexdigest()}
        receipt.parent.mkdir(parents=True, exist_ok=True)
        with receipt.open('x', encoding='utf-8') as output:
            json.dump(pending, output); output.flush(); os.fsync(output.fileno())
        self.state['pending_turn'] = pending; self._save()
        deadline = time.monotonic() + timeout
        response_queue = queue.Queue(maxsize=1); self._active_response = response_queue
        deltas = []; items = []; failed = False; interrupted = False; sent = False; tool_names = {}

        def emit(method, values):
            if eventcallback:
                eventcallback({'method': method, 'params': dict(threadId=self.thread_id, turnId=request_id, **values)})

        def send_prompt():
            try:
                content = [{'type': 'text', 'text': item['text']} for item in prompt]
                result = self.client.request('session/prompt', {'sessionId': self.thread_id,
                    'prompt': content}, timeout=timeout)
            except BaseException as error:
                result = error
            response_queue.put(result)

        def event(event):
            nonlocal failed, interrupted
            if 'id' in event and 'method' in event:
                self.client.reject_request(event)
                failed = True
                self.client.notify('session/cancel', {'sessionId': self.thread_id})
                return
            values = event.get('params') or {}
            if values.get('sessionId') != self.thread_id:
                return
            update = values.get('update') or {}; kind = update.get('sessionUpdate')
            if kind == 'agent_message_chunk':
                content = update.get('content') or {}
                if content.get('type') == 'text' and isinstance(content.get('text'), str):
                    deltas.append(content['text']); emit('item/agentMessage/delta', {'delta': content['text']})
            elif kind in {'tool_call', 'tool_call_update'}:
                tool_id = update.get('toolCallId')
                name = update.get('name') or tool_names.get(tool_id); status = update.get('status')
                if isinstance(tool_id, str) and name:
                    tool_names[tool_id] = name
                item = {'id': update.get('toolCallId'), 'type': 'mcpToolCall', 'name': name,
                        'status': status, 'arguments': update.get('args') or update.get('rawInput')}
                if len(items) >= 2048:
                    raise TransportError('AGY tool event limit exceeded')
                items.append(item)
                emit('item/started' if kind == 'tool_call' and status == 'in_progress' else 'item/completed', {'item': item})
                # Native execution is excluded by agent allowlist + explicit deny.
                # Cancelling unknown events is an additional check, not that gate.
                if name != OWNED_TOOL or status == 'failed':
                    failed = True
                    self.client.notify('session/cancel', {'sessionId': self.thread_id})

        try:
            if self._cancelled(cancel):
                pending['phase'] = 'cancelled'; self._save()
                return {'thread_id': self.thread_id, 'turn_id': request_id, 'status': 'cancelled', 'final_text': '', 'items': []}
            if dispatch_guard:
                dispatch_guard()
            self.client.verify_identity()
            pending['phase'] = 'running'; self._save()
            sent = True
            threading.Thread(target=send_prompt, daemon=True).start()
            while True:
                if dispatch_guard:
                    dispatch_guard()
                left = deadline - time.monotonic()
                if left <= 0:
                    raise RequestTimeout('AGY completion timed out; no automatic retry')
                if self._cancelled(cancel) and not interrupted:
                    interrupted = True
                    self.client.notify('session/cancel', {'sessionId': self.thread_id})
                value = self.client.next_event(timeout=min(.1, left))
                if value is not None:
                    event(value)
                if response_queue.empty():
                    continue
                # The ACP response follows all emitted chunks on the same stream.
                while True:
                    value = self.client.next_event(timeout=0)
                    if value is None:
                        break
                    if dispatch_guard:
                        dispatch_guard()
                    event(value)
                result = response_queue.get_nowait()
                if isinstance(result, BaseException):
                    raise result
                reason = result.get('stopReason')
                status = 'failed' if failed else 'interrupted' if interrupted or reason == 'cancelled' else 'completed' if reason == 'end_turn' else 'unknown'
                pending.update(phase=status, finished_utc=_stamp()); self._save()
                _write(receipt, json.dumps(pending, indent=2))
                raw_usage = result.get('usage') or {}; usage = {}; event_usage = {}
                for native, normal, event_key in (
                        ('inputTokens', 'input_tokens', 'inputTokens'),
                        ('outputTokens', 'output_tokens', 'outputTokens'),
                        ('totalTokens', 'total_tokens', 'totalTokens'),
                        ('cachedReadTokens', 'cached_input_tokens', 'cachedInputTokens'),
                        ('cachedWriteTokens', 'cached_write_tokens', 'cachedWriteTokens'),
                        ('thoughtTokens', 'reasoning_tokens', 'reasoningTokens')):
                    value = raw_usage.get(native)
                    if type(value) is int and value >= 0:
                        usage[normal] = value; event_usage[event_key] = value
                if event_usage:
                    emit('thread/tokenUsage/updated', {'tokenUsage': {'last': event_usage}})
                return {'thread_id': self.thread_id, 'turn_id': request_id, 'request_id': request_id,
                        'status': status, 'final_text': ''.join(deltas), 'items': items,
                        'usage': usage, 'stop_reason': reason}
        except BaseException:
            if sent:
                self.interrupt_and_confirm(timeout=3)
            if pending.get('phase') not in TERMINAL:
                pending.update(phase='unknown' if sent else 'rejected', finished_utc=_stamp()); self._save()
            _write(receipt, json.dumps(pending, indent=2))
            raise
        finally:
            self._active_response = None
