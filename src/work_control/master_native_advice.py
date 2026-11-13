"""Master's scoped native research client; no paid Codex browser courier.

Uses the same installed broker and preserved wire receipts as project CLIs.
The existing legacy Master history is never migrated, relabeled or replayed.
"""
from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
from uuid import UUID

from .config import ConfigError
from .master_bridge import _regular
from .runtime_paths import configuration_source_root

ADVISORS = {'chatgpt-personal':'chatgpt', 'deepseek':'deepseek'}


def _read(path):
    path = _regular(Path(path).absolute())
    if not path.is_file() or path.stat().st_size > 1024 * 1024:
        raise ConfigError('Native Master Bridge metadata is unavailable')
    value = json.loads(path.read_text(encoding='utf-8-sig'))
    if not isinstance(value,dict):
        raise ConfigError('Native Master Bridge metadata must be an object')
    return value


def _sealed(root, name):
    manifest = _read(root/'manifest.json')
    rows = manifest.get('files', [])
    if not isinstance(rows,list) or not 1 <= len(rows) <= 150:
        raise ConfigError('Native Bridge manifest is invalid')
    expected = next((row.get('sha256') for row in rows if isinstance(row,dict) and row.get('path') == name), None)
    path = _regular(root/name)
    if not expected or not path.is_file() or path.stat().st_size > 2 * 1024 * 1024 or hashlib.sha256(path.read_bytes()).hexdigest() != expected:
        raise ConfigError('Installed native Bridge integrity failed: ' + name)
    return path


def _module(root,name):
    path = _sealed(root,name+'.py')
    spec = importlib.util.spec_from_file_location('_master_native_'+name,path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def settings():
    root = _regular(configuration_source_root()/'web-chat-bridge').absolute()
    path = _regular(root/'lupita.json')
    if not path.is_file():
        return None
    config = _read(path)
    if config.get('transport') != 'chrome-devtools-mcp':
        return None
    binding = config.get('research',{}).get('project_bindings',{}).get('lupita',{})
    if (config.get('allowed_projects') != ['lupita'] or config.get('automatic_routing') is not True
            or config.get('research',{}).get('enabled') is not True or not binding.get('project_root')
            or not binding.get('memory_namespace') or not Path(binding['project_root']).is_absolute()
            or config.get('workspace_root') != binding['project_root']):
        raise ConfigError('Native Master Bridge needs its own exact root and memory binding')
    return root,path,config


def modes(config,advisor):
    provider = ADVISORS.get(advisor)
    enabled = config.get('devtools',{}).get('enabled_modes',{})
    available = enabled.get(provider,['chat']) if isinstance(enabled,dict) else []
    allowed = ('chat',) if provider == 'deepseek' else ('chat','pro','deep-research')
    return [mode for mode in allowed if isinstance(available,list) and mode in available]


def options():
    """None means absent; an unhealthy configured native client yields no routes."""
    configured = settings()
    if configured is None:
        return None
    root,path,config = configured
    health = _module(root,'devtools_receipts').read_native_transport_health(config,bridge_root=root)
    if health.get('status') != 'ready' or health.get('fresh') is not True:
        return {}
    result = {}
    for advisor,provider in ADVISORS.items():
        row = config.get('advisors',{}).get(advisor,{})
        allowed = modes(config,advisor)
        if row.get('enabled') is True and row.get('provider') == provider and allowed:
            result[advisor] = {'provider':provider, 'workspace_name':row.get('workspace_name'),
                'expected_email':row.get('expected_email'), 'supported_modes':allowed,
                'transport':'chrome-devtools-mcp', 'quota':'not_reported',
                'identity':'must_be_checked_before_send', 'mode_availability':'configured; real UI verified per request'}
    return result


def _call(root, config_path, action, *, identity=None, packet=None, digest=None, timeout=210):
    # Verify every installed import before starting the broker, not just its entry point.
    for row in _read(root/'manifest.json').get('files',[]):
        name = row.get('path') if isinstance(row,dict) else None
        if not isinstance(name,str) or Path(name).is_absolute() or '..' in Path(name).parts:
            raise ConfigError('Unsafe native Bridge manifest path')
        _sealed(root,name)
    argv = [sys.executable,'-B',str(_sealed(root,'research_broker.py')),
            '--config',str(config_path),'--root',str(root/'runtime'),action]
    if action == 'submit': argv += ['--packet',str(packet)]
    else: argv.append(identity)
    if action == 'get': argv.append('--include-report')
    if action == 'commit': argv += ['--preparation-sha256',digest]
    if action == 'confirm-plan': argv += ['--plan-sha256',digest]
    done = subprocess.run(argv,cwd=str(root),env={**os.environ,'PYTHONUTF8':'1'},capture_output=True,
                          text=True,encoding='utf-8',timeout=timeout,check=False)
    if done.returncode or len(done.stdout or '') > 1024 * 1024:
        raise ConfigError('Native research phase failed; preserve the existing UUID')
    result = json.loads(done.stdout)
    if not isinstance(result,dict) or result.get('error'):
        raise ConfigError('Native research returned an invalid receipt')
    return result


def verified(result,identity,advisor,mode):
    configured = settings()
    if configured is None or not isinstance(result,dict): return False
    root,_,config = configured
    return (all(result.get(key) == value for key,value in (
        ('id',identity),('project','lupita'),('advisor',advisor),('provider',ADVISORS.get(advisor)),
        ('requested_mode',mode),('status','completed')))
        and all(result.get('evidence',{}).get(key) is True for key in ('verified','context_match','send_verified'))
        and _module(root,'devtools_receipts').validate_native_receipt(result,config,bridge_root=root))


def resume(workspace,identity,action='status',*,plan_sha256=None):
    """Continue only an owned saved UUID; this API never submits/sends/commits a prompt."""
    if str(UUID(identity)) != identity or action not in {'status','collect','confirm-plan'}:
        raise ConfigError('Use status, collect or confirm-plan with an existing canonical research UUID')
    configured=settings()
    if configured is None: raise ConfigError('Native Master Bridge is not configured')
    root,path,config=configured
    binding=config['research']['project_bindings']['lupita']
    if Path(workspace).resolve() != Path(binding['project_root']).resolve():
        raise ConfigError('Research belongs to another workspace')
    packet=_read(Path(workspace).resolve()/'.ai-control/inbox/bridge-research'/(identity+'.json'))
    manifest=packet.get('dossier',{}).get('manifest',{})
    if manifest.get('request_id') != identity or manifest.get('project') != 'lupita':
        raise ConfigError('Research packet ownership does not match')
    advisor=packet.get('advisor'); mode=packet.get('requested_mode')
    result=_call(root,path,'get',identity=identity,timeout=30)
    if any(result.get(key) != value for key,value in (
            ('id',identity),('project','lupita'),('advisor',advisor),('requested_mode',mode))):
        raise ConfigError('Saved research identity does not match its packet')
    if action != 'status':
        if advisor not in (options() or {}): raise ConfigError('Native research transport is unavailable')
        if action == 'confirm-plan':
            pending=result.get('pending_action',{})
            if (mode != 'deep-research' or result.get('status') != 'action_required'
                    or not isinstance(plan_sha256,str) or len(plan_sha256) != 64
                    or pending.get('plan_sha256') != plan_sha256
                    or not _module(root,'devtools_receipts').validate_native_receipt(result,config,bridge_root=root)):
                raise ConfigError('Confirm only the exact verified visible research plan hash')
        result=_call(root,path,action,identity=identity,digest=plan_sha256)
        result=_call(root,path,'get',identity=identity,timeout=30)
    if result.get('status') == 'completed' and not verified(result,identity,advisor,mode):
        raise ConfigError('Completed research has no valid native proof; answer remains quarantined')
    return result


def ask(workspace,advisor,question,*,request_id,requested_mode='chat'):
    if str(UUID(request_id)) != request_id:
        raise ConfigError('Native Master research requires its canonical UUID')
    configured = settings()
    if configured is None: raise ConfigError('Native Master Bridge is not configured')
    root,path,config = configured
    binding = config['research']['project_bindings']['lupita']
    if (advisor not in ADVISORS or requested_mode not in modes(config,advisor)
            or Path(workspace).resolve() != Path(binding['project_root']).resolve()
            or advisor not in (options() or {})):
        raise ConfigError('Native Master advisor, mode, health or workspace unavailable')
    folder = _regular(Path(workspace).resolve()/'.ai-control/inbox/bridge-research')
    folder.mkdir(parents=True,exist_ok=True)
    packet_path = _regular(folder/(request_id+'.json'))
    if packet_path.exists():
        # The caller's durable reservation normally handles this; never repeat a phase here.
        return _call(root,path,'get',identity=request_id,timeout=30)
    target = config['advisors'][advisor]
    dossier = _module(root,'research_context').build_dossier(project='lupita',project_root=str(Path(workspace).resolve()),
        memory_namespace=binding['memory_namespace'],request_id=request_id,objective=question,sources=[],
        constraints=['Advice only. The local executor verifies and applies changes.',
                     'Public sources only if needed. No private connectors, communications, purchases or external mutations.'],
        created_utc=datetime.now(timezone.utc).isoformat(),
        destination={'provider':ADVISORS[advisor],'account_route':advisor,'workspace':target.get('workspace_name')},
        authorization={'authorized':True,'basis':'project_policy','reference':'Jev selected this bounded own-project advisory under Master policy.'},
        confidentiality='project_internal')
    packet = {'dossier':dossier,'advisor':advisor,'requested_mode':requested_mode,'timeout_seconds':180,'deep_think':advisor=='deepseek'}
    with packet_path.open('x',encoding='utf-8') as handle: json.dump(packet,handle,ensure_ascii=False)
    submitted = _call(root,path,'submit',packet=packet_path,timeout=30)
    if submitted.get('id') != request_id or submitted.get('status') != 'queued': return submitted
    result = _call(root,path,'send',identity=request_id)
    if (result.get('status') == 'prepared' and result.get('id') == request_id
            and result.get('requested_mode') == requested_mode
            and _module(root,'devtools_receipts').validate_native_receipt(result,config,bridge_root=root)):
        result = _call(root,path,'commit',identity=request_id,digest=result['pending_action']['preparation_sha256'])
    if result.get('status') == 'completed': result = _call(root,path,'get',identity=request_id,timeout=30)
    return result
