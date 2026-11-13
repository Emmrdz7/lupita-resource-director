"""Reuse or restart the owned personal Bridge with verified profile continuity.

Metadata readiness is local. Starting the service or resolving a durable binding
can inspect our own browser markers and reopen dedicated saved pages; it never
sends a model prompt. The driver still verifies the visible account and context.
Legacy enrollments require fresh independent proof for each new process. Durable
enrollments preserve that original proof and require actual matching own-marker
receipts to recover new page IDs. Chrome's Allow prompt is never bypassed.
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

from devtools_service import RemoteMCP, _plain, _write_state, load_profile_binding_state
from devtools_transport import ProfileEnrollment, TransportError, PROVIDER
from devtools_profile import OwnedProfileBinding, validate_claim


def _read_config(path):
    path=_plain(path)
    raw=path.read_bytes()
    if len(raw)>65536:
        raise TransportError('Service configuration exceeded its bound')
    value=json.loads(raw.decode('utf-8-sig'))
    if not isinstance(value,dict) or value.get('transport')!=PROVIDER or value.get('enabled') is not True:
        raise TransportError('Native service is not explicitly configured')
    return value,hashlib.sha256(raw).hexdigest()


def _process_alive(pid):
    if type(pid) is not int or pid<=0:return False
    if os.name=='nt':
        import ctypes
        from ctypes import wintypes
        kernel=ctypes.WinDLL('kernel32',use_last_error=True)
        kernel.OpenProcess.argtypes=[wintypes.DWORD,wintypes.BOOL,wintypes.DWORD]
        kernel.OpenProcess.restype=wintypes.HANDLE
        handle=kernel.OpenProcess(0x1000,False,pid)
        if not handle:return False
        try:
            code=wintypes.DWORD()
            kernel.GetExitCodeProcess.argtypes=[wintypes.HANDLE,ctypes.POINTER(wintypes.DWORD)]
            return bool(kernel.GetExitCodeProcess(handle,ctypes.byref(code))) and code.value==259
        finally:
            kernel.CloseHandle.argtypes=[wintypes.HANDLE];kernel.CloseHandle(handle)
    try:os.kill(pid,0);return True
    except OSError:return False


def ensure_service(config_path, state_path, *, expected_session_id=None, start=False,
                   expected_binding_id=None, expected_marker_sha256=None, expected_evidence_sha256=None,
                   wait_seconds=8, client_factory=RemoteMCP, popen=subprocess.Popen):
    """Local readiness; start=True permits one bounded owned-process start.

    Existing processes remain valid after initial evidence ages. A new legacy
    process needs fresh external enrollment; a durable process must rediscover
    its own previously installed markers, never trust old page IDs or URL alone.
    Browser calls made by the child are reported by its actual protocol journal;
    the zero browser_calls count here covers this metadata helper, not the child.
    """
    if type(wait_seconds) not in (int,float) or not 0<=wait_seconds<=30:
        raise ValueError('Startup wait must be between zero and 30 seconds')
    config_path,state_path=_plain(config_path),_plain(state_path)
    # Scheduled startup has no request/config session to update. Reuse the
    # independently installed local binding, never invent a new enrollment.
    if expected_binding_id is None and expected_session_id is None:
        try:
            startup_config,_=_read_config(config_path)
            saved=load_profile_binding_state(state_path)
            if saved:
                enrolled=OwnedProfileBinding(**saved['binding'])
                enrolled.validate(startup_config['expected_profile'])
                if enrolled.original_evidence_sha256!=startup_config['enrollment']['proof_sha256']:
                    raise ValueError('Original evidence mismatch')
                expected_binding_id=enrolled.binding_id
                expected_marker_sha256=enrolled.marker_sha256
                expected_evidence_sha256=enrolled.original_evidence_sha256
        except (OSError,ValueError,RuntimeError,KeyError,TypeError):
            pass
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
        durable=expected_binding_id is not None
        if durable and (result.get('profile_binding_id')!=expected_binding_id
                or result.get('profile_marker_sha256')!=expected_marker_sha256
                or result.get('profile_evidence_sha256')!=expected_evidence_sha256):
            return base|{'status':'profile_reenrollment_required','session_id':session,
                'reason':'durable_profile_binding_changed','ready':False}
        if not durable and expected_session_id is not None and session!=expected_session_id:
            return base|{'status':'profile_reenrollment_required','session_id':session,
                'reason':'service_session_changed','ready':False}
        pages=result.get('approved_page_ids')
        ready=isinstance(pages,list) and len(set(pages))>=2
        if durable:
            routes=result.get('routes',{})
            try:
                if set(routes)!={'chatgpt','deepseek'} or result.get('reconnect_error'):
                    raise ValueError('Owned routes require reconnect')
                for provider,claim in routes.items():
                    validate_claim(claim,binding_id=expected_binding_id,marker_sha256=expected_marker_sha256,
                        evidence_sha256=expected_evidence_sha256,session_id=session,provider=provider)
            except (ValueError,TypeError,KeyError):
                ready=False
        return base|{'status':'service_available' if ready else 'profile_reenrollment_required',
            'session_id':session,'ready':ready,'reason':'owned_service_reused' if ready else 'personal_anchors_not_enrolled',
            'profile_binding_id':result.get('profile_binding_id'),'routes':result.get('routes',{})}
    try:
        return inspect()
    except (OSError,ValueError,RuntimeError,KeyError):
        pass
    if not start:
        return base|{'status':'service_unavailable','ready':False,'reason':'owned_service_not_running'}
    if state_path.is_file() and state_path.stat().st_size<=32768:
        previous=json.loads(state_path.read_text(encoding='utf-8'))
        if previous.get('status')=='running' and _process_alive(previous.get('pid')):
            return base|{'status':'service_busy','ready':False,'reason':'owned_service_running_but_not_responding_no_duplicate_start'}
    try:
        config,config_hash=_read_config(config_path)
        enrollment=ProfileEnrollment(**config['enrollment'])
        binding_state=load_profile_binding_state(state_path)
        binding=OwnedProfileBinding(**binding_state['binding']) if binding_state else None
        if binding:
            binding.validate(config['expected_profile'])
            if (binding.original_evidence_sha256!=enrollment.proof_sha256
                    or expected_binding_id is not None and (binding.binding_id!=expected_binding_id
                        or binding.marker_sha256!=expected_marker_sha256
                        or binding.original_evidence_sha256!=expected_evidence_sha256)):
                raise ValueError('Durable profile binding changed')
        enrollment.validate(config['expected_profile'],require_fresh=binding is None)
    except (OSError,ValueError,RuntimeError,TypeError,KeyError):
        return base|{'status':'profile_reenrollment_required','ready':False,
            'reason':'fresh_external_personal_profile_evidence_required'}
    # Legacy enrollments can start once. Durable enrollment permits another
    # process only after the previous process is gone, with a bounded cooldown.
    state_path.parent.mkdir(parents=True,exist_ok=True)
    launch_key=config_hash
    if binding:
        previous={}
        if state_path.is_file() and state_path.stat().st_size<=32768:
            previous=json.loads(state_path.read_text(encoding='utf-8'))
        launch_key=hashlib.sha256((config_hash+str(previous.get('session_id','first'))).encode()).hexdigest()
    intent=_plain(state_path.parent/('devtools-launch-'+launch_key+'.json'))
    try:
        fd=os.open(intent,os.O_CREAT|os.O_EXCL|os.O_WRONLY,0o600)
    except FileExistsError:
        old=json.loads(intent.read_text(encoding='utf-8')) if binding else {}
        age=time.time()-datetime.fromisoformat(old.get('created_at',base['observed_at'])).timestamp()
        if binding and age>=60 and not _process_alive(old.get('pid')):
            intent.unlink(missing_ok=True)
            try:fd=os.open(intent,os.O_CREAT|os.O_EXCL|os.O_WRONLY,0o600)
            except FileExistsError:
                return base|{'status':'service_starting','ready':False,'reason':'owned_restart_reserved_by_another_caller'}
        else:
            return base|{'status':'service_starting' if binding else 'profile_reenrollment_required','ready':False,
                'reason':'owned_restart_already_reserved_check_service' if binding else 'this_enrollment_already_started_a_service_new_enrollment_required'}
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


def resolve_service_binding(config, *, start=True, resume=None, provider=None, client_factory=RemoteMCP):
    """Resolve fresh page IDs from real marker receipts, preserving caller context.

    Returns a new devtools configuration. It never modifies task UUIDs, resumes,
    request ledgers, or provider messages. The browser driver checks the visible
    account before composing, committing, or accepting a response.
    """
    native=dict(config['devtools'])
    binding_id=native.get('profile_binding_id')
    if not native.get('service_config_file'):
        return native
    ready=ensure_service(native['service_config_file'],native['state_file'],
        expected_session_id=native.get('session_id'),expected_binding_id=binding_id,
        expected_marker_sha256=native.get('profile_marker_sha256'),
        expected_evidence_sha256=native.get('profile_evidence_sha256'),start=start,wait_seconds=12,
        client_factory=client_factory)
    if not binding_id:
        if not ready.get('ready'):
            raise TransportError('Bridge service: '+ready.get('reason','not ready'))
        return native
    # An authenticated live daemon may have lost a dedicated tab. Reconnect
    # reads only our marker and may reopen only saved URLs in the exact profile.
    if ready.get('reason') in {'durable_profile_binding_changed','fresh_external_personal_profile_evidence_required'}:
        raise TransportError('Bridge service: '+ready['reason'])
    client=client_factory(native['state_file'])
    try:
        status=client.status()
        if (status.get('profile_binding_id')!=binding_id
                or status.get('profile_marker_sha256')!=native.get('profile_marker_sha256')
                or status.get('profile_evidence_sha256')!=native.get('profile_evidence_sha256')):
            raise TransportError('The owned service belongs to another profile binding')
        preferred=None
        if isinstance(resume,dict) and resume.get('thread_id')==client.session_id:
            try:page_id=int(resume['tab_id'])
            except (ValueError,TypeError,KeyError):raise TransportError('Invalid durable request page reference')
            if provider not in {'chatgpt','deepseek'}:raise TransportError('Invalid resume provider')
            preferred={provider:{'session_id':client.session_id,'page_id':page_id}}
            if status.get('supports_resume_route') is not True:
                if status.get('routes',{}).get(provider,{}).get('page_id')!=page_id:
                    raise TransportError('The live service must preserve the original request tab before reconnecting')
                preferred=None  # Compatibility with the already enrolled daemon.
        status=client.reconnect_profile(reopen=start,**({'preferred':preferred} if preferred else {}))
        if not status.get('running') or set(status.get('routes',{}))!={'chatgpt','deepseek'}:
            raise TransportError('Durable profile routes are not ready')
        anchors={key:dict(value) for key,value in native['anchors'].items()}
        for provider,claim in status['routes'].items():
            validate_claim(claim,binding_id=binding_id,marker_sha256=native['profile_marker_sha256'],
                evidence_sha256=native['profile_evidence_sha256'],session_id=client.session_id,provider=provider)
            anchors[provider].update(page_id=claim['page_id'],url=claim.get('resume_url',claim['url']))
        native.update(session_id=client.session_id,anchors=anchors,binding_proofs=status['routes'])
        return native
    finally:
        client.close()


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config',required=True,type=Path)
    parser.add_argument('--state',required=True,type=Path)
    parser.add_argument('--expected-session')
    parser.add_argument('--ensure',action='store_true',help='May start with fresh initial enrollment or a previously verified durable binding')
    parser.add_argument('--report',type=Path,help='Safe metadata report; never includes the service token')
    args=parser.parse_args()
    result=ensure_service(args.config,args.state,expected_session_id=args.expected_session,start=args.ensure)
    if args.report:
        _write_state(_plain(args.report),result)
    print(json.dumps(result,ensure_ascii=False))
    return 0 if result['ready'] else 22 if result['status']=='profile_reenrollment_required' else 2


if __name__=='__main__':
    raise SystemExit(main())
