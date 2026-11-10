"""Real stdio framing against a synthetic MCP child; never launches Chrome."""
from datetime import datetime, timezone, timedelta
import json
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'src/bridges/web_chat'))
import devtools_transport as dt


FAKE = r'''
import json, sys, time
mode = sys.argv[1]
for line in sys.stdin:
    msg = json.loads(line)
    if 'id' not in msg:
        continue
    method = msg['method']
    result = {}
    if method == 'initialize':
        result = {'protocolVersion': '2024-11-05', 'capabilities': {'tools': {}},
                  'serverInfo': {'name': 'chrome_devtools', 'version': 'wrong' if mode == 'version' else '1.12.0'}}
    elif method == 'tools/list':
        result = {'tools': [{'name': n, 'inputSchema': {'type': 'object'}} for n in
            ('list_pages','take_snapshot','click','fill','type_text','press_key','evaluate_script','upload_file')]}
    elif method == 'tools/call':
        if mode == 'timeout': time.sleep(10)
        if mode == 'eof': sys.exit(0)
        if mode == 'oversize':
            print('x' * (2*1024*1024+3), flush=True); continue
        if mode == 'request':
            print(json.dumps({'jsonrpc':'2.0','id':'server-question','method':'elicitation/create','params':{}}),flush=True)
            answer=json.loads(sys.stdin.readline())
            if answer.get('error',{}).get('code') != -32601: sys.exit(4)
        text = ('# list_pages response\n1: https://chatgpt.com/?lupita-anchor=one [selected]\n'
                '2: https://chat.deepseek.com/?lupita-anchor=two\n3: https://chatgpt.com/c/unrelated\n'
                '4: https://example.com/') if msg['params']['name']=='list_pages' else 'actual synthetic UI text'
        result = {'content':[{'type':'text','text':text}]}
        if msg['params']['name']=='take_snapshot' and msg['params']['arguments']['pageId']==2:
            result={'content':[{'type':'text','text':'uid=2_0 RootWebArea "DeepSeek"\n  uid=2_7 StaticText "Pensamiento Profundo"'}]}
        if msg['params']['name']=='take_snapshot' and msg['params']['arguments']['pageId']==1 and mode=='potencia':
            result={'content':[{'type':'text','text':'uid=1_9 menuitem "Potencia" description="Pro, 5 de 5. Usa las teclas de flecha izquierda y derecha para ajustar la potencia." focusable focused keyshortcuts="ArrowLeft ArrowRight"'}]}
        if msg['params']['name']=='evaluate_script':
            result={'content':[{'type':'text','text':'# evaluate_script response\n"true"'}]}
        if mode == 'toolerror': result['isError']=True
    reply = {'jsonrpc':'2.0','id': msg['id'] + (1 if mode == 'badid' else 0),'result':result}
    print(json.dumps(reply), flush=True)
'''


class DevtoolsTransportTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.fake = self.root / 'fake_mcp.py'
        self.fake.write_text(FAKE, encoding='utf-8')

    def enrollment(self, **changes):
        return dt.ProfileEnrollment(**({'profile_name':'Personal', 'approval_reference':'explicit test approval',
            'proof_sha256':'a'*64, 'verified_at':datetime.now(timezone.utc).isoformat(),
            'browser_access_approved':True, 'allowed_page_urls':('https://chatgpt.com/?lupita-anchor=one',
                'https://chat.deepseek.com/?lupita-anchor=two')} | changes))

    def client(self, mode='ok', *, enroll=True):
        client = dt.StdioMCP([sys.executable, str(self.fake), mode], cwd=self.root,
            expected_profile='Personal', enrollment=self.enrollment() if enroll else None)
        self.addCleanup(client.close)
        return client

    def ready(self, mode='ok'):
        c = self.client(mode)
        c.initialize(); c.list_tools()
        return c

    def test_handshake_and_allowlist_are_metadata_only_without_enrollment(self):
        c = self.client(enroll=False)
        receipt = c.initialize()
        tools, listing = c.list_tools()
        self.assertEqual(receipt.request['method'], 'initialize')
        self.assertEqual(set(r['name'] for r in tools), dt.TOOLS)
        self.assertIn('evaluate_script', str(listing.result))  # true raw receipt, not fabricated
        self.assertNotIn('upload_file', {r['name'] for r in tools})
        with self.assertRaisesRegex(dt.TransportError, 'enrollment'):
            c.call_tool('list_pages', {})

    def test_exact_profile_approval_and_fresh_evidence_required(self):
        for changes in ({'browser_access_approved':False}, {'profile_name':'Other'}, {'proof_sha256':'bad'},
                {'verified_at':(datetime.now(timezone.utc)-timedelta(hours=1)).isoformat()}, {'allowed_page_urls':()}):
            with self.subTest(changes=changes), self.assertRaises(dt.TransportError):
                self.enrollment(**changes).validate('Personal')

    def test_actual_receipt_and_only_approved_anchor_content_access(self):
        c = self.ready()
        inventory = c.call_tool('list_pages', {})
        self.assertEqual(c.authorize_page(1, inventory), 'https://chatgpt.com/?lupita-anchor=one')
        for page in (3, 4, 10):
            with self.subTest(page=page), self.assertRaises(dt.TransportError): c.authorize_page(page, inventory)
        snap = c.call_tool('take_snapshot', {'pageId':1})
        self.assertEqual(snap.result['content'][0]['text'], 'actual synthetic UI text')
        self.assertEqual(snap.metadata()['transport'], 'chrome-devtools-mcp')
        self.assertNotIn('actual synthetic UI text', json.dumps(snap.metadata()))
        self.assertNotIn('codex-cua', str(snap.metadata()))
        self.assertNotIn('send_verified', snap.metadata())

    def test_rejects_evaluate_files_upload_and_unscoped_target(self):
        c = self.ready()
        inv=c.call_tool('list_pages', {}); c.authorize_page(1, inv)
        cases = [('evaluate_script', {}), ('upload_file', {}), ('new_page', {'url':'https://chatgpt.com/'}),
                 ('take_snapshot', {'pageId':1,'filePath':'stolen.txt'}), ('take_snapshot', {'pageId':3}),
                 ('type_text', {'pageId':1,'text':'a','submitKey':'Enter'}),
                 ('press_key', {'pageId':1,'key':'Control+L'}), ('click', {'pageId':1,'uid':'unobserved'})]
        for name,args in cases:
            old=c.last_receipt
            with self.subTest(name=name,args=args), self.assertRaises(dt.TransportError): c.call_tool(name,args)
            self.assertIs(old,c.last_receipt)

    def test_explicit_actions_have_distinct_true_receipts(self):
        c=self.ready(); inv=c.call_tool('list_pages', {}); c.authorize_page(1,inv)
        fill=c.call_tool('fill', {'pageId':1,'uid':'1_4','value':'bounded synthetic prompt'})
        click=c.call_tool('click', {'pageId':1,'uid':'1_5'})
        self.assertNotEqual(fill.request['id'],click.request['id'])
        self.assertEqual(fill.request['params']['arguments']['value'],'bounded synthetic prompt')

    def test_power_arrows_require_exact_fresh_focused_chatgpt_control(self):
        c=self.ready('potencia');inv=c.call_tool('list_pages',{});c.authorize_page(1,inv)
        with self.assertRaises(dt.TransportError):c.call_tool('press_key',{'pageId':1,'key':'ArrowRight'})
        c.call_tool('take_snapshot',{'pageId':1})
        receipt=c.call_tool('press_key',{'pageId':1,'key':'ArrowLeft'})
        self.assertEqual(receipt.request['params']['arguments']['key'],'ArrowLeft')
        with self.assertRaises(dt.TransportError):c.call_tool('press_key',{'pageId':1,'key':'ArrowRight'})
        c.call_tool('take_snapshot',{'pageId':1})
        c.call_tool('press_key',{'pageId':1,'key':'ArrowRight'})

    def test_unexpected_server_identity_closes_owned_child(self):
        c=self.client('version')
        with self.assertRaisesRegex(dt.TransportError,'identity'): c.initialize()
        self.assertIsNotNone(c.process.poll())

    def test_wrong_rpc_id_closes_owned_child(self):
        c=self.client('badid')
        with self.assertRaisesRegex(dt.TransportError,'Uncorrelated'): c.initialize()
        self.assertIsNotNone(c.process.poll())

    def test_timeout_stops_owned_child_without_retry(self):
        c=self.ready('timeout'); start=time.monotonic()
        with self.assertRaises(TimeoutError): c.call_tool('list_pages',{},timeout=.1)
        self.assertLess(time.monotonic()-start,4)
        self.assertIsNotNone(c.process.poll())
        self.assertEqual(c._next_id,3)

    def test_eof_and_oversize_fail_closed(self):
        for mode in ('eof','oversize'):
            c=self.ready(mode)
            with self.subTest(mode=mode), self.assertRaises(dt.TransportError): c.call_tool('list_pages',{})
            self.assertIsNotNone(c.process.poll())

    def test_tool_error_preserves_real_receipt_without_claiming_completion(self):
        c=self.ready('toolerror')
        with self.assertRaisesRegex(dt.TransportError,'uncertain'): c.call_tool('list_pages',{})
        self.assertTrue(c.last_receipt.result['isError'])
        self.assertTrue(c.last_receipt.metadata()['tool_error'])
        self.assertIsNone(c._last_inventory)

    def test_server_permission_question_is_not_automatically_approved(self):
        c=self.ready('request')
        self.assertIn('content', c.call_tool('list_pages',{}).result)

    def test_total_legitimate_session_output_does_not_exhaust_per_call_budget(self):
        c=self.ready()
        with patch.object(dt,'MAX_RPC_BYTES',600):
            receipts=[c.call_tool('list_pages',{}) for _ in range(8)]
        self.assertGreater(sum(len(r.response_json) for r in receipts),600)
        self.assertIsNone(c.process.poll())

    def test_oversized_single_rpc_still_fails_closed(self):
        c=self.ready()
        with patch.object(dt,'MAX_RPC_BYTES',100), self.assertRaisesRegex(dt.TransportError,'per-call'):
            c.call_tool('list_pages',{})
        self.assertIsNotNone(c.process.poll())

    def test_exact_deep_think_read_requires_fresh_observed_uid_and_deepseek_page(self):
        c=self.ready();inv=c.call_tool('list_pages',{});c.authorize_page(2,inv);c.authorize_page(1,inv)
        with self.assertRaisesRegex(dt.TransportError,'snapshot'):c.read_deep_think(2,'2_7')
        c.call_tool('take_snapshot',{'pageId':2})
        receipt=c.read_deep_think(2,'2_7')
        self.assertEqual(receipt.request['params']['arguments']['function'],dt.DEEP_THINK_FUNCTION)
        self.assertIn('"true"',receipt.result['content'][0]['text'])
        for page,uid,function in ((1,'2_7',dt.DEEP_THINK_FUNCTION),(2,'2_8',dt.DEEP_THINK_FUNCTION),
                (2,'2_7','() => document.cookie')):
            with self.subTest(page=page,uid=uid),self.assertRaises(dt.TransportError):
                c.call_tool('evaluate_script',{'pageId':page,'function':function,'args':[uid]})
        c.call_tool('click',{'pageId':2,'uid':'2_7'})
        with self.assertRaisesRegex(dt.TransportError,'snapshot'):c.read_deep_think(2,'2_7')

    def test_official_title_wrapped_inventory_urls_and_selected_suffix(self):
        actual=('8: ChatGPT (https://chatgpt.com/?lupita_bridge=abc)\n'
                '9: DeepSeek (Personal) (https://chat.deepseek.com/?lupita_bridge=def) [selected]\n'
                '10: A title (https://example.com/decoy) (https://chatgpt.com/c/actual)\n')
        self.assertEqual(dt.observed_page_urls(actual,8),['https://chatgpt.com/?lupita_bridge=abc'])
        self.assertEqual(dt.observed_page_urls(actual,9),['https://chat.deepseek.com/?lupita_bridge=def'])
        self.assertEqual(dt.observed_page_urls(actual,10),['https://chatgpt.com/c/actual'])
        self.assertEqual(dt.observed_page_urls(actual,7),[])


if __name__ == '__main__': unittest.main()
