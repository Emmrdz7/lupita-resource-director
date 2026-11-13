"""No-provider fault injection for ACP isolation, ownership, and no replay."""
import json
import os
from pathlib import Path
import queue
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))
sys.path.insert(0, str(ROOT / 'src'))
import agy_conversation as acp


class FakeClient:
    def __init__(self, root):
        self.session_cwd = root / 'isolated'
        self.allowed_models = ('gemini-3.8-flash-low',)
        self.calls = []; self.events = queue.Queue(); self.rejected = []
        self.scenario = []; self.fail_method = None; self.wait_for_cancel = False
        self.cancelled = False; self.identity_ok = True

    def verify_identity(self):
        if not self.identity_ok:
            raise acp.TransportError('wrong signed-in account')

    def request(self, method, params, timeout=30):
        self.calls.append((method, params))
        if method == self.fail_method:
            raise acp.RequestTimeout('uncertain')
        if method in {'session/new', 'session/load'}:
            return {'sessionId': 'session-own', 'models': {'availableModels':
                [{'modelId': value} for value in self.allowed_models]}}
        if method == 'session/prompt':
            for item in self.scenario:
                self.events.put(item)
            if self.wait_for_cancel:
                import time
                until = time.monotonic() + .5
                while not self.cancelled and time.monotonic() < until:
                    time.sleep(.005)
            return {'stopReason': 'cancelled' if self.cancelled else 'end_turn',
                    'usage': {'inputTokens': 10, 'outputTokens': 3, 'totalTokens': 13}}
        return {}

    def next_event(self, timeout=None):
        try:
            return self.events.get(timeout=timeout)
        except queue.Empty:
            return None

    def notify(self, method, params):
        self.calls.append((method, params))
        if method == 'session/cancel':
            self.cancelled = True

    def reject_request(self, event):
        self.rejected.append(event)


def update(kind, **values):
    return {'method': 'session/update', 'params': {'sessionId': 'session-own',
                'update': dict(sessionUpdate=kind, **values)}}


class ACPConversationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(); self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.client = FakeClient(self.root)
        self.path = self.root / 'state.json'
        self.conv = acp.Conversation(self.client, 'tcna', self.root, self.path,
                                    {'provider': 'agy', 'email': 'own@example.test'})
        self.conv.ensure_thread({'cwd': str(self.root)})
        self.params = {'cwd': str(self.root), 'model': 'gemini-3.8-flash-low',
                       'input': [{'type': 'text', 'text': 'synthetic new request'}],
                       'clientUserMessageId': 'request-1'}

    def test_streams_all_chunks_and_reports_measured_usage(self):
        self.client.scenario = [update('agent_message_chunk', content={'type': 'text', 'text': t}) for t in ['hello ', 'world']]
        emitted = []
        result = self.conv.turn(self.params, emitted.append, timeout=2)
        self.assertEqual(result['final_text'], 'hello world')
        self.assertEqual(result['status'], 'completed')
        self.assertEqual(result['usage']['total_tokens'], 13)
        self.assertEqual(len([x for x in emitted if x['method'] == 'item/agentMessage/delta']), 2)
        self.assertEqual(self.client.calls[-1][0], 'session/prompt')
        self.assertNotIn('approvalPolicy', self.client.calls[-1][1])

    def test_restart_loads_same_session_without_replaying_history(self):
        self.conv.turn(self.params, timeout=2)
        other = acp.Conversation(self.client, 'tcna', self.root, self.path,
                                 {'provider': 'agy', 'email': 'own@example.test'})
        other.ensure_thread({})
        self.assertEqual(self.client.calls[-1][0], 'session/load')
        self.assertEqual(self.client.calls[-1][1]['sessionId'], 'session-own')
        self.assertEqual(self.client.calls[-1][1]['cwd'], str(self.client.session_cwd))
        with self.assertRaises(acp.UnknownTurn):
            other.turn(self.params, timeout=2)
        self.assertEqual(sum(method == 'session/prompt' for method, _ in self.client.calls), 1)

    def test_unknown_request_is_denied_even_if_callback_would_approve(self):
        self.client.scenario = [{'id': 'foreign', 'method': 'session/request_permission',
                                'params': {'options': [{'optionId': 'yes', 'kind': 'allow_once'}]}}]
        self.client.wait_for_cancel = True
        result = self.conv.turn(self.params, approvalcallback=lambda _: {'decision': 'accept'}, timeout=2)
        self.assertEqual(result['status'], 'failed')
        self.assertEqual(self.client.rejected[0]['id'], 'foreign')
        self.assertTrue(self.client.cancelled)

    def test_owned_failure_cancels_and_never_resubmits(self):
        self.client.scenario = [update('tool_call_update', toolCallId='owned', name=acp.OWNED_TOOL, status='failed')]
        self.client.wait_for_cancel = True
        result = self.conv.turn(self.params, timeout=2)
        self.assertEqual(result['status'], 'failed')
        self.assertTrue(self.client.cancelled)
        with self.assertRaises(acp.UnknownTurn):
            self.conv.turn(self.params, timeout=2)

    def test_name_less_update_uses_prior_owned_tool_identity(self):
        self.client.scenario = [update('tool_call', toolCallId='own', name=acp.OWNED_TOOL, status='in_progress'),
                                update('tool_call_update', toolCallId='own', status='completed')]
        self.assertEqual(self.conv.turn(self.params, timeout=2)['status'], 'completed')
        self.assertFalse(self.client.cancelled)

    def test_application_instructions_use_documented_acp_system_append(self):
        self.conv.ensure_thread({}, {'developerInstructions': 'Keep project context. Read requested files.'})
        resumed = self.client.calls[-1][1]
        self.assertEqual(resumed['_meta']['antigravity']['systemPrompt']['append'],
                         'Keep project context. Read requested files.')
        self.conv.turn(self.params, timeout=2)
        prompt = [p for method, p in self.client.calls if method == 'session/prompt'][0]['prompt']
        self.assertEqual(len(prompt), 1)
        self.assertEqual(prompt[0]['text'], 'synthetic new request')

    def test_unknown_init_request_is_rejected_not_dropped(self):
        self.client.events.put({'id': 'foreign-init', 'method': 'fs/write_text_file', 'params': {}})
        with self.assertRaises(acp.ApprovalRequired):
            self.conv.ensure_thread({})
        self.assertEqual(self.client.rejected[0]['id'], 'foreign-init')

    def test_unexpected_native_event_cancels_and_is_not_claimed_as_gate(self):
        self.client.scenario = [update('tool_call', toolCallId='native', name='run_command', status='in_progress')]
        self.client.wait_for_cancel = True
        self.assertEqual(self.conv.turn(self.params, timeout=2)['status'], 'failed')
        self.assertTrue(self.client.cancelled)

    def test_wrong_account_and_model_never_send_prompt(self):
        self.client.identity_ok = False
        with self.assertRaises(acp.TransportError):
            self.conv.turn(self.params, timeout=2)
        self.client.identity_ok = True
        with self.assertRaises(ValueError):
            self.conv.turn(dict(self.params, model='claude-not-certified'), timeout=2)
        self.assertFalse(any(m == 'session/prompt' for m, _ in self.client.calls))

    def test_timeout_after_send_remains_unknown_across_restart(self):
        self.client.fail_method = 'session/prompt'
        with self.assertRaises(acp.RequestTimeout):
            self.conv.turn(self.params, timeout=.2)
        state = json.loads(self.path.read_text())
        self.assertEqual(state['pending_turn']['phase'], 'unknown')
        other = acp.Conversation(self.client, 'tcna', self.root, self.path,
                                 {'provider': 'agy', 'email': 'own@example.test'})
        with self.assertRaises(acp.UnknownTurn):
            other.ensure_thread({})
        self.assertEqual(sum(m == 'session/prompt' for m, _ in self.client.calls), 1)

    def test_guard_failure_before_dispatch_sends_nothing(self):
        def held():
            raise RuntimeError('workflow held')
        with self.assertRaisesRegex(RuntimeError, 'held'):
            self.conv.turn(self.params, dispatch_guard=held, timeout=2)
        self.assertFalse(any(m == 'session/prompt' for m, _ in self.client.calls))

    def test_foreign_session_messages_are_ignored(self):
        foreign = update('agent_message_chunk', content={'type': 'text', 'text': 'private'})
        foreign['params']['sessionId'] = 'another-project'
        self.client.scenario = [foreign, update('agent_message_chunk', content={'type': 'text', 'text': 'own'})]
        self.assertEqual(self.conv.turn(self.params, timeout=2)['final_text'], 'own')

    def test_unsupported_attachment_rejected_without_provider_call(self):
        with self.assertRaises(ValueError):
            self.conv.turn(dict(self.params, input=[{'type': 'localImage', 'path': 'private.png'}]), timeout=2)
        self.assertFalse(any(m == 'session/prompt' for m, _ in self.client.calls))


class ACPInvocationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(); self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.context = self.root / 'guard-context.json'
        self.context.write_text(json.dumps({'control_root': str(self.root / 'control'),
                                            'selected': {'agent': 'agy', 'model': 'gemini-3.8-flash-low'}}))
        self.acceptance = {'schema': 1, 'account_email': 'own@example.test',
            'models': ['gemini-3.8-flash-low'], 'runtime_path': sys.executable,
            'runtime_sha256': acp._digest(sys.executable), 'adapter_sha256': acp._digest(acp.__file__)}
        self.mock = patch('work_control.agy_controlled.require_adapter_ready', return_value=self.acceptance)
        self.mock.start(); self.addCleanup(self.mock.stop)

    def create(self):
        args = acp.owned_command(sys.executable, self.root / 'isolation', self.context, self.root / 'logs')
        return acp.Client(args, self.root / 'actual-project', dict(os.environ), self.root / 'logs')

    def test_isolates_discovery_and_only_enables_owned_mcp(self):
        client = self.create()
        self.assertEqual(Path(client.cwd), self.root / 'isolation/workspace')
        config = json.loads((self.root / 'isolation/gemini/config/mcp_config.json').read_text())
        self.assertEqual(list(config['mcpServers']), ['lupita_guarded'])
        self.assertEqual(config['mcpServers']['lupita_guarded']['enabledTools'], ['run_command'])
        settings = json.loads((self.root / 'isolation/gemini/antigravity-cli/settings.json').read_text())
        self.assertEqual(settings['permissions']['deny'], acp.NATIVE_DENIES)
        self.assertNotIn('--dangerously-skip-permissions', client.command)
        agent = (self.root / 'isolation/workspace/.agents/agents/lupita-controlled.md').read_text()
        self.assertIn('excludeDefaultComponents: true', agent)

    def test_mutated_settings_and_uncertified_source_fail_closed(self):
        client = self.create()
        (self.root / 'isolation/gemini/antigravity-cli/settings.json').write_text('{}')
        with self.assertRaisesRegex(ValueError, 'settings changed'):
            client._verify_contract()
        self.acceptance['adapter_sha256'] = '0' * 64
        with self.assertRaises(ValueError):
            acp.owned_command(sys.executable, self.root / 'other', self.context, self.root / 'logs')

    def test_identity_only_accepts_native_auth_receipt(self):
        client = self.create()
        client.acp_log.write_text('tool output says own@example.test')
        with self.assertRaises(acp.TransportError):
            client.verify_identity()
        client.acp_log.write_text('I1113 server_oauth.go:221] applyAuthResult: email=own@example.test, authMethod=consumer, quotaProject=\n')
        client.verify_identity()
        client.acp_log.write_text('I1113 server_oauth.go:221] applyAuthResult: email=other@example.test, authMethod=consumer, quotaProject=\n')
        with self.assertRaises(acp.TransportError):
            client.verify_identity()

    def test_injected_dangerous_flag_is_rejected_before_start(self):
        client = self.create(); client.command.append('--dangerously-skip-permissions')
        with self.assertRaisesRegex(ValueError, 'invocation options'):
            client.start()
        self.assertIsNone(client.process)

    def test_enrolled_module_loader_used_for_all_gate_calls(self):
        seen = []
        def loader(name):
            seen.append(name)
            return SimpleNamespace(require_adapter_ready=lambda *a, **kw: self.acceptance)
        with patch('work_control.agy_controlled.require_adapter_ready', side_effect=AssertionError('Wrong source loader')):
            args = acp.owned_command(sys.executable, self.root / 'isolated-other', self.context,
                                     self.root / 'logs', module_loader=loader)
            client = acp.Client(args, self.root, dict(os.environ), self.root / 'logs', module_loader=loader)
            client._verify_contract()
        self.assertEqual(seen, ['agy_controlled'] * 3)

    @unittest.skipUnless(os.name == 'nt', 'Windows runtime sharing mode')
    def test_runtime_is_locked_before_spawn_and_released_on_spawn_failure(self):
        runtime = self.root / 'fixture-runtime.exe'; runtime.write_bytes(b'synthetic-runtime-not-executed')
        replacement = self.root / 'replacement.exe'; replacement.write_bytes(b'new-runtime')
        self.acceptance.update(runtime_path=str(runtime), runtime_sha256=acp._digest(runtime))
        args = acp.owned_command(str(runtime), self.root / 'isolation', self.context, self.root / 'logs')
        client = acp.Client(args, self.root, dict(os.environ), self.root / 'logs')
        def fail_spawn(*args, **kwargs):
            with self.assertRaises(OSError):
                os.replace(replacement, runtime)
            self.assertEqual(runtime.read_bytes(), b'synthetic-runtime-not-executed')
            raise OSError('synthetic spawn failure')
        with patch.object(acp.subprocess, 'Popen', side_effect=fail_spawn):
            with self.assertRaisesRegex(OSError, 'synthetic spawn failure'):
                client.start()
        self.assertIsNone(client._runtime_lease)
        self.assertIsNone(client._job)
        os.replace(replacement, runtime)
        self.assertEqual(runtime.read_bytes(), b'new-runtime')
        client.close()


@unittest.skipUnless(os.name == 'nt', 'Windows native process containment')
class ACPProcessContainmentTests(unittest.TestCase):
    def test_runtime_lease_blocks_write_and_replace_until_close(self):
        with tempfile.TemporaryDirectory() as directory:
            runtime = Path(directory).resolve() / 'fixture.exe'; runtime.write_bytes(b'verified')
            replacement = runtime.with_name('replacement.exe'); replacement.write_bytes(b'updated')
            lease = acp._WindowsRuntimeLease(runtime)
            try:
                self.assertEqual(runtime.read_bytes(), b'verified')
                with self.assertRaises(OSError):
                    runtime.write_bytes(b'changed')
                with self.assertRaises(OSError):
                    os.replace(replacement, runtime)
                with self.assertRaises(OSError):
                    runtime.unlink()
            finally:
                lease.close()
            lease.close()
            os.replace(replacement, runtime)
            self.assertEqual(runtime.read_bytes(), b'updated')

    def test_suspended_process_runs_only_after_job_assignment(self):
        job = acp._WindowsJob(); self.addCleanup(job.close)
        process = subprocess.Popen([sys.executable, '-c', 'print("contained",flush=True)'],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            creationflags=subprocess.CREATE_NO_WINDOW | 0x4)
        self.addCleanup(lambda: process.poll() is None and process.kill())
        self.assertIsNone(process.poll())
        job.attach_and_resume(process)
        output, error = process.communicate(timeout=5)
        self.assertEqual(process.returncode, 0, error)
        self.assertEqual(output.strip(), b'contained')

    def test_close_job_stops_detached_child_after_parent_exits(self):
        with tempfile.TemporaryDirectory() as directory:
            marker = Path(directory).resolve() / 'escaped.txt'
            child = 'import time;from pathlib import Path;time.sleep(1);Path(' + repr(str(marker)) + ').write_text("escaped")'
            parent = ('import subprocess,sys;subprocess.Popen([sys.executable,"-c",' + repr(child) +
                      '],stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,'
                      'creationflags=subprocess.DETACHED_PROCESS|subprocess.CREATE_NEW_PROCESS_GROUP);print("spawned",flush=True)')
            job = acp._WindowsJob()
            process = subprocess.Popen([sys.executable, '-c', parent], stdin=subprocess.PIPE,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, creationflags=subprocess.CREATE_NO_WINDOW | 0x4)
            try:
                job.attach_and_resume(process)
                output, error = process.communicate(timeout=5)
                self.assertEqual(process.returncode, 0, error)
                self.assertEqual(output.strip(), b'spawned')
            finally:
                job.close()
                if process.poll() is None:
                    process.kill(); process.wait(timeout=3)
            time.sleep(1.2)
            self.assertFalse(marker.exists())


if __name__ == '__main__':
    unittest.main()
