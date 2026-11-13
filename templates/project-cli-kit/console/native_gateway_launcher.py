"""Native AGY presentation around the guarded Jev executor; no native tools.

The original conversation is backed up and resumed in place. The native frontend
receives guarded results for one presentation response; only the Jev-controlled
worker can execute tools. Remote input follows the same hook.
"""
from __future__ import annotations

import argparse
from contextlib import closing
from datetime import datetime, timezone
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import shutil
import signal
import sqlite3
import subprocess
import sys
import threading
import uuid

from project_console import plain, resolve, configure, module, background_telemetry

CREATE_SUSPENDED = 0x00000004


def read(path):
    return json.loads(plain(path).read_text(encoding='utf-8-sig'))


def write(path, value):
    path = plain(path); path.parent.mkdir(parents=True, exist_ok=True)
    raw = value if isinstance(value, bytes) else (json.dumps(value, indent=2, ensure_ascii=False)+'\n').encode()
    temp = path.with_name(path.name+'.'+uuid.uuid4().hex+'.tmp')
    try:
        with temp.open('xb') as stream:
            stream.write(raw); stream.flush(); os.fsync(stream.fileno())
        os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)


def digest(path):
    return hashlib.sha256(plain(path).read_bytes()).hexdigest()


def verify_host(host):
    host=plain(host); manifest=read(host/'manifest.json')
    if manifest.get('tests') != 'passed' or manifest.get('kind') != 'prevention-console-host':
        raise ValueError('Untested native host')
    for name, value in manifest.get('files',{}).items():
        if Path(name).name != name or not name.endswith('.py') or digest(host/name) != value:
            raise ValueError('Native host integrity mismatch')
    if not {'native_gateway_hook.py','native_gateway_launcher.py','project_agent.py','guarded_tools.py'}.issubset(manifest.get('files',{})):
        raise ValueError('Incomplete native host')
    return manifest


def load_file(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    value = importlib.util.module_from_spec(spec); sys.modules[name] = value
    spec.loader.exec_module(value)
    return value


def native_support(release, project):
    native=release/'chat/session-runtime'
    registry=load_file('remote_registry',native/'remote_registry.py');registry.PROJECTS=frozenset({project})
    load_file('stderr_filter',native/'stderr_filter.py')
    return registry,load_file('_native_session_support',native/'session_launcher.py')


def verify_own_conversation(binding, scope, root, launcher, record):
    """Revalidate exact ownership, including the existing empty-summary proof."""
    cid=binding['conversation_id']
    if str(uuid.UUID(cid))!=cid or record.get('conversation_id')!=cid:
        raise ValueError('Native conversation is not this project registry binding')
    proof=binding.get('conversation_proof') or record.get('conversation_proof') or record
    try:
        launcher.verify_conversation(cid,plain(root))
    except ValueError:
        if not isinstance(proof,dict) or proof.get('conversation_binding')!='native_fresh_log' or proof.get('conversation_id')!=cid:
            raise ValueError('Original native conversation ownership is not verified') from None
        # The sealed verifier requires the exact old PID/log/token, workspace,
        # CID and existing empty active summary. Malformed/foreign metadata is
        # not accepted merely because normal verification raised ValueError.
        launcher.verify_registered_fresh_conversation(cid,plain(root),scope/'runtime/remote-sessions'/binding['project'],proof)
    return proof


def _windows_short_path(path):
    if os.name!='nt':raise ValueError('A Windows short path is required for native hook commands')
    import ctypes
    from ctypes import wintypes
    path=Path(path)
    if not path.exists():
        return str(Path(_windows_short_path(path.parent))/path.name)
    kernel=ctypes.WinDLL('kernel32',use_last_error=True)
    function=kernel.GetShortPathNameW
    function.argtypes=[wintypes.LPCWSTR,wintypes.LPWSTR,wintypes.DWORD];function.restype=wintypes.DWORD
    needed=function(str(path),None,0)
    if not needed:raise ctypes.WinError(ctypes.get_last_error())
    result=ctypes.create_unicode_buffer(needed)
    written=function(str(path),result,needed)
    if not written or written>=needed:raise ctypes.WinError(ctypes.get_last_error())
    if not os.path.samefile(path,result.value):raise ValueError('Native hook short path changed identity')
    return result.value


def command_path(path):
    """AGY's hook launcher treats quotes as literal executable characters."""
    value=str(path)
    if not re.fullmatch(r'[A-Za-z0-9_:./\\~\-]+',value):value=_windows_short_path(path)
    if not re.fullmatch(r'[A-Za-z0-9_:./\\~\-]+',value):
        raise ValueError('Native hook path is not safely representable without quotes')
    return value


def stop_owned_process(child, job, lease):
    """Close containment and also reap a child whose startup never got assigned."""
    try:
        if job:job.close()
    finally:
        try:
            if child and child.poll() is None:
                child.kill();child.wait(timeout=5)
        finally:
            if lease:lease.close()


def own_summary(source, destination, conversation):
    """Copy just the bound summary, never other projects or search content."""
    with closing(sqlite3.connect(plain(source).as_uri()+'?mode=ro', uri=True)) as src:
        sql = src.execute("SELECT sql FROM sqlite_master WHERE name='conversation_summaries'").fetchone()[0]
        row = src.execute('SELECT * FROM conversation_summaries WHERE conversation_id=?', (conversation,)).fetchone()
        if not row: raise ValueError('Original conversation summary missing')
        with closing(sqlite3.connect(destination)) as dst:
            dst.execute(sql)
            dst.execute('INSERT INTO conversation_summaries VALUES ('+','.join('?' for _ in row)+')', row)
            dst.commit()


def copy_conversation(source, target, conversation):
    """Make a consistent own-conversation copy exactly once, retaining sources."""
    if str(uuid.UUID(conversation)) != conversation: raise ValueError('Invalid conversation UUID')
    source, target = plain(source), plain(target)
    database = plain(source/'conversations'/(conversation+'.db'))
    dest = target/'conversations'/(conversation+'.db')
    if dest.exists(): raise ValueError('Existing native history must never be overwritten')
    dest.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(database.as_uri()+'?mode=ro', uri=True)) as src:
        with closing(sqlite3.connect(dest)) as dst:
            src.backup(dst)
            if dst.execute('PRAGMA quick_check').fetchone()[0] != 'ok': raise ValueError('Conversation backup invalid')
            steps = dst.execute('SELECT count(*) FROM steps').fetchone()[0]
    own_summary(source/'conversation_summaries.db', target/'conversation_summaries.db', conversation)
    brain = plain(source/'brain'/conversation)
    if brain.is_dir():
        for folder, dirs, files in os.walk(brain, followlinks=False):
            for name in [*dirs, *files]: plain(Path(folder)/name)
        shutil.copytree(brain, target/'brain'/conversation)
    return {'conversation_id': conversation, 'steps_copied': steps, 'source_preserved': True,
            'copied_database_sha256': digest(dest), 'other_conversations_copied': 0}


def agent_text():
    return ('---\nname: lupita-native-gateway\ndescription: Native UI for the guarded Jev director.\n'
            'tools: []\nmainAgent: true\nsubagent: false\ninheritMcp: false\n'
            'inheritCustomizations: true\nexcludeDefaultComponents: true\ncommandExecutionPolicy: off\n---\n'
            '# System Prompt\nThis is a presentation-only frontend. The host hook handles each new human request '
            'through Jev and the guarded executor. Reproduce the completed worker result from the current hook '
            'faithfully, retaining uncertainty and limitations. Do not add facts, promise work, reinterpret failures, '
            'execute tools, delegate, or resume historical tasks. If invoked without a current handled result, '
            'report a gateway configuration error.\n')


def hook_config(binding, host, python):
    # This is a fixed administrator-written command. User input is JSON stdin.
    command = ' '.join([command_path(python), '-B', command_path(host/'native_gateway_hook.py'), '--binding', command_path(binding)])
    return {'lupita-guarded-gateway': {
        'PreInvocation': [{'type': 'command', 'command': command+' --event pre-invocation', 'timeout': 1500}],
        'PostInvocation': [{'type': 'command', 'command': command+' --event post-invocation', 'timeout': 15}],
        'PreToolUse': [{'matcher': '*', 'hooks': [{'type': 'command', 'command': command+' --event pre-tool', 'timeout': 15}]}]}}


def native_settings(binding_path, host, python):
    status = ' '.join([command_path(python), '-B', command_path(host/'native_gateway_launcher.py'), '--binding', command_path(binding_path), '--statusline'])
    return {'toolPermission':'request-review', 'allowNonWorkspaceAccess':False,
            'permissions':{'deny':['read_file(*)','write_file(*)','command(*)','read_url(*)',
                'execute_url(*)','download_url(*)','unsandboxed(*)','mcp(*)']},
            'statusLine':{'command':status}, 'title':{'command':''}}


def prepare(control, project, host, evidence, source=None):
    """Prepare only. Activation of project hooks/launcher is a separate idle step."""
    control, host, evidence = plain(control), plain(host), plain(evidence)
    descriptor, scope, release = resolve(control, project)
    verify_host(host)
    registry = read(scope/'runtime/remote-control.json')['sessions'][project]
    conversation = registry['conversation_id']
    _,support=native_support(release,project)
    proof=verify_own_conversation({'project':project,'conversation_id':conversation},scope,descriptor['root'],support,registry)
    source = plain(source or Path.home()/'.gemini/antigravity-cli')
    evidence.mkdir(parents=True, exist_ok=False)
    runtime = scope/'runtime/native-gateway'
    data = runtime
    if (scope/'config/native-gateway.json').exists(): raise ValueError('Existing gateway requires scoped upgrade, not reseeding')
    copy = copy_conversation(source, evidence/'native-history', conversation)
    native = module(release, 'agy_controlled').require_adapter_ready(None, root=control)
    binding = {'schema':1, 'enabled':True, 'project':project, 'workspace':descriptor['root'],
               'conversation_id':conversation, 'activation_utc':datetime.now(timezone.utc).isoformat(),
               'transcript_path':str(source/'brain'/conversation/'.system_generated/logs/transcript.jsonl'),
               'host_dir':str(host), 'runtime_path':native['runtime_path'], 'runtime_sha256':native['runtime_sha256'],
               'native_app_data':str(source), 'original_conversation':True, 'history_backup':copy,
               'conversation_proof':proof,
               'python':str(Path(sys.executable).resolve())}
    binding_path = scope/'config/native-gateway.json'
    hooks = hook_config(binding_path, host, Path(sys.executable).resolve())
    settings = native_settings(binding_path,host,Path(sys.executable).resolve())
    write(data/'settings.json', settings)
    root = plain(descriptor['root'])
    files = {str(root/'.agents/hooks.json'):json.dumps(hooks, indent=2).encode(),
             str(root/'.agents/agents/lupita-native-gateway.md'):agent_text().encode(),
             str(binding_path):json.dumps(binding, indent=2).encode()}
    before = {}
    for index, path in enumerate(files):
        target = plain(path)
        if target.exists():
            saved = evidence/('before-'+str(index)+'.bin'); saved.write_bytes(target.read_bytes())
            before[path] = {'backup':str(saved),'sha256':digest(target)}
        else: before[path] = None
    write(evidence/'prepared.json', {'project':project,'binding':binding,'before':before,
                                    'payload':{key:value.decode() for key,value in files.items()}})
    return binding


def launch(binding_path):
    binding_path = plain(binding_path); binding = read(binding_path)
    project = binding['project']; control = binding_path.parents[3]
    descriptor, scope, release = resolve(control, project); configure(descriptor, release)
    if binding_path != scope/'config/native-gateway.json' or binding.get('enabled') is not True: raise ValueError('Invalid native binding')
    host = plain(binding['host_dir'])
    verify_host(host)
    if digest(binding['runtime_path']) != binding['runtime_sha256']: raise ValueError('Native frontend binary changed')
    expected_hooks = hook_config(binding_path, host, Path(binding['python']))
    if read(Path(descriptor['root'])/'.agents/hooks.json') != expected_hooks: raise ValueError('Native execution gate changed')
    if (Path(descriptor['root'])/'.agents/agents/lupita-native-gateway.md').read_text(encoding='utf-8') != agent_text(): raise ValueError('Native tool exclusion changed')
    runtime=scope/'runtime/native-gateway'
    if plain(binding['native_app_data']) != plain(Path.home()/'.gemini/antigravity-cli'):
        raise ValueError('Original native data directory changed')
    if read(runtime/'settings.json') != native_settings(binding_path,host,Path(binding['python'])):
        raise ValueError('Native permission settings changed')
    registry,launcher=native_support(release,project)
    previous=read(scope/'runtime/remote-control.json').get('sessions',{}).get(project,{})
    proof=verify_own_conversation(binding,scope,descriptor['root'],launcher,previous)
    logs = scope/'runtime/remote-sessions'/project; logs.mkdir(parents=True, exist_ok=True)
    from agy_conversation import _WindowsJob, _WindowsRuntimeLease
    token=uuid.uuid4().hex; stamp=datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S')
    log=logs/(stamp+'-'+token+'.log'); err=logs/(stamp+'-'+token+'.stderr.log')
    with (logs/'launcher.lock').open('a+b') as lock:
        if not launcher.acquire_launcher_lock(lock): raise RuntimeError('TCNA is already open')
        job=None;lease=None;stop=threading.Event();child=None;record=None;registered=False
        monitor=None;drain=None;old_sigint=signal.getsignal(signal.SIGINT)
        try:
            job=_WindowsJob();lease=_WindowsRuntimeLease(binding['runtime_path'])
            if digest(binding['runtime_path'])!=binding['runtime_sha256']:raise ValueError('Native frontend binary changed before launch')
            command=[binding['runtime_path'],'--settings',str(runtime/'settings.json'),
                     '--agent','lupita-native-gateway','--conversation',binding['conversation_id'],
                     '--model','gemini-3.8-flash-low','--effort','low','--sandbox','--remote-control','--log-file',str(log)]
            child=subprocess.Popen(command,cwd=descriptor['root'],stdin=None,stdout=None,stderr=subprocess.PIPE,bufsize=0,
                creationflags=CREATE_SUSPENDED,env=dict(os.environ,PYTHONUTF8='1',PYTHONIOENCODING='utf-8'))
            record={'enabled':False,'url':'','session_token':token,'pid':child.pid,'conversation_id':binding['conversation_id'],
                    'connection_status':'starting','started_utc':datetime.now(timezone.utc).isoformat(),'log_file':str(log),
                    'conversation_binding':'native_guarded_gateway','transcript_path':binding['transcript_path'],
                    'conversation_proof':proof}
            if not registry.update_session(scope,project,record): raise RuntimeError('Cannot register native session')
            registered=True
            job.attach_and_resume(child)
            signal.signal(signal.SIGINT,lambda *_:None)
            filter_=launcher.StderrFilter()
            drain=threading.Thread(target=launcher.drain_stderr,args=(child.stderr,err,lambda data:sys.stderr.buffer.write(data),filter_),daemon=True)
            drain.start()
            def observe():
                monitor=registry.ConnectionMonitor(child.pid,descriptor['root'],binding['conversation_id'])
                while not stop.wait(.5):
                    try:
                        state=monitor.poll(log)
                        changed=launcher.connection_record(record,state)
                        if registry.update_session(scope,project,changed,expected_token=token):record.update(changed)
                    except (OSError,ValueError):pass
            monitor=threading.Thread(target=observe,daemon=True);monitor.start()
            with background_telemetry(control,project): code=child.wait()
            return code
        finally:
            stop.set()
            # A registry/Attach failure may precede assignment to the job.
            # Kill only this owned process, including a suspended startup.
            stop_owned_process(child,job,lease)
            for thread in (monitor,drain):
                if thread and thread.is_alive():thread.join(2)
            if registered:
                registry.update_session(scope,project,{**record,'enabled':False,'connection_status':'stopped',
                    'exit_code':child.returncode if child else None},expected_token=token)
            signal.signal(signal.SIGINT,old_sigint)


def main():
    parser=argparse.ArgumentParser();parser.add_argument('--binding',required=True);parser.add_argument('--statusline',action='store_true')
    args=parser.parse_args()
    if args.statusline:
        from console_display import ConsoleDisplay
        binding=read(args.binding);control=Path(args.binding).absolute().parents[3]
        descriptor,_,release=resolve(control,binding['project'])
        try: payload=json.loads(sys.stdin.read(131072))
        except (ValueError,OSError):payload={}
        width=payload.get('terminal_width',120) if isinstance(payload,dict) else 120
        print(ConsoleDisplay(descriptor,release,control).render(width=max(40,min(int(width or 120),400))))
        return 0
    return launch(args.binding)


if __name__=='__main__':
    try: raise SystemExit(main())
    except Exception as error:
        print('Native gateway: '+str(error),file=sys.stderr);raise SystemExit(2)
