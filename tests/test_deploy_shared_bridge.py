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
        for name in deployment.REQUIRED_PAYLOAD:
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
        self.assertEqual('1.6.0-native-continuity', json.loads((self.root/'manifest.json').read_text())['version'])

    def test_native_release_requires_all_verifier_transport_and_driver_modules(self):
        (self.source/'devtools_receipts.py').unlink()
        with self.assertRaisesRegex(ValueError,'source is incomplete'):
            deployment.inspect(self.root,self.source)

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

    def add_sealed_client(self, project='smurfit'):
        scope=self.root.parent/'projects'/project
        release=scope/'releases/v1-fixture';release.mkdir(parents=True)
        descriptor={'schema':1,'id':project,'root':str(self.root.parent/'workspace'/project),
            'control_root_ref':str(self.root.parent),'config_dir':str(scope/'config'),
            'private_release_id':release.name}
        raw=json.dumps(descriptor).encode()
        (scope/'project-descriptor.json').write_bytes(raw)
        (release/'project-descriptor.json').write_bytes(raw)
        manifest=release/'release-manifest.json'
        manifest.write_text(json.dumps({'project':project,'release_id':release.name,
            'files':[{'path':'project-descriptor.json','sha256':deployment.sha(raw)}]}))
        (scope/'controller-binding.json').write_text(json.dumps({'schema':1,'id':project,
            'release_id':release.name,'release_dir':str(release),'manifest_path':str(manifest),
            'manifest_sha256':deployment.sha(manifest.read_bytes())}))
        client=self.root/(project+'.json')
        client.write_text(json.dumps({'allowed_projects':[project],'workspace_root':descriptor['root']}))
        installed=json.loads((self.root/'manifest.json').read_text())
        installed['files'].append({'path':client.name,'sha256':deployment.sha(client.read_bytes())})
        (self.root/'manifest.json').write_text(json.dumps(installed))
        return client, release

    def test_sealed_new_project_client_drift_requires_acceptance_and_is_preserved(self):
        client,_=self.add_sealed_client()
        original=client.read_bytes()+b'\n'
        client.write_bytes(original)
        with self.assertRaisesRegex(ValueError,'explicit'):
            deployment.deploy(self.root,self.backup,source=self.source)
        result=deployment.deploy(self.root,self.backup,source=self.source,accept_config_drift=True)
        self.assertEqual(['smurfit.json'],result['preserved_config_drift'])
        self.assertEqual(original,client.read_bytes())
        self.assertEqual(original,(self.backup/client.name).read_bytes())

    def test_arbitrary_json_drift_is_not_treated_as_mutable(self):
        path=self.root/'unregistered.json';path.write_bytes(b'{}')
        manifest=json.loads((self.root/'manifest.json').read_text())
        manifest['files'].append({'path':path.name,'sha256':deployment.sha(path.read_bytes())})
        (self.root/'manifest.json').write_text(json.dumps(manifest))
        path.write_bytes(b'{"changed":true}')
        with self.assertRaisesRegex(ValueError,'integrity failed'):
            deployment.inspect(self.root,self.source)

    def test_new_client_wrong_scope_or_broken_seal_is_not_mutable(self):
        client,release=self.add_sealed_client('future-work-2')
        original=client.read_bytes()
        value=json.loads(original);value['allowed_projects']=['personal']
        client.write_text(json.dumps(value))
        with self.assertRaisesRegex(ValueError,'integrity failed'):
            deployment.inspect(self.root,self.source)
        client.write_bytes(original+b'\n')
        descriptor=release/'project-descriptor.json'
        descriptor.write_bytes(descriptor.read_bytes()+b' ')
        with self.assertRaisesRegex(ValueError,'integrity failed'):
            deployment.inspect(self.root,self.source)


if __name__=='__main__': unittest.main()
