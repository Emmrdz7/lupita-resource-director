"""Project browser guards and outcome preservation without connecting a browser."""
from pathlib import Path
import json
import os
import sys
import tempfile
import time
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

BRIDGE = Path(__file__).resolve().parents[1] / 'src/bridges/web_chat'
sys.path.insert(0, str(BRIDGE))
import project_browser as browser
sys.path.pop(0)


def receipt(text='', session='fixture', **extra):
    return SimpleNamespace(session_id=session, result={'content':[{'type':'text','text':text}], **extra},
        metadata=lambda:{'session_id':session,'rpc_id':7,'method':'tools/call','rpc_error':False,'tool_error':False})


class ProjectBrowserTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(); self.addCleanup(temp.cleanup)
        self.root=Path(temp.name).resolve()
        self.anchor='http://127.0.0.1:12345/lupita/'+'a'*32
        self.client=browser.WorkMCP.__new__(browser.WorkMCP)
        self.client.session_id='fixture'; self.client.anchor_url=self.anchor
        self.client.work_state=self.root/'work-state.json'; self.client.work_page=None
        self.client._page_grants={}; self.client._authorized_once=set(); self.client._snapshots={}
        self.client._initialized=True; self.client._tools={name:{} for name in browser.WORK_TOOLS}
        self.client.expected_profile='rivka.mx'

    def inventory(self, text):
        value=receipt(text); self.client._last_inventory=value; self.client._inventory_at=time.monotonic()
        return value

    def bind(self):
        self.client.authorize_page(2,self.inventory('2: '+self.anchor))

    def test_startup_lock_contention_is_bounded_and_releases_without_reading_locked_byte(self):
        path=self.root/'startup.lock'
        with browser.startup_lock(path):
            with self.assertRaisesRegex(browser.TransportError,'Another caller'):
                with browser.startup_lock(path): self.fail('second owner acquired lock')
        with browser.startup_lock(path): pass

    def test_current_windows_process_check_does_not_signal_process(self):
        if os.name!='nt': self.skipTest('Windows-specific process check')
        with patch.object(browser.os,'kill',side_effect=AssertionError('must not signal Windows process')):
            self.assertTrue(browser.process_alive(os.getpid()))
            self.assertFalse(browser.process_alive(True))
            self.assertFalse(browser.process_alive(-1))

    def test_enrollment_requires_unique_fresh_nonce_and_never_adopts_another_tab(self):
        with self.assertRaises(browser.TransportError):
            self.client.authorize_page(2,self.inventory('2: '+self.anchor+'\n3: '+self.anchor))
        self.assertIsNone(self.client.work_page)
        self.bind()
        inv=self.inventory('2: https://work.example.invalid/\n3: https://work.example.invalid/')
        self.assertEqual(self.client.authorize_page(2,inv),'https://work.example.invalid/')
        with self.assertRaises(browser.TransportError):self.client.authorize_page(3,inv)
        self.client._inventory_at-=61
        with self.assertRaises(browser.TransportError):self.client.authorize_page(2,inv)

    def test_navigation_observed_in_inventory_invalidates_prior_snapshot(self):
        self.bind(); self.client._snapshots[2]=(receipt('uid=1_1 button "Inspect"'),time.monotonic())
        self.inventory('2: https://work.example.invalid/changed')
        with patch.object(self.client,'_rpc') as rpc, self.assertRaisesRegex(browser.TransportError,'snapshot'):
            self.client.call_tool('click',{'pageId':2,'uid':'1_1'})
        rpc.assert_not_called(); self.assertNotIn(2,self.client._snapshots)

    def test_only_observed_controls_and_nonsecret_nonsend_interactions_allowed(self):
        self.bind()
        for text, name, args in (
            ('uid=1_1 textbox "Password"','fill',{'uid':'1_1','value':'fixture'}),
            ('uid=1_1 button "Send"','click',{'uid':'1_1'}),
            ('uid=1_1 button "Inspect"','click',{'uid':'1_2'}),
            ('uid=1_1 button "Inspect"','press_key',{'key':'Enter'})):
            with self.subTest(name=name,text=text), patch.object(self.client,'_rpc') as rpc:
                self.client._snapshots[2]=(receipt(text),time.monotonic())
                with self.assertRaises(browser.TransportError):self.client.call_tool(name,{'pageId':2,**args})
                rpc.assert_not_called()

    def test_authentication_queries_fragments_and_login_urls_are_not_restored(self):
        for url in ('https://work.example.invalid/?code=fixture','https://work.example.invalid/#access_token=fixture',
                    'https://work.example.invalid/#id_token=fixture','https://auth.openai.com/authorize',
                    'https://user:secret@work.example.invalid/'):
            with self.subTest(url=url), self.assertRaises(browser.TransportError):browser.safe_url(url,restore=True)
        self.assertEqual(browser.safe_url('https://work.example.invalid/ticket/123#details',restore=True),
                         'https://work.example.invalid/ticket/123#details')

    def test_reconnect_rejects_wrong_profile_even_if_process_is_running(self):
        remote=Mock(); remote.status.return_value={'running':True,'profile_name':'personal','purpose':'project_work'}
        with patch.object(browser,'RemoteMCP',return_value=remote),patch.object(browser.subprocess,'Popen') as launch:
            with self.assertRaisesRegex(browser.TransportError,'not running'):
                browser._connect_locked(self.root/'config.json',{'profile_name':'rivka.mx'},self.root,start=False)
            launch.assert_not_called()

    def test_reconnect_poll_does_not_accept_wrong_profile_then_accepts_matching_service(self):
        remote=Mock(); remote.status.side_effect=[
            {'running':True,'profile_name':'personal','purpose':'project_work'},
            {'running':True,'profile_name':'personal','purpose':'project_work'},
            {'running':True,'profile_name':'rivka.mx','purpose':'project_work'}]
        process=Mock(pid=999999); process.poll.return_value=None
        with patch.object(browser,'RemoteMCP',return_value=remote),patch.object(browser.subprocess,'Popen',return_value=process),patch.object(browser.time,'sleep'):
            result=browser._connect_locked(self.root/'config.json',{'profile_name':'rivka.mx'},self.root,start=True)
        self.assertIs(result[0],remote); self.assertEqual(remote.status.call_count,3)

    def fake_remote(self, effect_error=None, followup_error=None):
        remote=Mock(session_id='fixture')
        remote.status.return_value={'approved_page_ids':[2]}
        remote.authorize_page.return_value='https://work.example.invalid/'
        def call(name,args):
            if name=='click':
                if effect_error:raise effect_error
                return receipt()
            if name=='list_pages':
                if followup_error and remote.call_tool.call_count>2:raise followup_error
                return receipt('2: https://work.example.invalid/')
            return receipt('uid=1_0 RootWebArea')
        remote.call_tool.side_effect=call
        return remote

    def test_uncertain_action_preserves_evidence_and_is_not_automatically_retried(self):
        remote=self.fake_remote(effect_error=browser.TransportError('fixture timeout'))
        with patch.object(browser,'connect',return_value=(remote,{'project':'smurfit','profile_name':'rivka.mx'},self.root)):
            result=browser.perform(self.root/'config.json','click',target='1_1')
        self.assertEqual(result['status'],'effect_unknown'); self.assertFalse(result['automatic_retry'])
        self.assertEqual(sum(call.args[0]=='click' for call in remote.call_tool.call_args_list),1)
        self.assertEqual(json.loads(Path(result['evidence']).read_text())['status'],'effect_unknown')

    def test_successful_mutation_followup_failure_retains_actual_action_receipt(self):
        remote=self.fake_remote(followup_error=browser.TransportError('read failed'))
        with patch.object(browser,'connect',return_value=(remote,{'project':'smurfit','profile_name':'rivka.mx'},self.root)):
            result=browser.perform(self.root/'config.json','click',target='1_1')
        self.assertEqual(result['status'],'action_returned_followup_failed')
        self.assertEqual(result['action_receipt']['rpc_id'],7)
        self.assertEqual(sum(call.args[0]=='click' for call in remote.call_tool.call_args_list),1)
        self.assertEqual(json.loads(Path(result['evidence']).read_text())['status'],'action_returned')


if __name__=='__main__':unittest.main()
