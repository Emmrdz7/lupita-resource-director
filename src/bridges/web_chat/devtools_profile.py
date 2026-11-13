"""LupItA's own non-secret, origin/profile-local continuity marker.

Only this application's single storage key is read/written. No cookies, tokens,
other storage entries or hidden provider state are inspected. Initial installation
requires an already verified page. Later discovery uses the marker plus the exact
dedicated conversation URL; account verification remains the driver's obligation.
This is operational profile continuity, not attestation against a malicious site
that could deliberately copy its own origin's non-secret storage to another user.
"""
from __future__ import annotations

from dataclasses import dataclass, asdict
from datetime import datetime, timezone
import hashlib
import json
import re
import secrets
import os
from pathlib import Path
import subprocess
import csv
import io
from urllib.parse import urlsplit
from uuid import UUID, uuid4

KEY='__lupita_profile_binding_v1'
READ_FUNCTION='() => ({marker:window.localStorage.getItem("__lupita_profile_binding_v1"),url:window.location.href})'


def canonical(value):
    return json.dumps(value,ensure_ascii=True,sort_keys=True,separators=(',',':'))


def origin(url):
    value=urlsplit(url)
    result=value.scheme+'://'+value.netloc
    if (value.username or value.password or value.fragment or '\\' in url
            or value.scheme not in {'https','http'}
            or value.scheme=='http' and value.hostname!='127.0.0.1'):
        raise ValueError('Unsupported profile-marker origin')
    return result


@dataclass(frozen=True)
class OwnedProfileBinding:
    binding_id: str
    profile_id: str
    profile_name: str
    origins: tuple[str,...]
    original_evidence_sha256: str
    approval_reference: str
    enrolled_at: str
    schema: int=1

    def validate(self,expected_profile):
        if (type(self.schema) is not int or self.schema!=1 or str(UUID(self.binding_id))!=self.binding_id
                or not re.fullmatch('[a-f0-9]{64}',self.profile_id)
                or self.profile_name!=expected_profile or not self.approval_reference
                or not re.fullmatch('[a-f0-9]{64}',self.original_evidence_sha256)
                or not self.origins or len(set(self.origins))!=len(self.origins)):
            raise ValueError('Invalid owned-profile enrollment')
        for value in self.origins:
            if origin(value)!=value or urlsplit(value).path or urlsplit(value).query:
                raise ValueError('Expected an exact marker origin')
        parsed=datetime.fromisoformat(self.enrolled_at.replace('Z','+00:00'))
        if parsed.tzinfo is None or parsed>datetime.now(timezone.utc):
            raise ValueError('Invalid original marker enrollment time')

    def marker(self):
        return {'schema':1,'binding_id':self.binding_id,'profile_id':self.profile_id}

    def marker_text(self):
        return canonical(self.marker())

    @property
    def marker_sha256(self):
        return hashlib.sha256(self.marker_text().encode()).hexdigest()

    def install_function(self):
        expected=json.dumps(self.marker_text(),ensure_ascii=True)
        return ('() => { const key="'+KEY+'"; const expected='+expected+'; '
            'const found=window.localStorage.getItem(key); '
            'if(found!==null && found!==expected) return {status:"conflict"}; '
            'if(found===null) window.localStorage.setItem(key,expected); '
            'return {status:"installed",value:window.localStorage.getItem(key),url:window.location.href}; }')

    def public(self):
        return asdict(self)


def new_binding(profile_name,origins,original_evidence_sha256,approval_reference):
    value=OwnedProfileBinding(str(uuid4()),secrets.token_hex(32),profile_name,tuple(origins),
        original_evidence_sha256,approval_reference,datetime.now(timezone.utc).isoformat())
    value.validate(profile_name)
    return value


def evaluation_value(result):
    """Parse one actual official MCP scalar/object result, without guessing."""
    text='\n'.join(row.get('text','') for row in result.get('content',[]) if row.get('type')=='text')
    blocks=re.findall(r'```(?:json)?\s*([\s\S]*?)\s*```',text)
    choices=blocks if blocks else [text.strip()]
    values=[]
    for choice in choices:
        try: values.append(json.loads(choice))
        except ValueError: continue
    if len(values)!=1:
        raise ValueError('Marker read did not return one real MCP value')
    return values[0]


def matches(result,binding,*,install=False):
    value=evaluation_value(result)
    if install:
        if not isinstance(value,dict) or value.get('status')!='installed':
            return False
        value=value.get('value')
    elif isinstance(value,dict):
        value=value.get('marker')
    return isinstance(value,str) and value==binding.marker_text()


def validate_claim(claim, *, binding_id, marker_sha256, evidence_sha256, session_id, provider):
    """Verify the actual own-key wire receipt, never a mere matching label."""
    from devtools_transport import ProtocolReceipt
    expected='https://chatgpt.com' if provider=='chatgpt' else 'https://chat.deepseek.com' if provider=='deepseek' else None
    if not isinstance(claim,dict) or expected is None:
        raise ValueError('Invalid durable route proof')
    receipt=ProtocolReceipt(**claim['protocol_receipt'])
    request,response=receipt.request,receipt.response
    result=evaluation_value(receipt.result)
    marker=result.get('marker',result.get('value')) if isinstance(result,dict) else None
    value=json.loads(marker) if isinstance(marker,str) else None
    if not isinstance(value,dict) or set(value)!={'schema','binding_id','profile_id'}:
        raise ValueError('Invalid actual marker value')
    selected=OwnedProfileBinding(value['binding_id'],value['profile_id'],'proof',
        (expected,),evidence_sha256,'receipt validation','2000-01-01T00:00:00+00:00')
    selected.validate('proof')
    if (claim.get('binding_id')!=binding_id or value['binding_id']!=binding_id
            or value['schema']!=1 or selected.marker_sha256!=marker_sha256
            or claim.get('marker_sha256')!=marker_sha256 or claim.get('session_id')!=session_id
            or receipt.session_id!=session_id or receipt.profile_evidence_sha256!=evidence_sha256
            or claim.get('receipt')!=receipt.metadata() or claim.get('evidence_source')!='lupita_owned_profile_marker'
            or request.get('method')!='tools/call' or request.get('jsonrpc')!='2.0'
            or response.get('jsonrpc')!='2.0' or response.get('id')!=request.get('id')
            or 'error' in response or receipt.result.get('isError') is True
            or type(claim.get('page_id')) is not int
            or request.get('params',{}).get('name')!='evaluate_script'
            or request.get('params',{}).get('arguments') not in [
                {'pageId':claim['page_id'],'function':READ_FUNCTION},
                {'pageId':claim['page_id'],'function':selected.install_function()}]
            or result.get('url')!=claim.get('url') or origin(claim['url'])!=expected
            or marker!=selected.marker_text()):
        raise ValueError('Durable route does not match its actual marker receipt')
    if request['params']['arguments']['function']!=READ_FUNCTION and result.get('status')!='installed':
        raise ValueError('Marker installation was not confirmed')
    return claim


def profile_launch_argv(config,binding,urls):
    """Supported Chrome profile-directory launch, followed by marker verification.

    This is not identity evidence by itself. Missing, renamed or locked profiles
    never fall back to the user's last-used profile or a newly created profile.
    """
    from devtools_service import _plain
    executable=_plain(config['chrome_executable'])
    data=_plain(config['user_data_dir'])
    directory=config['profile_directory']
    if (not isinstance(directory,str) or not re.fullmatch(r'Default|Profile [0-9]+',directory)
            or not executable.is_file() or executable.name.casefold()!='chrome.exe'
            or not _plain(data/directory).is_dir()):
        raise ValueError('Configured existing Chrome profile is unavailable')
    local=_plain(data/'Local State')
    if local.stat().st_size>16*1024*1024:
        raise ValueError('Chrome profile registry exceeded its bound')
    registry=json.loads(local.read_text(encoding='utf-8'))
    info=registry.get('profile',{}).get('info_cache',{}).get(directory)
    if (not isinstance(info,dict) or info.get('name')!=binding.profile_name
            or info.get('is_signin_required') is True or info.get('is_omitted') is True):
        raise ValueError('Chrome profile identity changed or requires user unlock')
    if not isinstance(urls,list) or not 1<=len(urls)<=2 or len(set(urls))!=len(urls):
        raise ValueError('Only the two dedicated Bridge routes may reopen')
    if any(not isinstance(url,str) or len(url)>3000 or origin(url) not in binding.origins for url in urls):
        raise ValueError('A saved route left its enrolled origin')
    return [str(executable),'--user-data-dir='+str(data),'--profile-directory='+directory,*urls]


def chrome_process_running(*,run=subprocess.run):
    """Process metadata only; never attaches to a browser or reads a page."""
    if os.name!='nt':
        return True  # No portable process assumption; caller can open Chrome.
    tasklist=Path(os.environ.get('SystemRoot',r'C:\Windows'))/'System32/tasklist.exe'
    reply=run([str(tasklist),'/FI','IMAGENAME eq chrome.exe','/FO','CSV','/NH'],
        capture_output=True,text=True,timeout=5,creationflags=subprocess.CREATE_NO_WINDOW)
    if reply.returncode!=0:
        raise ValueError('Cannot determine whether the configured browser is running')
    return any(row and row[0].casefold()=='chrome.exe' for row in csv.reader(io.StringIO(reply.stdout)))


def launch_dedicated_profile_urls(config,binding,urls,*,popen=subprocess.Popen):
    argv=profile_launch_argv(config,binding,urls)
    flags=subprocess.CREATE_NO_WINDOW if os.name=='nt' else 0
    child=popen(argv,stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,
                creationflags=flags,close_fds=True)
    return {'method':'chrome_profile_directory_launch','profile_name':binding.profile_name,
        'profile_directory':config['profile_directory'],'pid':child.pid,
        'url_sha256':[hashlib.sha256(u.encode()).hexdigest() for u in urls],
        'profile_proven':False,'required_next_step':'owned_marker_and_account_verification'}
