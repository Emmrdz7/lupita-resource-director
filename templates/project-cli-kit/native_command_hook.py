"""Handle explicit local resource commands before inference; forward other hooks.

The native CLI may retain its local input event. This handler never submits it
to a model, injects a tool call, changes a conversation DB or restarts an agent.
"""
from __future__ import annotations
import argparse
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time

PATTERN = re.compile(r'\s*/?command(?:\s+(menu|manual|status|list|tree|auto|worker:auto|(?:pool|model|bridge):[A-Za-z0-9_.:/-]{1,160}))?\s*\Z')


def plain(value):
    path=Path(value).absolute();cursor=path
    while True:
        if cursor.is_symlink() or getattr(cursor,'is_junction',lambda:False)():raise ValueError('linked_controller')
        if cursor.parent==cursor:break
        cursor=cursor.parent
    return path.resolve()


def resolve(descriptor_path):
    descriptor_path=plain(descriptor_path)
    d=json.loads(descriptor_path.read_text(encoding='utf-8-sig'))
    project=d.get('id')
    if not isinstance(project,str) or not re.fullmatch(r'[a-z][a-z0-9-]{0,47}',project) or project in {'trr','therealreal'}:
        raise ValueError('invalid_project')
    control=plain(d['control_root_ref']);scope=control/'projects'/project
    if descriptor_path != scope/'project-descriptor.json':raise ValueError('descriptor_scope')
    binding=json.loads((scope/'controller-binding.json').read_text(encoding='utf-8-sig'))
    release=plain(binding['release_dir']);manifest=plain(binding['manifest_path'])
    if release.parent != scope/'releases' or manifest != release/'release-manifest.json':raise ValueError('release_scope')
    raw=manifest.read_bytes()
    if hashlib.sha256(raw).hexdigest()!=binding['manifest_sha256']:raise ValueError('manifest_mismatch')
    for row in json.loads(raw)['files']:
        path=release/row['path']
        if not path.resolve().is_relative_to(release.resolve()) or path.resolve()!=path:raise ValueError('linked_payload')
        if hashlib.sha256(path.read_bytes()).hexdigest()!=row['sha256']:raise ValueError('payload_mismatch')
    if (release/'project-descriptor.json').read_bytes()!=descriptor_path.read_bytes():raise ValueError('descriptor_mismatch')
    return d,scope,release


def load_frontdoor(release):
    import importlib
    source=release/'src/work_control';name='_local_menu_'+hashlib.sha256(str(source).encode()).hexdigest()[:16]
    if name not in sys.modules:
        spec=importlib.util.spec_from_file_location(name,source/'__init__.py',submodule_search_locations=[str(source)])
        module=importlib.util.module_from_spec(spec);sys.modules[name]=module;spec.loader.exec_module(module)
    return importlib.import_module(name+'.frontdoor_dispatch')


def local(payload, descriptor_path, *, spawn=subprocess.Popen):
    typed=payload.get('lastUserInput') if isinstance(payload,dict) else None
    match=PATTERN.fullmatch(typed) if isinstance(typed,str) else None
    if not isinstance(typed,str) or not re.match(r'\s*/?command(?:\s|$)',typed):return None
    # A local completion marker also lets the interactive TUI return to idle.
    # It is SDK metadata, never an assistant reply or inference instruction.
    stopped={'injectSteps':[{'ephemeralMessage':'Selector local /command: apertura procesada sin consultar modelos.'}],
             'terminationBehavior':'terminate'}
    try:
        if not match:raise ValueError('unknown_local_command_option')
        d,scope,release=resolve(descriptor_path);front=load_frontdoor(release)
        context=front._scope(d,payload)
        rows=front._tail_rows(context['transcript'])
        users=[r for r in rows if r.get('source')=='USER_EXPLICIT' and r.get('type')=='USER_INPUT' and r.get('status')=='DONE']
        if not users:raise ValueError('explicit_user_missing')
        row=users[-1];raw=row.get('content','');step=row.get('step_index')
        if type(step) is not int or row.get('truncated_fields') or front._stamp(row.get('created_at'))<=context['activation']:
            raise ValueError('stale_user_command')
        # Only the first native USER_REQUEST is authority; settings/skill metadata
        # is never interpreted as a command. Accept the exact plain legacy form.
        prefix=re.match(r'\A<USER_REQUEST>\r?\n([\s\S]*?)\r?\n</USER_REQUEST>(?:\r?\n|$)',raw)
        if (prefix.group(1) if prefix else raw)!=typed:raise ValueError('user_command_mismatch')
        identity=hashlib.sha256(json.dumps([context['session_key'],step,row['created_at'],typed]).encode()).hexdigest()
        folder=scope/'runtime/local-commands';folder.mkdir(parents=True,exist_ok=True)
        journal=folder/(identity+'.json')
        if journal.exists():return stopped
        if any(r.get('source')=='MODEL' and type(r.get('step_index')) is int and r['step_index']>step for r in rows):
            raise ValueError('command_turn_already_started')
        action=match.group(1) or 'manual'
        with journal.open('x',encoding='utf-8') as f:
            json.dump({'schema':1,'project':d['id'],'conversation_id':payload['conversationId'],
                'human_step':step,'action':action,'state':'launch_reserved','model_calls':0,
                'created_at':time.time()},f)
        # Direct process arguments, no shell interpolation or AI permission grant.
        output=folder/(identity+'.output.log')
        args=[sys.executable,'-B',str(Path(__file__).resolve()),'--descriptor',str(descriptor_path),'--gui-worker','--action',action]
        with output.open('ab') as log:
            child=spawn(args,stdin=subprocess.DEVNULL,stdout=log,stderr=log,close_fds=True,
                creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0),
                env=dict(os.environ,PYTHONUTF8='1',PYTHONIOENCODING='utf-8'))
        receipt=json.loads(journal.read_text(encoding='utf-8'));receipt.update(state='process_started',pid=child.pid)
        front._atomic(journal,receipt)
        return stopped
    except Exception as error:
        # A local command must never fall through to an AI turn after an error.
        return {'terminationBehavior':'terminate','injectSteps':[{'errorMessage':{'userMessage':
            'No se abrió el selector local: '+type(error).__name__+'. No se consultó al modelo.'}}]}


def worker(descriptor_path,action):
    d,scope,release=resolve(descriptor_path)
    sys.path.insert(0,str(release/'src'))
    os.environ.update(AI_CONTROL_ROOT=d['control_root_ref'],AI_CONTROL_PROJECT_CONFIG_DIR=d['config_dir'],
                      AI_CONTROL_SOURCE_ROOT=str(release/'src'))
    from work_control import config,resource_menu
    config.PROJECT_ALIASES={d['id']:d['id']}
    if action not in {'menu','manual','list','status','tree'}:
        resource_menu.command(d['id'],action)
    return resource_menu.open_tree(d['id'])


def main():
    parser=argparse.ArgumentParser();parser.add_argument('--descriptor',required=True)
    parser.add_argument('--event',default='pre-invocation');parser.add_argument('--gui-worker',action='store_true');parser.add_argument('--action',default='manual')
    args=parser.parse_args()
    if args.gui_worker:
        print(json.dumps(worker(args.descriptor,args.action)));return 0
    raw=sys.stdin.buffer.read(512*1024+1)
    payload=json.loads(raw)
    result=local(payload,args.descriptor) if args.event=='pre-invocation' else None
    if result is not None:print(json.dumps(result));return 0
    # Preserve the installed hook for every non-menu event; no new agent turn.
    _,_,release=resolve(args.descriptor)
    done=subprocess.run([sys.executable,'-B',str(release/'project_director_hook.py'),
        '--descriptor',args.descriptor,'--event',args.event],input=raw,capture_output=True,timeout=10)
    sys.stdout.buffer.write(done.stdout);sys.stderr.buffer.write(done.stderr);return done.returncode


if __name__=='__main__':raise SystemExit(main())
