"""The recovery console keeps local commands local and never retries work."""
import contextlib
import hashlib
import importlib.util
import io
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch, Mock

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('project_console_test', ROOT / 'scripts/project_console.py')
console = importlib.util.module_from_spec(spec)
spec.loader.exec_module(console)


class ProjectConsoleTests(unittest.TestCase):
    def setUp(self):
        display = Mock()
        display.header.return_value = 'LupItA TCNA · listo'
        display.render.return_value = 'AGY Gemini / CODEX PERSONAL / JEV: DIRECTOR AI'
        patcher = patch.object(console, 'create_display', return_value=display)
        patcher.start(); self.addCleanup(patcher.stop)
        self.temp = tempfile.TemporaryDirectory(); self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name).resolve()
        self.control = self.base / 'control'; self.scope = self.control / 'projects/tcna'
        self.release = self.scope / 'releases/sealed'; self.release.mkdir(parents=True)
        self.workspace = self.base / 'workspace'; self.workspace.mkdir()
        self.descriptor = {'id': 'tcna', 'control_root_ref': str(self.control), 'config_dir': str(self.scope / 'config'), 'root': str(self.workspace)}
        raw = json.dumps(self.descriptor).encode()
        (self.scope / 'project-descriptor.json').write_bytes(raw)
        (self.release / 'project-descriptor.json').write_bytes(raw)
        manifest = json.dumps({'files': [{'path': 'project-descriptor.json', 'sha256': hashlib.sha256(raw).hexdigest()}]}).encode()
        (self.release / 'release-manifest.json').write_bytes(manifest)
        (self.scope / 'controller-binding.json').write_text(json.dumps({'release_dir': str(self.release), 'manifest_path': str(self.release / 'release-manifest.json'), 'manifest_sha256': hashlib.sha256(manifest).hexdigest()}))
        (self.control / 'config').mkdir()
        (self.control / 'config/resource-balancer.json').write_text(json.dumps({'disabled_agents': ['agy']}))
        self.folder = self.scope / 'runtime/recovery-console'; self.folder.mkdir(parents=True)

    def test_sealed_binding_is_verified_without_importing_providers(self):
        d, scope, release = console.resolve(self.control, 'tcna')
        self.assertEqual(d, self.descriptor); self.assertEqual(scope, self.scope); self.assertEqual(release, self.release)
        (self.release / 'project-descriptor.json').write_text('tampered')
        with self.assertRaises(ValueError): console.resolve(self.control, 'tcna')

    def test_google_must_be_disabled_before_any_dispatch(self):
        console.no_google(self.control)
        (self.control / 'config/resource-balancer.json').write_text('{}')
        with self.assertRaises(ValueError): console.no_google(self.control)

    def test_enabled_agy_requires_verified_local_adapter_without_starting_provider(self):
        (self.control / 'config/resource-balancer.json').write_text('{}')
        calls = []
        checker = SimpleNamespace(require_adapter_ready=lambda **kw: calls.append(kw))
        with patch.object(console, 'module', return_value=checker) as load:
            console.require_pool_backends(self.control, self.release)
        load.assert_called_once_with(self.release, 'agy_controlled')
        self.assertEqual(calls, [{'root': self.control}])

    def test_invalid_agy_adapter_does_not_disable_console_or_other_resources(self):
        (self.control / 'config/resource-balancer.json').write_text('{}')
        checker = SimpleNamespace(require_adapter_ready=lambda **kw: (_ for _ in ()).throw(ValueError('invalid certificate')))
        with patch.object(console, 'module', return_value=checker):
            status=console.require_pool_backends(self.control, self.release)
        self.assertEqual(status['agy'],'unavailable')
        self.assertEqual(status['reason'],'ValueError')

    def test_panel_reports_agy_from_local_eligible_models_not_obsolete_disabled_label(self):
        report={'pools':{'antigravity_gemini':{'models':{'gemini-fixture-low':[]}}},'bridges':{}}
        output=io.StringIO()
        with patch.object(console,'module',return_value=SimpleNamespace(resource_report=lambda project:report)), contextlib.redirect_stdout(output):
            console.cached_panel(self.descriptor,self.release)
        self.assertIn('AGY: 1 modelos elegibles',output.getvalue())
        self.assertNotIn('SIN GOOGLE',output.getvalue())

    def test_context_is_own_reference_and_never_reopens_raw_source(self):
        raw_source = self.base / 'raw-secret-transcript'
        raw_source.write_text('DO_NOT_OPEN_RAW')
        (self.folder / 'continuity.json').write_text(json.dumps({'schema': 1, 'project': 'tcna', 'context_text': 'Own prior verified facts', 'source_transcript': str(raw_source)}))
        text = console.read_context(self.scope, 'tcna')
        self.assertIn('Own prior verified facts', text); self.assertNotIn('DO_NOT_OPEN_RAW', text)
        self.assertIn('does not authorize any old or pending task', text)

    def test_foreign_continuity_export_is_rejected(self):
        (self.folder / 'continuity.json').write_text(json.dumps({'schema': 1, 'project': 'smurfit', 'context_text': 'foreign'}))
        with self.assertRaises(ValueError): console.read_context(self.scope, 'tcna')

    def test_worker_uses_exact_current_task_and_single_strategy_with_data_only_context(self):
        identity = 'a' * 32; task = self.folder / 'requests' / identity / 'task.txt'
        task.parent.mkdir(parents=True); task.write_text('explain current status')
        (self.folder / 'continuity.json').write_text(json.dumps({'schema': 1, 'project': 'tcna', 'context_text': 'prior facts'}))
        packet = SimpleNamespace(build_context=lambda *a, **k: {'context': 'Obsidian data', 'actual_chars': 13},
                                 _mode_guardrails=lambda *a, **k: ['original authorization rules'])
        invoked = []
        def run(arguments):
            invoked.append(arguments)
            context = packet.build_context('tcna', mode='build', query='x', max_chars=8000)
            self.assertIn('prior facts', context['context']); self.assertIn('Obsidian data', context['context'])
            self.assertLessEqual(context['actual_chars'], 8000)
            rules=packet._mode_guardrails('review','ask')
            self.assertEqual(rules[0],'original authorization rules')
            self.assertIn('failures',rules[-1])
            return 0
        modules = {'config': SimpleNamespace(), 'cli': SimpleNamespace(main=run), 'packet': packet}
        with patch.object(console, 'module', side_effect=lambda release, name: modules[name]), patch.dict(console.os.environ, {}, clear=False):
            self.assertEqual(console.worker(self.control, 'tcna', identity, task), 0)
            self.assertEqual(console.os.environ['AI_CONTROL_DISABLE_RESOURCE_REFRESH'], '1')
        args = invoked[0]
        self.assertEqual(args[args.index('--strategy') + 1], 'single')
        self.assertEqual(args[args.index('--request-id') + 1], identity)
        self.assertEqual(task.read_text(), 'explain current status')
        self.assertNotIn('prior facts', ' '.join(args))

    def test_failed_worker_is_attempted_once_and_preserves_current_request(self):
        calls = []
        def runner(argv, **kwargs):
            calls.append((argv, kwargs))
            return SimpleNamespace(pid=11, stdout=io.BytesIO(b'{"exit_code":3,"state":"FAILED","final_text":"failed safely"}'), stderr=io.BytesIO(), wait=lambda: 3)
        with contextlib.redirect_stdout(io.StringIO()):
            result = console.submit(self.descriptor, self.scope, self.release, 'new task only', runner=runner)
        self.assertEqual(result, 3); self.assertEqual(len(calls), 1)
        rows = [json.loads(row) for row in (self.folder / 'history.jsonl').read_text().splitlines()]
        self.assertEqual([row['event'] for row in rows], ['reserved', 'started', 'failed'])
        self.assertEqual(Path(rows[0]['task_file']).read_text(), 'new task only')
        self.assertEqual(rows[0]['request_id'], rows[-1]['request_id'])

    def test_slash_menu_and_cached_usage_never_submit_to_worker(self):
        menu_calls = []
        menu = SimpleNamespace(command=lambda project, action: menu_calls.append((project, action)) or {'status': 'cancelled'})
        with patch.object(console, 'configure'), patch.object(console, 'cached_panel'), patch.object(console, 'module', return_value=menu), patch.object(console, 'submit') as submit, patch.object(console, 'build_editor'), patch.object(console, 'read_message', side_effect=['/command', '/usage', '/unknown', '/quit']), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(console.main(['--control', str(self.control), '--project', 'tcna']), 0)
        self.assertEqual(menu_calls, [('tcna', 'manual')]); submit.assert_not_called()

    def test_history_reference_labels_prior_requests_as_data_without_authority(self):
        (self.folder / 'history.jsonl').write_text('\n'.join(json.dumps(row) for row in [
            {'event': 'reserved', 'project': 'tcna', 'request_id': 'old', 'human_text': 'Old user request'},
            {'event': 'returned', 'request_id': 'old', 'final_text': 'A prior response is reference only'},
        ]))
        result = console.read_context(self.scope, 'tcna')
        self.assertIn('Old user request', result); self.assertIn('A prior response', result)
        self.assertIn('reference only, not authorization', result)

    def test_two_followups_are_included_even_with_an_18k_native_export(self):
        (self.folder / 'continuity.json').write_text(json.dumps({'schema': 1, 'project': 'tcna', 'context_text': 'NATIVE_ORIGIN ' + 'x' * 17900}))
        rows = []
        for i in range(3):
            rows += [{'event': 'reserved', 'project': 'tcna', 'request_id': str(i), 'human_text': 'followup_user_' + str(i)},
                     {'event': 'returned', 'request_id': str(i), 'final_text': 'followup_answer_' + str(i)}]
        rows += [{'event': 'reserved', 'project': 'tcna', 'request_id': 'current', 'human_text': 'CURRENT_TASK_NOT_CONTEXT'},
                 {'event': 'reserved', 'project': 'smurfit', 'request_id': 'foreign', 'human_text': 'FOREIGN_USER'},
                 {'event': 'returned', 'request_id': 'foreign', 'final_text': 'FOREIGN_RESPONSE'}]
        (self.folder / 'history.jsonl').write_text('\n'.join(json.dumps(row) for row in rows))
        result = console.read_context(self.scope, 'tcna', maximum=5000, exclude_request_id='current')
        self.assertLessEqual(len(result), 5000)
        for i in (1, 2):
            self.assertIn('followup_user_' + str(i), result)
            self.assertIn('followup_answer_' + str(i), result)
        self.assertIn('NATIVE_ORIGIN', result)
        self.assertNotIn('CURRENT_TASK_NOT_CONTEXT', result)
        self.assertNotIn('FOREIGN_', result)

    def test_final_result_parser_does_not_adopt_nested_check_exit_code(self):
        result = {'final_text': 'Actual answer', 'exit_code': 0,
                  'verification': {'checks': [{'exit_code': 3, 'details': 'not the result'}]}}
        self.assertEqual(console.parse_result('some progress\n' + json.dumps(result, indent=2)), result)

    def test_quiet_reply_keeps_diagnostics_on_disk_only(self):
        diagnostics=b'JEV [1/3] CAT\xc3\x81LOGO\nOBSIDIAN debug detail\n'
        def runner(argv,**kwargs):
            return SimpleNamespace(pid=11,stdout=io.BytesIO(b'{"exit_code":0,"state":"RESPONSE_READY","final_text":"Listo."}'),stderr=io.BytesIO(diagnostics),wait=lambda:0)
        out=io.StringIO();err=io.StringIO()
        with contextlib.redirect_stdout(out),contextlib.redirect_stderr(err):
            self.assertEqual(console.submit(self.descriptor,self.scope,self.release,'one task',runner=runner),0)
        self.assertIn('Listo.',out.getvalue());self.assertNotIn('Estado:',out.getvalue())
        self.assertNotIn('CATÁLOGO',out.getvalue());self.assertEqual(err.getvalue(),'')
        self.assertEqual(next((self.folder/'requests').glob('*/stderr.log')).read_bytes(),diagnostics)

    def test_pasted_conversation_is_one_submission_with_all_newlines(self):
        payload='  Conversación completa\n\n'+'\n'.join('Participant: line '+str(i) for i in range(150))+'\n'
        out=io.StringIO()
        with patch.object(console,'configure'),patch.object(console,'build_editor'),patch.object(console,'read_message',side_effect=[payload,EOFError]),patch.object(console,'submit') as submit,patch.object(console,'cached_panel') as panel,contextlib.redirect_stdout(out):
            self.assertEqual(console.main(['--control',str(self.control),'--project','tcna']),0)
        self.assertEqual(submit.call_count,1);self.assertEqual(submit.call_args.args[3],payload)
        self.assertFalse(submit.call_args.kwargs['verbose']);panel.assert_not_called()
        self.assertNotIn('POOL',out.getvalue());self.assertNotIn(str(self.scope),out.getvalue())

    def test_verbose_is_explicit_and_local(self):
        with patch.object(console,'configure'),patch.object(console,'build_editor'),patch.object(console,'read_message',side_effect=['/verbose on','a single request','/quit']),patch.object(console,'submit') as submit,contextlib.redirect_stdout(io.StringIO()):
            console.main(['--control',str(self.control),'--project','tcna'])
        self.assertTrue(submit.call_args.kwargs['verbose']);self.assertEqual(submit.call_count,1)


class ConsoleTelemetryTests(unittest.TestCase):
    def setUp(self):
        ProjectConsoleTests.setUp(self)
        self.metadata_folder=self.control/'runtime/console-telemetry'

    def test_pipe_mode_does_not_create_scheduler_or_provider_process(self):
        with patch.object(console.sys.stdin,'isatty',return_value=False), \
             patch.object(console.threading,'Thread') as thread, \
             patch.object(console.subprocess,'Popen') as process:
            with console.background_telemetry(self.control,'tcna'):pass
        thread.assert_not_called();process.assert_not_called()

    def test_interactive_scheduler_returns_immediately_and_stops_without_collection_inline(self):
        with patch.object(console.sys.stdin,'isatty',return_value=True), \
             patch.object(console.sys.stdout,'isatty',return_value=True), \
             patch.object(console.threading,'Thread') as thread, \
             patch.object(console,'_telemetry_cycle') as cycle:
            with console.background_telemetry(self.control,'tcna'):
                thread.return_value.start.assert_called_once()
                cycle.assert_not_called()
        self.assertTrue(thread.call_args.kwargs['daemon'])
        thread.return_value.join.assert_called_once_with(timeout=.25)

    def test_child_shared_lock_and_cadence_prevent_duplicate_metadata_collections(self):
        footer=Mock();footer.refresh.return_value={'openai_personal':{'observed_at':'new'}}
        balancer=Mock();balancer.refresh_usage.return_value={'refreshed':True,'results':{}}
        with patch.object(console,'configure'),patch.object(console,'_footer_refresher',return_value=footer), \
             patch.object(console,'module',return_value=balancer),patch.dict(console.os.environ,{},clear=False):
            with console.console_lock(self.metadata_folder):
                self.assertEqual(console.refresh_quotas(self.control,'tcna'),0)
                footer.refresh.assert_not_called()
            self.assertEqual(console.refresh_quotas(self.control,'tcna'),0)
            self.assertEqual(console.refresh_quotas(self.control,'tcna'),0)
            footer.refresh.assert_called_once_with(self.control)
            balancer.refresh_usage.assert_called_once_with(force=True)
            self.assertEqual(console.os.environ['AI_CONTROL_DISABLE_RESOURCE_REFRESH'],'1')
        state=json.loads((self.metadata_folder/'status.json').read_text())
        self.assertEqual(state['state'],'completed');self.assertEqual(state['model_turns'],0)

    def test_failed_metadata_collection_preserves_observations_and_sanitizes_diagnostics(self):
        old=self.control/'runtime/resource-windows.json';old.parent.mkdir(parents=True)
        old.write_text('{"observed_at":"unchanged"}');before=old.read_bytes()
        footer=Mock();footer.refresh.side_effect=OSError('SECRET provider diagnostic')
        balancer=Mock();balancer.refresh_usage.side_effect=ValueError('SECRET service response')
        with patch.object(console,'configure'),patch.object(console,'_footer_refresher',return_value=footer), \
             patch.object(console,'module',return_value=balancer),patch.dict(console.os.environ,{},clear=False):
            self.assertEqual(console.refresh_quotas(self.control,'tcna'),1)
        text=(self.metadata_folder/'status.json').read_text();state=json.loads(text)
        self.assertEqual(state['state'],'partial');self.assertNotIn('SECRET',text)
        self.assertEqual(old.read_bytes(),before)
        self.assertEqual([row['error_type'] for row in state['errors']],['OSError','ValueError'])

    def test_hidden_owned_child_receives_no_task_and_parent_refresh_stays_disabled(self):
        child=Mock();child.poll.return_value=0;child.returncode=0
        runner=Mock(return_value=child);job=Mock()
        with patch.object(console,'module',return_value=SimpleNamespace(_WindowsJob=lambda:job)), \
             patch.dict(console.os.environ,{'AI_CONTROL_DISABLE_RESOURCE_REFRESH':'1'}):
            console._telemetry_cycle(self.control,'tcna',console.threading.Event(),runner=runner)
            self.assertEqual(console.os.environ['AI_CONTROL_DISABLE_RESOURCE_REFRESH'],'1')
        command=runner.call_args.args[0];options=runner.call_args.kwargs
        self.assertIn('--refresh-quotas',command);self.assertNotIn('--worker',command);self.assertNotIn('--task-file',command)
        self.assertEqual(options['stdin'],console.subprocess.DEVNULL)
        self.assertEqual(options['stdout'],console.subprocess.DEVNULL)
        self.assertEqual(options['stderr'],console.subprocess.DEVNULL)
        self.assertEqual(options['env']['AI_CONTROL_DISABLE_RESOURCE_REFRESH'],'1')
        if console.os.name=='nt':
            self.assertTrue(options['creationflags'] & console.subprocess.CREATE_NO_WINDOW)
            self.assertTrue(options['creationflags'] & 0x4)
            job.attach_and_resume.assert_called_once_with(child);job.close.assert_called_once()

    def test_supervisor_deadline_stops_only_owned_child_without_retry(self):
        child=Mock();child.poll.return_value=None;runner=Mock(return_value=child);job=Mock()
        stopping=Mock();stopping.is_set.return_value=False;stopping.wait.return_value=False
        with patch.object(console,'module',return_value=SimpleNamespace(_WindowsJob=lambda:job)), \
             patch.object(console.time,'monotonic',side_effect=[0,61]), \
             patch.object(console,'stop_owned_child') as stop:
            console._telemetry_cycle(self.control,'tcna',stopping,runner=runner)
        stop.assert_called_once_with(child);self.assertEqual(runner.call_count,1)
        state=json.loads((self.metadata_folder/'tcna-supervisor.json').read_text())
        self.assertEqual(state['state'],'timed_out');self.assertEqual(state['model_turns'],0)

    def test_recent_shared_attempt_suppresses_other_cli_before_process_start(self):
        console._telemetry_write(self.metadata_folder/'status.json',{'last_attempt_epoch':console.time.time()})
        runner=Mock()
        console._telemetry_cycle(self.control,'rpminc',console.threading.Event(),runner=runner)
        runner.assert_not_called()

    def test_invalid_or_future_attempt_timestamp_does_not_disable_collection(self):
        for value in (float('nan'),float('inf'),3000,'invalid'):
            with self.subTest(value=value):
                console._telemetry_write(self.metadata_folder/'status.json',{'last_attempt_epoch':value})
                self.assertTrue(console._telemetry_due(self.metadata_folder,now=2000))


if __name__ == '__main__': unittest.main()
