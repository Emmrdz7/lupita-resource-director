from __future__ import annotations
import importlib
import importlib.util
import json
from datetime import datetime, timezone, timedelta
from pathlib import Path
import sys
import tempfile
import unittest
import uuid
from unittest.mock import patch, MagicMock

REPO = Path(__file__).resolve().parents[1]
KIT = REPO / 'templates' / 'project-cli-kit'


def package():
    name = 'memory_kit_' + uuid.uuid4().hex
    source = KIT / 'src' / 'work_control'
    spec = importlib.util.spec_from_file_location(name, source / '__init__.py', submodule_search_locations=[str(source)])
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return name


def footer():
    spec = importlib.util.spec_from_file_location('memory_footer_' + uuid.uuid4().hex, KIT / 'statusline/private_memory_status.py')
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class ProjectMemoryIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.pkg = package()
        self.bridge_mod = importlib.import_module(self.pkg + '.obsidian_bridge')
        self.memory = importlib.import_module(self.pkg + '.memory')
        self.config = importlib.import_module(self.pkg + '.config')
        self.binding = importlib.import_module(self.pkg + '.project_binding')

    def test_cold_ordinary_read_uses_bounded_startup_allowance(self):
        bridge = self.bridge_mod.WorkMemoryBridge(Path.cwd(), {})
        with patch.object(bridge, '_project', return_value='rpminc'), patch.object(bridge, '_cache') as cache, patch.object(bridge, 'refresh_read', return_value={'available': True, 'context': 'scoped'}) as refresh:
            cache.return_value.get.return_value = None
            self.assertTrue(bridge.retrieve('rpminc', wait_for_refresh=True)['available'])
            refresh.assert_called_once_with('rpminc', query='', max_chars=1400, background=True)
            cache.return_value.schedule.assert_not_called()

    def test_meeting_read_remains_nonblocking(self):
        bridge = self.bridge_mod.WorkMemoryBridge(Path.cwd(), {})
        with patch.object(bridge, '_project', return_value='rpminc'), patch.object(bridge, '_cache') as cache, patch.object(bridge, 'refresh_read') as refresh:
            cache.return_value.get.return_value = None
            cache.return_value.schedule.return_value = True
            self.assertFalse(bridge.retrieve('rpminc')['available'])
            refresh.assert_not_called()
            cache.return_value.schedule.assert_called_once()

    def test_task_query_is_bounded_and_context_reaches_packet(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            bridge = MagicMock()
            bridge._project.return_value = 'rpminc'
            bridge.retrieve.return_value = {'available': True, 'category': 'ready', 'context': 'Exact project evidence'}
            with patch.object(self.memory, 'normalize_project', return_value='rpminc'), patch.object(self.memory, 'load_limits', return_value={}), patch.object(self.memory, 'ensure_memory', return_value=root), patch.object(self.bridge_mod, 'default_bridge', return_value=bridge), patch.object(self.binding, 'load_binding', return_value={'root': str(root)}):
                result = self.memory.build_context('rpminc', mode='build', query='technical task ' * 100)
                self.assertIn('Exact project evidence', result['context'])
                self.assertLessEqual(len(bridge.retrieve.call_args.kwargs['query']), 240)
                self.assertTrue(bridge.retrieve.call_args.kwargs['wait_for_refresh'])
                self.memory.build_context('rpminc', mode='meeting', query='live question')
                self.assertFalse(bridge.retrieve.call_args.kwargs['wait_for_refresh'])

    def test_station_local_memory_namespace_is_preserved(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder).resolve()
            work = root / 'workspace'
            mem = root / 'memory/station'
            work.mkdir(); mem.mkdir(parents=True)
            desc = {'id': 'station', 'root': str(work), 'control_root_ref': str(root), 'integration_contract': {'memory_namespace': 'ultron-station', 'local_memory_namespace': 'station'}}
            data = {'station': {'root': str(work), 'memory': str(mem), 'enabled': True}}
            with patch.object(self.config, 'project_descriptor', return_value=desc), patch.object(self.config, 'projects_path', return_value=root / 'projects.json'), patch.object(self.config, 'load_json', return_value=data):
                self.assertEqual(self.config.load_projects(), data)
                desc['integration_contract']['local_memory_namespace'] = '../personal'
                with self.assertRaises(self.config.ConfigError):
                    self.config.load_projects()

    def fixture_footer(self, folder):
        root = Path(folder).resolve()
        scope = root / 'projects/station'
        (scope / 'config').mkdir(parents=True)
        cfg = {'enabled': True, 'projects': {'station': 'ultron-station'}, 'python': 'python', 'server': 'server', 'vault': str(root / 'vault'), 'timeout_seconds': 2.7, 'context_chars': 1400}
        desc = {'id': 'station', 'control_root_ref': str(root), 'config_dir': str(scope / 'config'), 'integration_contract': {'memory_namespace': 'ultron-station'}}
        (scope / 'config/obsidian-bridge.json').write_text(json.dumps(cfg))
        (scope / 'project-descriptor.json').write_text(json.dumps(desc))
        module = footer()
        path = root / 'runtime/memory-read-health/ultron-station.json'
        path.parent.mkdir(parents=True)
        health = {'schema': 1, 'project': 'ultron-station', 'settings_hash': module._signature(cfg), 'category': 'ready', 'last_success_at': datetime.now(timezone.utc).isoformat()}
        path.write_text(json.dumps(health))
        return scope, module, path, health, cfg

    def test_footer_reads_shared_receipt_and_matches_signature(self):
        with tempfile.TemporaryDirectory() as folder:
            scope, module, path, health, cfg = self.fixture_footer(folder)
            cache = importlib.import_module(self.pkg + '.memory_read_cache')
            self.assertEqual(module._signature(cfg), cache.settings_hash(cfg))
            self.assertIn('CONECTADO', module.obsidian_text(scope, 'station'))
            health['last_success_at'] = (datetime.now(timezone.utc) - timedelta(days=1)).isoformat()
            path.write_text(json.dumps(health))
            self.assertIn('CACHE ANTIGUA', module.obsidian_text(scope, 'station'))

    def test_footer_refuses_other_namespace_and_changed_configuration(self):
        with tempfile.TemporaryDirectory() as folder:
            scope, module, path, health, cfg = self.fixture_footer(folder)
            health['project'] = 'rpminc'
            path.write_text(json.dumps(health))
            self.assertIn('lectura pendiente', module.obsidian_text(scope, 'station'))
            health['project'] = 'ultron-station'; health['settings_hash'] = 'bad'
            path.write_text(json.dumps(health))
            self.assertIn('lectura pendiente', module.obsidian_text(scope, 'station'))
            self.assertIn('SIN RUTA', module.obsidian_text(scope, 'personal'))

    def test_execution_receipt_is_metadata_only_and_uses_own_result(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder).resolve()
            result_dir = root / 'results/rpminc/packet-1'
            result_dir.mkdir(parents=True)
            (result_dir / 'result.json').write_text(json.dumps({'packet_id': 'packet-1', 'state': 'FAILED', 'exit_code': 3, 'final_text': 'SECRET task body never copied'}))
            bridge = MagicMock(root=root, settings={})
            bridge.enqueue.return_value = {'queued': True, 'category': 'queued'}
            bridge.schedule_delivery.return_value = {'scheduled': True}
            with patch.object(self.memory, 'normalize_project', return_value='rpminc'), patch.object(self.bridge_mod, 'default_bridge', return_value=bridge):
                result = self.memory.record_execution_memory('rpminc', packet_id='packet-1', state='FAILED', exit_code=3, result_dir=str(result_dir), verification_status='failed')
                self.assertTrue(result['queued'])
                payload = bridge.enqueue.call_args.args[2]
                self.assertNotIn('SECRET', str(payload))
                self.assertIn('not acceptance', payload['knowledge'])
                self.assertEqual(payload['topic'], 'CLI latest execution')
                bridge.enqueue.reset_mock()
                result = self.memory.record_execution_memory('rpminc', packet_id='packet-2', state='FAILED', exit_code=3, result_dir=str(result_dir), verification_status='failed')
                self.assertFalse(result['queued'])
                bridge.enqueue.assert_not_called()

    def test_scope_mismatch_cannot_enter_context(self):
        transport = MagicMock()
        transport.call.return_value = [{'ok': True, 'data': {'project': 'personal', 'content': 'PRIVATE OTHER PROJECT', 'revision': 'a' * 64}}]
        bridge = self.bridge_mod.WorkMemoryBridge(Path.cwd(), {}, transport=transport)
        with patch.object(bridge, '_project', return_value='rpminc'):
            result = bridge._retrieve_remote('rpminc', query='current task')
        self.assertFalse(result['available'])
        self.assertEqual(result['context'], '')

    def test_targeted_delivery_does_not_replay_an_older_summary(self):
        import sqlite3
        with tempfile.TemporaryDirectory() as folder:
            transport = MagicMock()
            transport.deliver.return_value = {'phase': 'delivered', 'base_revision': 'a' * 64}
            bridge = self.bridge_mod.WorkMemoryBridge(Path(folder), {'vault': str(Path(folder) / 'vault')}, transport=transport)
            with patch.object(bridge, '_project', return_value='rpminc'), patch.object(bridge, '_cache'):
                for event, topic in [('old-event', 'CLI older pending'), ('new-check', 'CLI integration validation')]:
                    queued = bridge.enqueue('rpminc', 'knowledge', {'topic': topic, 'knowledge': 'Bounded integration observation.'}, event_id=event, approved=True)
                    self.assertTrue(queued['queued'])
                result = bridge.flush('rpminc', new_only=True, background=True, event_id='new-check')
                self.assertEqual(result['sent'], 1)
                transport.deliver.assert_called_once()
                self.assertEqual(transport.deliver.call_args.args[0]['arguments']['topic'], 'CLI integration validation')
                connection = sqlite3.connect(bridge.database)
                try:
                    self.assertEqual(connection.execute('SELECT phase,attempts FROM events WHERE event_id=?', ('old-event',)).fetchone(), ('pending', 0))
                finally:
                    connection.close()

    def test_completion_burst_gets_full_deadline_each_without_uncertain_replay(self):
        import sqlite3
        worker = importlib.import_module(self.pkg + '.memory_cache_worker')
        with tempfile.TemporaryDirectory() as folder:
            transport = MagicMock()
            transport.deliver.return_value = {'phase': 'delivered', 'base_revision': 'a' * 64}
            bridge = self.bridge_mod.WorkMemoryBridge(Path(folder), {'vault': str(Path(folder) / 'vault')}, transport=transport)
            with patch.object(bridge, '_project', return_value='rpminc'), patch.object(bridge, '_cache'):
                for event in ('uncertain-old', 'checkpoint-new', 'handoff-new', 'execution-new'):
                    self.assertTrue(bridge.enqueue('rpminc', 'knowledge', {'topic': event, 'knowledge': 'Bounded runtime observation.'}, event_id=event, approved=True)['queued'])
                connection = sqlite3.connect(bridge.database)
                connection.execute("UPDATE events SET attempts=1,error_category='memory_unavailable' WHERE event_id='uncertain-old'")
                connection.commit(); connection.close()
                cache = MagicMock()
                cache.delivery_lease.return_value = True
                self.assertEqual(worker.deliver_pending(bridge, cache, {'project': 'rpminc', 'token': 'lease', 'event_id': 'execution-new'}), 0)
                self.assertEqual(transport.deliver.call_count, 3)
                for call in transport.deliver.call_args_list:
                    self.assertGreater(call.args[1], 5.5)
                    self.assertLessEqual(call.args[1], 6.0)
                self.assertEqual(transport.deliver.call_args_list[0].args[0]['arguments']['topic'], 'execution-new')
                cache.delivery_lease.assert_called_with('rpminc', 'lease', release=True)
                connection = sqlite3.connect(bridge.database)
                try:
                    self.assertEqual(connection.execute("SELECT phase,attempts FROM events WHERE event_id='uncertain-old'").fetchone(), ('pending', 1))
                    self.assertEqual(connection.execute("SELECT count(*) FROM events WHERE phase='delivered'").fetchone()[0], 3)
                finally:
                    connection.close()

    def test_schedule_targets_only_own_new_unattempted_event(self):
        with tempfile.TemporaryDirectory() as folder:
            bridge = self.bridge_mod.WorkMemoryBridge(Path(folder), {'vault': str(Path(folder) / 'vault')})
            with patch.object(bridge, '_project', return_value='rpminc'), patch.object(bridge, '_cache') as cache:
                bridge.enqueue('rpminc', 'knowledge', {'topic': 'CLI checkpoint', 'knowledge': 'A real recorded local change.'}, event_id='own-new', approved=True)
                cache.return_value.schedule.return_value = True
                self.assertFalse(bridge.schedule_delivery('rpminc', event_id='different-event')['scheduled'])
                cache.return_value.schedule.assert_not_called()
                self.assertTrue(bridge.schedule_delivery('rpminc', event_id='own-new')['scheduled'])
                cache.return_value.schedule.assert_called_once_with('rpminc', '', 1400, operation='delivery', event_id='own-new')


if __name__ == '__main__':
    unittest.main()
