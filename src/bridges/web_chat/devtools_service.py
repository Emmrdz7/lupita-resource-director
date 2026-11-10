"""User-owned persistent DevTools MCP session over authenticated loopback JSON.

Only this service owns the MCP child; callers cannot choose commands or arbitrary
RPC methods. The bearer token is DPAPI-protected for the current Windows user.
Every browser operation is serialized and retains its genuine protocol receipt.
No pickle, remote bind, automatic retries, model calls, or CUA impersonation.
"""
from __future__ import annotations

import argparse
import base64
from dataclasses import asdict
from datetime import datetime, timezone
import hashlib
import hmac
import json
import os
from pathlib import Path
import secrets
import socket
import socketserver
import sys
import threading
import uuid

from devtools_transport import StdioMCP, ProfileEnrollment, ProtocolReceipt, TransportError, MAX_LINE, PROVIDER


MAX_REQUEST = 512 * 1024
MAX_RESPONSE = 4 * 1024 * 1024


def _plain(path: str | Path) -> Path:
    path = Path(path).absolute()
    for entry in (path, *path.parents):
        if entry.exists() and (entry.is_symlink() or getattr(entry.lstat(), 'st_file_attributes', 0) & 0x400):
            raise TransportError('Service files must not use links or junctions')
    return path


def _encode(value) -> bytes:
    return json.dumps(value, ensure_ascii=False, separators=(',', ':'), allow_nan=False).encode('utf-8')


def _protect(value: bytes, *, decrypt: bool = False) -> bytes:
    if os.name != 'nt':
        return value
    import ctypes
    from ctypes import wintypes
    class Blob(ctypes.Structure):
        _fields_ = [('cbData', wintypes.DWORD), ('pbData', ctypes.POINTER(ctypes.c_byte))]
    buffer = ctypes.create_string_buffer(value)
    source = Blob(len(value), ctypes.cast(buffer, ctypes.POINTER(ctypes.c_byte)))
    result = Blob()
    crypt = ctypes.WinDLL('crypt32', use_last_error=True)
    fn = crypt.CryptUnprotectData if decrypt else crypt.CryptProtectData
    fn.argtypes = [ctypes.POINTER(Blob), ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p,
                   ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(Blob)]
    fn.restype = wintypes.BOOL
    if not fn(ctypes.byref(source), None, None, None, None, 1, ctypes.byref(result)):
        raise TransportError('Unable to protect this user service credential')
    try:
        return ctypes.string_at(result.pbData, result.cbData)
    finally:
        kernel = ctypes.WinDLL('kernel32', use_last_error=True)
        kernel.LocalFree.argtypes = [ctypes.c_void_p]
        kernel.LocalFree.restype = ctypes.c_void_p
        kernel.LocalFree(result.pbData)


def _write_state(path: Path, state: dict) -> None:
    path = _plain(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + '.' + uuid.uuid4().hex + '.tmp')
    fd = os.open(temporary, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    try:
        with os.fdopen(fd, 'wb') as stream:
            stream.write(_encode(state)); stream.flush(); os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def _load_state(path: str | Path) -> dict:
    path = _plain(path)
    if path.stat().st_size > 32768:
        raise TransportError('Service state exceeded its bound')
    if os.name != 'nt' and path.stat().st_mode & 0o077:
        raise TransportError('Service credential file is not private')
    state = json.loads(path.read_text(encoding='utf-8'))
    if (not isinstance(state, dict) or state.get('schema') != 1 or state.get('transport') != PROVIDER
            or state.get('host') != '127.0.0.1' or type(state.get('port')) is not int
            or not 1 <= state['port'] <= 65535 or state.get('status') != 'running'
            or not isinstance(state.get('session_id'), str)):
        raise TransportError('Invalid or stopped DevTools service')
    return state


class _Server(socketserver.TCPServer):
    allow_reuse_address = False

    def service_actions(self):
        callback=getattr(self,'heartbeat',None)
        if callback is not None:
            callback()


class DevtoolsService:
    def __init__(self, client: StdioMCP, state_path: str | Path):
        self.client, self.state_path = client, _plain(state_path)
        self.token = secrets.token_bytes(32)
        self.seen: set[str] = set()
        self.log = self.state_path.with_suffix('.events.jsonl')
        self._closed = False
        self._last_health_at=0.0
        lockpath=_plain(self.state_path.with_suffix('.lock'))
        self._owner_lock=open(lockpath,'a+b') if self.state_path.parent.is_dir() else None
        if self._owner_lock is None:
            self.state_path.parent.mkdir(parents=True,exist_ok=True)
            self._owner_lock=open(lockpath,'a+b')
        try:
            self._owner_lock.seek(0)
            if os.name=='nt':
                import msvcrt
                if self._owner_lock.read(1)==b'':
                    self._owner_lock.write(b'0');self._owner_lock.flush()
                self._owner_lock.seek(0);msvcrt.locking(self._owner_lock.fileno(),msvcrt.LK_NBLCK,1)
            else:
                import fcntl
                fcntl.flock(self._owner_lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        except OSError as exc:
            self._owner_lock.close()
            raise TransportError('An owned DevTools service already holds this state') from exc
        owner = self
        class Handler(socketserver.StreamRequestHandler):
            def handle(self):
                self.connection.settimeout(5)
                try:
                    line = self.rfile.readline(MAX_REQUEST+1)
                    if not line.endswith(b'\n') or len(line) > MAX_REQUEST:
                        return
                    request = json.loads(line.decode('utf-8'))
                    reply = owner.dispatch(request)
                except (ValueError, OSError, TransportError, TimeoutError):
                    reply = {'ok':False, 'error':'Request failed; any dispatched action is uncertain. Do not retry automatically.'}
                data = _encode(reply) + b'\n'
                if len(data) > MAX_RESPONSE:
                    data = _encode({'ok':False, 'error':'Response exceeded its bound; do not repeat the action.'}) + b'\n'
                try:
                    self.wfile.write(data)
                except (OSError, ValueError):
                    pass
        self.server = _Server(('127.0.0.1', 0), Handler)
        self.server.heartbeat=self._heartbeat
        self.state = {'schema':1, 'transport':PROVIDER, 'host':'127.0.0.1', 'port':self.server.server_address[1],
            'session_id':client.session_id, 'pid':os.getpid(), 'status':'running',
            'token_protection':'dpapi-current-user' if os.name=='nt' else 'file-mode-0600',
            'protected_token':base64.b64encode(_protect(self.token)).decode(),
            'started_at':datetime.now(timezone.utc).isoformat()}
        if self.state_path.exists():
            try:
                existing = RemoteMCP(self.state_path)
                existing.status()
            except (OSError, ValueError, TransportError, TimeoutError):
                pass
            else:
                self.server.server_close()
                raise TransportError('An existing DevTools service is still active')
        _write_state(self.state_path, self.state)

    def _log(self, event: dict) -> None:
        self.log.parent.mkdir(parents=True, exist_ok=True)
        _plain(self.log)
        record = {'at':datetime.now(timezone.utc).isoformat(), 'session_id':self.client.session_id, **event}
        fd=os.open(self.log, os.O_WRONLY|os.O_APPEND|os.O_CREAT, 0o600)
        with os.fdopen(fd,'ab') as stream:
            stream.write(_encode(record)+b'\n'); stream.flush(); os.fsync(stream.fileno())

    def _status(self):
        return {'session_id':self.client.session_id,'transport':PROVIDER,
            'running':self.client.process.poll() is None,'allowed_tools':sorted(self.client._tools),
            'approved_page_ids':sorted(self.client._authorized_once)}

    def _health(self):
        """Safe local-process/anchor proof; never claims account identity or quota."""
        observed=datetime.now(timezone.utc).isoformat()
        status=self._status()
        proof={'schema':1,'evidence_source':'chrome_devtools_mcp_service','observed_at':observed,
            **status,'profile_name':self.client.expected_profile,
            'profile_evidence_sha256':self.client.enrollment.proof_sha256,
            'last_protocol_receipt':self.client.last_receipt.metadata() if self.client.last_receipt else None}
        proofdir=_plain(self.state_path.parent/'devtools-health');proofdir.mkdir(parents=True,exist_ok=True)
        proofpath=proofdir/(uuid.uuid4().hex+'.json')
        _write_state(proofpath,proof)
        digest=hashlib.sha256(proofpath.read_bytes()).hexdigest()
        _write_state(self.state_path.parent/'devtools-transport-health.json',{
            'schema':1,'status':'ready' if status['running'] and len(status['approved_page_ids'])>=2 else 'unavailable',
            'session_id':self.client.session_id,'profile_name':self.client.expected_profile,
            'profile_evidence_sha256':self.client.enrollment.proof_sha256,'observed_at':observed,
            'evidence_source':'chrome_devtools_mcp_service','proof_sha256':digest,'proof_path':str(proofpath)})
        import time
        self._last_health_at=time.monotonic()

    def _heartbeat(self):
        """Refresh owned-process liveness, not provider login/browser content."""
        import time
        if not self._closed and time.monotonic()-self._last_health_at >= 30:
            try:
                self._health()
            except (OSError,ValueError,TransportError):
                # Keep serving if disk is temporarily unavailable; old health
                # expires visibly rather than being replaced with guessed data.
                pass

    def dispatch(self, request: dict) -> dict:
        if (not isinstance(request,dict) or not isinstance(request.get('token'),str)
                or not hmac.compare_digest(request['token'], self.token.hex())
                or request.get('session_id') != self.client.session_id):
            return {'ok':False,'error':'Unauthorized service session'}
        identifier = request.get('request_id')
        try:
            if str(uuid.UUID(identifier)) != identifier:
                raise ValueError
        except (ValueError, TypeError, AttributeError):
            return {'ok':False,'error':'Canonical request UUID required'}
        if identifier in self.seen:
            return {'ok':False,'error':'This request was already accepted; no automatic replay'}
        if len(self.seen) >= 20000:
            return {'ok':False,'error':'Service call bound reached; re-enrollment required'}
        method, args = request.get('method'), request.get('arguments', {})
        if not isinstance(args, dict):
            return {'ok':False,'error':'Invalid service arguments'}
        self.seen.add(identifier)
        # Flush acceptance before any possible browser effect. This is metadata,
        # not an invented send receipt. UUIDs cannot resume across session IDs.
        self._log({'event':'accepted','request_id':identifier,'method':method,
            'arguments_sha256':hashlib.sha256(_encode(args)).hexdigest()})
        try:
            if method == 'status':
                payload = self._status()
            elif method == 'list_tools':
                tools, receipt = self.client.list_tools()
                payload = {'tools':tools,'receipt':asdict(receipt)}
            elif method == 'call_tool':
                if set(args) != {'name','arguments','timeout'}:
                    raise TransportError('Invalid call_tool envelope')
                receipt = self.client.call_tool(args['name'],args['arguments'],timeout=args['timeout'])
                payload = {'receipt':asdict(receipt)}
                self._log({'event':'tool_completed','request_id':identifier,**receipt.metadata()})
            elif method == 'authorize_page':
                if set(args) != {'page_id','inventory_rpc_id'}:
                    raise TransportError('Invalid page enrollment envelope')
                receipt = self.client._last_inventory
                if receipt is None or receipt.request['id'] != args['inventory_rpc_id']:
                    raise TransportError('Inventory receipt is not the current real observation')
                payload = {'url':self.client.authorize_page(args['page_id'],receipt)}
            else:
                raise TransportError('Service method is not permitted')
            self._health()
            return {'ok':True,'session_id':self.client.session_id,'request_id':identifier,**payload}
        except (TransportError, TimeoutError, OSError, ValueError, TypeError) as exc:
            self._log({'event':'failed','request_id':identifier,'error_type':type(exc).__name__})
            self._health()
            return {'ok':False,'session_id':self.client.session_id,'request_id':identifier,
                    'error':str(exc)[:400], 'effect':'uncertain_if_dispatched',
                    'last_protocol_receipt':asdict(self.client.last_receipt) if self.client.last_receipt else None}

    def serve_forever(self):
        try:
            self.server.serve_forever(poll_interval=.2)
        finally:
            self.close()

    def close(self):
        if self._closed:
            return
        self._closed=True
        self.server.server_close()
        self.client.close()
        self._health()
        current=json.loads(self.state_path.read_text(encoding='utf-8')) if self.state_path.exists() else {}
        if current.get('session_id')==self.client.session_id:
            _write_state(self.state_path,{**self.state,'status':'stopped'})
        self._owner_lock.close()


class RemoteMCP:
    """A caller handle; close() never shuts down the persistent shared service."""
    def __init__(self,state_file: str | Path):
        self.state_file=_plain(state_file)
        self.state=_load_state(self.state_file)
        self.session_id=self.state['session_id']
        try:
            expected='dpapi-current-user' if os.name=='nt' else 'file-mode-0600'
            if self.state.get('token_protection')!=expected:
                raise ValueError
            self._token=_protect(base64.b64decode(self.state['protected_token'],validate=True),decrypt=True)
            if len(self._token)!=32:
                raise ValueError
        except (ValueError,KeyError,TypeError) as exc:
            raise TransportError('Invalid local service credential') from exc
        self.last_receipt=None

    def _request(self,method,args=None,timeout=25):
        identifier=str(uuid.uuid4())
        request={'token':self._token.hex(),'session_id':self.session_id,'request_id':identifier,
                 'method':method,'arguments':args or {}}
        data=_encode(request)+b'\n'
        if len(data)>MAX_REQUEST:
            raise TransportError('Service request exceeded its bound')
        with socket.create_connection(('127.0.0.1',self.state['port']),timeout=min(timeout,5)) as sock:
            sock.settimeout(timeout)
            sock.sendall(data)
            with sock.makefile('rb') as reader:
                line=reader.readline(MAX_RESPONSE+1)
        if not line.endswith(b'\n') or len(line)>MAX_RESPONSE:
            raise TransportError('Invalid service response; do not repeat the action')
        reply=json.loads(line.decode('utf-8'))
        if not isinstance(reply,dict) or reply.get('ok') is not True:
            raise TransportError(str(reply.get('error','Service rejected request'))[:400] if isinstance(reply,dict) else 'Invalid reply')
        if reply.get('session_id')!=self.session_id or reply.get('request_id')!=identifier:
            raise TransportError('Uncorrelated service response')
        return reply

    def status(self):
        return self._request('status')

    def list_tools(self):
        reply=self._request('list_tools')
        return reply['tools'],self._receipt(reply)

    def _receipt(self,reply):
        receipt=ProtocolReceipt(**reply['receipt'])
        if receipt.session_id!=self.session_id:
            raise TransportError('Receipt came from another service session')
        self.last_receipt=receipt
        return receipt

    def call_tool(self,name,arguments,*,timeout=20):
        return self._receipt(self._request('call_tool',{'name':name,'arguments':arguments,'timeout':timeout},timeout=timeout+5))

    def read_deep_think(self,page_id,uid,*,timeout=20):
        from devtools_transport import DEEP_THINK_FUNCTION
        return self.call_tool('evaluate_script',{'pageId':page_id,'function':DEEP_THINK_FUNCTION,
            'args':[uid]},timeout=timeout)

    def authorize_page(self,page_id,inventory):
        if not isinstance(inventory,ProtocolReceipt) or inventory.session_id!=self.session_id:
            raise TransportError('Page enrollment requires this service inventory')
        return self._request('authorize_page',{'page_id':page_id,'inventory_rpc_id':inventory.request['id']})['url']

    def close(self):
        pass


def main():
    parser=argparse.ArgumentParser()
    parser.add_argument('--config',required=True,type=Path)
    parser.add_argument('--state',required=True,type=Path)
    args=parser.parse_args()
    path=_plain(args.config)
    if path.stat().st_size>65536:
        raise TransportError('Configuration too large')
    config=json.loads(path.read_text(encoding='utf-8-sig'))
    if config.get('transport')!=PROVIDER or config.get('enabled') is not True:
        raise TransportError('Transport is not explicitly enabled')
    enrollment=ProfileEnrollment(**config['enrollment'])
    with StdioMCP(config['argv'],cwd=config['cwd'],expected_profile=config['expected_profile'],
                  enrollment=enrollment,expected_version=config.get('expected_version','1.12.0')) as client:
        client.initialize(); client.list_tools()
        DevtoolsService(client,args.state).serve_forever()
    return 0


if __name__=='__main__':
    try:
        raise SystemExit(main())
    except (OSError,ValueError,KeyError,TransportError) as exc:
        print('DevTools service failed: '+str(exc)[:400],file=sys.stderr)
        raise SystemExit(2)
