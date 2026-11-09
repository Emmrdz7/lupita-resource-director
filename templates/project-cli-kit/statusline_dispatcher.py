"""Additive future-project dispatcher; existing rendering remains unchanged."""
from __future__ import annotations
import hashlib
import io
import json
import os
from pathlib import Path
import re
import runpy
import sys
from urllib.parse import unquote, urlsplit

ROOT = Path(__file__).resolve().parent.parent

def load(path):
    try:
        value=json.loads(Path(path).read_text(encoding='utf-8-sig'))
        return value if isinstance(value,dict) else {}
    except (OSError,ValueError):
        return {}

def plain(path):
    path=Path(path)
    if not path.is_absolute() or path.absolute()!=path.resolve():
        raise ValueError('redirected path')
    cursor=path
    while cursor.parent!=cursor:
        if cursor.is_symlink() or getattr(cursor,'is_junction',lambda:False)():
            raise ValueError('redirected path')
        cursor=cursor.parent
    return path

def path_key(value):
    if not isinstance(value,str) or not value or any(ord(c)<32 for c in value):
        return None
    if value.startswith('file:'):
        value=unquote(urlsplit(value).path)
        if os.name=='nt' and len(value)>2 and value[0]=='/' and value[2]==':':
            value=value[1:]
    try:
        return str(plain(value)).casefold()
    except (OSError,ValueError):
        return None

def future_target(payload,root=ROOT,*,allow_existing=False):
    """Own registry + sealed binding + exact workspace, no CWD-only guessing."""
    if not isinstance(payload,dict):
        return None
    workspace=payload.get('workspace')
    if not isinstance(workspace,dict):
        return None
    declared=workspace.get('project_dir')
    if not declared:
        return None
    project_key=path_key(declared)
    if project_key is None:
        return None
    current=workspace.get('current_dir')
    if current:
        current_key=path_key(current)
        if current_key is None or not Path(current_key).is_relative_to(Path(project_key)):
            return None
    registry=load(root/'project-cli-template/project-registry.json')
    if registry.get('schema')!=1 or not isinstance(registry.get('projects'),dict):
        return None
    matches=[(p,r) for p,r in registry['projects'].items() if isinstance(r,dict) and path_key(r.get('root'))==project_key]
    if len(matches)!=1:
        return None
    project,record=matches[0]
    excluded = {'trr','therealreal'} if allow_existing else {'trr','therealreal','rpminc','personal','station'}
    if not isinstance(project,str) or not re.fullmatch(r'[a-z][a-z0-9]*(?:-[a-z0-9]+)*',project) or project in excluded:
        return None
    try:
        scope=plain(root/'projects'/project)
        descriptor_path=plain(record['descriptor'])
        if descriptor_path!=scope/'project-descriptor.json':
            return None
        raw=descriptor_path.read_bytes()
        if hashlib.sha256(raw).hexdigest()!=record['descriptor_sha256']:
            return None
        descriptor=json.loads(raw)
        binding=load(scope/'controller-binding.json')
        release=plain(record['release_dir'])
        registry_root = root if allow_existing and project == 'rpminc' else scope
        if (descriptor.get('id')!=project or descriptor.get('control_root_ref')!=str(root)
                or path_key(descriptor.get('root'))!=project_key
                or descriptor.get('config_dir')!=str(scope/'config')
                or descriptor.get('integration_contract',{}).get('session_registry_root')!=str(registry_root)
                or binding.get('schema')!=1 or binding.get('id')!=project
                or release.parent!=scope/'releases' or binding.get('release_dir')!=str(release)
                or binding.get('release_id')!=release.name
                or binding.get('manifest_path')!=str(release/'release-manifest.json')
                or binding.get('manifest_sha256')!=record['manifest_sha256']):
            return None
        manifest_raw=(release/'release-manifest.json').read_bytes()
        if hashlib.sha256(manifest_raw).hexdigest()!=record['manifest_sha256']:
            return None
        manifest=json.loads(manifest_raw)
        if (release/'project-descriptor.json').read_bytes()!=raw:
            return None
        covered=set()
        for item in manifest['files']:
            path=plain(release/item['path'])
            if not path.is_relative_to(release) or hashlib.sha256(path.read_bytes()).hexdigest()!=item['sha256']:
                return None
            covered.add(item['path'])
        if not {'project-descriptor.json','statusline/ai_resource_status.py'}.issubset(covered):
            return None
        conversation_id=payload.get('conversation_id')
        session_id=payload.get('session_id')
        if conversation_id and session_id and conversation_id!=session_id:
            return None
        conversation=conversation_id or session_id
        if conversation:
            sessions=load(registry_root/'runtime/remote-control.json').get('sessions',{})
            session=sessions.get(project,{}) if isinstance(sessions,dict) else {}
            if (not isinstance(conversation,str) or session.get('conversation_id')!=conversation
                    or type(session.get('pid')) is not int or session['pid']<=0
                    ):
                return None
        return release/'statusline/ai_resource_status.py'
    except (KeyError,TypeError,ValueError,OSError):
        return None


def authoritative_binding_route(payload, root=ROOT):
    """Prefer the verified current release over legacy private footer files.

    A cwd-only native callback is valid when the registered project root is an
    ancestor. Workspace hints and registered session identity must agree.
    """
    if not isinstance(payload, dict):
        return None
    registry = load(root/'project-cli-template/project-registry.json')
    records = registry.get('projects', {})
    if registry.get('schema') != 1 or not isinstance(records, dict):
        return None
    workspace = payload.get('workspace', {})
    if not isinstance(workspace, dict):
        return None
    cwd = path_key(payload.get('cwd'))
    declared = path_key(workspace.get('project_dir')) if workspace.get('project_dir') else None
    matches = []
    for project, record in records.items():
        if (not isinstance(project, str) or project in {'trr', 'therealreal'}
                or not re.fullmatch(r'[a-z][a-z0-9]*(?:-[a-z0-9]+)*', project)
                or not isinstance(record, dict)):
            continue
        expected = path_key(record.get('root'))
        if expected is None:
            continue
        if declared == expected or declared is None and cwd is not None and Path(cwd).is_relative_to(Path(expected)):
            matches.append((project, expected))
    if len(matches) != 1:
        return None
    project, expected = matches[0]
    # Neither cwd nor current_dir can contradict an explicit project root.
    for value in (payload.get('cwd'), workspace.get('current_dir')):
        if value not in (None, ''):
            actual = path_key(value)
            if actual is None or not Path(actual).is_relative_to(Path(expected)):
                return None
    normalized = {**payload, 'cwd': cwd or expected,
                  'workspace': {**workspace, 'project_dir': expected}}
    target = future_target(normalized, root, allow_existing=True)
    return (target, normalized) if target is not None else None


def rpm_route(payload, root=ROOT):
    """Private RPM route also works when its registered tunnel is disconnected."""
    if not isinstance(payload, dict):
        return None
    expected = path_key(r'D:\LupItA-Work\RPM-INC')
    workspace = payload.get('workspace')
    if workspace is not None and not isinstance(workspace, dict):
        return None
    workspace = workspace or {}
    paths = {}
    for name in ('project_dir', 'current_dir'):
        value = workspace.get(name)
        if value not in (None, ''):
            key = path_key(value)
            if key is None or not Path(key).is_relative_to(Path(expected)):
                return None
            paths[name] = key
    if 'project_dir' in paths and paths['project_dir'] != expected:
        return None
    cwd = path_key(payload.get('cwd'))
    cwd_is_rpm = cwd is not None and Path(cwd).is_relative_to(Path(expected))
    ids = [payload[k] for k in ('conversation_id', 'session_id')
           if payload.get(k) not in (None, '')]
    if (any(not isinstance(value, str) or not re.fullmatch(r'[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}', value) for value in ids)
            or len(set(ids)) > 1):
        return None
    if ids:
        try:
            registry_path = plain(root/'runtime/remote-control.json')
            if registry_path.stat().st_size > 1048576:
                return None
            sessions = load(registry_path).get('sessions', {})
            row = sessions.get('rpminc', {}) if isinstance(sessions, dict) else {}
        except (OSError, ValueError):
            return None
        if (not isinstance(row, dict) or row.get('conversation_id') != ids[0]
                or type(row.get('pid')) is not int or row['pid'] <= 0):
            return None
        if not cwd_is_rpm:
            # An explicit RPM project root may correct a neutral launch cwd;
            # a different LupItA project's cwd cannot be reassigned.
            other = [path_key(p) for p in (r'D:\LupItA-Work\TRR', r'D:\LupItA-Work\PERSONAL', r'D:\LupItA-Work\LUPITA-STATION')]
            if (paths.get('project_dir') != expected
                    or cwd is not None and any(Path(cwd).is_relative_to(Path(p)) for p in other)):
                return None
    elif not cwd_is_rpm:
        return None
    try:
        target = plain(root/'projects/rpminc/statusline/ai_resource_status.py')
        if not target.is_file():
            return None
        return target, {**payload, 'cwd': cwd if cwd_is_rpm else expected}
    except (OSError, ValueError):
        return None


def scoped_route(payload, project, expected_root, root=ROOT):
    """Private RPM route also works when its registered tunnel is disconnected."""
    if (project,expected_root) not in (('personal', 'D:\\LupItA-Work\\PERSONAL'), ('station', 'D:\\LupItA-Work\\LUPITA-STATION')):
        return None
    if not isinstance(payload, dict):
        return None
    expected = path_key(expected_root)
    workspace = payload.get('workspace')
    if workspace is not None and not isinstance(workspace, dict):
        return None
    workspace = workspace or {}
    paths = {}
    for name in ('project_dir', 'current_dir'):
        value = workspace.get(name)
        if value not in (None, ''):
            key = path_key(value)
            if key is None or not Path(key).is_relative_to(Path(expected)):
                return None
            paths[name] = key
    if 'project_dir' in paths and paths['project_dir'] != expected:
        return None
    cwd = path_key(payload.get('cwd'))
    cwd_is_rpm = cwd is not None and Path(cwd).is_relative_to(Path(expected))
    ids = [payload[k] for k in ('conversation_id', 'session_id')
           if payload.get(k) not in (None, '')]
    if (any(not isinstance(value, str) or not re.fullmatch(r'[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}', value) for value in ids)
            or len(set(ids)) > 1):
        return None
    if not cwd_is_rpm and paths.get('project_dir') != expected:
        return None
    peers=[path_key(p) for p in (r'D:\LupItA-Work\TRR', r'D:\LupItA-Work\RPM-INC', r'D:\LupItA-Work\PERSONAL', r'D:\LupItA-Work\LUPITA-STATION') if path_key(p)!=expected]
    if cwd is not None and not cwd_is_rpm and any(Path(cwd).is_relative_to(Path(p)) for p in peers):
        return None
    if ids:
        try:
            registry_path = plain(root/'projects'/project/'runtime/remote-control.json')
            if registry_path.stat().st_size > 1048576:
                return None
            sessions = load(registry_path).get('sessions', {})
            row = sessions.get(project, {}) if isinstance(sessions, dict) else {}
        except (OSError, ValueError):
            return None
        if (not isinstance(row, dict) or row.get('conversation_id') != ids[0]
                or type(row.get('pid')) is not int or row['pid'] <= 0):
            return None
        if not cwd_is_rpm:
            # An explicit RPM project root may correct a neutral launch cwd;
            # a different LupItA project's cwd cannot be reassigned.
            other = [path_key(p) for p in (r'D:\LupItA-Work\TRR', r'D:\LupItA-Work\RPM-INC', r'D:\LupItA-Work\PERSONAL', r'D:\LupItA-Work\LUPITA-STATION') if path_key(p) != expected]
            if (paths.get('project_dir') != expected
                    or cwd is not None and any(Path(cwd).is_relative_to(Path(p)) for p in other)):
                return None
    elif not cwd_is_rpm:
        return None
    try:
        target = plain(root/'projects'/project/'statusline/ai_resource_status.py')
        if not target.is_file():
            return None
        return target, {**payload, 'cwd': cwd if cwd_is_rpm else expected}
    except (OSError, ValueError):
        return None

def own_route(payload, root=ROOT):
    for project,workspace in (('personal', 'D:\\LupItA-Work\\PERSONAL'), ('station', 'D:\\LupItA-Work\\LUPITA-STATION')):
        match=scoped_route(payload,project,workspace,root)
        if match is not None:
            return match
    return None

def main():
    raw=sys.stdin.read(1048577)
    try:
        payload=json.loads(raw) if len(raw)<=1048576 else {}
    except ValueError:
        payload={}
    rpm=authoritative_binding_route(payload)
    if rpm is None:
        rpm=rpm_route(payload)
    if rpm is None:
        rpm=own_route(payload)
    if rpm is not None:
        target,payload=rpm
        raw=json.dumps(payload,ensure_ascii=True)
    else:
        target=future_target(payload)
    if target is None:
        # Execute the original dispatcher verbatim, preserving original scope,
        # quotas, colors, callbacks and existing projects' stdin behavior.
        target=ROOT/'statusline/ai_resource_status.py'
    sys.stdin=io.StringIO(raw)
    sys.path.insert(0,str(target.parent))
    runpy.run_path(str(target),run_name='__main__')
    return 0

if __name__=='__main__':
    if hasattr(sys.stdout, 'reconfigure'):
        sys.stdout.reconfigure(encoding='utf-8', errors='replace')
    raise SystemExit(main())
