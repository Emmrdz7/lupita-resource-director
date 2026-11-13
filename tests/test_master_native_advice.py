import importlib.util
import json
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import uuid

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/'src'))
from work_control import master_native_advice as native
from work_control.config import ConfigError


class MasterNativeAdviceTests(unittest.TestCase):
    def setUp(self):
        temp=tempfile.TemporaryDirectory(); self.addCleanup(temp.cleanup)
        self.root=Path(temp.name).resolve()
        self.config={'research':{'project_bindings':{'lupita':{'project_root':str(self.root),'memory_namespace':'lupita'}}},
            'devtools':{'enabled_modes':{'chatgpt':['chat','pro','deep-research'],'deepseek':['chat']}},
            'advisors':{'chatgpt-personal':{'workspace_name':'Personal'}}}
        spec=importlib.util.spec_from_file_location('native_master_context',ROOT/'src/bridges/web_chat/research_context.py')
        self.builder=importlib.util.module_from_spec(spec);spec.loader.exec_module(self.builder)

    def test_same_uuid_actual_pro_reaches_native_broker_without_paid_courier(self):
        key=str(uuid.uuid4()); calls=[]
        def invoke(root,path,action,**kwargs):
            calls.append((action,kwargs))
            if action=='submit':
                packet=json.loads(kwargs['packet'].read_text())
                self.assertEqual(packet['requested_mode'],'pro')
                self.assertEqual(packet['dossier']['manifest']['request_id'],key)
                return {'id':key,'status':'queued'}
            self.assertEqual(kwargs['identity'],key)
            if action=='send':return {'id':key,'status':'prepared','requested_mode':'pro','pending_action':{'preparation_sha256':'a'*64}}
            return {'id':key,'status':'pending'}
        module=lambda root,name:self.builder if name=='research_context' else SimpleNamespace(validate_native_receipt=lambda *a,**kw:True)
        with patch.object(native,'settings',return_value=(self.root,self.root/'lupita.json',self.config)), \
             patch.object(native,'options',return_value={'chatgpt-personal':{}}), \
             patch.object(native,'_module',side_effect=module), patch.object(native,'_call',side_effect=invoke), \
             patch('work_control.master_advice._select_courier',side_effect=AssertionError('No paid courier')):
            result=native.ask(self.root,'chatgpt-personal','Synthetic owned question',request_id=key,requested_mode='pro')
            again=native.ask(self.root,'chatgpt-personal','Synthetic owned question',request_id=key,requested_mode='pro')
        self.assertEqual(result['status'],'pending');self.assertEqual(again['status'],'pending')
        self.assertEqual([item[0] for item in calls],['submit','send','commit','get'])

    def test_unavailable_mode_or_foreign_workspace_never_starts_broker(self):
        with patch.object(native,'settings',return_value=(self.root,self.root/'lupita.json',self.config)), patch.object(native,'_call') as call:
            with self.assertRaises(ConfigError):native.ask(self.root,'deepseek','Synthetic',request_id=str(uuid.uuid4()),requested_mode='pro')
            with self.assertRaises(ConfigError):native.ask(self.root/'foreign','chatgpt-personal','Synthetic',request_id=str(uuid.uuid4()),requested_mode='pro')
        call.assert_not_called()

    def test_resume_is_get_collect_only_and_never_replays_submission(self):
        key=str(uuid.uuid4()); folder=self.root/'.ai-control/inbox/bridge-research';folder.mkdir(parents=True)
        (folder/(key+'.json')).write_text(json.dumps({'advisor':'chatgpt-personal','requested_mode':'deep-research',
            'dossier':{'manifest':{'request_id':key,'project':'lupita'}}}))
        result={'id':key,'project':'lupita','advisor':'chatgpt-personal','requested_mode':'deep-research','status':'pending'}
        with patch.object(native,'settings',return_value=(self.root,self.root/'lupita.json',self.config)), \
             patch.object(native,'options',return_value={'chatgpt-personal':{}}), \
             patch.object(native,'_call',return_value=result) as call:
            native.resume(self.root,key,'collect')
            self.assertEqual([item.args[2] for item in call.call_args_list],['get','collect','get'])
            call.reset_mock()
            with self.assertRaises(ConfigError):native.resume(self.root,key,'commit')
            call.assert_not_called()
            with self.assertRaises(ConfigError):native.resume(self.root,key,'confirm-plan',plan_sha256='a'*64)
            self.assertEqual([item.args[2] for item in call.call_args_list],['get'])


if __name__ == '__main__':unittest.main()
