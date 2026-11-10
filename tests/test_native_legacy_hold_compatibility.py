"""New same-account work preserves uncertain legacy IDs and existing switch holds."""
import importlib
import json
from pathlib import Path
import sys
import tempfile
import unittest

SOURCE = Path(__file__).resolve().parents[1] / 'src/bridges/web_chat'
sys.path.insert(0, str(SOURCE))
broker = importlib.import_module('web_chat_bridge')


class LegacyHoldCompatibilityTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.calls = []
        def worker(request, config):
            self.calls.append(request['id'])
            return {'status': 'blocked', 'answer': '', 'reason': 'Synthetic fixture; no browser call'}
        self.bridge = broker.Bridge(Path(self.temp.name) / 'runtime', {
            'allowed_projects': ['personal'], 'transport': 'chrome-devtools-mcp',
            'binding': {'browser_family': 'chrome', 'profile_name': 'Fixture', 'extension_instance_id': 'fixture'},
            'advisors': {'chatgpt-personal': {'provider': 'chatgpt', 'enabled': True,
                'workspace_kind': 'personal', 'workspace_name': 'Cuenta personal',
                'resource_group': 'chatgpt-personal', 'expected_email': 'fixture@example.invalid',
                'account_menus': ['Fixture'], 'identity_controls': []}}}, worker=worker)

    def enqueue(self):
        return self.bridge.submit('personal', 'chatgpt', 'New synthetic scoped request', advisor='chatgpt-personal')['id']

    def mark_unknown(self, identity, *, different_account=False):
        with self.bridge.db() as db:
            row = db.execute('SELECT request FROM jobs WHERE id=?', (identity,)).fetchone()
            request = json.loads(row['request'])
            if different_account:
                request['target']['workspace_kind'] = 'enterprise'
                request['target']['workspace_name'] = 'Unresolved old workspace'
            db.execute("UPDATE jobs SET status='unknown_effect',request=?,payload_hash=?,result=? WHERE id=?",
                (json.dumps(request), broker.digest(request), json.dumps({'status': 'unknown_effect', 'answer': ''}), identity))

    def row(self, identity):
        with self.bridge.db() as db:
            return tuple(db.execute('SELECT * FROM jobs WHERE id=?', (identity,)).fetchone())

    def test_new_uuid_same_account_can_run_without_replaying_or_reclassifying_old_unknown(self):
        old = self.enqueue();self.mark_unknown(old);before = self.row(old)
        self.assertEqual('unknown_effect', self.bridge.run(old)['status'])
        self.assertFalse(self.calls)
        new = self.enqueue();self.bridge.run(new)
        self.assertEqual([new], self.calls)
        self.assertEqual(before, self.row(old))

    def test_unresolved_other_account_hold_is_not_bypassed_by_native_transport(self):
        old = self.enqueue();self.mark_unknown(old, different_account=True);before = self.row(old)
        new = self.enqueue()
        with self.assertRaisesRegex(broker.BridgeError, 'workspace_busy'):
            self.bridge.run(new)
        self.assertFalse(self.calls)
        self.assertEqual(before, self.row(old))


if __name__ == '__main__':
    unittest.main()
