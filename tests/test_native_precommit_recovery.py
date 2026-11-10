"""Explicit preflight recovery preserves the old phase and never retries a send."""
import json
from pathlib import Path
import sys
import tempfile
import uuid
import hashlib
from copy import deepcopy
from types import SimpleNamespace
from datetime import datetime,timezone
import unittest
from unittest.mock import patch

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'src/bridges/web_chat'))
from research_broker import ResearchBroker,BridgeError
from research_context import build_dossier
from devtools_worker import contract
from tests import test_project_native_bridge_receipts as receipt_fixtures


class NativePrecommitRecoveryTests(unittest.TestCase):
    def test_real_wire_guards_reject_existing_intent_mutations_and_changed_preparation(self):
        fixture=receipt_fixtures.NativeBridgeReceiptTests();fixture.setUp();self.addCleanup(fixture.doCleanups)
        request={key:fixture.raw[key] for key in ('id','project','provider','advisor','requested_mode')}
        request.update(target=fixture.config['advisors']['chatgpt-personal'],prompt='Synthetic recovery',deep_think=False)
        key=contract(request);identity=request['id']
        fixture.raw.update(status='prepared',phase='send',answer='',pending_action={'kind':'commit_prepared_request','preparation_sha256':'a'*64})
        fixture.raw['resume']={'thread_id':'fixture','tab_id':'7','url':fixture.raw['source']['url'],'contract_hash':key,
            'prepared':True,'context_match':True,'mode_verified':True,'submission_observed':False,
            'submission_attempt_verified':False,'preparation_sha256':'a'*64}
        fixture.raw['evidence'].update(prepared=True,preparation_verified=True,verified=False,send_verified=False,fill_count=1,send_count=0)
        fixture.snapshot='uid=1_0 RootWebArea "ChatGPT" url="https://chatgpt.com/c/synthetic"\nuid=1_1 textbox "Pregunta a ChatGPT" value="WEB_CHAT_REQUEST:'+identity+' Synthetic recovery"'
        preparation,_=fixture.write_receipt(phase='send',suffix='original-preparation')
        reference=deepcopy(fixture.raw['diagnostics']['native_transport']);resume=deepcopy(fixture.raw['resume'])
        directory=Path(fixture.config['runtime_dir'])/'devtools-worker'
        (directory/(identity+'.state.json')).write_text(json.dumps({'contract_hash':key,'resume':resume,'preparation_proof':reference}))
        (directory/'chatgpt.owner.json').write_text(json.dumps({'id':identity,'contract_hash':key}))
        fixture.raw.update(status='blocked',phase='commit');fixture.raw.pop('pending_action')
        fixture.raw['evidence']={'verified':False,'send_verified':False,'request_id':identity,'requested_mode':'chat',
            'phase_fill_count':0,'phase_send_count':0,'phase_plan_start_count':0}
        fixture.write_receipt(phase='commit')
        broker=object.__new__(ResearchBroker);broker.config=fixture.config;broker.bridge=SimpleNamespace(root=fixture.root/'runtime')
        self.assertEqual(broker._native_precommit_preparation(request,fixture.raw,'a'*64)['status'],'prepared')
        intent=directory/(identity+'.commit-intent.json');intent.write_text('{}')
        with self.assertRaises(BridgeError):broker._native_precommit_preparation(request,fixture.raw,'a'*64)
        intent.unlink()
        for action,args in [('click',{'uid':'1_2'}),('press_key',{'key':'Enter'}),('fill',{'uid':'1_1','value':'different'})]:
            with self.subTest(action=action):
                path,bundle=fixture.write_receipt(phase='commit')
                second=deepcopy(bundle['records'][0]);second['request_json']=json.dumps({'jsonrpc':'2.0','id':2,'method':'tools/call',
                    'params':{'name':action,'arguments':{'pageId':7,**args}}})
                second['response_json']=json.dumps({'jsonrpc':'2.0','id':2,'result':{'content':[{'type':'text','text':'Observed tool response'}]}})
                bundle['records'].append(second);path.write_text(json.dumps(bundle),encoding='utf-8')
                sha=hashlib.sha256(path.read_bytes()).hexdigest();fixture.raw['diagnostics']['native_transport']['receipt_sha256']=sha
                fixture.raw['evidence']['native_receipt_sha256']=sha
                with self.assertRaises(BridgeError):broker._native_precommit_preparation(request,fixture.raw,'a'*64)
        fixture.write_receipt(phase='commit');preparation.write_bytes(preparation.read_bytes()+b' ')
        with self.assertRaises(BridgeError):broker._native_precommit_preparation(request,fixture.raw,'a'*64)

    def test_recorded_recovery_runs_once_and_keeps_failed_commit_immutable(self):
        with tempfile.TemporaryDirectory() as temp:
            root=Path(temp).resolve();calls=[]
            config={'allowed_projects':['personal'],'transport':'chrome-devtools-mcp',
                'binding':{'browser_family':'chrome','profile_name':'Fixture','extension_instance_id':'fixture'},
                'advisors':{'chatgpt-personal':{'provider':'chatgpt','enabled':True,'workspace_kind':'personal',
                    'workspace_name':'Cuenta personal','resource_group':'chatgpt-personal','expected_email':'fixture@example.invalid',
                    'account_menus':['Fixture'],'identity_controls':[]}},
                'research':{'enabled':True,'project_bindings':{'personal':{'project_root':str(root),'memory_namespace':'personal'}}}}
            def worker(request,config,phase):
                calls.append((request['id'],phase))
                return {'status':'pending','answer':'','resume':request['resume']}
            broker=ResearchBroker(root/'runtime',config,worker=worker)
            dossier=build_dossier(project='personal',project_root=str(root),memory_namespace='personal',
                request_id=str(uuid.uuid4()),created_utc=datetime.now(timezone.utc).isoformat(),
                objective='Synthetic independent recovery check',sources=[],confidentiality='public',
                destination={'provider':'chatgpt','account_route':'chatgpt-personal','workspace':'Cuenta personal'},
                authorization={'authorized':True,'basis':'current_user_request','reference':'synthetic test'})
            identity=broker.submit({'dossier':dossier,'advisor':'chatgpt-personal','requested_mode':'chat'})['id']
            resume={'thread_id':'fixture','contract_hash':'b'*64,'preparation_sha256':'a'*64}
            prepared={'status':'prepared','answer':'','resume':resume,'pending_action':{'preparation_sha256':'a'*64}}
            with broker.bridge.db() as db:
                db.execute("UPDATE research_jobs SET status='blocked',result=? WHERE id=?",(json.dumps({'status':'blocked','phase':'commit',
                    'diagnostics':{'native_transport':{'receipt_sha256':'c'*64}}}),identity))
                db.execute("UPDATE jobs SET status='blocked' WHERE id=?",(identity,))
                db.execute("INSERT INTO research_phases(attempt_token,request_id,phase,started_at,outcome,accepted) VALUES('original',?,'commit','fixture','blocked',1)",(identity,))
                original=tuple(db.execute("SELECT * FROM research_phases WHERE attempt_token='original'").fetchone())
            with patch.object(broker,'_native_precommit_preparation',return_value=prepared) as proof, \
                 patch.object(broker,'_resume',return_value=resume),patch.object(broker,'_validate_preparation'), \
                 patch.object(broker,'_validate_result',side_effect=lambda request,result:result):
                with self.assertRaises(BridgeError):broker.recover_commit(identity,'a'*64,'d'*64)
                first=broker.recover_commit(identity,'a'*64,'c'*64)
                again=broker.recover_commit(identity,'a'*64,'c'*64)
            self.assertEqual(first['status'],'pending');self.assertEqual(again['status'],'pending')
            self.assertEqual(calls,[(identity,'commit')]);proof.assert_called_once()
            with broker.bridge.db() as db:
                self.assertEqual(original,tuple(db.execute("SELECT * FROM research_phases WHERE attempt_token='original'").fetchone()))
                self.assertEqual(db.execute("SELECT COUNT(*) FROM research_phases WHERE phase='recover_commit'").fetchone()[0],1)


if __name__=='__main__':unittest.main()
