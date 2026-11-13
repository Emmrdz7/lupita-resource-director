from __future__ import annotations
import importlib.util
import json
import os
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import Mock, patch

SOURCE = Path(__file__).resolve().parents[1]/'templates/project-cli-kit/statusline/footer_cache_refresh.py'
spec = importlib.util.spec_from_file_location('tested_footer_cache_refresh', SOURCE)
refresh = importlib.util.module_from_spec(spec)
spec.loader.exec_module(refresh)


class FooterRefreshTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()

    def accounts(self):
        path = self.root/'config/codex-accounts.json'
        path.parent.mkdir()
        path.write_text(json.dumps({'accounts': {'personal': {'enabled': True},
            'enterprise': {'enabled': False}, 'enterprise_standard': {'enabled': False}}}))

    def test_redraw_only_spawns_once_and_never_collects_inline(self):
        spawn = Mock()
        with patch.dict(os.environ, {}, clear=True), patch.object(refresh, 'refresh', side_effect=AssertionError):
            self.assertTrue(refresh.schedule(self.root, spawn=spawn))
            self.assertFalse(refresh.schedule(self.root, spawn=spawn))
        spawn.assert_called_once()
        self.assertEqual('--claimed', spawn.call_args.args[0][-2])
        self.assertEqual(refresh.subprocess.DEVNULL, spawn.call_args.kwargs['stdout'])

    def test_disabled_refresh_does_not_spawn_or_create_runtime(self):
        spawn = Mock()
        with patch.dict(os.environ, {'AI_CONTROL_DISABLE_RESOURCE_REFRESH': '1'}):
            self.assertFalse(refresh.schedule(self.root, spawn=spawn))
        spawn.assert_not_called()
        self.assertFalse((self.root/'runtime').exists())

    def test_stale_or_failed_worker_lock_can_recover_without_flood(self):
        runtime = self.root/'runtime';runtime.mkdir()
        lock = runtime/'resource-windows-refresh.lock';lock.touch()
        stale = time.time()-1000;os.utime(lock,(stale,stale))
        spawn = Mock(side_effect=OSError('launch failed'))
        with patch.dict(os.environ, {}, clear=True):
            self.assertFalse(refresh.schedule(self.root, spawn=spawn))
            self.assertFalse(lock.exists())
            # NTFS timestamps can round ahead of time.time() on CI. Exercise
            # the actual cooldown interval using the persisted attempt clock.
            attempted = (runtime/'resource-windows-refresh.attempt').stat().st_mtime
            self.assertFalse(refresh.schedule(self.root, now=attempted + 1, spawn=spawn))
        spawn.assert_called_once()

    def test_disabled_accounts_never_queried_and_failed_quota_preserves_observation(self):
        self.accounts()
        path = self.root/'runtime/resource-windows.json';path.parent.mkdir()
        previous = {'providers': {'openai_personal': {'observed_at': 'old', 'windows': [1]},
                                  'openai_enterprise': {'retired_marker': True}}}
        path.write_text(json.dumps(previous))
        collectors = Mock()
        collectors.collect_antigravity.return_value = {'observed_at': 'new', 'windows': [2]}
        collectors.collect_codex_account.side_effect = RuntimeError('not persisted')
        updates = refresh.refresh(self.root, collectors)
        collectors.collect_codex_account.assert_called_once_with('personal')
        self.assertEqual({'antigravity', 'openai_personal'}, set(updates))
        current = json.loads(path.read_text())['providers']
        self.assertEqual('old', current['openai_personal']['observed_at'])
        self.assertEqual([1], current['openai_personal']['windows'])
        self.assertEqual('RuntimeError', current['openai_personal']['refresh_error'])
        self.assertNotIn('not persisted', path.read_text())
        self.assertEqual({'retired_marker': True}, current['openai_enterprise'])


if __name__ == '__main__':
    unittest.main()
