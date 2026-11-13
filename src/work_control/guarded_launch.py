"""Prepare a preselected worker with controller-owned tools, without dispatch."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import platform
import shutil
import sys

from .config import ConfigError, control_root, load_launch
from .execution_guard import packet_workflow
from .guard_state import shared_root


def native_runtime() -> str:
    entry = shutil.which('codex') or shutil.which('codex.cmd') or shutil.which('codex.exe')
    if not entry:
        raise ConfigError('Configured Codex CLI was not found')
    path = Path(entry).absolute()
    if os.name != 'nt':
        return str(path.resolve())
    candidates = [path] if path.suffix.lower() == '.exe' else []
    if not candidates:
        package = path.parent / 'node_modules/@openai/codex'
        metadata = package / 'package.json'
        if not metadata.is_file() or metadata.stat().st_size > 65536:
            raise ConfigError('Configured Codex installation metadata unavailable')
        if json.loads(metadata.read_text(encoding='utf-8')).get('name') != '@openai/codex':
            raise ConfigError('Configured Codex installation is not supported')
        architecture = platform.machine().lower()
        choices = {'amd64': ('codex-win32-x64', 'x86_64-pc-windows-msvc'),
                   'x86_64': ('codex-win32-x64', 'x86_64-pc-windows-msvc'),
                   'arm64': ('codex-win32-arm64', 'aarch64-pc-windows-msvc')}
        if architecture not in choices:
            raise ConfigError('Unsupported Codex native architecture')
        dependency, target = choices[architecture]
        suffix = Path('vendor') / target / 'bin/codex.exe'
        candidates = [package / 'node_modules/@openai' / dependency / suffix,
                      package.parent / dependency / suffix, package / suffix]
    for candidate in candidates:
        if candidate.is_file() and not candidate.is_symlink() and not getattr(candidate, 'is_junction', lambda: False)():
            return str(candidate.resolve())
    raise ConfigError('Configured Codex native executable unavailable')


def worker_host() -> Path:
    configured = os.environ.get('AI_CONTROL_GUARDED_HOST', '').strip()
    candidates = [Path(configured)] if configured else [Path(__file__).resolve().parents[2] / 'scripts']
    if not configured:
        candidates.extend(parent / name for parent in Path(__file__).resolve().parents[:5]
                          for name in ('console', 'scripts'))
    for candidate in candidates:
        host = candidate.parent if candidate.name == 'guarded_worker.py' else candidate
        if all((host / name).is_file() for name in ('guarded_worker.py', 'guarded_tools.py', 'guarded_command.py',
                                                   'codex_conversation.py', 'agy_conversation.py', 'project_agent.py', 'project_console.py', 'console_session.py', 'console_input.py')):
            return host.resolve()
    raise ConfigError('Controlled worker host unavailable; no native Codex fallback was started')


def prepare_worker(packet, *, action: str, result_dir: Path, capabilities: dict | None = None,
                   settings: dict | None = None) -> tuple[list[str], str]:
    """Bind a selected packet to one runner; never consult Jev a second time."""
    if packet.route['selected']['agent'] == 'agy':
        from .agy_controlled import require_adapter_ready
        require_adapter_ready(packet.route['selected'])
    host = worker_host()
    settings = load_launch() if settings is None else settings
    final = result_dir / 'final.txt'
    request_id = str(packet.route.get('master_request_id') or getattr(packet, 'request_id', None) or packet.packet_id)
    policy = {'type': 'readOnly'} if action == 'ask' or packet.mode in {'review', 'plan', 'meeting'} else {
        'type': 'workspaceWrite', 'writableRoots': [str(Path(packet.root).resolve())],
        'networkAccess': bool((capabilities or {}).get('network', {}).get('enabled', True))}
    descriptor = {'schema': 1, 'project': packet.project, 'project_root': str(Path(packet.root).resolve()),
                  'config_root': str(control_root().resolve()), 'control_root': str(shared_root()),
                  'source_root': str(Path(__file__).resolve().parents[1]), 'host_root': str(host),
                  'packet_id': packet.packet_id, 'request_id': request_id,
                  'workflow_id': packet_workflow(packet), 'selected': packet.route['selected'],
                  'mode': packet.mode, 'action': action, 'sandbox_policy': policy,
                  'result_dir': str(result_dir.resolve()), 'final_output': str(final.resolve()),
                  'timeout_seconds': int(settings.get('headless_timeout_seconds', 1200))}
    target = result_dir / 'guarded-worker.json'
    raw = (json.dumps(descriptor, ensure_ascii=False, sort_keys=True, indent=2) + '\n').encode('utf-8')
    target.write_bytes(raw)
    return [sys.executable, '-B', str(host / 'guarded_worker.py'), '--job', str(target),
            '--sha256', hashlib.sha256(raw).hexdigest()], str(final)
