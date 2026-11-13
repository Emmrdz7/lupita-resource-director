import io
import json
import os
import queue
import subprocess
import sys
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
from work_control.master_remote import RemoteControl
from work_control.config import save_json


class RemoteOwnerTests(unittest.TestCase):
    def handler(self, remote, login, token, origin=None):
        handler = object.__new__(remote.handler())
        handler.client_address = ('127.0.0.1', 234)
        handler.headers = {'Tailscale-User-Login': login, 'X-Lupita-Token': token}
        handler.path = '/api/task'
        body = json.dumps({'task': 'Inspect Master'}).encode()
        handler.rfile = io.BytesIO(body)
        handler.headers['Content-Length'] = str(len(body))
        if origin:
            handler.headers['Origin'] = origin
        handler.reply = lambda code, data, *args: (code, data)
        return handler

    def test_command_requires_owner_and_nonce_and_same_origin(self):
        with tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parents[1]) as folder:
            remote = RemoteControl(Path(folder), Path(folder), queue.Queue())
            remote.login, remote.url = 'owner@example.test', 'https://machine.example.ts.net/lupita-master/'
            self.assertEqual(self.handler(remote, 'other@example.test', remote.token).do_POST()[0], 403)
            self.assertEqual(self.handler(remote, remote.login, 'wrong').do_POST()[0], 403)
            self.assertEqual(self.handler(remote, remote.login, remote.token, 'https://evil.example').do_POST()[0], 403)
            self.assertTrue(remote.inbox.empty())
            self.assertEqual(self.handler(remote, remote.login, remote.token, 'https://machine.example.ts.net').do_POST()[0], 202)
            origin, task = remote.inbox.get()
            self.assertTrue(origin.startswith('remote:'))
            self.assertEqual(task, 'Inspect Master')
            receipt = next((Path(folder)/'runtime'/'remote-inbox').glob('*.json'))
            self.assertEqual(json.loads(receipt.read_text())['state'], 'queued')

    def test_queue_limit_prevents_unbounded_remote_requests(self):
        remote = RemoteControl(Path('.'), Path('.'), queue.Queue())
        remote.login = 'owner@example.test'
        for _ in range(4):
            remote.inbox.put(('remote', 'queued'))
        self.assertEqual(self.handler(remote, remote.login, remote.token).do_POST()[0], 429)

    def test_concurrent_state_requests_keep_valid_state_without_queueing_tasks(self):
        with tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parents[1]) as folder:
            root = Path(folder)
            remote = RemoteControl(root, root, queue.Queue())
            remote.login = 'owner@example.test'
            remote.url = 'https://fixture.example.ts.net/lupita-master/'
            remote.console = 'Existing session output'
            remote.mark(True, 'ready')
            start = threading.Barrier(12)

            def read_state(_):
                handler = self.handler(remote, remote.login, remote.token)
                handler.path = '/api/state'
                start.wait(timeout=10)
                return handler.do_GET()

            with (
                patch('work_control.master_remote.snapshot', return_value={'percent': 42}),
                patch('work_control.master_remote.render', return_value='Existing task'),
                ThreadPoolExecutor(max_workers=12) as workers,
            ):
                replies = list(workers.map(read_state, range(12)))
            self.assertTrue(all(code == 200 for code, _ in replies))
            self.assertTrue(all(body['percent'] == 42 for _, body in replies))
            self.assertTrue(all(body['result'] == 'Existing session output' for _, body in replies))
            self.assertTrue(remote.inbox.empty())
            self.assertFalse((root / 'runtime' / 'remote-inbox').exists())
            state = json.loads((root / 'runtime' / 'remote-control.json').read_text(encoding='utf-8'))
            self.assertTrue(state['sessions']['lupita']['enabled'])
            self.assertEqual(state['sessions']['lupita']['url'], remote.url)
            self.assertEqual(list((root / 'runtime').iterdir()), [root / 'runtime' / 'remote-control.json'])


class AtomicJsonPublicationTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parents[1])
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.destination = self.root / 'state.json'
        self.destination.write_text('{"previous": true}\n', encoding='utf-8')

    def assert_no_temporary_files(self):
        self.assertEqual(list(self.root.iterdir()), [self.destination])

    @staticmethod
    def windows_error(code):
        error = PermissionError(13, 'synthetic Windows file contention')
        error.winerror = code
        return error

    def test_simultaneous_writers_publish_complete_documents_from_distinct_temporaries(self):
        before_publish = threading.Barrier(8)
        names = []
        names_lock = threading.Lock()
        original_dump = json.dump
        documents = [{'writer': number, 'text': ('ñ-%d-' % number) * 4000} for number in range(8)]

        def write_document(document, handle, *args, **kwargs):
            result = original_dump(document, handle, *args, **kwargs)
            with names_lock:
                names.append(Path(handle.name))
            before_publish.wait(timeout=10)
            return result

        with (
            patch('work_control.config.json.dump', side_effect=write_document),
            ThreadPoolExecutor(max_workers=8) as workers,
        ):
            list(workers.map(lambda document: save_json(self.destination, document), documents))
        self.assertEqual(len(names), 8)
        self.assertEqual(len(set(names)), 8)
        self.assertTrue(all(path.parent == self.destination.parent for path in names))
        self.assertIn(json.loads(self.destination.read_text(encoding='utf-8')), documents)
        self.assert_no_temporary_files()

    def test_serialization_error_preserves_previous_document_and_removes_own_temporary(self):
        previous = self.destination.read_bytes()
        with self.assertRaises(TypeError):
            save_json(self.destination, {'cannot_serialize': object()})
        self.assertEqual(self.destination.read_bytes(), previous)
        self.assert_no_temporary_files()

    def test_transient_windows_sharing_errors_recover_without_rewriting_destination_early(self):
        for code in (32, 33):
            with self.subTest(winerror=code):
                previous = self.destination.read_bytes()
                original_replace = Path.replace
                attempts = []

                def publish(temporary, destination):
                    attempts.append(temporary)
                    if len(attempts) < 3:
                        self.assertEqual(self.destination.read_bytes(), previous)
                        raise self.windows_error(code)
                    return original_replace(temporary, destination)

                with (
                    patch.object(Path, 'replace', autospec=True, side_effect=publish),
                    patch('work_control.config.time.sleep') as sleep,
                ):
                    save_json(self.destination, {'recovered': code})
                self.assertEqual(len(attempts), 3)
                self.assertEqual(sleep.call_count, 2)
                self.assertEqual(json.loads(self.destination.read_text()), {'recovered': code})
                self.assert_no_temporary_files()

    def test_persistent_windows_sharing_errors_are_bounded_and_preserve_destination(self):
        for code in (32, 33):
            with self.subTest(winerror=code):
                previous = self.destination.read_bytes()
                with (
                    patch.object(Path, 'replace', side_effect=self.windows_error(code)) as publish,
                    patch('work_control.config.time.sleep') as sleep,
                ):
                    with self.assertRaises(PermissionError) as raised:
                        save_json(self.destination, {'not_published': True})
                self.assertEqual(raised.exception.winerror, code)
                self.assertEqual(publish.call_count, 5)
                self.assertEqual(sleep.call_count, 4)
                self.assertLessEqual(sum(call.args[0] for call in sleep.call_args_list), 0.151)
                self.assertEqual(self.destination.read_bytes(), previous)
                self.assert_no_temporary_files()

    def test_access_denied_is_not_retried_or_suppressed(self):
        previous = self.destination.read_bytes()
        with (
            patch.object(Path, 'replace', side_effect=self.windows_error(5)) as publish,
            patch('work_control.config.time.sleep') as sleep,
        ):
            with self.assertRaises(PermissionError) as raised:
                save_json(self.destination, {'not_published': True})
        self.assertEqual(raised.exception.winerror, 5)
        publish.assert_called_once()
        sleep.assert_not_called()
        self.assertEqual(self.destination.read_bytes(), previous)
        self.assert_no_temporary_files()


class RemoteStartupStatusTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parents[1])
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.remote = RemoteControl(self.root, self.root, queue.Queue())
        self.path = self.root / 'runtime' / 'remote-control.json'

    def state(self):
        return json.loads(self.path.read_text(encoding='utf-8'))['sessions']['lupita']

    def previous_ready(self):
        self.remote.url = 'https://fixture.example.ts.net/lupita-master/'
        self.remote.mark(True, 'ready')
        observed = self.state()['last_verified_at']
        self.remote.url = ''
        return observed

    def test_permission_failure_is_unverified_and_keeps_previous_url_as_history(self):
        observed = self.previous_ready()
        with (
            patch('work_control.master_remote.subprocess.run', side_effect=PermissionError('Access is denied')) as run,
            patch('work_control.master_remote.ThreadingHTTPServer') as server,
        ):
            self.assertEqual(self.remote.start(), '')
        row = self.state()
        self.assertFalse(row['enabled'])
        self.assertEqual(row['connection_status'], 'NO VERIFICABLE / PERMISO')
        self.assertEqual(row['reason_code'], 'permission_denied')
        self.assertEqual(row['url'], 'https://fixture.example.ts.net/lupita-master/')
        self.assertEqual(row['url_verification'], 'historical_only')
        self.assertEqual(row['last_verified_at'], observed)
        self.assertEqual(self.remote.url, '')
        run.assert_called_once()
        server.assert_not_called()
        self.assertTrue(self.remote.inbox.empty())

    def test_cli_permission_error_is_classified_without_exposing_raw_stderr(self):
        failure = subprocess.CalledProcessError(5, ['tailscale', 'status', '--json'],
                                              stderr='Access is denied: private-detail')
        with patch('work_control.master_remote.subprocess.run', side_effect=failure):
            self.remote.start()
        row = self.state()
        self.assertEqual(row['reason_code'], 'permission_denied')
        self.assertEqual(row['url_verification'], 'not_verified')
        self.assertNotIn('private-detail', json.dumps(row))

    def test_unreachable_daemon_does_not_claim_service_is_stopped(self):
        failure = subprocess.CalledProcessError(1, ['tailscale', 'status', '--json'],
                                              stderr='failed to connect to local tailscaled process')
        with patch('work_control.master_remote.subprocess.run', side_effect=failure):
            self.remote.start()
        self.assertEqual(self.state()['connection_status'], 'NO VERIFICABLE / SONDA')
        self.assertEqual(self.state()['reason_code'], 'probe_failed')

    def test_observed_non_running_backend_remains_distinct_from_probe_failure(self):
        with patch('work_control.master_remote.subprocess.run', return_value=subprocess.CompletedProcess(
                ['tailscale'], 0, json.dumps({'BackendState': 'NoState'}), '')) as run:
            self.remote.start()
        row = self.state()
        self.assertEqual(row['reason_code'], 'tailscale_not_running')
        self.assertEqual(row['connection_status'], 'TAILSCALE NO CONECTADO')
        run.assert_called_once()

    def test_transient_timeout_preserves_historical_url_across_multiple_failures(self):
        observed = self.previous_ready()
        with patch('work_control.master_remote.subprocess.run', side_effect=subprocess.TimeoutExpired('tailscale', 6)):
            self.remote.start()
            self.remote.start()
        row = self.state()
        self.assertEqual(row['reason_code'], 'probe_timeout')
        self.assertEqual(row['last_verified_at'], observed)
        self.assertEqual(row['last_verified_url'], 'https://fixture.example.ts.net/lupita-master/')
        self.assertFalse(row['enabled'])

    def test_failed_serve_does_not_publish_candidate_url_as_verified(self):
        status = {'BackendState': 'Running', 'Self': {'DNSName': 'new.example.ts.net.', 'UserID': 7},
                  'User': {'7': {'LoginName': 'owner@example.test'}}}
        with (
            patch('work_control.master_remote.subprocess.run', side_effect=[
                subprocess.CompletedProcess(['tailscale'], 0, json.dumps(status), ''),
                subprocess.CompletedProcess(['tailscale'], 1, '', 'Access is denied'),
            ]) as run,
            patch('work_control.master_remote.ThreadingHTTPServer') as server,
            patch('work_control.master_remote.threading.Thread'),
        ):
            self.remote.start()
        row = self.state()
        self.assertEqual(run.call_count, 2)
        self.assertEqual(row['reason_code'], 'permission_denied')
        self.assertEqual(row['url'], '')
        self.assertEqual(row['last_verified_url'], '')
        self.assertEqual(self.remote.url, '')
        server.return_value.shutdown.assert_called_once()
        server.return_value.server_close.assert_called_once()


class RemoteClientRecoveryTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parents[1])
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.remote = RemoteControl(self.root, self.root, queue.Queue())
        self.config = self.root / 'config' / 'launch.json'
        self.config.parent.mkdir()
        self.configure(True)
        self.program_files = self.root / 'Program Files'
        self.client = self.program_files / 'Tailscale' / 'tailscale-ipn.exe'
        self.client.parent.mkdir(parents=True)
        self.client.write_bytes(b'fixture never executed')
        self.no_state = {'BackendState': 'NoState', 'HaveNodeKey': True}
        self.running = {'BackendState': 'Running', 'HaveNodeKey': True,
                        'Self': {'DNSName': 'fixture.example.ts.net.', 'UserID': 7},
                        'User': {'7': {'LoginName': 'owner@example.test'}}}
        self.windows = patch('work_control.master_remote._IS_WINDOWS', True)
        self.environment = patch.dict(os.environ, {'ProgramFiles': str(self.program_files)})
        self.windows.start()
        self.environment.start()
        self.addCleanup(self.windows.stop)
        self.addCleanup(self.environment.stop)

    def configure(self, value):
        self.config.write_text(json.dumps({'master_remote_start_client': value}), encoding='utf-8')

    def reply(self, status):
        return subprocess.CompletedProcess(['tailscale'], 0, json.dumps(status), '')

    def test_opt_in_starts_only_official_client_hidden_then_starts_one_server(self):
        with (
            patch('work_control.master_remote.subprocess.run', side_effect=[
                self.reply(self.no_state), self.reply(self.running), self.reply({})]) as run,
            patch('work_control.master_remote.subprocess.Popen') as popen,
            patch('work_control.master_remote.ThreadingHTTPServer') as server,
            patch('work_control.master_remote.threading.Thread'),
        ):
            self.assertEqual(self.remote.start(), 'https://fixture.example.ts.net/lupita-master/')
            self.assertEqual(self.remote.start(), self.remote.url)
        popen.assert_called_once()
        self.assertEqual(popen.call_args.args[0], [str(self.client)])
        options = popen.call_args.kwargs
        self.assertEqual(options['startupinfo'].wShowWindow, subprocess.SW_HIDE)
        self.assertTrue(options['startupinfo'].dwFlags & subprocess.STARTF_USESHOWWINDOW)
        self.assertTrue(options['creationflags'] & subprocess.CREATE_NO_WINDOW)
        self.assertEqual(options['stdout'], subprocess.DEVNULL)
        self.assertEqual(options['stderr'], subprocess.DEVNULL)
        self.assertNotIn('shell', options)
        self.assertEqual([call.args[0][1] for call in run.call_args_list], ['status', 'status', 'serve'])
        self.assertLessEqual(run.call_args_list[1].kwargs['timeout'], 8)
        server.assert_called_once()
        self.assertTrue(self.remote.inbox.empty())
        self.assertEqual(self.remote.client_recovery,
                         {'attempted': True, 'status': 'client_started', 'backend_running': True})

    def test_absent_false_or_non_boolean_opt_in_never_starts_client(self):
        for configured in (None, False, 'true', 1):
            with self.subTest(configured=configured):
                if configured is None:
                    self.config.unlink(missing_ok=True)
                else:
                    self.configure(configured)
                with (
                    patch('work_control.master_remote.subprocess.run', return_value=self.reply(self.no_state)) as run,
                    patch('work_control.master_remote.subprocess.Popen') as popen,
                ):
                    self.assertEqual(self.remote.start(), '')
                run.assert_called_once()
                popen.assert_not_called()

    def test_non_windows_missing_key_and_other_backend_states_do_not_start_client(self):
        for windows, status in (
            (False, self.no_state), (True, {'BackendState': 'NoState'}),
            (True, {'BackendState': 'NoState', 'HaveNodeKey': 'true'}),
            (True, {'BackendState': 'NeedsLogin', 'HaveNodeKey': True}),
            (True, {'BackendState': 'Stopped', 'HaveNodeKey': True}),
        ):
            with (
                self.subTest(windows=windows, status=status),
                patch('work_control.master_remote._IS_WINDOWS', windows),
                patch('work_control.master_remote.subprocess.run', return_value=self.reply(status)) as run,
                patch('work_control.master_remote.subprocess.Popen') as popen,
            ):
                self.assertEqual(self.remote.start(), '')
                run.assert_called_once()
                popen.assert_not_called()

    def test_permission_failure_never_launches_client_or_claims_disconnected(self):
        with (
            patch('work_control.master_remote.subprocess.run', side_effect=PermissionError('Access is denied')),
            patch('work_control.master_remote.subprocess.Popen') as popen,
        ):
            self.remote.start()
        popen.assert_not_called()
        saved = json.loads((self.root / 'runtime' / 'remote-control.json').read_text())
        self.assertEqual(saved['sessions']['lupita']['reason_code'], 'permission_denied')

    def test_missing_installed_client_does_not_use_path_or_authentication_fallback(self):
        self.client.unlink()
        with (
            patch('work_control.master_remote.subprocess.run', return_value=self.reply(self.no_state)) as run,
            patch('work_control.master_remote.subprocess.Popen') as popen,
        ):
            self.assertEqual(self.remote.start(), '')
        popen.assert_not_called()
        run.assert_called_once()

    def test_poll_has_eight_second_deadline_and_preserves_historical_endpoint(self):
        self.remote.url = 'https://old.example.ts.net/lupita-master/'
        self.remote.mark(True, 'ready')
        self.remote.url = ''
        with (
            patch('work_control.master_remote.subprocess.run', return_value=self.reply(self.no_state)) as run,
            patch('work_control.master_remote.subprocess.Popen') as popen,
            patch('work_control.master_remote.time.monotonic', side_effect=[0, 7.75, 8.1]),
            patch('work_control.master_remote.time.sleep') as sleep,
            patch('work_control.master_remote.ThreadingHTTPServer') as server,
        ):
            self.assertEqual(self.remote.start(), '')
        popen.assert_called_once()
        self.assertEqual(run.call_count, 2)
        self.assertEqual(run.call_args.kwargs['timeout'], 0.25)
        sleep.assert_not_called()
        server.assert_not_called()
        saved = json.loads((self.root / 'runtime' / 'remote-control.json').read_text())['sessions']['lupita']
        self.assertFalse(saved['enabled'])
        self.assertEqual(saved['url_verification'], 'historical_only')
        self.assertEqual(saved['url'], 'https://old.example.ts.net/lupita-master/')
        self.assertFalse(saved['client_recovery']['backend_running'])

    def test_repeated_start_does_not_duplicate_still_running_client(self):
        with (
            patch('work_control.master_remote.subprocess.run', return_value=self.reply(self.no_state)) as run,
            patch('work_control.master_remote.subprocess.Popen') as popen,
            patch('work_control.master_remote.time.monotonic', side_effect=[0, 9, 10, 19]),
        ):
            popen.return_value.poll.return_value = None
            self.assertEqual(self.remote.start(), '')
            self.assertEqual(self.remote.start(), '')
        self.assertEqual(run.call_count, 2)
        popen.assert_called_once()
        self.assertEqual(self.remote.client_recovery['status'], 'existing_client_process')

    def test_poll_attempt_count_is_bounded_even_without_clock_progress(self):
        with (
            patch('work_control.master_remote.subprocess.run', return_value=self.reply(self.no_state)) as run,
            patch('work_control.master_remote.subprocess.Popen') as popen,
            patch('work_control.master_remote.time.monotonic', return_value=0),
            patch('work_control.master_remote.time.sleep') as sleep,
        ):
            self.assertEqual(self.remote.start(), '')
        popen.assert_called_once()
        self.assertEqual(run.call_count, 13)
        self.assertEqual(sleep.call_count, 12)
        self.assertTrue(all(call.args[0][1:] == ['status', '--json'] for call in run.call_args_list))

    def test_close_releases_server_without_terminating_official_client(self):
        server, client = Mock(), Mock()
        self.remote.server, self.remote.client_process = server, client
        self.remote.close()
        self.assertIsNone(self.remote.server)
        server.shutdown.assert_called_once()
        server.server_close.assert_called_once()
        client.terminate.assert_not_called()
        client.kill.assert_not_called()

    def test_closing_prevents_inflight_and_late_heartbeats_from_reenabling_remote(self):
        self.remote.url = 'https://fixture.example.ts.net/lupita-master/'
        self.remote.mark(True, 'ready')
        server = Mock()
        # Simulate an already-authenticated GET reaching its heartbeat while
        # shutdown waits for HTTP threads, then another finishing after close.
        server.shutdown.side_effect = lambda: self.remote.mark(True, 'ready')
        self.remote.server = server
        self.remote.close()
        closed = json.loads((self.root / 'runtime' / 'remote-control.json').read_text())
        self.assertFalse(closed['sessions']['lupita']['enabled'])
        self.remote.mark(True, 'ready')
        after = json.loads((self.root / 'runtime' / 'remote-control.json').read_text())
        self.assertEqual(after, closed)
        self.assertEqual(after['sessions']['lupita']['connection_status'], 'Master cerrada')
        self.assertEqual(after['sessions']['lupita']['last_verified_url'], self.remote.url)
        self.assertIsNone(self.remote.server)
        server.shutdown.assert_called_once()
