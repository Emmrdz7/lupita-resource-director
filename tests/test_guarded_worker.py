import hashlib
import io
import json
import os
from pathlib import Path
import sys
import subprocess
import tempfile
import unittest
from contextlib import redirect_stdout
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / 'scripts'), str(ROOT / 'src')]
import guarded_worker
from work_control import guarded_launch, launcher, codex_accounts, execution_guard
from work_control.packet import TaskPacket


class GuardedWorkerTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name).resolve()
        self.workspace = self.base / 'workspace'; self.workspace.mkdir()
        self.shared = self.base / 'control'; self.shared.mkdir()
        self.runtime = self.workspace / 'lupita/.lupita-state/runtime'
        (self.runtime / 'config').mkdir(parents=True)
        (self.runtime / 'config/launch.json').write_text('{}')
        self.result = self.runtime / 'results/lupita/20261112-150000-12345678'
        self.result.mkdir(parents=True)
        env = patch.dict(os.environ, {'AI_CONTROL_ROOT': str(self.runtime), 'AI_CONTROL_GUARD_ROOT': str(self.shared),
            'AI_CONTROL_GUARDED_HOST': str(ROOT / 'scripts'), 'AI_CONTROL_CONFIG_SOURCE_ROOT': str(self.shared)}, clear=True)
        env.start(); self.addCleanup(env.stop)
        self.selected = {'agent': 'codex', 'pool': 'openai_personal', 'account_pool_id': 'personal',
                         'profile': 'fixture', 'model': 'fixture-model', 'effort': 'high',
                         'account_binding_id': 'own-account', 'account_binding_email': 'own@example.test'}
        self.packet = TaskPacket(packet_id=self.result.name, project='lupita', mode='build', action='launch',
            task='Update a local file', root=str(self.workspace), packet_path='packet.md', local_packet_path='packet.md',
            metadata_path='packet.json', outbox_path='outbox.json', context_chars=0, packet_chars=20,
            text='FULL TASK\nCONTEXT\nOUTBOX CONTRACT', route={'master_request_id': 'a' * 32, 'selected': self.selected})

    def prepare(self):
        command, final = guarded_launch.prepare_worker(self.packet, action='launch', result_dir=self.result)
        return command, guarded_worker.load_job(command[command.index('--job') + 1], command[-1])

    def test_descriptor_preserves_preselected_route_and_rejects_tampering(self):
        command, job = self.prepare()
        self.assertEqual(job['selected'], self.selected)
        self.assertEqual(job['workflow_id'], 'a' * 32)
        self.assertEqual(job['control_root'], str(self.shared))
        self.assertNotIn('exec', command)
        path = Path(command[command.index('--job') + 1]); path.write_text('{}')
        with self.assertRaisesRegex(ValueError, 'changed'):
            guarded_worker.load_job(path, command[-1])

    def test_launcher_never_falls_back_to_native_codex_exec(self):
        with patch.object(codex_accounts, 'accounts_configured', return_value=False):
            spec = launcher.build_command_spec(self.packet, action='launch')
        self.assertEqual(Path(spec.command[2]).name, 'guarded_worker.py')
        self.assertFalse(spec.interactive)
        self.assertTrue(spec.stdin_text.startswith(self.packet.text))
        self.assertEqual(Path(spec.final_output_path), self.result / 'final.txt')
        with patch.dict(os.environ, {'AI_CONTROL_GUARDED_HOST': str(self.base / 'missing')}):
            with self.assertRaisesRegex(Exception, 'host unavailable'):
                launcher.build_command_spec(self.packet, action='launch')

    def test_snapshot_does_not_change_when_worker_edits_source(self):
        _, job = self.prepare()
        source = self.base / 'fixture-source/work_control'; source.mkdir(parents=True)
        (source / 'execution_guard.py').write_text('guard = True\n')
        host = self.base / 'fixture-host'; host.mkdir()
        for name in guarded_worker.HOST_FILES:
            (host / name).write_text('# fixture\n')
        job.update(source_root=str(source.parent), host_root=str(host))
        snapshot, _ = guarded_worker.seal_runtime(job)
        sealed = snapshot / 'src/work_control/execution_guard.py'
        (source / 'execution_guard.py').write_text('guard = False\n')
        self.assertEqual(sealed.read_text(), 'guard = True\n')
        (source / 'execution_guard.py').write_text('guard = True\n')
        sealed.write_text('tampered\n')
        with self.assertRaisesRegex(ValueError, 'modified'):
            guarded_worker.seal_runtime(job)

    def test_sealed_host_imports_in_a_fresh_process_without_repository_paths(self):
        _, job = self.prepare()
        snapshot, _ = guarded_worker.seal_runtime(job)
        program = 'import sys; sys.path[:0]=sys.argv[1:]; import guarded_tools, project_console, project_agent; print("sealed-host-ok")'
        result = subprocess.run([sys.executable, '-I', '-c', program, str(snapshot / 'host'), str(snapshot / 'src')],
                                cwd=self.base, capture_output=True, text=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), 'sealed-host-ok')

    def execute_fake(self, job, turn_effect=None):
        fake_client = Mock()
        conversation = Mock()
        def turn(params, **kw):
            self.assertEqual(params['environments'], [])
            self.assertEqual(params['model'], self.selected['model'])
            self.assertEqual(params['effort'], 'high')
            self.assertEqual(params['input'][0]['text'], self.packet.text)
            kw['dispatch_guard']()
            if turn_effect:
                return turn_effect(params, kw)
            for _ in range(2):
                kw['eventcallback']({'method': 'thread/tokenUsage/updated', 'params': {'tokenUsage': {
                    'total': {'inputTokens': 15, 'outputTokens': 4, 'totalTokens': 19}}}})
            return {'status': 'completed', 'final_text': 'Local task response'}
        conversation.turn.side_effect = turn
        with (patch.object(guarded_worker, 'bind_runtime', return_value=(ROOT, {})),
              patch.object(codex_accounts, 'get_account', return_value={'home': str(self.base / 'auth'), 'pool': 'openai_personal'}),
              patch.object(codex_accounts, 'read_identity', return_value={'account_id': 'own-account', 'email': 'own@example.test', 'user_id': 'u'}),
              patch.object(codex_accounts, 'account_environment', return_value={}),
              patch.object(codex_accounts, 'validate_snapshot', return_value={'account_id': 'own-account'}),
              patch.object(guarded_launch, 'native_runtime', return_value='fake-codex'),
              patch('codex_conversation.Conversation', return_value=conversation),
              patch('project_agent.server_command', return_value=['synthetic-app-server']) as server,
              redirect_stdout(io.StringIO()) as output):
            code = guarded_worker.execute(job, self.packet.text, client_factory=lambda *a: fake_client)
        self.assertEqual(conversation.ensure_thread.call_args.args[0]['environments'], [])
        self.assertIn('guard-context.json', str(server.call_args.args[-1]))
        fake_client.close.assert_called_once()
        return code, output.getvalue()

    def test_guarded_turn_full_packet_no_reroute_and_usage_not_double_counted(self):
        _, job = self.prepare()
        code, output = self.execute_fake(job)
        self.assertEqual(code, 0)
        self.assertEqual((self.result / 'final.txt').read_text(), 'Local task response')
        event = json.loads(output.splitlines()[-1])
        self.assertEqual(event['usage'], {'input_tokens': 15, 'output_tokens': 4, 'total_tokens': 19})
        context = self.shared / 'projects/lupita/runtime/recovery-console/guard-context.json'
        self.assertFalse(json.loads(context.read_text())['active'])
        with guarded_worker.acquire_lease(context.with_name('guarded-worker.lock')):
            pass

    def test_same_descriptor_is_never_sent_twice_even_when_called_directly(self):
        _, job = self.prepare()
        self.execute_fake(job)
        with self.assertRaisesRegex(Exception, 'already|repet|confirmad|state|operaci'):
            self.execute_fake(job)

    def test_unavailable_workflow_stops_before_model_and_headless_approval_is_rejected(self):
        _, job = self.prepare()
        def turn(params, kw):
            return kw['approvalcallback']({'method': 'item/commandExecution/requestApproval'})
        with self.assertRaisesRegex(Exception, 'requires user approval'):
            self.execute_fake(job, turn)
        self.assertFalse((self.result / 'final.txt').exists())
        execution_guard.hold_workflow('lupita', job['workflow_id'], operation_id='fixture', reason='fixture_stop', root=self.shared)
        with patch('codex_conversation.Client') as client:
            with self.assertRaises(Exception):
                self.execute_fake(job)
            client.assert_not_called()

    def test_agy_launcher_requires_acceptance_and_has_no_native_permission_bypass(self):
        self.packet.route['selected'] = {'agent': 'agy', 'pool': 'antigravity_gemini',
                                         'model': 'gemini-fixture-low', 'effort': 'low'}
        with self.assertRaises(Exception):
            launcher.build_command_spec(self.packet, action='launch')
        with patch('work_control.agy_controlled.require_adapter_ready', return_value={}):
            spec = launcher.build_command_spec(self.packet, action='launch')
        self.assertEqual(Path(spec.command[2]).name, 'guarded_worker.py')
        self.assertEqual(spec.stdin_text, self.packet.text)
        self.assertFalse(spec.interactive)
        self.assertNotIn('--dangerously-skip-permissions', spec.command)
        job = guarded_worker.load_job(spec.command[spec.command.index('--job') + 1], spec.command[-1])
        self.assertEqual(job['selected'], self.packet.route['selected'])

    def test_agy_worker_uses_owned_executor_without_codex_inference_or_rerouting(self):
        self.packet.route['selected'] = {'agent': 'agy', 'pool': 'antigravity_gemini',
                                         'model': 'gemini-fixture-low', 'effort': 'low'}
        ready = {'runtime_path': 'fake-agy', 'account_email': 'own@example.test'}
        with patch('work_control.agy_controlled.require_adapter_ready', return_value=ready):
            _, job = self.prepare()
            conversation = Mock()
            conversation.turn.return_value = {'status': 'completed', 'final_text': 'AGY evidence',
                                              'usage': {'input_tokens': 20, 'output_tokens': 5, 'total_tokens': 25}}
            fake_client = Mock()
            with (patch.object(guarded_worker, 'bind_runtime', return_value=(ROOT, {})),
                  patch.object(codex_accounts, 'get_account', return_value={'home': str(self.base / 'auth')}) as account,
                  patch.object(codex_accounts, 'read_identity', return_value={'email': 'own@example.test'}),
                  patch.object(codex_accounts, 'account_environment', return_value={}),
                  patch.object(guarded_launch, 'native_runtime', return_value='fake-local-command-engine'),
                  patch('agy_conversation.Conversation', return_value=conversation),
                  patch('agy_conversation.owned_command', return_value=['fake-agy-acp']),
                  patch('codex_conversation.Conversation', side_effect=AssertionError('No Codex model')),
                  redirect_stdout(io.StringIO()) as output):
                code = guarded_worker.execute(job, self.packet.text, client_factory=lambda *a: fake_client)
            self.assertEqual(code, 0)
            account.assert_called_once_with('personal')  # Local native executor only.
            params = conversation.turn.call_args.args[0]
            self.assertEqual(params['model'], 'gemini-fixture-low')
            self.assertEqual(params['input'][0]['text'], self.packet.text)
            self.assertEqual(json.loads(output.getvalue().splitlines()[-1])['usage']['total_tokens'], 25)
            self.assertEqual((self.result / 'final.txt').read_text(), 'AGY evidence')


if __name__ == '__main__':
    unittest.main()
