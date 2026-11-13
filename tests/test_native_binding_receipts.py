"""Post-restart acceptance requires owned-profile marker wire evidence."""
from copy import deepcopy
from dataclasses import asdict
import hashlib
import json
from pathlib import Path
import sys
import unittest
import uuid

from tests import test_project_native_bridge_receipts as fixture_module
receipts=fixture_module.receipts

BRIDGE=Path(__file__).resolve().parents[1]/'src/bridges/web_chat'
sys.path.insert(0,str(BRIDGE))
from devtools_profile import new_binding, READ_FUNCTION
from devtools_transport import ProtocolReceipt
sys.path.pop(0)


class NativeBindingReceiptTests(unittest.TestCase):
    def setUp(self):
        self.fixture=fixture_module.NativeBridgeReceiptTests(); self.fixture.setUp(); self.addCleanup(self.fixture.doCleanups)
        self.binding=new_binding('Synthetic',('https://chatgpt.com','https://chat.deepseek.com'),'a'*64,'synthetic test authorization')
        self.session=str(uuid.uuid4())
        self.fixture.config['devtools'].update(profile_binding_id=self.binding.binding_id,
                                               profile_marker_sha256=self.binding.marker_sha256)
        self.fixture.raw['source'].update(profile_binding_id=self.binding.binding_id,transport_session_id=self.session)

    def claim(self, provider='chatgpt', page=7, install=False):
        url=('https://chatgpt.com' if provider=='chatgpt' else 'https://chat.deepseek.com')+'/?fixture=owned'
        result={'status':'installed','value':self.binding.marker_text(),'url':url} if install else {
            'marker':self.binding.marker_text(),'url':url}
        record=ProtocolReceipt(self.session,json.dumps({'jsonrpc':'2.0','id':page+200,'method':'tools/call',
            'params':{'name':'evaluate_script','arguments':{'pageId':page,
                'function':self.binding.install_function() if install else READ_FUNCTION}}}),
            json.dumps({'jsonrpc':'2.0','id':page+200,'result':{'content':[{'type':'text','text':json.dumps(result)}]}}),
            self.fixture.current,.1,'a'*64)
        return {'binding_id':self.binding.binding_id,'marker_sha256':self.binding.marker_sha256,
                'page_id':page,'url':url,'session_id':self.session,'evidence_source':'lupita_owned_profile_marker',
                'receipt':record.metadata(),'protocol_receipt':asdict(record)}

    def publish(self, claim=None):
        path,bundle=self.fixture.write_receipt()
        bundle['session_id']=self.session
        for row in bundle['records']:row['session_id']=self.session
        bundle['binding_proof']=self.claim() if claim is None else claim
        self.fixture.raw['diagnostics']['native_transport']['session_id']=self.session
        path.write_text(json.dumps(bundle),encoding='utf-8')
        digest=hashlib.sha256(path.read_bytes()).hexdigest()
        self.fixture.raw['diagnostics']['native_transport']['receipt_sha256']=digest
        self.fixture.raw['evidence']['native_receipt_sha256']=digest
        return path,bundle

    def test_new_service_session_is_accepted_only_with_actual_own_marker(self):
        self.publish()
        self.assertNotEqual(self.session,self.fixture.config['devtools']['session_id'])
        self.assertTrue(self.fixture.valid())
        self.publish({})
        self.assertFalse(self.fixture.valid())
        self.publish(self.claim(install=True))
        self.assertTrue(self.fixture.valid())

    def test_cross_page_binding_marker_source_or_unrelated_script_is_rejected(self):
        for kind in ('binding','page','marker','script','url','metadata','session'):
            with self.subTest(kind=kind):
                claim=deepcopy(self.claim())
                if kind=='binding':claim['binding_id']=str(uuid.uuid4())
                elif kind=='page':claim['page_id']=8
                elif kind=='marker':claim['marker_sha256']='f'*64
                elif kind=='url':claim['url']='https://chat.deepseek.com/'
                elif kind=='metadata':claim['receipt']['response_sha256']='d'*64
                elif kind=='session':claim['session_id']=str(uuid.uuid4())
                else:
                    req=json.loads(claim['protocol_receipt']['request_json'])
                    req['params']['arguments']['function']='() => window.localStorage'
                    claim['protocol_receipt']['request_json']=json.dumps(req)
                    claim['receipt']['request_sha256']=hashlib.sha256(json.dumps(req).encode()).hexdigest()
                self.publish(claim);self.assertFalse(self.fixture.valid())

    def test_labels_without_raw_marker_protocol_cannot_certify_reconnect(self):
        claim=self.claim();claim.pop('protocol_receipt');self.publish(claim)
        self.assertFalse(self.fixture.valid())
        claim=self.claim();claim['protocol_receipt']['response_json']='{}';self.publish(claim)
        self.assertFalse(self.fixture.valid())

    def health(self, mutate=None):
        proof_path=self.fixture.health()
        proof=json.loads(proof_path.read_text())
        proof.update(session_id=self.session,profile_binding_id=self.binding.binding_id,
                     routes={'chatgpt':self.claim(),'deepseek':self.claim('deepseek',8)})
        proof['last_protocol_receipt']['session_id']=self.session
        if mutate:mutate(proof)
        proof_path.write_text(json.dumps(proof))
        health_path=proof_path.parent.parent/'devtools-transport-health.json'
        health=json.loads(health_path.read_text());health.update(session_id=self.session,
            profile_binding_id=self.binding.binding_id,proof_sha256=hashlib.sha256(proof_path.read_bytes()).hexdigest())
        health_path.write_text(json.dumps(health))
        return receipts.read_native_transport_health(self.fixture.config,bridge_root=self.fixture.root)

    def test_restarted_health_requires_two_independent_same_session_route_proofs(self):
        self.assertEqual(self.health()['status'],'ready')
        for mutation in (lambda p:p['routes'].pop('deepseek'),
                         lambda p:p['routes']['deepseek'].update(page_id=7),
                         lambda p:p['routes']['chatgpt'].pop('protocol_receipt'),
                         lambda p:p['routes']['deepseek'].update(session_id=str(uuid.uuid4())),
                         lambda p:p.update(approved_page_ids=[99,100])):
            self.assertEqual(self.health(mutation)['status'],'native_transport_unverified')


if __name__=='__main__':unittest.main()
