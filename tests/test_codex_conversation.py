"""No-provider tests for persistent conversation and app-server transport."""
import importlib.util
import json
import os
from pathlib import Path
import queue
import sys
import tempfile
import threading
import unittest

ROOT=Path(__file__).resolve().parents[1]
spec=importlib.util.spec_from_file_location('codex_conversation_test',ROOT/'scripts/codex_conversation.py')
conversation=importlib.util.module_from_spec(spec);spec.loader.exec_module(conversation)

SERVER='''import json,sys,time
for line in sys.stdin:
 v=json.loads(line);m=v.get('method');i=v.get('id')
 if m=='initialized':continue
 if m=='never':continue
 if m=='delay':time.sleep(.1)
 if m=='events':
  print(json.dumps({'method':'item/agentMessage/delta','params':{'delta':'stream'}}),flush=True)
  print(json.dumps({'id':'server-42','method':'item/commandExecution/requestApproval','params':{}}),flush=True)
 if m=='error':print(json.dumps({'id':i,'error':{'code':-32602,'message':'invalid'}}),flush=True)
 elif i is not None and m:print(json.dumps({'id':i,'result':{'method':m,'params':v.get('params')}}),flush=True)
'''


class TransportTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.root=Path(self.temp.name);server=self.root/'fake_server.py';server.write_text(SERVER,encoding='utf-8')
        self.client=conversation.Client([sys.executable,'-u',str(server)],self.root,dict(os.environ),self.root/'logs').start()
        self.addCleanup(self.client.close)

    def test_real_stdio_routes_results_notifications_and_server_requests(self):
        result=self.client.request('events',{'own':True},timeout=2)
        self.assertEqual(result['params'],{'own':True})
        self.assertEqual(self.client.next_event(1)['params']['delta'],'stream')
        event=self.client.next_event(1);self.assertEqual(event['id'],'server-42')
        self.client.respond(event['id'],{'decision':'decline'})
        self.assertEqual(self.client.request('echo',{},timeout=2)['method'],'echo')

    def test_timeout_does_not_retry_and_late_reply_is_retained(self):
        with self.assertRaises(conversation.RequestTimeout):self.client.request('delay',{},timeout=.01)
        event=self.client.next_event(2)
        self.assertEqual(event['method'],'transport/lateResponse')
        self.assertEqual(event['params']['result']['method'],'delay')

    def test_structured_rpc_errors_do_not_break_transport(self):
        with self.assertRaises(conversation.RPCError) as context:self.client.request('error',{},timeout=2)
        self.assertEqual(context.exception.error['code'],-32602)
        self.assertEqual(self.client.request('echo',{},timeout=2)['method'],'echo')

    def test_close_only_owned_process(self):
        process=self.client.process;self.client.close()
        self.assertIsNotNone(process.poll())
        with self.assertRaises(conversation.TransportError):self.client.request('echo',{},timeout=.2)


class FakeClient:
    def __init__(self,root):self.root=root;self.calls=[];self.events=[];self.responses=[];self.failure=None
    def request(self,method,params,timeout=30):
        self.calls.append((method,params))
        if self.failure==method:raise conversation.RequestTimeout('synthetic timeout')
        if method.startswith('thread/'):
            return {'thread':{'id':'thread-own','cwd':str(self.root)}}
        if method=='turn/start':return {'turn':{'id':'turn-own','status':'inProgress'}}
        return {}
    def next_event(self,timeout=None):
        return self.events.pop(0) if self.events else None
    def respond(self,server_id,result):self.responses.append((server_id,result))


class ConversationTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.root=Path(self.temp.name).resolve();self.path=self.root/'state.json';self.client=FakeClient(self.root)
        self.conv=conversation.Conversation(self.client,'tcna',self.root,self.path,account_binding='personal-own')

    def complete(self,status='completed'):
        return {'method':'turn/completed','params':{'threadId':'thread-own','turn':{'id':'turn-own','status':status}}}

    def test_thread_is_resumed_after_process_restart_with_same_binding(self):
        self.assertEqual(self.conv.ensure_thread({'model':'m'}),'thread-own')
        other=conversation.Conversation(self.client,'tcna',self.root,self.path,account_binding='personal-own')
        other.ensure_thread({}, {'model':'m2'})
        self.assertEqual([x[0] for x in self.client.calls],['thread/start','thread/resume'])
        self.assertEqual(self.client.calls[-1][1]['threadId'],'thread-own')
        self.assertIs(self.client.calls[-1][1]['excludeTurns'],True)

    def test_resume_cannot_request_full_display_history(self):
        self.conv.ensure_thread({'model':'m'})
        self.conv.ensure_thread({}, {'excludeTurns':False})
        self.assertIs(self.client.calls[-1][1]['excludeTurns'],True)

    def test_resume_failure_never_starts_fresh_thread(self):
        self.conv.ensure_thread({});self.client.failure='thread/resume'
        with self.assertRaises(conversation.RequestTimeout):self.conv.ensure_thread({})
        self.assertEqual([m for m,_ in self.client.calls].count('thread/start'),1)
        self.assertEqual(json.loads(self.path.read_text())['thread_id'],'thread-own')

    def test_account_project_and_root_mismatch_are_rejected(self):
        self.conv.ensure_thread({})
        for project,root,binding in [('other',self.root,'personal-own'),('tcna',self.root/'other','personal-own'),('tcna',self.root,'another-account')]:
            with self.assertRaises(ValueError):conversation.Conversation(self.client,project,root,self.path,account_binding=binding)

    def test_streaming_final_item_and_wrong_turn_filter(self):
        self.conv.ensure_thread({});events=[]
        self.client.events=[{'method':'item/agentMessage/delta','params':{'threadId':'other','turnId':'turn-own','delta':'WRONG'}},
            {'method':'item/agentMessage/delta','params':{'threadId':'thread-own','turnId':'turn-own','delta':'Hello'}},
            {'method':'turn/completed','params':{'threadId':'thread-own','turn':{'id':'unrelated','status':'completed'}}},
            {'method':'item/completed','params':{'threadId':'thread-own','turnId':'turn-own','item':{'id':'i','type':'agentMessage','text':'Hello complete'}}},self.complete()]
        result=self.conv.turn({'input':[{'type':'text','text':'new request'}]},events.append,timeout=1)
        self.assertEqual(result['final_text'],'Hello complete');self.assertEqual(result['turn_id'],'turn-own')
        self.assertEqual(len(events),3);self.assertEqual(json.loads(self.path.read_text())['pending_turn']['phase'],'completed')

    def test_approval_only_explicit_callback_and_same_server_id(self):
        self.conv.ensure_thread({});request={'id':'approve-own','method':'item/commandExecution/requestApproval','params':{'threadId':'thread-own','turnId':'turn-own'}}
        self.client.events=[request,self.complete()]
        self.conv.turn({},approvalcallback=lambda event:{'decision':'decline'},timeout=1)
        self.assertEqual(self.client.responses,[('approve-own',{'decision':'decline'})])

    def test_missing_approval_handler_stops_and_marks_unknown(self):
        self.conv.ensure_thread({});self.client.events=[{'id':4,'method':'item/commandExecution/requestApproval','params':{'threadId':'thread-own','turnId':'turn-own'}}]
        with self.assertRaises(conversation.ApprovalRequired):self.conv.turn({},timeout=1)
        self.assertEqual(self.client.responses,[]);self.assertEqual(json.loads(self.path.read_text())['pending_turn']['phase'],'unknown')

    def test_turn_start_timeout_is_persisted_unknown_and_cannot_replay(self):
        self.conv.ensure_thread({});self.client.failure='turn/start'
        with self.assertRaises(conversation.RequestTimeout):self.conv.turn({},timeout=1)
        with self.assertRaises(conversation.UnknownTurn):self.conv.turn({},timeout=1)
        self.assertEqual([m for m,_ in self.client.calls].count('turn/start'),1)
        self.assertEqual(json.loads(self.path.read_text())['pending_turn']['phase'],'unknown')

    def test_completion_timeout_retains_turn_id(self):
        self.conv.ensure_thread({})
        with self.assertRaises(conversation.RequestTimeout):self.conv.turn({},timeout=.005)
        self.assertEqual(json.loads(self.path.read_text())['pending_turn']['turn_id'],'turn-own')

    def test_cancel_interrupts_exact_turn_once_and_retains_completion(self):
        self.conv.ensure_thread({});cancel=threading.Event()
        self.client.events=[{'method':'turn/started','params':{'threadId':'thread-own','turnId':'turn-own'}},self.complete('interrupted')]
        def callback(event):cancel.set()
        result=self.conv.turn({},callback,timeout=1,cancel=cancel)
        interrupts=[p for m,p in self.client.calls if m=='turn/interrupt']
        self.assertEqual(interrupts,[{'threadId':'thread-own','turnId':'turn-own'}])
        self.assertEqual(result['status'],'interrupted')

    def test_guard_interrupt_confirmation_allows_unrelated_new_turn_without_replay(self):
        self.conv.ensure_thread({});checks=[]
        self.client.events=[self.complete('interrupted')]
        def guard():
            checks.append(True)
            if len(checks)>1:raise RuntimeError('workflow held')
        with self.assertRaisesRegex(RuntimeError,'workflow held'):
            self.conv.turn({},dispatch_guard=guard,timeout=1)
        self.assertEqual(self.conv.state['pending_turn']['phase'],'interrupted')
        self.assertEqual([m for m,_ in self.client.calls].count('turn/start'),1)
        self.client.events=[self.complete()]
        self.assertEqual(self.conv.turn({},timeout=1)['status'],'completed')

    def test_guard_rejection_before_send_is_known_and_does_not_stick_conversation(self):
        self.conv.ensure_thread({})
        def guard():raise RuntimeError('blocked before send')
        with self.assertRaises(RuntimeError):self.conv.turn({},dispatch_guard=guard,timeout=1)
        self.assertEqual(self.conv.state['pending_turn']['phase'],'rejected')
        self.assertNotIn('turn/start',[m for m,_ in self.client.calls])

    def test_unconfirmed_guard_interruption_remains_unknown_not_replayed(self):
        self.conv.ensure_thread({});checks=[]
        def guard():
            checks.append(True)
            if len(checks)>1:raise RuntimeError('workflow held')
        with self.assertRaises(RuntimeError):self.conv.turn({},dispatch_guard=guard,timeout=.02)
        self.assertEqual(self.conv.state['pending_turn']['phase'],'unknown')
        with self.assertRaises(conversation.UnknownTurn):self.conv.turn({},timeout=.02)
        self.assertEqual([m for m,_ in self.client.calls].count('turn/start'),1)

    def test_uncertain_thread_start_cannot_create_second_thread(self):
        self.client.failure='thread/start'
        with self.assertRaises(conversation.RequestTimeout):self.conv.ensure_thread({})
        with self.assertRaises(conversation.UnknownTurn):self.conv.ensure_thread({})
        self.assertEqual([m for m,_ in self.client.calls].count('thread/start'),1)

    def test_received_thread_start_rejection_is_not_mislabeled_unknown(self):
        def rejected(*args,**kwargs):raise conversation.RPCError({'code':-32602,'message':'bad parameter'})
        self.client.request=rejected
        with self.assertRaises(conversation.RPCError):self.conv.ensure_thread({})
        self.assertFalse(json.loads(self.path.read_text())['thread_start_unknown'])


if __name__=='__main__':unittest.main()
