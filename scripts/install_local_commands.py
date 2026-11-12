"""Install only local slash interception, without restarting any CLI or job.

Business runtimes and their sealed controller bindings are read-only. Every
changed hook/skill is backed up and compared before atomic replacement.
"""
from __future__ import annotations
import argparse
from datetime import datetime, timezone
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import sys

REPO=Path(__file__).resolve().parents[1]
KIT=REPO/'templates/project-cli-kit'
sys.path.insert(0,str(KIT))
from command_templates import generated_command_skill


def short_python():
    import ctypes
    result=ctypes.create_unicode_buffer(32768)
    if not ctypes.windll.kernel32.GetShortPathNameW(sys.executable,result,len(result)):
        raise RuntimeError('Cannot resolve Python short path')
    if any(c in result.value for c in ' "'):raise ValueError('Python path is not space-free')
    return result.value


def atomic(path,data):
    path.parent.mkdir(parents=True,exist_ok=True)
    temporary=path.with_name(path.name+'.'+str(os.getpid())+'.tmp')
    try:
        with temporary.open('xb') as f:f.write(data)
        os.replace(temporary,path)
    finally:temporary.unlink(missing_ok=True)


def install(control,projects,evidence,*,apply=False,python=None):
    source=KIT/'native_command_hook.py';data=source.read_bytes()
    digest=hashlib.sha256(data).hexdigest()
    destination=control/'local-commands'/digest[:16]/source.name
    spec=importlib.util.spec_from_file_location('_command_install_validation',source)
    native=importlib.util.module_from_spec(spec);spec.loader.exec_module(native)
    python=python or short_python()
    changes=[];bindings={}
    for project in projects:
        descriptor=control/'projects'/project/'project-descriptor.json'
        d,scope,release=native.resolve(descriptor)
        root=Path(d['root'])
        hooks_path=root/'.agents/hooks.json'
        before=hooks_path.read_bytes();hooks=json.loads(before)
        events=hooks['project-director-continuity']
        if len(events.get('PreInvocation',[]))!=1:raise ValueError('Unexpected PreInvocation handlers')
        prior=events['PreInvocation'][0]
        if prior.get('type')!='command':raise ValueError('Unexpected hook type')
        argv=f'{python} -B {destination} --descriptor {descriptor} --event pre-invocation'
        if any(c in str(destination)+str(descriptor) for c in ' "'):raise ValueError('Hook paths must be space-free')
        events['PreInvocation']=[dict(prior,command=argv,timeout=4)]
        changes.append((hooks_path,before,(json.dumps(hooks,indent=2,ensure_ascii=False)+'\n').encode()))
        skill=root/'.agents/skills/command/SKILL.md'
        changes.append((skill,skill.read_bytes() if skill.exists() else None,
                        generated_command_skill(project,scope/('work-rpm.ps1' if project=='rpminc' else 'work-'+project+'.ps1')).encode()))
        bindings[project]=hashlib.sha256((scope/'controller-binding.json').read_bytes()).hexdigest()
    receipt={'schema':1,'utc':datetime.now(timezone.utc).isoformat(),'projects':projects,
             'handler':str(destination),'handler_sha256':digest,'restarted_sessions':0,
             'provider_calls':0,'controller_binding_sha256':bindings,
             'files':[{'path':str(p),'before_sha256':hashlib.sha256(b).hexdigest() if b is not None else None,
                       'after_sha256':hashlib.sha256(a).hexdigest()} for p,b,a in changes],'applied':False}
    if not apply:return receipt
    evidence.mkdir(parents=True,exist_ok=False)
    for i,(path,before,after) in enumerate(changes):
        if before is not None:(evidence/f'{i:03}-{path.name}.before').write_bytes(before)
    (evidence/'plan.json').write_text(json.dumps(receipt,indent=2)+'\n',encoding='utf-8')
    # Check all preimages before the first live write.
    for path,before,_ in changes:
        if (path.read_bytes() if path.exists() else None)!=before:raise ValueError('Live integration changed during planning')
    if destination.exists() and destination.read_bytes()!=data:raise ValueError('Handler destination collision')
    atomic(destination,data)
    atomic(destination.with_name('manifest.json'),(json.dumps({'schema':1,'files':[{'path':source.name,'sha256':digest}]},indent=2)+'\n').encode())
    done=[]
    try:
        for path,before,after in changes:
            if (path.read_bytes() if path.exists() else None)!=before:raise ValueError('Concurrent hook edit')
            atomic(path,after);done.append((path,before))
        for project,value in bindings.items():
            if hashlib.sha256((control/'projects'/project/'controller-binding.json').read_bytes()).hexdigest()!=value:
                raise ValueError('Controller binding changed concurrently')
    except Exception:
        for path,before in reversed(done):
            if before is not None:atomic(path,before)
            else:path.unlink(missing_ok=True)
        raise
    receipt['applied']=True
    (evidence/'receipt.json').write_text(json.dumps(receipt,indent=2)+'\n',encoding='utf-8')
    return receipt


if __name__=='__main__':
    parser=argparse.ArgumentParser();parser.add_argument('--control',type=Path,default=Path('C:/AI-Control'))
    parser.add_argument('--projects',nargs='+',default=['rpminc','personal','station','tcna','smurfit'])
    parser.add_argument('--evidence',type=Path,required=True);parser.add_argument('--apply',action='store_true')
    args=parser.parse_args()
    print(json.dumps(install(args.control,args.projects,args.evidence,apply=args.apply),indent=2))
