"""Reuse the owned personal Bridge service, or start a freshly enrolled one.

No browser/provider/model calls occur here. A status response proves process and
session ownership only. The browser driver still verifies the selected page and
account. A full service restart never silently adopts old page IDs or refreshes
profile evidence: autoConnect exposes several Chrome profiles, so URL equality
alone cannot prove the profile after restart.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import time

from devtools_service import RemoteMCP, _plain, _write_state
from devtools_transport import ProfileEnrollment, TransportError, PROVIDER


def _read_config(path):
    path=_plain(path)
    raw=path.read_bytes()
    if len(raw)>65536:
        raise TransportError('Service configuration exceeded its bound')
    value=json.loads(raw.decode('utf-8-sig'))
    if not isinstance(value,dict) or value.get('transport')!=PROVIDER or value.get('enabled') is not True:
        raise TransportError('Native service is not explicitly configured')
    return value,hashlib.sha256(raw).hexdigest()


def ensure_service(config_path, state_path, *, expected_session_id=None, start=False,
                   wait_seconds=8, client_factory=RemoteMCP, popen=subprocess.Popen):
    """Cheap per-CLI readiness; default checks only, --ensure permits one start.

    An existing service is reusable even when the original enrollment is older
    than 15 minutes. New service processes require a fresh external enrollment.
    A different live session must be explicitly rebound by the trusted owner.
    """
    if type(wait_seconds) not in (int,float) or not 0<=wait_seconds<=30:
        raise ValueError('Startup wait must be between zero and 30 seconds')
    config_path,state_path=_plain(config_path),_plain(state_path)
    base={'schema':1,'transport':PROVIDER,'state_file':str(state_path),
          'observed_at':datetime.now(timezone.utc).isoformat(),
          'provider_calls':0,'browser_calls':0,'model_calls':0,'process_started':False}
    def inspect():
        client=client_factory(state_path)
        try:
            result=client.status()
        finally:
            client.close()
        session=result.get('session_id')
        if result.get('transport')!=PROVIDER or not isinstance(session,str) or not result.get('running'):
            raise TransportError('Owned MCP process is not running')
        if expected_session_id is not None and session!=expected_session_id:
            return base|{'status':'profile_reenrollment_required','session_id':session,
                'reason':'service_session_changed','ready':False}
        pages=result.get('approved_page_ids')
        ready=isinstance(pages,list) and len(set(pages))>=2
        return base|{'status':'service_available' if ready else 'profile_reenrollment_required',
            'session_id':session,'ready':ready,'reason':'owned_service_reused' if ready else 'personal_anchors_not_enrolled'}
    try:
        return inspect()
    except (OSError,ValueError,RuntimeError,KeyError):
        pass
    if not start:
        return base|{'status':'service_unavailable','ready':False,'reason':'owned_service_not_running'}
    try:
        config,config_hash=_read_config(config_path)
        enrollment=ProfileEnrollment(**config['enrollment'])
        enrollment.validate(config['expected_profile'])
    except (OSError,ValueError,RuntimeError,TypeError,KeyError):
        return base|{'status':'profile_reenrollment_required','ready':False,
            'reason':'fresh_external_personal_profile_evidence_required'}
    # One automatic launch per approved configuration. A start cannot cause a
    # permission-prompt loop, or silently restart an uncertain old session.
    state_path.parent.mkdir(parents=True,exist_ok=True)
    intent=_plain(state_path.parent/('devtools-launch-'+config_hash+'.json'))
    try:
        fd=os.open(intent,os.O_CREAT|os.O_EXCL|os.O_WRONLY,0o600)
    except FileExistsError:
        return base|{'status':'profile_reenrollment_required','ready':False,
            'reason':'this_enrollment_already_started_a_service_new_enrollment_required'}
    with os.fdopen(fd,'w',encoding='utf-8') as handle:
        json.dump({'schema':1,'config_sha256':config_hash,'created_at':base['observed_at'],
                   'status':'launch_reserved'},handle)
        handle.flush();os.fsync(handle.fileno())
    service=Path(__file__).resolve().with_name('devtools_service.py')
    argv=[sys.executable,str(service),'--config',str(config_path),'--state',str(state_path)]
    flags=subprocess.CREATE_NO_WINDOW if os.name=='nt' else 0
    log=_plain(state_path.parent/'devtools-service-startup.log')
    try:
        with log.open('ab') as output:
            child=popen(argv,cwd=str(service.parent),stdin=subprocess.DEVNULL,stdout=output,stderr=output,
                        creationflags=flags,close_fds=True)
        base['process_started']=True
        _write_state(intent,{'schema':1,'config_sha256':config_hash,'created_at':base['observed_at'],
            'status':'process_started','pid':child.pid})
        deadline=time.monotonic()+wait_seconds
        while time.monotonic()<deadline:
            try:
                result=inspect()
                return result|{'process_started':True}
            except (OSError,ValueError,RuntimeError,KeyError):
                if child.poll() is not None:
                    return base|{'status':'service_start_failed','ready':False,'exit_code':child.returncode,
                                 'reason':'inspect_private_startup_log','log_path':str(log)}
                time.sleep(.1)
        return base|{'status':'service_starting','ready':False,'reason':'check_owned_service_status_again',
                     'pid':child.pid,'log_path':str(log)}
    except OSError:
        return base|{'status':'service_start_failed','ready':False,'reason':'local_process_launch_failed'}


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config',required=True,type=Path)
    parser.add_argument('--state',required=True,type=Path)
    parser.add_argument('--expected-session')
    parser.add_argument('--ensure',action='store_true',help='May start once with fresh, independently verified enrollment')
    parser.add_argument('--report',type=Path,help='Safe metadata report; never includes the service token')
    args=parser.parse_args()
    result=ensure_service(args.config,args.state,expected_session_id=args.expected_session,start=args.ensure)
    if args.report:
        _write_state(_plain(args.report),result)
    print(json.dumps(result,ensure_ascii=False))
    return 0 if result['ready'] else 22 if result['status']=='profile_reenrollment_required' else 2


if __name__=='__main__':
    raise SystemExit(main())
