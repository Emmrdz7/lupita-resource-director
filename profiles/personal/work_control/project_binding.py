"""Exact private CLI memory binding; never infer a project from a task or URL."""
from pathlib import Path
import json
import re

SLUG = re.compile(r'[a-z][a-z0-9]*(?:-[a-z0-9]+)*')


def plain_path(value):
    path = Path(value)
    if not path.is_absolute() or path.absolute() != path.resolve():
        raise ValueError('redirected_path')
    cursor = path
    while True:
        if cursor.is_symlink() or getattr(cursor, 'is_junction', lambda: False)():
            raise ValueError('redirected_path')
        if cursor.parent == cursor:
            break
        cursor = cursor.parent
    return path


def load_binding(control_root, config_path, settings, descriptor_path=None):
    root, config = plain_path(control_root), plain_path(config_path)
    sealed = plain_path(descriptor_path or Path(__file__).resolve().parents[2] / 'project-descriptor.json')
    raw = sealed.read_bytes()
    descriptor = json.loads(raw)
    logical = descriptor.get('id')
    namespace = descriptor.get('integration_contract', {}).get('memory_namespace')
    if (descriptor.get('schema') != 1 or not isinstance(logical, str)
            or not SLUG.fullmatch(logical) or len(logical) > 48
            or logical in {'trr', 'therealreal'} or not isinstance(namespace, str)
            or not SLUG.fullmatch(namespace) or len(namespace) > 80
            or namespace in {'trr', 'therealreal'}):
        raise ValueError('invalid_project_binding')
    expected_dir = root / 'projects' / logical / 'config'
    if (plain_path(descriptor['control_root_ref']) != root
            or plain_path(descriptor['config_dir']) != expected_dir
            or config != expected_dir / 'obsidian-bridge.json'
            or not isinstance(descriptor.get('name'), str)
            or not descriptor['name'].strip()):
        raise ValueError('scope_mismatch')
    plain_path(descriptor['root'])
    public = plain_path(root / 'projects' / logical / 'project-descriptor.json')
    if public.read_bytes() != raw:
        raise ValueError('descriptor_mismatch')
    if settings.get('projects') != {logical: namespace}:
        raise ValueError('namespace_mismatch')
    # The descriptor is sealed by the enclosing private controller manifest;
    # config changes must not silently repoint this release to another vault.
    actual = json.loads(config.read_text(encoding='utf-8-sig'))
    fields = ('enabled', 'projects', 'python', 'server', 'vault', 'timeout_seconds', 'context_chars')
    if any(settings.get(k) != actual.get(k) for k in fields):
        raise ValueError('stale_settings')
    return descriptor


def namespace_for(project, control_root, config_path, settings):
    if settings.get('enabled') is not True:
        return None
    descriptor = load_binding(control_root, config_path, settings)
    logical = descriptor['id']
    namespace = descriptor['integration_contract']['memory_namespace']
    requested = str(project).strip().lower()
    aliases = {logical, namespace}
    if logical == 'rpminc':
        aliases.update(('rpm', 'rpm-inc'))
    return namespace if requested in aliases else None
