import importlib.util
import json
from pathlib import Path
import tempfile
import unittest
from uuid import UUID

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('native_acceptance_fixture',ROOT/'scripts/native_bridge_acceptance.py')
harness = importlib.util.module_from_spec(spec); spec.loader.exec_module(harness)


class NativeAcceptanceHarnessTests(unittest.TestCase):
    def test_offline_packets_have_distinct_uuid_exact_modes_and_no_source_context(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder).resolve()
            config = root/'client.json'
            config.write_text(json.dumps({'transport':'chrome-devtools-mcp','allowed_projects':['lupita'],
                'research':{'project_bindings':{'lupita':{'project_root':str(root),'memory_namespace':'lupita'}}},
                'advisors':{'chatgpt-personal':{'workspace_name':'Personal'}}}))
            records = [harness.prepare(config,root/'output',mode) for mode in ('pro','deep-research')]
            self.assertNotEqual(records[0]['id'],records[1]['id'])
            for row in records:
                self.assertEqual(str(UUID(row['id'])),row['id'])
                self.assertEqual(row['provider_calls'],0)
                packet = json.loads(Path(row['packet_record']).read_text())['packet']
                self.assertEqual(packet['requested_mode'],row['mode'])
                self.assertEqual(packet['dossier']['manifest']['sources'],[])
            with self.assertRaises(FileExistsError): harness.prepare(config,root/'output','pro')

    def test_live_phase_requires_explicit_switch_before_any_broker_import(self):
        with self.assertRaises(ValueError):
            harness.phase(Path('not-read.json'),Path('not-read'),'pro','commit')


if __name__ == '__main__': unittest.main()
