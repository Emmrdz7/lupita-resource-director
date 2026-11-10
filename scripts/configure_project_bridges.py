"""Prepare scoped Bridge policies, with verified backups and no provider calls.

Default is read-only dry-run. Apply changes only two configuration files per project;
does not change jobs, receipts, holds, conversations, browser tabs or credentials.
The broker transport and sealed CLI source releases are deployed separately.
"""
from __future__ import annotations

import argparse
import copy
from datetime import datetime, timezone
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import sys
import uuid
from urllib.parse import urlsplit


REPO = Path(__file__).resolve().parents[1]
PROJECTS = ('rpminc', 'personal', 'station', 'tcna')
ACTIVE_ADVISORS = ('chatgpt-personal', 'deepseek')
PROJECT_ID = re.compile(r'[a-z][a-z0-9]*(?:-[a-z0-9]+)*')
RESERVED_PROJECTS = {'trr', 'therealreal', 'config', 'manifest', 'web-reasoning-advisors'}


def load_module(name, relative):
    spec = importlib.util.spec_from_file_location(name, REPO / relative)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


policy_module = load_module('configure_bridge_policy',
    'templates/project-cli-kit/src/work_control/bridge_director.py')
target_module = load_module('configure_bridge_targets',
    'src/bridges/web_chat/web_chat_targets.py')


def plain(path):
    path = Path(path).absolute()
    for item in (path, *path.parents):
        if item.exists() and (item.is_symlink() or
                getattr(item.lstat(), 'st_file_attributes', 0) & 0x400):
            raise ValueError('Configuration paths cannot use links or junctions')
    return path


def digest(data):
    return hashlib.sha256(data).hexdigest()


def load_json(path):
    path = plain(path)
    data = path.read_bytes()
    if len(data) > 1024 * 1024:
        raise ValueError('Configuration is unexpectedly large: ' + str(path))
    value = json.loads(data.decode('utf-8-sig'))
    if not isinstance(value, dict):
        raise ValueError('Configuration must be an object: ' + str(path))
    return value


def json_bytes(value):
    return (json.dumps(value, ensure_ascii=False, indent=2) + '\n').encode('utf-8')


def validate_binding(config):
    binding = config.get('binding')
    if (not isinstance(binding, dict) or binding.get('browser_family') != 'chrome'
            or not isinstance(binding.get('profile_name'), str) or not binding['profile_name']
            or not isinstance(binding.get('extension_instance_id'), str)
            or not binding['extension_instance_id']):
        raise ValueError('An existing Chrome identity binding is required')
    targets = target_module.advisors_for(config)
    if not isinstance(targets.get('chatgpt-personal', {}).get('expected_email'), str):
        raise ValueError('The existing Personal ChatGPT identity must be enrolled')
    if not targets.get('chatgpt-personal', {}).get('account_menus'):
        raise ValueError('The Personal ChatGPT identity requires visible account menu selectors')
    return targets


def verify_new_project_seal(control, project, descriptor, track):
    """Additional projects must be provisioned, not inferred from a directory."""
    scope = plain(control / 'projects' / project)
    binding_path = scope / 'controller-binding.json'
    binding = load_json(binding_path)
    track(binding_path)
    release_id = binding.get('release_id')
    if (descriptor.get('schema') != 1 or binding.get('schema') != 1 or binding.get('id') != project
            or not isinstance(release_id, str) or not re.fullmatch(r'[A-Za-z0-9_.-]+', release_id)
            or release_id in {'.', '..'}):
        raise ValueError('Additional project requires a valid sealed controller binding')
    release = plain(scope / 'releases' / release_id)
    manifest_path = release / 'release-manifest.json'
    if (binding.get('release_dir') != str(release)
            or binding.get('manifest_path') != str(manifest_path)
            or descriptor.get('private_release_id') != release_id):
        raise ValueError('Additional project controller escaped its private release')
    manifest = load_json(manifest_path)
    track(manifest_path)
    if (digest(manifest_path.read_bytes()) != binding.get('manifest_sha256')
            or manifest.get('project') != project or manifest.get('release_id') != release_id):
        raise ValueError('Additional project release seal mismatch')
    rows = manifest.get('files')
    if not isinstance(rows, list):
        raise ValueError('Additional project release has no file manifest')
    descriptors = [row for row in rows if isinstance(row, dict) and row.get('path') == 'project-descriptor.json']
    sealed = release / 'project-descriptor.json'
    track(sealed)
    raw = plain(sealed).read_bytes()
    if (len(descriptors) != 1 or descriptors[0].get('sha256') != digest(raw)
            or raw != (scope / 'project-descriptor.json').read_bytes()):
        raise ValueError('Additional project public/private descriptor seal mismatch')


def native_transport_override(value, control, existing):
    """Copy an explicit enrollment, never infer it from an open browser/profile."""
    if value.get('transport') != 'chrome-devtools-mcp':
        raise ValueError('Explicit transport configuration must name chrome-devtools-mcp')
    targets = validate_binding(value)
    native = value.get('devtools')
    if not isinstance(native, dict):
        raise ValueError('Explicit native profile/session enrollment is missing')
    try:
        if str(uuid.UUID(native['session_id'])) != native['session_id']:
            raise ValueError()
        if not re.fullmatch('[a-f0-9]{64}', native.get('profile_evidence_sha256', '')):
            raise ValueError()
        state = plain(native['state_file'])
        if not state.is_relative_to(control / 'web-chat-bridge/runtime'):
            raise ValueError()
        anchors = native['anchors']
        if set(anchors) != {'chatgpt', 'deepseek'}:
            raise ValueError()
        for provider, host in (('chatgpt', 'chatgpt.com'), ('deepseek', 'chat.deepseek.com')):
            anchor = anchors[provider]
            url = urlsplit(anchor['enrolled_url'])
            if (type(anchor['page_id']) is not int or anchor['page_id'] < 0
                    or url.scheme != 'https' or url.hostname != host or url.port not in (None, 443)
                    or url.username or url.password):
                raise ValueError()
        enabled_modes = native.get('enabled_modes', {'chatgpt':['chat'], 'deepseek':['chat']})
        if not isinstance(enabled_modes,dict) or set(enabled_modes) != {'chatgpt','deepseek'}:
            raise ValueError()
        for provider, supported in (('chatgpt', {'chat','pro','deep-research'}), ('deepseek', {'chat'})):
            modes = enabled_modes[provider]
            if (not isinstance(modes,list) or not modes or not all(isinstance(mode,str) for mode in modes)
                    or len(set(modes)) != len(modes) or not set(modes) <= supported):
                raise ValueError()
    except (KeyError, TypeError, AttributeError, ValueError) as exc:
        raise ValueError('Explicit native transport enrollment is malformed or outside this broker') from exc
    previous = validate_binding(existing)
    if (targets['chatgpt-personal'].get('expected_email') != previous['chatgpt-personal'].get('expected_email')
            or targets['chatgpt-personal'].get('workspace_kind') != 'personal'):
        raise ValueError('Native configuration cannot silently replace the enrolled Personal account')
    return {'transport': 'chrome-devtools-mcp', 'devtools': copy.deepcopy(native),
            'binding': copy.deepcopy(value['binding']),
            'advisors': {**copy.deepcopy(previous), **{k: copy.deepcopy(targets[k]) for k in ACTIVE_ADVISORS}}}


def build_plan(control_root, projects=PROJECTS, *, timeout_seconds=300, courier_model='gpt-6-luna', transport_config=None):
    control = plain(control_root)
    if (not isinstance(projects, (tuple, list)) or not projects
            or any(not isinstance(p, str) or len(p) > 48 or not PROJECT_ID.fullmatch(p)
                   or p in RESERVED_PROJECTS for p in projects)
            or len(set(projects)) != len(projects)):
        raise ValueError('Explicit project IDs must be distinct valid active project names')
    if type(timeout_seconds) is not int or not 60 <= timeout_seconds <= 600:
        raise ValueError('Bridge timeout must be from 60 to 600 seconds')
    if not isinstance(courier_model, str) or not courier_model or len(courier_model) > 100 or any(
            character not in 'abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789._-' for character in courier_model):
        raise ValueError('An explicit verified courier model is required')
    bridge = plain(control / 'web-chat-bridge')
    fallback_path = bridge / 'personal.json'
    if not fallback_path.is_file():
        fallback_path = bridge / 'config.json'
    base = load_json(fallback_path)
    validate_binding(base)
    changes = []
    summaries = []
    inputs = {}

    def track(path):
        path = plain(path)
        inputs[str(path)] = digest(path.read_bytes()) if path.is_file() else None

    track(fallback_path)
    override = None
    if transport_config is not None:
        transport_config = plain(transport_config)
        override = native_transport_override(load_json(transport_config), control, base)
        track(transport_config)
    for project in projects:
        scope = plain(control / 'projects' / project)
        descriptor_path = scope / 'project-descriptor.json'
        descriptor = load_json(descriptor_path)
        track(descriptor_path)
        workspace = plain(descriptor.get('root', ''))
        namespace = descriptor.get('integration_contract', {}).get('memory_namespace')
        if (descriptor.get('id') != project or not Path(descriptor.get('root', '')).is_absolute()
                or not workspace.is_dir() or not isinstance(namespace, str) or not namespace.strip()
                or len(namespace) > 160 or any(ord(c) < 32 for c in namespace)):
            raise ValueError('Invalid project descriptor scope: ' + project)
        if plain(descriptor.get('control_root_ref', '')) != control:
            raise ValueError('Project descriptor belongs to another controller: ' + project)
        if plain(descriptor.get('config_dir', '')) != scope / 'config':
            raise ValueError('Project policy path is not its private configuration directory')
        if project not in PROJECTS:
            verify_new_project_seal(control, project, descriptor, track)
        config_path = bridge / (project + '.json')
        config = load_json(config_path) if config_path.is_file() else copy.deepcopy(base)
        track(config_path)
        if override is not None:
            config.update(copy.deepcopy(override))
        targets = validate_binding(config)
        for advisor, target in targets.items():
            target['enabled'] = advisor in ACTIVE_ADVISORS
        if not all(advisor in targets for advisor in ACTIVE_ADVISORS):
            raise ValueError('Both Personal ChatGPT and DeepSeek must already be described')
        config.update(schema=1, allowed_projects=[project], workspace_root=str(workspace),
                      advisors=targets, automatic_routing=True, timeout_seconds=timeout_seconds,
                      courier_account_home=str(control / 'accounts/codex-personal'),
                      web_quota='not_reported')
        # Never inherit another account's pinned worker model or auth directory.
        config['courier_model'] = courier_model
        config['max_prompt_chars'] = 12000
        research = config.get('research')
        research = copy.deepcopy(research) if isinstance(research, dict) else {}
        research.update(enabled=True, project_bindings={project: {
            'project_root': str(workspace), 'memory_namespace': namespace}})
        research.setdefault('max_prompt_chars', 60000)
        research['allowed_confidentiality'] = ['public', 'project_internal']
        config['research'] = research
        policy_path = scope / 'config/bridge-director.json'
        policy = load_json(policy_path) if policy_path.is_file() else {}
        track(policy_path)
        # First-generation unbound templates carried explanatory fields which
        # are not executable policy. Their original bytes remain in the backup.
        policy.pop('state', None)
        policy.pop('rule', None)
        policy = policy_module.normalize_policy(policy)
        policy.update(enabled=True, authorized_projects=[project],
                      require_explicit_brief_authorization=False, max_prompt_bytes=9000,
                      timeout_seconds=timeout_seconds,
                      automatic_task_kinds=list(policy_module.DEFAULT_POLICY['automatic_task_kinds']))
        policy = policy_module.normalize_policy(policy)
        for path, value in ((config_path, config), (policy_path, policy)):
            old_data = path.read_bytes() if path.is_file() else None
            new_data = json_bytes(value)
            changes.append({'path': str(path), 'old_sha256': digest(old_data) if old_data is not None else None,
                            'new_sha256': digest(new_data), 'data': new_data})
        summaries.append({'project': project, 'workspace': str(workspace),
                          'memory_namespace': namespace, 'advisors': list(ACTIVE_ADVISORS),
                          'authority': 'jev', 'timeout_seconds': timeout_seconds,
                          'context_authorization': 'standing_project_scoped_brief',
                          'transport': config.get('transport', 'codex-cua-extension'),
                          'transport_acceptance': 'not_run_by_configuration'})
    return {'schema': 1, 'control_root': str(control), 'projects': summaries,
            'inputs': inputs, 'changes': changes}


def public_plan(plan):
    return {**{key: value for key, value in plan.items() if key != 'changes'},
            'changes': [{key: value for key, value in row.items() if key != 'data'}
                        for row in plan['changes']], 'provider_calls': 0,
            'runtime_state_changed': False}


def atomic_bytes(path, data):
    path = plain(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(path.name + '.' + uuid.uuid4().hex + '.tmp')
    try:
        with temp.open('xb') as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp, path)
    finally:
        if temp.exists():
            temp.unlink()


def apply_plan(plan, backup_dir, *, writer=atomic_bytes):
    backup_dir = plain(backup_dir)
    # Check every observed input before making a backup or writing anything.
    for filename, expected in plan['inputs'].items():
        path = plain(filename)
        actual = digest(path.read_bytes()) if path.is_file() else None
        if actual != expected:
            raise ValueError('Configuration changed since planning: ' + str(path))
    if backup_dir.exists():
        raise ValueError('Use a new backup directory for each apply')
    backup_dir.mkdir(parents=True, exist_ok=False)
    manifest = {'schema': 1, 'created_utc': datetime.now(timezone.utc).isoformat(), 'files': []}
    for index, row in enumerate(plan['changes']):
        path = plain(row['path'])
        old_data = path.read_bytes() if path.is_file() else None
        entry = {'path': str(path), 'existed': old_data is not None,
                 'old_sha256': row['old_sha256'], 'new_sha256': row['new_sha256']}
        if old_data is not None:
            name = f'{index:02d}-{path.name}'
            target = backup_dir / name
            target.write_bytes(old_data)
            if digest(target.read_bytes()) != row['old_sha256']:
                raise RuntimeError('Backup verification failed')
            entry['backup'] = name
        manifest['files'].append(entry)
    (backup_dir / 'manifest.json').write_bytes(json_bytes(manifest))
    (backup_dir / 'plan.json').write_bytes(json_bytes(public_plan(plan)))
    published = []
    try:
        for row in plan['changes']:
            path = plain(row['path'])
            current = digest(path.read_bytes()) if path.is_file() else None
            if current != row['old_sha256']:
                raise RuntimeError('Concurrent configuration change detected')
            published.append(row)
            writer(path, row['data'])
            if digest(path.read_bytes()) != row['new_sha256']:
                raise RuntimeError('Published configuration verification failed')
    except Exception:
        by_path = {entry['path']: entry for entry in manifest['files']}
        for row in reversed(published):
            path = plain(row['path'])
            original = by_path[str(path)]
            if original['existed']:
                atomic_bytes(path, (backup_dir / original['backup']).read_bytes())
            elif path.exists():
                path.unlink()
        (backup_dir / 'result.json').write_bytes(json_bytes({'status': 'rolled_back',
            'provider_calls': 0, 'context_changed': False}))
        raise
    result = {'schema': 1, 'status': 'applied', 'backup': str(backup_dir),
              'files': [{key: value for key, value in row.items() if key != 'data'}
                        for row in plan['changes']], 'provider_calls': 0,
              'context_changed': False, 'runtime_state_changed': False,
              'transport_acceptance': 'not_run'}
    (backup_dir / 'result.json').write_bytes(json_bytes(result))
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--control-root', type=Path, default=Path(r'C:\AI-Control'))
    parser.add_argument('--project', action='append',
                        help='Explicit provisioned project ID; omitted keeps the four existing defaults')
    parser.add_argument('--timeout-seconds', type=int, default=300)
    parser.add_argument('--courier-model', default='gpt-6-luna',
                        help='Model verified in the owner account; independent from the web advisor')
    parser.add_argument('--transport-config', type=Path,
                        help='Explicit independently enrolled native transport configuration; never discovers a browser')
    parser.add_argument('--apply', action='store_true')
    parser.add_argument('--backup-dir', type=Path)
    args = parser.parse_args()
    if args.apply and args.backup_dir is None:
        parser.error('--apply requires a new --backup-dir')
    plan = build_plan(args.control_root, args.project or list(PROJECTS),
                      timeout_seconds=args.timeout_seconds, courier_model=args.courier_model,
                      transport_config=args.transport_config)
    result = apply_plan(plan, args.backup_dir) if args.apply else public_plan(plan)
    print(json.dumps(result, ensure_ascii=True, indent=2))
    return 0


if __name__ == '__main__':
    sys.exit(main())
