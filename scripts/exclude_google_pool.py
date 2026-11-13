"""Reversibly exclude AGY routes without querying or changing any account.

Dry-run by default. Only routing.json/resource-balancer.json are editable.
No credentials, quotas, transcripts, business files or processes are touched.
"""
from __future__ import annotations
import argparse
import hashlib
import json
import os
from pathlib import Path

PROJECTS=('rpminc','personal','station','tcna','smurfit')


def digest(data):return hashlib.sha256(data).hexdigest()


def atomic(path,data):
    temp=path.with_name(path.name+'.'+str(os.getpid())+'.tmp')
    try:
        with temp.open('xb') as handle:handle.write(data)
        os.replace(temp,path)
    finally:temp.unlink(missing_ok=True)


def transform(name,value):
    result=json.loads(json.dumps(value))
    if name=='routing.json':
        for profile in result.get('profiles',{}).values():
            if isinstance(profile,dict) and str(profile.get('agent','')).lower()=='agy':
                profile['enabled']=False
    elif name=='resource-balancer.json':
        disabled=result.get('disabled_agents',[])
        if not isinstance(disabled,list):raise ValueError('Invalid disabled_agents')
        if 'agy' not in {str(v).lower() for v in disabled}:disabled.append('agy')
        result['disabled_agents']=disabled
        pins=result.setdefault('pinned_modes',{})
        if not isinstance(pins,dict):raise ValueError('Invalid pinned_modes')
        # The loader shallow-merges DEFAULT_CONFIG (whose browser pin is AGY).
        # Empty values neutralize this default; deleting keys reinstates it.
        pins.setdefault('browser','')
        for key,value in list(pins.items()):
            if isinstance(value,str) and (value.lower().startswith(('antigravity','cert-agy-')) or value.lower()=='agy'):
                pins[key]=''
    else:raise ValueError('Unexpected configuration file')
    return result


def plan(control,extra=()):
    folders=[control/'config']+[control/'projects'/p/'config' for p in PROJECTS]+[Path(p) for p in extra]
    rows=[]
    for folder in dict.fromkeys(folders):
        for name in ('routing.json','resource-balancer.json'):
            path=folder/name
            if not path.exists():continue
            if path.resolve()!=path.absolute() or path.is_symlink():raise ValueError('Linked config refused')
            before=path.read_bytes();value=json.loads(before.decode('utf-8-sig'))
            updated=transform(name,value)
            if updated==value:continue
            after=(json.dumps(updated,indent=2,ensure_ascii=False)+'\n').encode('utf-8')
            rows.append({'path':str(path),'before':before,'after':after})
    return rows


def apply(rows,evidence):
    evidence.mkdir(parents=True,exist_ok=False)
    records=[]
    for index,row in enumerate(rows):
        path=Path(row['path']);saved=evidence/(str(index).zfill(3)+'-'+path.name+'.before')
        saved.write_bytes(row['before'])
        records.append({'path':str(path),'backup':str(saved),'before_sha256':digest(row['before']),'after_sha256':digest(row['after'])})
    (evidence/'manifest.json').write_text(json.dumps({'schema':1,'files':records},indent=2)+'\n',encoding='utf-8')
    for row in rows:
        if Path(row['path']).read_bytes()!=row['before']:raise ValueError('Configuration changed during planning')
    done=[]
    try:
        for row in rows:
            path=Path(row['path'])
            if path.read_bytes()!=row['before']:raise ValueError('Concurrent configuration edit')
            atomic(path,row['after']);done.append(row)
    except Exception:
        for row in reversed(done):atomic(Path(row['path']),row['before'])
        raise
    return {'applied':True,'changed_files':len(rows),'evidence':str(evidence),'model_calls':0,'account_changes':0}


def restore(evidence):
    rows=json.loads((evidence/'manifest.json').read_text(encoding='utf-8'))['files']
    for row in rows:
        if digest(Path(row['path']).read_bytes())!=row['after_sha256']:raise ValueError('Restore would overwrite a later change')
        if digest(Path(row['backup']).read_bytes())!=row['before_sha256']:raise ValueError('Backup changed')
    for row in rows:atomic(Path(row['path']),Path(row['backup']).read_bytes())
    return {'restored_files':len(rows)}


if __name__=='__main__':
    parser=argparse.ArgumentParser();parser.add_argument('--control',type=Path,default=Path('C:/AI-Control'))
    parser.add_argument('--extra-config',type=Path,action='append',default=[])
    parser.add_argument('--evidence',type=Path);parser.add_argument('--apply',action='store_true');parser.add_argument('--restore',type=Path)
    args=parser.parse_args()
    if args.restore:result=restore(args.restore)
    else:
        rows=plan(args.control,args.extra_config)
        if args.apply:
            if args.evidence is None:parser.error('--apply requires --evidence')
            result=apply(rows,args.evidence)
        else:result={'applied':False,'changes':[{'path':r['path'],'before_sha256':digest(r['before']),'after_sha256':digest(r['after'])} for r in rows]}
    print(json.dumps(result,indent=2))
