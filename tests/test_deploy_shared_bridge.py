from __future__ import annotations

import importlib.util
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

SCRIPT=Path(__file__).resolve().parents[1]/'scripts/deploy_shared_bridge.py'
spec=importlib.util.spec_from_file_location('deploy_shared_bridge',SCRIPT)
deployment=importlib.util.module_from_spec(spec);spec.loader.exec_module(deployment)


class DeploySharedBridgeTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.root=Path(self.temp.name)/'installed';self.root.mkdir()
        self.source=Path(self.temp.name)/'source';self.source.mkdir()
        self.backup=Path(self.temp.name)/'backup'
        for name in ('web_chat_worker.py','web_chat_bridge.py','research_worker.py','browser_transport.py',
            'browser_app_server.py','browser_account_menu.py','browser_source.py','browser_receipts.py','browser_diagnostics.py'):
            (self.source/name).write_bytes(b'new source\r\n')
        (self.root/'web_chat_worker.py').write_bytes(b'old source\r\n')
        (self.root/'config.json').write_bytes(b'{"enabled":false}\r\n')
        (self.root/'README.md').write_bytes(b'preserve documentation')
        (self.root/'runtime').mkdir();(self.root/'runtime/jobs.sqlite').write_bytes(b'preserve jobs')
        rows=[{'path':p.name,'sha256':deployment.sha(p.read_bytes())} for p in self.root.iterdir() if p.is_file()]
        (self.root/'manifest.json').write_text(json.dumps({'schema':1,'files':rows}))

    def test_publish_preserves_config_history_and_docs_and_seals_new_files(self):
        original=(self.root/'config.json').read_bytes()
        result=deployment.deploy(self.root,self.backup,source=self.source)
        self.assertTrue(result['verified'])
        self.assertEqual((self.root/'config.json').read_bytes(),original)
        self.assertEqual((self.root/'runtime/jobs.sqlite').read_bytes(),b'preserve jobs')
        self.assertEqual((self.root/'README.md').read_bytes(),b'preserve documentation')
        self.assertEqual((self.backup/'web_chat_worker.py').read_bytes(),b'old source\r\n')
        self.assertFalse(deployment.inspect(self.root,self.source)['changed_files'])

    def test_config_drift_requires_explicit_acceptance_and_remains_unchanged(self):
        (self.root/'config.json').write_bytes(b'new user config')
        with self.assertRaises(ValueError): deployment.deploy(self.root,self.backup,source=self.source)
        result=deployment.deploy(self.root,self.backup,source=self.source,accept_config_drift=True)
        self.assertEqual(result['preserved_config_drift'],['config.json'])
        self.assertEqual((self.root/'config.json').read_bytes(),b'new user config')

    def test_code_drift_never_silently_resigned(self):
        (self.root/'web_chat_worker.py').write_bytes(b'untracked local edit')
        with self.assertRaises(ValueError): deployment.inspect(self.root,self.source)
        self.assertFalse(self.backup.exists())

    def test_failure_rolls_back_byte_exact_and_removes_only_new_files(self):
        before={p.name:p.read_bytes() for p in self.root.iterdir() if p.is_file()}
        atomic=deployment.atomic_bytes
        calls=0
        def fail_second(path,data):
            nonlocal calls
            calls+=1
            if calls==2: raise OSError('fixture disk write failure')
            return atomic(path,data)
        with patch.object(deployment,'atomic_bytes',side_effect=fail_second),self.assertRaises(OSError):
            deployment.deploy(self.root,self.backup,source=self.source)
        after={p.name:p.read_bytes() for p in self.root.iterdir() if p.is_file()}
        self.assertEqual(after,before)
        self.assertEqual((self.root/'runtime/jobs.sqlite').read_bytes(),b'preserve jobs')


if __name__=='__main__': unittest.main()
