"""Upgrade one console without replacing its history, context or sealed controller.

Installation does not contact providers, stop sessions or replay any request.
"""
from __future__ import annotations
import argparse
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import sys

from project_console import IDS, require_pool_backends, plain, resolve

FILES=('project_console.py','console_input.py','project_agent.py',
       'codex_conversation.py','agy_conversation.py','console_session.py','guarded_tools.py','guarded_media.py','guarded_command.py','guarded_worker.py')


def atomic(path,data):
    path.parent.mkdir(parents=True,exist_ok=True)
    temporary=path.with_name(path.name+'.'+str(os.getpid())+'.tmp')
    try:
        with temporary.open('xb') as out:
            out.write(data);out.flush();os.fsync(out.fileno())
        os.replace(temporary,path)
    finally:temporary.unlink(missing_ok=True)


def install(control,project,evidence):
    control=plain(control);evidence=plain(evidence)
    descriptor,scope,release=resolve(control,project);require_pool_backends(control,release)
    import prompt_toolkit  # Fail before changing a launcher if input support is absent.
    source=Path(__file__).resolve().parent
    files=FILES+tuple(name for name in ('local_supervisor.py',) if (source/name).exists())
    payloads={name:(source/name).read_bytes() for name in files}
    digests={name:hashlib.sha256(data).hexdigest() for name,data in payloads.items()}
    identity=hashlib.sha256(json.dumps(digests,sort_keys=True).encode()).hexdigest()[:16]
    host=plain(control/'project-console'/identity)
    evidence.mkdir(parents=True,exist_ok=False)
    launch=plain(scope/'Start-Current-AI.ps1')
    settings=plain(Path(descriptor['config_dir'])/'console.json')
    for name,path in [('launcher.before.ps1',launch),('console.before.json',settings)]:
        if path.exists():(evidence/name).write_bytes(path.read_bytes())
    for name,data in payloads.items():atomic(host/name,data)
    atomic(host/'manifest.json',json.dumps({'schema':1,'files':digests},indent=2).encode())
    quote=lambda value:str(value).replace("'","''")
    checks='\n'.join("if ((Get-FileHash -LiteralPath '"+quote(host/name)+"' -Algorithm SHA256).Hash.ToLowerInvariant() -ne '"+digest+"') { throw 'Console module integrity mismatch: "+name+"' }" for name,digest in digests.items())
    text=f'''#Requires -Version 5.1
[CmdletBinding()]
param([Parameter(ValueFromRemainingArguments=$true)][string[]]$ControllerArgs)
$ErrorActionPreference = 'Stop'
$env:PYTHONUTF8 = '1'
$env:PYTHONIOENCODING = 'utf-8'
$env:AI_CONTROL_DISABLE_RESOURCE_REFRESH = '1'
$Host.UI.RawUI.WindowTitle = 'LupItA {project.upper()} | Jev + pool'
Set-Location -LiteralPath '{quote(descriptor['root'])}'
{checks}
& '{quote(sys.executable)}' -B '{quote(host/'project_console.py')}' --project {project} --control '{quote(control)}'
exit $LASTEXITCODE
'''
    atomic(settings,json.dumps({'schema':1,'backend':'conversation','host_manifest':str(host/'manifest.json')},indent=2).encode())
    atomic(launch,text.encode('utf-8-sig'))
    receipt={'schema':1,'project':project,'host':str(host),'files':digests,
             'release':str(release),'launcher':str(launch),'backend':'conversation',
             'installed_utc':datetime.now(timezone.utc).isoformat(),
             'history_replaced':False,'providers_called':0,'sessions_terminated':0,'automatic_replays':0}
    atomic(evidence/'installation.json',json.dumps(receipt,indent=2).encode())
    return receipt


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--control',type=Path,default=Path('C:/AI-Control'))
    parser.add_argument('--project',choices=sorted(IDS),required=True)
    parser.add_argument('--evidence',type=Path,required=True)
    parser.add_argument('--apply',action='store_true')
    args=parser.parse_args()
    if not args.apply:raise SystemExit('Use --apply to install one explicitly selected console')
    print(json.dumps(install(args.control,args.project,args.evidence),indent=2))
