from __future__ import annotations

import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT/'src/bridges/web_chat'))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import browser_transport as transport
import browser_app_server as runner
import web_chat_worker as worker
from test_master_bridge_runner import FakeClient, PrivateCourierRunnerTests


class SharedCourierRunnerTests(PrivateCourierRunnerTests):
    """The shared courier must satisfy the original owned-session contract."""
    def execute(self, client):
        return runner.run_supervised(self.command, cwd=str(self.root), env={'CODEX_HOME':'selected-home'},
            stdin_text='explicit bounded fixture', timeout=90, client_factory=lambda *a, **k: client)

    def test_persistent_research_resume_checks_own_id_and_flushes_events(self):
        identity = '12345678-1234-1234-1234-123456789abc'
        client = FakeClient()
        original = client.call
        def call(method, params, deadline):
            if method == 'thread/resume':
                client.calls.append((method, params))
                return {'thread': {'id': identity}}
            if method == 'turn/start':
                client.calls.append((method, params))
                client.on_notification({'method':'turn/started','params':{'threadId':identity,'turn':{'id':'own-turn'}}})
                client.notifications = [
                    {'method':'item/completed','params':{'threadId':identity,'turnId':'own-turn','item':{
                        'type':'agentMessage','id':'answer','phase':'final_answer','text':'{"status":"prepared"}'}}},
                    {'method':'turn/completed','params':{'threadId':identity,'turn':{'id':'own-turn','status':'completed'}}}]
                return {'turn': {'id':'own-turn'}}
            return original(method, params, deadline)
        client.call = call
        command = [self.command[0], 'exec', 'resume', identity, *self.command[3:]]
        snapshots = []
        result = runner.run_supervised(command, cwd=str(self.root), env={}, stdin_text='resume same dossier', timeout=90,
            client_factory=lambda *a, **k: client, on_event=lambda events: snapshots.append(json.loads(json.dumps(events))))
        self.assertEqual(result.returncode, 0)
        self.assertFalse(any(method == 'thread/start' for method, _ in client.calls))
        self.assertEqual(snapshots[0], [{'type':'thread.started','thread_id':identity}])
        cleanup = next(params for method,params in client.calls if method == 'mcpServer/tool/call')
        self.assertEqual(cleanup['threadId'], identity)
        self.assertEqual(cleanup['arguments']['turn_id'], 'own-turn')

    def test_model_free_probe_reports_real_permission_error_without_starting_model(self):
        client=FakeClient()
        original=client.call
        def call(method,params,deadline):
            if method=='mcpServer/tool/call':
                client.calls.append((method,params))
                return {'content':[{'type':'text','text':json.dumps({'browsers':[],
                    'errors':['Browsers: Error: Local browser use is disabled in Work settings']})}]}
            return original(method,params,deadline)
        client.call=call
        result=runner.browser_inventory_probe(['codex','app-server','--listen','stdio://'],cwd=str(self.root),env={},
            binding={'profile_name':'Own','extension_instance_id':'own'},client_factory=lambda *a,**k:client)
        self.assertEqual(result['status'],'browser_access_disabled')
        self.assertEqual(len(result['proof_sha256']),64)
        self.assertFalse(result['model_started'])
        self.assertFalse(any(method=='turn/start' for method,_ in client.calls))
        tool=next(params for method,params in client.calls if method=='mcpServer/tool/call')
        self.assertEqual(tool['arguments']['code'],'await cua.getState();')
        self.assertTrue(client.closed)


class DesktopDescriptorTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.version = self.root/'version'
        self.version.mkdir()
        self.node, self.entry, self.shim = [self.root/name for name in ('node.exe','cua.mjs','access shim.mjs')]
        for path in (self.node,self.entry,self.shim): path.write_text('fixture')
        self.server = {'enabled':True,'command':str(self.node),'args':['--import',self.shim.as_uri(),str(self.entry)],
            'env_vars':['BROWSER_USE_ACCESS_EXECUTOR_ID'], 'env':{'CODEX_HOME':'desktop-home'}}

    def values(self):
        (self.version/'.mcp.json').write_text(json.dumps({'mcpServers':{'cua_repl':self.server}}))
        args = transport.desktop_cua_overrides(self.root)
        return {args[i].split('=',1)[0]:json.loads(args[i].split('=',1)[1]) for i in range(1,len(args),2)}

    def test_current_official_import_shim_and_access_fields_preserved_verbatim(self):
        values = self.values()
        self.assertEqual(values['mcp_servers.cua_repl.args'], self.server['args'])
        self.assertEqual(values['mcp_servers.cua_repl.env_vars'], ['BROWSER_USE_ACCESS_EXECUTOR_ID'])
        self.assertEqual(values['mcp_servers.cua_repl.env.CODEX_HOME'], 'desktop-home')
        self.assertEqual(values['mcp_servers.cua_repl.env.CUA_REPL_ENABLED_SURFACES'], 'browser')

    def test_legacy_entrypoint_still_supported(self):
        self.server['args'] = [str(self.entry)]
        self.assertEqual(self.values()['mcp_servers.cua_repl.args'], [str(self.entry)])

    def test_remote_missing_or_unknown_node_args_rejected(self):
        for args in (['--import','https://example.test/shim',str(self.entry)],
                     ['--import',str(self.root/'missing'),str(self.entry)],
                     ['--eval','unsafe_code',str(self.entry)]):
            self.server['args'] = args
            with self.subTest(args=args), self.assertRaises(transport.TransportError): self.values()

    def test_personal_home_explicit_and_auth_override_removed_without_touching_access_controls(self):
        home = self.root/'personal';home.mkdir();(home/'config.toml').write_text('')
        base = {'CODEX_HOME':'wrong-home','OPENAI_API_KEY':'must-not-flow',
            'CODEX_EXTERNAL_AUTH_TOKEN':'must-not-flow','BROWSER_USE_ACCESS_EXECUTOR_ID':'inherited-permission'}
        result = transport.courier_environment({'courier_account_home':str(home)},base)
        self.assertEqual(result['CODEX_HOME'],str(home))
        self.assertNotIn('OPENAI_API_KEY',result)
        self.assertNotIn('CODEX_EXTERNAL_AUTH_TOKEN',result)
        self.assertEqual(result['BROWSER_USE_ACCESS_EXECUTOR_ID'],'inherited-permission')
        self.assertEqual(base['CODEX_HOME'],'wrong-home')
        with self.assertRaises(transport.TransportError): transport.courier_environment({},base)

    def test_disabled_work_browser_setting_is_a_specific_block_and_not_reinterpreted_as_missing_profile(self):
        result={'content':[{'type':'text','text':json.dumps({'browsers':[],
            'errors':['Browsers: Error: Local browser use is disabled in Work settings']})}]}
        item={'type':'mcp_tool_call','server':'cua_repl','tool':'js','status':'completed',
            'arguments':{'code':'await cua.getState();'},'result':result,'error':None}
        with self.assertRaises(worker.WorkerError) as caught:
            worker.inventory_browser(item,{'profile_name':'Own','extension_instance_id':'own'})
        self.assertEqual(caught.exception.rejection,{'guard':'browser_access_disabled'})
        events=[{'type':'item.completed','item':item}]
        self.assertTrue(worker.inventory_only_trace(events))
        attempted={'type':'mcp_tool_call','server':'cua_repl','tool':'js','status':'in_progress',
            'arguments':{'code':'await chatTab.playwright.getByRole("button", {name:"Send"}).click();'}}
        self.assertFalse(worker.inventory_only_trace(events+[{'type':'item.started','item':attempted}]))

    def test_health_uses_verified_inventory_and_omits_raw_browser_context(self):
        binding={'profile_name':'Own','extension_instance_id':'own'}
        body={'browsers':[{'id':'3','type':'extension','family':'chrome','profileName':'Own',
            'metadata':{'extensionInstanceId':'own'},'tabs':[{'title':'PRIVATE_TITLE'}]}]}
        item={'type':'mcp_tool_call','server':'cua_repl','tool':'js','status':'completed',
            'arguments':{'code':'await cua.getState();'},'result':{'content':[{'type':'text','text':json.dumps(body)}]},'error':None}
        events=[{'type':'item.completed','item':item}]
        worker.record_inventory_health(events,binding,{'runtime_dir':str(self.root/'worker')})
        saved=(self.root/'transport-health.json').read_text()
        self.assertEqual(json.loads(saved)['status'],'ready')
        self.assertNotIn('PRIVATE_TITLE',saved)
        self.assertNotIn('profile_name',saved)
        item['result']={'content':[{'type':'text','text':'No structured inventory available'}]}
        worker.record_inventory_health(events,binding,{'runtime_dir':str(self.root/'worker')})
        self.assertEqual((self.root/'transport-health.json').read_text(),saved)

    def test_explicit_doctor_uses_one_inventory_and_no_web_submission(self):
        home=self.root/'personal';home.mkdir();(home/'config.toml').write_text('')
        cfg={'courier_account_home':str(home),'courier_model':'gpt-6-luna','codex_path':'codex',
            'runtime_dir':str(self.root/'worker'),
            'binding':{'profile_name':'Own','extension_instance_id':'own'}}
        item={'type':'mcp_tool_call','server':'cua_repl','tool':'js','status':'completed',
            'arguments':{'code':'await cua.getState();'},'result':{'content':[{'type':'text','text':json.dumps({
                'browsers':[{'id':'3','family':'chrome','type':'extension','profileName':'Own',
                    'metadata':{'extensionInstanceId':'own'}}]})}]},'error':None}
        events=[{'type':'item.completed','item':item},{'type':'turn.completed','usage':{'input_tokens':123,'output_tokens':5}},
            {'type':'bridge.runner','model_started':True}]
        from subprocess import CompletedProcess
        calls=[]
        def fake(command,**options):
            calls.append((command,options))
            return CompletedProcess(command,0,'\n'.join(json.dumps(e) for e in events),'')
        with patch.object(transport,'desktop_cua_overrides',return_value=[]):
            result=worker.diagnose(cfg,runner=fake)
        self.assertEqual(result['status'],'ready')
        self.assertEqual(result['web_prompts_sent'],0)
        self.assertEqual(result['courier_usage']['input_tokens'],123)
        self.assertEqual(len(calls),1)
        self.assertIn('First and ONLY tool call',calls[0][1]['stdin_text'])
        self.assertEqual(json.loads((self.root/'transport-health.json').read_text())['status'],'ready')


if __name__ == '__main__':
    unittest.main()
