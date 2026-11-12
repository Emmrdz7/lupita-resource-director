"""Offline regression for account-wide Google exclusion and safe rollback."""
import importlib.util
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT=Path(__file__).resolve().parents[1]
spec=importlib.util.spec_from_file_location('exclude_google_test',ROOT/'scripts/exclude_google_pool.py')
exclusion=importlib.util.module_from_spec(spec);spec.loader.exec_module(exclusion)
sys.path.insert(0,str(ROOT/'src'))
from work_control import resource_balancer as balancer


class GoogleExclusionTests(unittest.TestCase):
    def test_transform_preserves_codex_all_metadata_and_neutralizes_pins(self):
        routing={'profiles':{'google':{'agent':'agy','enabled':True,'model':'keep'},'codex':{'agent':'codex','enabled':True,'account':'personal'}},'untouched':{'x':1}}
        updated=exclusion.transform('routing.json',routing)
        self.assertFalse(updated['profiles']['google']['enabled'])
        self.assertEqual(updated['profiles']['google']['model'],'keep')
        self.assertEqual(updated['profiles']['codex'],routing['profiles']['codex'])
        self.assertTrue(routing['profiles']['google']['enabled'])
        config={'disabled_agents':['glab-duo'],'pinned_modes':{'browser':'antigravity_gemini','review':'openai_personal'},'other':2}
        result=exclusion.transform('resource-balancer.json',config)
        self.assertEqual(result['disabled_agents'],['glab-duo','agy'])
        self.assertEqual(result['pinned_modes'],{'browser':'','review':'openai_personal'})

    def test_real_balancer_excludes_google_keeps_codex_without_provider_calls(self):
        config=exclusion.transform('resource-balancer.json',{'enabled':True})
        # Mirrors the actual loader's shallow dictionary merge.
        merged=json.loads(json.dumps(balancer.DEFAULT_CONFIG))
        merged.update(config);merged['pinned_modes']={**balancer.DEFAULT_CONFIG['pinned_modes'],**config['pinned_modes']}
        candidates=[{'profile':agent,'agent':agent,'pool':pool,'model':'fixture','enabled':True,'action_supported':True,'cost_class':'economical'} for agent,pool in [('agy','antigravity_gemini'),('codex','openai_personal')]]
        usage={'pools':{p:{'remaining_percent':99,'available':True,'status':'green'} for p in ['antigravity_gemini','openai_personal']}}
        with patch.object(balancer,'load_resource_config',return_value=merged),patch.object(balancer,'load_resource_ledger',return_value={'events':[]}):
            rows,_=balancer.balance_candidates(candidates,mode='browser',complexity='normal',usage=usage)
        selected={r['agent']:r for r in rows}
        self.assertFalse(selected['agy']['eligible']);self.assertIn('agent disabled',selected['agy']['balance_reason'])
        self.assertTrue(selected['codex']['eligible'])

    def test_dryrun_apply_and_restore_without_touching_credentials(self):
        with tempfile.TemporaryDirectory() as folder:
            control=Path(folder).resolve();config=control/'config';config.mkdir()
            raw=b'{"profiles":{"google":{"agent":"agy","enabled":true},"local":{"agent":"codex","enabled":true}}}'
            routing=config/'routing.json';routing.write_bytes(raw)
            secret=config/'codex-accounts.json';secret.write_text('never read or changed')
            rows=exclusion.plan(control)
            self.assertEqual(routing.read_bytes(),raw)
            receipt=exclusion.apply(rows,control/'evidence')
            self.assertEqual(receipt['model_calls'],0)
            self.assertFalse(json.loads(routing.read_text())['profiles']['google']['enabled'])
            exclusion.restore(control/'evidence');self.assertEqual(routing.read_bytes(),raw)
            self.assertEqual(secret.read_text(),'never read or changed')

    def test_restore_refuses_to_overwrite_later_user_changes(self):
        with tempfile.TemporaryDirectory() as folder:
            control=Path(folder).resolve();config=control/'config';config.mkdir()
            path=config/'resource-balancer.json';path.write_text('{}')
            exclusion.apply(exclusion.plan(control),control/'evidence')
            path.write_text('{"later":true}')
            with self.assertRaises(ValueError):exclusion.restore(control/'evidence')
            self.assertEqual(json.loads(path.read_text()),{'later':True})


if __name__=='__main__':unittest.main()
