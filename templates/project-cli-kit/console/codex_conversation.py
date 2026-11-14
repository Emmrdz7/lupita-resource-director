"""Owned persistent Codex app-server transport and conversation state.

No account is selected or authenticated here. The caller supplies its executable,
environment, project and verified account binding. Requests are never retried.
"""
from __future__ import annotations
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import queue
import subprocess
import threading
import time
import uuid


class TransportError(RuntimeError):pass
class RequestTimeout(TransportError):pass
class UnknownTurn(TransportError):pass
class ApprovalRequired(TransportError):pass


class RPCError(TransportError):
    def __init__(self, error):
        self.error=error
        super().__init__('Codex RPC rejected request: '+str(error.get('code','unknown')))


class Client:
    def __init__(self, command, cwd, env, logdir):
        if not isinstance(command,(tuple,list)) or not command or any(not isinstance(p,str) for p in command):
            raise ValueError('Command must be an argument array')
        self.command=list(command);self.cwd=str(Path(cwd).resolve())
        self.env=dict(env) if env is not None else None;self.logdir=Path(logdir)
        self.process=None;self.events=queue.Queue();self._pending={}
        self._lock=threading.Lock();self._write_lock=threading.Lock();self._sequence=0
        self._reader_thread=None;self._stderr=None;self._closing=False;self._fatal=None

    def start(self):
        if self.process is not None:raise TransportError('Client already started')
        self.logdir.mkdir(parents=True,exist_ok=True)
        self._stderr=(self.logdir/('app-server-'+uuid.uuid4().hex+'.stderr.log')).open('xb')
        try:
            self.process=subprocess.Popen(self.command,cwd=self.cwd,env=self.env,
                stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=self._stderr,
                creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0),bufsize=0)
            self._reader_thread=threading.Thread(target=self._read,daemon=True)
            self._reader_thread.start()
            self.request('initialize',{'clientInfo':{'name':'lupita_tcna','title':'LupItA TCNA','version':'1.0'},
                                       'capabilities':{'experimentalApi':True}},timeout=30)
            self.notify('initialized',{})
            return self
        except BaseException:
            self.close();raise

    def _read(self):
        try:
            while True:
                line=self.process.stdout.readline(4*1024*1024+1)
                if not line:
                    if self._closing:return
                    raise TransportError('Codex app-server closed its output')
                if len(line)>4*1024*1024:raise TransportError('Oversized RPC frame')
                if not line.strip():continue
                value=json.loads(line)
                if not isinstance(value,dict):raise TransportError('Invalid RPC frame')
                if 'id' in value and ('result' in value or 'error' in value) and 'method' not in value:
                    with self._lock:waiting=self._pending.pop(value['id'],None)
                    if waiting is not None:waiting.put(value)
                    else:self.events.put({'method':'transport/lateResponse','params':value})
                else:self.events.put(value)
        except BaseException as error:
            failure=error if isinstance(error,TransportError) else TransportError('Invalid app-server output')
            with self._lock:
                self._fatal=failure;waiting=list(self._pending.values());self._pending.clear()
            for target in waiting:target.put(failure)
            self.events.put(failure)

    def _send(self, value):
        data=(json.dumps(value,ensure_ascii=False,separators=(',',':'))+'\n').encode('utf-8')
        with self._write_lock:
            if self.process is None or self.process.poll() is not None or self._fatal is not None:
                raise TransportError('Codex app-server is not available')
            try:self.process.stdin.write(data);self.process.stdin.flush()
            except (OSError,ValueError) as error:raise TransportError('RPC write failed; effect unknown') from error

    def request(self, method, params, timeout=30):
        if timeout<=0:raise RequestTimeout('RPC deadline elapsed')
        with self._lock:
            self._sequence+=1;identity=self._sequence;waiting=queue.Queue(maxsize=1)
            self._pending[identity]=waiting
        try:
            self._send({'id':identity,'method':method,'params':params})
            try:value=waiting.get(timeout=timeout)
            except queue.Empty as error:raise RequestTimeout('RPC timed out; not retried: '+method) from error
            if isinstance(value,BaseException):raise value
            if 'error' in value:raise RPCError(value['error'])
            return value.get('result')
        finally:
            with self._lock:self._pending.pop(identity,None)

    def notify(self, method, params=None):self._send({'method':method,'params':params or {}})

    def next_event(self, timeout=None):
        try:value=self.events.get(timeout=timeout)
        except queue.Empty:return None
        if isinstance(value,BaseException):raise value
        return value

    def respond(self, server_id, result):
        if not isinstance(server_id,(str,int)) or isinstance(server_id,bool):raise ValueError('Invalid server request ID')
        self._send({'id':server_id,'result':result})

    def close(self):
        self._closing=True
        process=self.process
        if process is not None:
            try:process.stdin.close()
            except (OSError,ValueError):pass
            try:process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                process.terminate()
                try:process.wait(timeout=2)
                except subprocess.TimeoutExpired:process.kill();process.wait(timeout=2)
            if self._reader_thread is not None:self._reader_thread.join(timeout=2)
            try:process.stdout.close()
            except (OSError,ValueError):pass
        if self._stderr is not None:self._stderr.close()
        with self._lock:
            pending=list(self._pending.values());self._pending.clear()
        for target in pending:target.put(TransportError('Client closed'))


def _stamp():return datetime.now(timezone.utc).isoformat()


class Conversation:
    def __init__(self, client, project, root, statepath, account_binding=None):
        self.client=client;self.project=project;self.root=str(Path(root).resolve());self.path=Path(statepath)
        self.binding=account_binding;self.thread_id=None;self._turn_lock=threading.Lock()
        self.state={'schema':1,'project':project,'root':self.root,'account_binding':account_binding,
                    'thread_id':None,'pending_turn':None}
        if self.path.exists():
            if self.path.stat().st_size>128*1024:raise ValueError('Conversation state too large')
            state=json.loads(self.path.read_text(encoding='utf-8'))
            for key in ('schema','project','root','account_binding'):
                if state.get(key)!=self.state[key]:raise ValueError('Conversation ownership mismatch: '+key)
            self.state=state;self.thread_id=state.get('thread_id')
            if self.thread_id is not None and not isinstance(self.thread_id,str):raise ValueError('Invalid persisted thread')

    def _save(self):
        self.path.parent.mkdir(parents=True,exist_ok=True)
        temp=self.path.with_name(self.path.name+'.'+uuid.uuid4().hex+'.tmp')
        try:
            with temp.open('x',encoding='utf-8') as handle:
                json.dump(self.state,handle,ensure_ascii=False,indent=2);handle.flush();os.fsync(handle.fileno())
            os.replace(temp,self.path)
        finally:temp.unlink(missing_ok=True)

    def ensure_thread(self, startparams, resumeparams=None):
        params=dict(resumeparams or {}) if self.thread_id else dict(startparams)
        if 'cwd' in params and str(Path(params['cwd']).resolve())!=self.root:raise ValueError('Thread root mismatch')
        params['cwd']=self.root
        if self.thread_id:
            if params.get('threadId',self.thread_id)!=self.thread_id:raise ValueError('Thread ID mismatch')
            params['threadId']=self.thread_id
            # Resume the existing server-side history, but do not hydrate its
            # entire display copy over stdio. Image-heavy histories can exceed
            # the bounded RPC frame even though each original tool result fits.
            # This protocol option changes only the reply, not model context.
            params['excludeTurns']=True
            result=self.client.request('thread/resume',params,timeout=30)
        else:
            # Thread start itself is not retried if an uncertain reply occurs.
            if self.state.get('thread_start_unknown'):raise UnknownTurn('Previous thread start is uncertain; inspect before creating another')
            self.state['thread_start_unknown']=True;self._save()
            try:result=self.client.request('thread/start',params,timeout=30)
            except RPCError:
                # A received rejection is a known non-start, unlike a timeout.
                # Do not retry; a later explicit attempt may correct parameters.
                self.state['thread_start_unknown']=False;self._save();raise
        thread=result.get('thread') if isinstance(result,dict) else None
        if not isinstance(thread,dict) or not isinstance(thread.get('id'),str) or not thread['id']:
            raise TransportError('Missing thread identity')
        if self.thread_id and thread['id']!=self.thread_id:raise ValueError('Resumed a different thread')
        if thread.get('cwd') and str(Path(thread['cwd']).resolve())!=self.root:raise ValueError('Provider thread root mismatch')
        self.thread_id=thread['id'];self.state.update(thread_id=self.thread_id,thread_start_unknown=False)
        self._save();return self.thread_id

    @staticmethod
    def _cancelled(cancel):
        if cancel is None:return False
        return bool(cancel.is_set() if hasattr(cancel,'is_set') else cancel())

    def turn(self, params, eventcallback=None, approvalcallback=None, timeout=1200, cancel=None, dispatch_guard=None):
        if not self._turn_lock.acquire(blocking=False):raise UnknownTurn('A turn is already active')
        try:return self._turn(params,eventcallback,approvalcallback,timeout,cancel,dispatch_guard)
        finally:self._turn_lock.release()

    def interrupt_and_confirm(self, timeout=5):
        """Stop only our active turn and drain confirmation; never resend input."""
        pending=self.state.get('pending_turn') or {}
        if pending.get('phase') in {'completed','failed','interrupted','cancelled','rejected'}:
            return True
        turn_id=pending.get('turn_id')
        if not turn_id:return False
        deadline=time.monotonic()+max(0,timeout)
        pending['phase']='interrupt_requested';self._save()
        try:
            self.client.request('turn/interrupt',{'threadId':self.thread_id,'turnId':turn_id},timeout=max(.01,min(2,timeout)))
            while time.monotonic()<deadline:
                event=self.client.next_event(timeout=min(.2,max(.01,deadline-time.monotonic())))
                if not event:continue
                values=event.get('params') or {};turn=values.get('turn') or {}
                if event.get('method')=='turn/completed' and values.get('threadId')==self.thread_id and turn.get('id')==turn_id:
                    if turn.get('status') in {'completed','failed','interrupted'}:
                        pending.update(phase=turn['status'],finished_utc=_stamp());self._save();return True
        except Exception:pass
        pending.update(phase='unknown',finished_utc=_stamp());self._save();return False

    def _turn(self, params, eventcallback, approvalcallback, timeout, cancel, dispatch_guard=None):
        if not self.thread_id:raise ValueError('Bind a thread first')
        old=self.state.get('pending_turn') or {}
        if old.get('phase') in {'reserved','running','unknown','interrupt_requested'}:
            raise UnknownTurn('Previous turn has unresolved effects; no automatic resubmission')
        values=dict(params)
        if values.get('threadId',self.thread_id)!=self.thread_id:raise ValueError('Turn belongs to another thread')
        if values.get('cwd') and str(Path(values['cwd']).resolve())!=self.root:raise ValueError('Turn root mismatch')
        values['threadId']=self.thread_id
        deadline=time.monotonic()+timeout
        if timeout<=0:raise RequestTimeout('Turn deadline elapsed')
        pending={'request_id':uuid.uuid4().hex,'turn_id':None,'phase':'reserved','created_utc':_stamp(),
                 'params_sha256':hashlib.sha256(json.dumps(values,sort_keys=True).encode()).hexdigest()}
        self.state['pending_turn']=pending;self._save()
        items=[];final_messages=[];deltas=[];turn_id=None;interrupted=False;start_attempted=False
        def check_dispatch():
            if dispatch_guard:
                try:dispatch_guard()
                except Exception:
                    if turn_id:self.interrupt_and_confirm(timeout=min(5,max(.01,deadline-time.monotonic())))
                    raise
        try:
            check_dispatch()
            if self._cancelled(cancel):
                pending.update(phase='cancelled',finished_utc=_stamp());self._save()
                return {'thread_id':self.thread_id,'turn_id':None,'status':'cancelled','final_text':'','items':[]}
            start_attempted=True
            result=self.client.request('turn/start',values,timeout=min(30,max(.01,deadline-time.monotonic())))
            turn=result.get('turn') if isinstance(result,dict) else None
            if not isinstance(turn,dict) or not isinstance(turn.get('id'),str):raise TransportError('Missing turn identity')
            turn_id=turn['id'];pending.update(turn_id=turn_id,phase='running');self._save()
            while True:
                left=deadline-time.monotonic()
                if left<=0:raise RequestTimeout('Turn completion timed out; not retried')
                check_dispatch()
                if self._cancelled(cancel) and not interrupted:
                    interrupted=True;pending['phase']='interrupt_requested';self._save()
                    self.client.request('turn/interrupt',{'threadId':self.thread_id,'turnId':turn_id},timeout=min(5,left))
                event=self.client.next_event(timeout=min(.2,left))
                if event is None:continue
                payload=event.get('params') or {};method=event.get('method','')
                if not isinstance(payload,dict):continue
                event_thread=payload.get('threadId')
                if event_thread is not None and event_thread!=self.thread_id:continue
                event_turn=payload.get('turnId')
                if method=='turn/completed':event_turn=(payload.get('turn') or {}).get('id')
                if event_turn is not None and event_turn!=turn_id:continue
                if 'id' in event and 'method' in event:
                    check_dispatch()
                    if approvalcallback is None:raise ApprovalRequired('Server request needs explicit handling: '+method)
                    response=approvalcallback(event)
                    if response is None:raise ApprovalRequired('Server request was not answered: '+method)
                    self.client.respond(event['id'],response)
                elif eventcallback is not None:
                    check_dispatch()
                    eventcallback(event)
                if method=='item/agentMessage/delta':
                    if isinstance(payload.get('delta'),str):deltas.append(payload['delta'])
                elif method=='item/completed':
                    item=payload.get('item')
                    if isinstance(item,dict):
                        if len(items)>=2048:raise TransportError('Turn item limit exceeded')
                        items.append(item)
                        if item.get('type')=='agentMessage' and isinstance(item.get('text'),str):final_messages.append(item['text'])
                elif method=='turn/completed':
                    turn=payload['turn'];status=str(turn.get('status','unknown'))
                    pending.update(phase=status if status in {'completed','failed','interrupted'} else 'unknown',finished_utc=_stamp())
                    self._save()
                    return {'thread_id':self.thread_id,'turn_id':turn_id,'status':status,
                            'final_text':final_messages[-1] if final_messages else ''.join(deltas),
                            'items':items,'error':turn.get('error'),'request_id':pending['request_id']}
        except RPCError:
            pending.update(phase='rejected' if turn_id is None else 'unknown',finished_utc=_stamp());self._save();raise
        except BaseException:
            if pending.get('phase') not in {'completed','failed','interrupted','cancelled','rejected'}:
                pending.update(phase='unknown' if start_attempted else 'rejected',finished_utc=_stamp());self._save()
            raise
