"""Fault injection at the actual controlled local-tool boundary; no providers."""
import json
import hashlib
import base64
import shutil
import subprocess
import time
import os
from pathlib import Path
import sys
import tempfile
import unittest
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import patch

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/'scripts'));sys.path.insert(0,str(ROOT/'src'))
from guarded_tools import GuardedTools, atomic_context, native_result_state, serve, resolve_powershell, _powershell_version_supported, _registered_powershell_candidates
from project_agent import server_command
from work_control import execution_guard, provider_health, config


class Client:
    def __init__(self,*args):self.calls=[];self.result={'exitCode':0,'stdout':'local fixture','stderr':''};self.error=None
    def start(self):pass
    def close(self):pass
    def request(self,method,params,**kw):
        self.calls.append((method,params))
        if self.error:raise self.error
        return self.result


class GuardedToolsTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.root=Path(self.temp.name);self.control=self.root/'control';self.home=self.root/'home';self.home.mkdir()
        self.workspace=self.root/'workspace';self.workspace.mkdir()
        self.path=self.control/'projects/tcna/runtime/recovery-console/guard-context.json'
        self.value={'schema':1,'active':True,'control_root':str(self.control),'project':'tcna',
            'project_root':str(self.workspace),'workflow_id':'workflow-own','request_id':'request-own',
            'account_home':str(self.home),'native_runtime':'native-codex.exe',
            'selected':{'agent':'codex','pool':'openai_personal','model':'model'},
            'sandbox_policy':{'type':'readOnly'}}
        atomic_context(self.path,self.value)
        self.client=Client()
        self.call_count=0
        shell=patch('guarded_tools.resolve_powershell',return_value='controlled-pwsh.exe');shell.start();self.addCleanup(shell.stop)
        self.executor=GuardedTools(self.path,client_factory=lambda *a:self.client,
            module_loader=lambda name:execution_guard if name=='execution_guard' else None)
        alias=patch.dict(config.PROJECT_ALIASES,{'tcna':'tcna','smurfit':'smurfit'});alias.start();self.addCleanup(alias.stop)

    def call(self, arguments, *, call_id=None):
        self.call_count+=1
        return self.executor.execute(arguments,call_id=call_id if call_id is not None else self.call_count)

    def test_one_tool_uses_bounded_command_api_not_model_or_unrestricted_shell(self):
        value=self.call({'command':'Get-Content ./fixture.txt'})
        self.assertEqual(value['exit_code'],0);self.assertFalse(value['task_verified'])
        self.assertEqual(len(self.client.calls),1)
        method,args=self.client.calls[0];self.assertEqual(method,'command/exec')
        self.assertEqual(args['sandboxPolicy'],{'type':'readOnly'})
        self.assertFalse(args['streamStdin']);self.assertFalse(args['tty'])
        if os.name=='nt':self.assertNotIn('outputBytesCap',args)
        self.assertLessEqual(args['timeoutMs'],120000)
        self.assertIn('guarded_command.py',args['command'][2])
        self.assertNotIn('-Command',args['command'])
        self.assertFalse(list(self.path.parent.glob('requests/request-own/tool-calls/*.ps1')))

    def test_large_unicode_output_is_bounded_and_explicitly_marked(self):
        self.client.result={'exitCode':0,'stdout':'\u00e9'*40000,'stderr':'x'*70000}
        value=self.call({'command':'Write-Output synthetic-large-output'})
        self.assertTrue(value['output_truncated'])
        self.assertLessEqual(len(value['stdout'].encode()),65536)
        self.assertLessEqual(len(value['stderr'].encode()),65536)
        self.assertIn('truncated',value['controller_note'])
        self.assertFalse(value['task_verified'])

    def test_each_command_binds_current_request_and_worker_environment(self):
        self.call({'command':'Write-Output first'})
        next_context={**self.value,'workflow_id':'workflow-next','request_id':'request-next'}
        atomic_context(self.path,next_context)
        self.call({'command':'Write-Output second'})
        for (_,params),expected in zip(self.client.calls,(self.value,next_context)):
            self.assertEqual(params['env'],{'AI_CONTROL_AGENT_ACTIVE':'1',
                'AI_CONTROL_WORKFLOW_ID':expected['workflow_id'],
                'AI_CONTROL_MASTER_REQUEST_ID':expected['request_id'],
                'AI_CONTROL_GUARD_ROOT':str(self.control)})

    def test_failed_tool_blocks_next_call_before_send(self):
        self.client.result={'exitCode':1,'stdout':'','stderr':'command not found'}
        self.call({'command':'missing-command'})
        with self.assertRaises(config.ConfigError):self.call({'command':'Write-Output SHOULD_NOT_RUN'})
        self.assertEqual(len(self.client.calls),1)

    def test_uncertain_tool_survives_restart_without_replay(self):
        self.client.error=TimeoutError('lost response')
        with self.assertRaises(TimeoutError):self.call({'command':'Write-Output once'})
        second=GuardedTools(self.path,client_factory=lambda *a:self.client,module_loader=lambda _:execution_guard)
        with self.assertRaises(config.ConfigError):second.execute({'command':'Write-Output once'},call_id=2)
        self.assertEqual(len(self.client.calls),1)

    def test_missing_shell_is_recorded_before_dispatch_without_claim_or_hold(self):
        with patch('guarded_tools.resolve_powershell',side_effect=ValueError('shell unavailable')):
            with self.assertRaisesRegex(ValueError,'shell unavailable'):
                self.call({'command':'Get-Content ./fixture.txt'},call_id='preflight')
        status=execution_guard.workflow_status('tcna','workflow-own',root=self.control)
        self.assertEqual(status,{'hold':None,'operations':[]})
        self.assertEqual(self.client.calls,[])
        receipt=json.loads((self.path.parent/'requests/request-own/guarded-tools.jsonl').read_text())
        self.assertEqual(receipt['state'],'failed_before_dispatch')
        self.assertFalse(receipt['dispatch_started'])
        # A known preflight failure is not an automatic replay authorization.
        with self.assertRaisesRegex(ValueError,'already recorded'):
            self.call({'command':'Get-Content ./fixture.txt'},call_id='preflight')
        self.assertFalse(list(self.path.parent.glob('requests/request-own/tool-calls/*.ps1')))
        self.call({'command':'Get-Content ./other-fixture.txt'},call_id='new-explicit-call')
        self.assertEqual(len(self.client.calls),1)

    def test_control_plane_start_failure_is_preflight_and_client_is_not_reused(self):
        with patch.object(self.client,'start',side_effect=OSError('startup unavailable')),patch.object(self.client,'close') as close:
            with self.assertRaises(OSError):self.call({'command':'Write-Output no-send'})
            close.assert_called_once()
        self.assertIsNone(self.executor.client)
        self.assertIsNone(self.executor.binding)
        self.assertEqual(self.client.calls,[])
        status=execution_guard.workflow_status('tcna','workflow-own',root=self.control)
        self.assertEqual(status,{'hold':None,'operations':[]})
        receipt=json.loads((self.path.parent/'requests/request-own/guarded-tools.jsonl').read_text())
        self.assertEqual(receipt['state'],'failed_before_dispatch')
        self.assertFalse(receipt['dispatch_started'])

    def test_shared_provider_suspend_blocks_tool_without_connect(self):
        selected={'agent':'agy','pool':'antigravity_gemini','model':'gemini-test'}
        message='This service has been disabled in this account for violation of Terms of Service. Please submit an appeal to continue using this product.'
        provider_health.observe_agy_failure(selected,3,json.dumps({'status':'ERROR','error':message}),
            'AGY_ERROR: '+json.dumps({'status':'PERMISSION_DENIED','error_code':403,'retryable':False,'short_error':message}),
            'worker-smurfit',root=self.control)
        atomic_context(self.path,{**self.value,'selected':selected})
        with self.assertRaises(config.ConfigError):self.call({'command':'Write-Output blocked'})
        self.assertEqual(self.client.calls,[])

    def test_idle_context_and_oversized_timeout_cannot_execute(self):
        with self.assertRaises(ValueError):self.call({'command':'echo x','timeout_seconds':121})
        atomic_context(self.path,{'schema':1,'active':False})
        with self.assertRaises(ValueError):self.call({'command':'echo x'})
        self.assertEqual(self.client.calls,[])

    def test_reasoning_process_has_only_owned_executor_for_local_commands(self):
        command=server_command('native.exe',self.home,self.path)
        for expected in ('features.shell_tool=false','features.request_permissions_tool=false',
                         'mcp_servers.lupita_guarded.required=true','mcp_servers.lupita_guarded.enabled=true'):
            self.assertIn(expected,command)
        self.assertNotIn('--dangerously-bypass-approvals-and-sandbox',command)

    def test_preapproval_is_only_for_exact_owned_tool_not_foreign_servers(self):
        (self.home/'config.toml').write_text('[mcp_servers.foreign]\ncommand="fixture"\ndefault_tools_approval_mode="approve"\n',encoding='utf-8')
        command=server_command('native.exe',self.home,self.path)
        options=[command[i+1] for i,value in enumerate(command[:-1]) if value=='-c']
        self.assertIn('mcp_servers.foreign.enabled=false',options)
        self.assertIn('mcp_servers.lupita_guarded.enabled_tools=["run_command", "view_image", "video_info", "video_frames"]',options)
        self.assertIn('mcp_servers.lupita_guarded.default_tools_approval_mode="prompt"',options)
        self.assertEqual([value for value in options if value.endswith('="approve"')],
            ['mcp_servers.lupita_guarded.tools.'+name+'.approval_mode="approve"'
             for name in ('run_command','view_image','video_info','video_frames')])
        self.assertIn('approval_policy="on-request"',options)
        self.assertNotIn('approval_policy="never"',options)
        self.assertFalse(any('approval_mode=' in value for value in server_command('native.exe',self.home)))

    def test_same_mcp_call_cannot_be_replayed_or_rebound_after_restart(self):
        args={'command':'Write-Output once'}
        first=self.call(args,call_id='stable-call')
        second=GuardedTools(self.path,client_factory=lambda *a:self.client,module_loader=lambda _:execution_guard)
        with self.assertRaisesRegex(ValueError,'already recorded'):
            second.execute(args,call_id='stable-call')
        with self.assertRaisesRegex(ValueError,'different arguments'):
            second.execute({'command':'Write-Output changed'},call_id='stable-call')
        self.assertEqual(len(self.client.calls),1)
        self.assertTrue(first['operation_id'].startswith('tool-'))

    def test_pending_json_preserves_reference_and_stops_dependent_calls(self):
        self.client.result={'exitCode':0,'stdout':json.dumps({'status':'InProgress','runId':'fixture-run'}),'stderr':''}
        value=self.call({'command':'Write-Output synthetic-status'})
        self.assertEqual(value['state'],'in_progress');self.assertFalse(value['task_verified'])
        self.assertEqual(value['external_operation_id'],'fixture-run')
        status=execution_guard.workflow_status('tcna','workflow-own',root=self.control)
        self.assertEqual(status['operations'][0]['state'],'in_progress')
        self.assertEqual(status['operations'][0]['external_operation_id'],'fixture-run')
        with self.assertRaises(config.ConfigError):self.call({'command':'Write-Output no-poll'})
        self.assertEqual(len(self.client.calls),1)

    def test_structured_failed_response_is_failure_even_with_exit_zero(self):
        self.client.result={'exitCode':0,'stdout':'{"success":false,"status":"Failed"}','stderr':''}
        result=self.call({'command':'Write-Output synthetic-failure'})
        self.assertEqual(result['state'],'failed');self.assertFalse(result['task_verified'])
        with self.assertRaises(config.ConfigError):self.call({'command':'Write-Output no'})

    def test_explicit_external_states_never_imply_task_verified(self):
        for value,expected in [({'status':'Accepted','operationId':'op'},'accepted'),
                               ({'properties':{'provisioningState':'Updating'},'id':'resource/path'},'in_progress'),
                               ({'status':'Succeeded'},'response_received_unverified'),
                               ({'success':False},'failed')]:
            with self.subTest(value=value):
                state,_=native_result_state({'exitCode':0,'stdout':json.dumps(value)})
                self.assertEqual(state,expected);self.assertNotEqual(state,'verified')

    def test_new_template_project_is_bound_to_own_descriptor_in_mcp_process(self):
        import project_console
        project='preventioncanary';scope=self.control/'projects'/project
        release=scope/'releases/fixture';release.mkdir(parents=True)
        descriptor={'id':project,'control_root_ref':str(self.control),'config_dir':str(scope/'config'),
                    'root':str(self.workspace)}
        raw=json.dumps(descriptor).encode()
        (scope/'project-descriptor.json').write_bytes(raw)
        (release/'project-descriptor.json').write_bytes(raw)
        manifest=release/'release-manifest.json';manifest.write_text('{"files":[]}',encoding='utf-8')
        (scope/'controller-binding.json').write_text(json.dumps({'release_dir':str(release),
            'manifest_path':str(manifest),'manifest_sha256':hashlib.sha256(manifest.read_bytes()).hexdigest()}),encoding='utf-8')
        path=scope/'runtime/recovery-console/guard-context.json'
        atomic_context(path,{**self.value,'project':project})
        original_ids=project_console.IDS
        with patch('project_console.configure') as configure, patch('project_console.module',return_value=execution_guard):
            context,loader=GuardedTools(path).context()
            self.assertEqual(context['project'],project);self.assertIs(loader('execution_guard'),execution_guard)
            configure.assert_called_once()
        self.assertEqual(project_console.IDS,original_ids)
        atomic_context(path,{**self.value,'project':'tcna'})
        with self.assertRaisesRegex(ValueError,'outside its owner'):GuardedTools(path).context()
        atomic_context(path,{**self.value,'project':'../tcna'})
        with self.assertRaisesRegex(ValueError,'Invalid controller project'):GuardedTools(path).context()


class ProtocolEncodingTests(unittest.TestCase):
    """Real subprocess pipe encoding; no context load, media read or providers."""
    def run_wire(self, command, requests):
        raw=''.join(json.dumps(value,ensure_ascii=False)+'\n' for value in requests).encode('utf-8')
        result=subprocess.run(command,input=raw,capture_output=True,timeout=10,
            env=dict(os.environ,PYTHONUTF8='0',PYTHONIOENCODING='cp1252'),
            creationflags=subprocess.CREATE_NO_WINDOW if os.name=='nt' else 0)
        self.assertEqual(result.returncode,0,result.stderr.decode('utf-8',errors='replace'))
        self.assertEqual(result.stderr,b'')
        return [json.loads(line) for line in result.stdout.decode('utf-8').splitlines()]

    def test_cli_uses_utf8_under_cp1252_for_tools_list_ids_and_tool_errors(self):
        requests=[{'jsonrpc':'2.0','id':'list-réquête-漢字','method':'tools/list'},
                  {'jsonrpc':'2.0','id':'error-niño-漢字','method':'tools/call',
                   'params':{'name':'run_command','arguments':{'command':'not executed','timeout_seconds':121}}}]
        rows=self.run_wire([sys.executable,'-B',str(ROOT/'scripts/guarded_tools.py'),
                            '--context','unused-context.json'],requests)
        self.assertEqual(rows[0]['id'],requests[0]['id'])
        frames=next(tool for tool in rows[0]['result']['tools'] if tool['name']=='video_frames')
        self.assertIn('1–4',frames['description'])
        self.assertEqual(rows[1]['id'],requests[1]['id'])
        self.assertTrue(rows[1]['result']['isError'])
        self.assertIn('1–120',rows[1]['result']['content'][0]['text'])

    def test_utf8_input_preserves_unicode_file_path_before_owned_tool_dispatch(self):
        code=("import sys\n"
              "sys.path.insert(0,"+repr(str(ROOT/'scripts'))+")\n"
              "from unittest.mock import patch\n"
              "import guarded_tools\n"
              "guarded_tools.configure_protocol_stdio()\n"
              "class Fixture:\n"
              " def media(self,name,arguments,**kwargs):\n"
              "  return {'content':[{'type':'text','text':arguments['path']}],'isError':False}\n"
              " def close(self): pass\n"
              "with patch('guarded_tools.GuardedTools',return_value=Fixture()):\n"
              " guarded_tools.serve('unused-context.json')\n")
        path='C:\\Usuarios\\Emmanuel Rodríguez\\Vídeos\\会議.png'
        rows=self.run_wire([sys.executable,'-B','-c',code],
            [{'jsonrpc':'2.0','id':1,'method':'tools/call',
              'params':{'name':'view_image','arguments':{'path':path}}}])
        self.assertEqual(rows[0]['result']['content'][0]['text'],path)


class PowerShellDiscoveryTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.root=Path(self.temp.name)
        self.context={'native_runtime':str(self.root/'npm/codex/codex.exe')}
        self.environment={'ProgramFiles':str(self.root/'programfiles'),'LOCALAPPDATA':str(self.root/'local')}

    def shell(self,relative):
        path=self.root/relative;path.parent.mkdir(parents=True,exist_ok=True);path.write_bytes(b'fixture')
        return path.resolve()

    def test_normal_terminal_finds_known_app_dependency_without_private_path(self):
        expected=self.shell('programfiles/WindowsApps/OpenAI.CodexPrimaryRuntime.v26-1111_26.1111.0_x64__3k8sg7r9htsxt/dependencies/native/powershell/pwsh.exe')
        with patch.dict(os.environ,self.environment),patch('guarded_tools.shutil.which',return_value=None),patch('guarded_tools._powershell_version_supported',return_value=True) as probe:
            self.assertEqual(resolve_powershell(self.context),str(expected))
            self.assertEqual(probe.call_args.args[0],str(expected))

    def test_registered_package_path_works_when_windowsapps_cannot_be_listed(self):
        name='OpenAI.CodexPrimaryRuntime.v26-1111_26.1111.0_x64__3k8sg7r9htsxt'
        expected=self.shell('programfiles/WindowsApps/'+name+'/dependencies/native/powershell/pwsh.exe')
        fake=SimpleNamespace(HKEY_CURRENT_USER=1,REG_SZ=1,
            OpenKey=lambda *args:nullcontext(args[-1]),QueryInfoKey=lambda key:(1,0,0),
            EnumKey=lambda key,index:name,QueryValueEx=lambda *args:(str(expected.parents[3]),1))
        with patch.dict(sys.modules,winreg=fake),patch.dict(os.environ,self.environment),patch('guarded_tools.shutil.which',return_value=None),patch('guarded_tools._powershell_version_supported',return_value=True),patch.object(Path,'glob',side_effect=PermissionError('WindowsApps listing denied')):
            self.assertEqual(resolve_powershell(self.context),str(expected))
        # Registry metadata outside the known WindowsApps installation is ignored.
        fake.QueryValueEx=lambda *args:(str(self.root/'downloads'/name),1)
        with patch.dict(sys.modules,winreg=fake):
            self.assertEqual(_registered_powershell_candidates(self.environment['ProgramFiles']),[])

    def test_known_standalone_shell_is_used_and_unsupported_version_is_skipped(self):
        old=self.shell('programfiles/PowerShell/7/pwsh.exe')
        expected=self.shell('local/Programs/PowerShell/7/pwsh.exe')
        with patch.dict(os.environ,self.environment),patch('guarded_tools.shutil.which',return_value=str(old)),patch('guarded_tools._powershell_version_supported',side_effect=lambda path,*_:path==str(expected)) as probe:
            self.assertEqual(resolve_powershell(self.context),str(expected))
            self.assertEqual(sum(call.args[0]==str(old) for call in probe.call_args_list),1)

    def test_foreign_package_and_user_downloads_are_not_discovered(self):
        self.shell('programfiles/WindowsApps/OpenAI.CodexPrimaryRuntime.v26-1111_26.1111.0_x64__foreign/dependencies/native/powershell/pwsh.exe')
        self.shell('local/Downloads/PowerShell/7/pwsh.exe')
        with patch.dict(os.environ,self.environment),patch('guarded_tools.shutil.which',return_value=None),patch('guarded_tools._powershell_version_supported') as probe:
            with self.assertRaisesRegex(ValueError,'no command was started'):resolve_powershell(self.context)
            probe.assert_not_called()

    def test_version_probe_is_bounded_profile_free_and_requires_supported_version(self):
        _powershell_version_supported.cache_clear()
        self.addCleanup(_powershell_version_supported.cache_clear)
        with patch('guarded_tools.subprocess.run') as run:
            run.return_value=subprocess.CompletedProcess([],0,'7.4.0\r\n','')
            self.assertTrue(_powershell_version_supported('pwsh.exe',1,1))
            args,kw=run.call_args
            self.assertEqual(args[0],['pwsh.exe','-NoLogo','-NoProfile','-NonInteractive','-Command','$PSVersionTable.PSVersion.ToString()'])
            self.assertEqual(kw['timeout'],5)
            run.return_value=subprocess.CompletedProcess([],0,'7.3.9\r\n','')
            self.assertFalse(_powershell_version_supported('pwsh.exe',1,2))
            run.side_effect=subprocess.TimeoutExpired('pwsh.exe',5)
            self.assertFalse(_powershell_version_supported('pwsh.exe',1,3))


@unittest.skipUnless(os.name=='nt' and shutil.which('pwsh'), 'Windows and PowerShell 7 are required')
class ContainedCommandTests(unittest.TestCase):
    """Real local process tests only; never invoke a provider, network or Azure."""
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.root=Path(self.temp.name);self.shell=shutil.which('pwsh')

    @staticmethod
    def quoted(value):return "'"+str(value).replace("'","''")+"'"

    def execute(self, command, timeout=20, env=None):
        return subprocess.run([sys.executable,'-B',str(ROOT/'scripts/guarded_command.py'),
            '--command-base64',base64.b64encode(command.encode()).decode(),
            '--powershell',self.shell,'--timeout-seconds',str(timeout)],
            capture_output=True,text=True,encoding='utf-8',timeout=timeout+10,
            env=dict(os.environ,**(env or {})))

    def test_contained_child_inherits_worker_identity_without_legacy_execution(self):
        expected={'AI_CONTROL_AGENT_ACTIVE':'1','AI_CONTROL_WORKFLOW_ID':'local-test-workflow',
                  'AI_CONTROL_MASTER_REQUEST_ID':'local-test-request','AI_CONTROL_GUARD_ROOT':str(self.root)}
        command="@{ "+'; '.join(key+' = $env:'+key for key in expected)+" } | ConvertTo-Json -Compress"
        result=self.execute(command,env=expected)
        self.assertEqual(result.returncode,0,result.stderr)
        self.assertEqual(json.loads(result.stdout),expected)

    def test_normal_multiline_read_and_write_remain_functional(self):
        path=self.root/'normal.txt'
        result=self.execute("$value = 'preserved'\nSet-Content -LiteralPath "+self.quoted(path)+" -Value $value\nGet-Content -LiteralPath "+self.quoted(path))
        self.assertEqual(result.returncode,0,result.stderr)
        self.assertIn('preserved',result.stdout)

    def test_native_nonzero_and_cmdlet_failure_stop_later_statement(self):
        for first in ('& '+self.quoted(sys.executable)+' -c "import sys;sys.exit(7)"',
                      'Get-Content -LiteralPath '+self.quoted(self.root/'missing.txt')):
            marker=self.root/'should-not-exist.txt'
            with self.subTest(first=first):
                result=self.execute(first+'; Set-Content -LiteralPath '+self.quoted(marker)+" -Value 'bad'")
                self.assertNotEqual(result.returncode,0)
                self.assertFalse(marker.exists(),result.stdout+result.stderr)

    def test_detached_descendant_cannot_survive_completed_parent(self):
        marker=self.root/'detached.txt'
        child='Start-Sleep -Seconds 3; Set-Content -LiteralPath '+self.quoted(marker)+" -Value 'escaped'"
        encoded=base64.b64encode(child.encode('utf-16-le')).decode()
        command='$p = Start-Process -FilePath '+self.quoted(self.shell)+" -ArgumentList '-NoProfile','-NonInteractive','-EncodedCommand',"+self.quoted(encoded)+" -WindowStyle Hidden -PassThru; Write-Output $p.Id"
        result=self.execute(command)
        self.assertEqual(result.returncode,0,result.stderr)
        self.assertTrue(result.stdout.strip().isdigit(),result.stdout)
        time.sleep(4)
        self.assertFalse(marker.exists(),'Descendant escaped the lifetime of the controlled command')

    def test_timeout_terminates_tree_without_repeating_command(self):
        marker=self.root/'timeout.txt'
        result=self.execute('Start-Sleep -Seconds 4; Set-Content -LiteralPath '+self.quoted(marker)+" -Value 'late'",timeout=1)
        self.assertEqual(result.returncode,124,result.stderr)
        self.assertFalse(marker.exists())


if __name__=='__main__':unittest.main()
