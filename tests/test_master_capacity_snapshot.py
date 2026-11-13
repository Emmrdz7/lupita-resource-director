from pathlib import Path
import hashlib
import json
import os
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
from work_control.config import ConfigError, load_routing


class CapacitySnapshotTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parents[1])
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.runtime = self.root/'runtime'
        self.source = self.root/'shared'
        for path in (self.runtime, self.source):
            (path/'config').mkdir(parents=True)
        self.live = {'profiles': {'new-shared-profile': {'enabled': True}}, 'modes': {}}
        (self.source/'config'/'routing.json').write_text(json.dumps(self.live), encoding='utf-8')
        env = patch.dict(os.environ, {'AI_CONTROL_ROOT': str(self.runtime),
            'AI_CONTROL_CONFIG_SOURCE_ROOT': str(self.source)}, clear=True)
        env.start()
        self.addCleanup(env.stop)

    def snapshot(self):
        data = {'profiles': {'old-held-profile': {'enabled': False}}, 'modes': {}}
        digest = hashlib.sha256(json.dumps(data, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
        data['_master_capacity_snapshot'] = {'schema': 1, 'snapshot_sha256': digest}
        (self.runtime/'config'/'routing.json').write_text(json.dumps(data), encoding='utf-8')
        return data

    def test_new_code_uses_current_shared_catalog_not_compatibility_snapshot(self):
        self.snapshot()
        self.assertEqual(load_routing(), self.live)

    def test_user_edits_to_owned_snapshot_are_not_silently_discarded(self):
        data = self.snapshot()
        data['profiles']['old-held-profile']['enabled'] = True
        (self.runtime/'config'/'routing.json').write_text(json.dumps(data), encoding='utf-8')
        with self.assertRaisesRegex(ConfigError, 'snapshot changed'):
            load_routing()

    def test_ordinary_private_routing_is_unchanged(self):
        custom = {'profiles': {'owner-route': {}}, 'modes': {}}
        (self.runtime/'config'/'routing.json').write_text(json.dumps(custom), encoding='utf-8')
        self.assertEqual(load_routing(), custom)
