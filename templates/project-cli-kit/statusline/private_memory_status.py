"""Read-only project memory receipts. Rendering performs no vault/provider I/O."""
from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import re
import sqlite3


def _read(path: Path) -> dict:
    try:
        if path.is_symlink() or path.resolve() != path.absolute() or path.stat().st_size > 65536:
            return {}
        value = json.loads(path.read_text(encoding='utf-8-sig'))
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError):
        return {}


def _signature(config):
    # Same cache identity as memory_read_cache.settings_hash; standalone so the
    # footer never imports a second project's controller package.
    fields = {'schema': 1, 'enabled': config.get('enabled') is True,
              'projects': config.get('projects', {}),
              **{k: str(config.get(k, '')) for k in ('python', 'server', 'vault')},
              'timeout_seconds': max(0.2, min(float(config.get('timeout_seconds', 2.7)), 2.7)),
              'context_chars': max(200, min(int(config.get('context_chars', 1400)), 6000))}
    return hashlib.sha256(json.dumps(fields, sort_keys=True, ensure_ascii=False,
                         separators=(',', ':')).encode('utf-8')).hexdigest()


def _delivery(control, namespace):
    path = control / 'memory-bridge' / 'outbox.sqlite'
    try:
        if not path.is_file() or path.is_symlink() or path.resolve() != path.absolute():
            return ''
        connection = sqlite3.connect(path.as_uri() + '?mode=ro', uri=True, timeout=0.05)
        try:
            rows = dict(connection.execute('SELECT phase,count(*) FROM events WHERE project=? GROUP BY phase', (namespace,)))
        finally:
            connection.close()
        pending = sum(v for k, v in rows.items() if k not in {'delivered', 'superseded', 'blocked'})
        return f" | guardados {rows.get('delivered', 0)} | pendientes {pending}" + (f" | conflictos {rows['blocked']}" if rows.get('blocked') else '')
    except (OSError, sqlite3.Error):
        return ' | entregas sin verificar'


def obsidian_text(control: Path, project: str | None) -> str:
    private = Path(control).absolute()
    config = _read(private / 'config' / 'obsidian-bridge.json')
    if config.get('enabled') is not True:
        return 'INACTIVO'
    projects = config.get('projects', {})
    if not project or not isinstance(projects, dict) or set(projects) != {project}:
        return 'SIN RUTA DEL PROYECTO'
    namespace = projects[project]
    if not isinstance(namespace, str) or not re.fullmatch(r'[a-z][a-z0-9-]{0,79}', namespace):
        return 'SIN RUTA DEL PROYECTO'
    descriptor = _read(private / 'project-descriptor.json')
    shared = Path(descriptor.get('control_root_ref', str(private))).absolute()
    if (descriptor.get('id') != project or shared / 'projects' / project != private
            or descriptor.get('integration_contract', {}).get('memory_namespace') != namespace
            or Path(descriptor.get('config_dir', '')).absolute() != private / 'config'):
        return 'SIN RUTA DEL PROYECTO'
    try:
        signature = _signature(config)
    except (ValueError, TypeError):
        return 'CONFIGURACION INVALIDA'
    health = _read(shared / 'runtime' / 'memory-read-health' / (namespace + '.json'))
    suffix = _delivery(shared, namespace)
    if (health.get('project') != namespace or health.get('settings_hash') != signature
            or not health.get('last_success_at')):
        return 'CONFIGURADO (lectura pendiente)' + suffix
    try:
        stamp = datetime.fromisoformat(health['last_success_at'].replace('Z', '+00:00'))
        if stamp.tzinfo is None:
            raise ValueError('undated')
        age = (datetime.now(timezone.utc) - stamp).total_seconds()
        if age < 0:
            raise ValueError('future')
    except (ValueError, TypeError):
        return 'CONFIGURADO (lectura sin fecha valida)' + suffix
    if health.get('category') != 'ready':
        return 'LECTURA NO DISPONIBLE (ultimo exito ' + stamp.strftime('%m-%d %H:%M UTC') + ')' + suffix
    if age > 600:
        return 'CACHE ANTIGUA (lectura ' + stamp.strftime('%m-%d %H:%M UTC') + ')' + suffix
    return 'CONECTADO (lectura MCP comprobada)' + suffix
