"""Persistent service tests use only the synthetic MCP child, no Chrome."""
from dataclasses import replace
import hashlib
import json
from pathlib import Path
import sys
import threading
import unittest
import uuid
from unittest.mock import patch

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'src/bridges/web_chat'))
import test_devtools_transport as fixtures
import devtools_service as ds
import devtools_transport as dt


class DevtoolsServiceTests(unittest.TestCase):
    setUp=fixtures.DevtoolsTransportTests.setUp
    enrollment=fixtures.DevtoolsTransportTests.enrollment
    client=fixtures.DevtoolsTransportTests.client
    ready=fixtures.DevtoolsTransportTests.ready
    def service(self):
        client=self.ready()
        state=self.root/'service.json'
        server=ds.DevtoolsService(client,state)
        thread=threading.Thread(target=server.serve_forever,daemon=True)
        thread.start()
        def cleanup():
            server.server.shutdown();thread.join(5);server.close()
        self.addCleanup(cleanup)
        return server,ds.RemoteMCP(state),state

    def test_persistent_clients_share_exact_session_and_real_receipts(self):
        server,one,state=self.service()
        two=ds.RemoteMCP(state)
        self.assertEqual(one.session_id,two.session_id)
        first=one.call_tool('list_pages',{})
        one.authorize_page(1,first)
        snap=two.call_tool('take_snapshot',{'pageId':1})
        self.assertEqual(snap.result['content'][0]['text'],'actual synthetic UI text')
        self.assertEqual(snap.session_id,server.client.session_id)
        one.close()
        self.assertTrue(two.status()['running'])
        self.assertEqual(two.status()['approved_page_ids'],[1])

    def test_authentication_session_and_duplicate_guards_precede_tools(self):
        server,remote,_=self.service()
        base={'token':server.token.hex(),'session_id':remote.session_id,'request_id':str(uuid.uuid4()),
              'method':'call_tool','arguments':{'name':'list_pages','arguments':{},'timeout':3}}
        for changes in ({'token':'wrong'},{'session_id':str(uuid.uuid4())}):
            old=server.client.last_receipt
            self.assertFalse(server.dispatch(base|changes)['ok'])
            self.assertIs(old,server.client.last_receipt)
        self.assertTrue(server.dispatch(base)['ok'])
        old=server.client.last_receipt
        self.assertFalse(server.dispatch(base)['ok'])
        self.assertIs(old,server.client.last_receipt)

    def test_cannot_forge_inventory_or_access_another_profile_same_origin(self):
        _,remote,_=self.service()
        inv=remote.call_tool('list_pages',{})
        with self.assertRaises(dt.TransportError):remote.authorize_page(3,inv)
        fake=replace(inv,request_json=json.dumps(inv.request|{'id':999}))
        with self.assertRaises(dt.TransportError):remote.authorize_page(1,fake)
        with self.assertRaises(dt.TransportError):remote.call_tool('take_snapshot',{'pageId':1})

    def test_user_token_is_protected_and_logs_omit_payloads(self):
        server,remote,state=self.service()
        inv=remote.call_tool('list_pages',{});remote.authorize_page(1,inv)
        remote.call_tool('fill',{'pageId':1,'uid':'1_4','value':'PRIVATE SYNTHETIC BODY'})
        raw=state.read_text()
        self.assertNotIn(server.token.hex(),raw)
        log=server.log.read_text()
        self.assertNotIn('PRIVATE SYNTHETIC BODY',log)
        self.assertNotIn(server.token.hex(),log)
        self.assertIn('chrome-devtools-mcp',log)

    def test_health_proof_matches_actual_running_process_and_approved_anchors(self):
        server,remote,state=self.service()
        remote.status()
        health=state.parent/'devtools-transport-health.json'
        self.assertEqual(json.loads(health.read_text())['status'],'unavailable')
        inv=remote.call_tool('list_pages',{})
        remote.authorize_page(1,inv);remote.authorize_page(2,inv)
        data=json.loads(health.read_text());proof=Path(data['proof_path'])
        self.assertEqual(data['status'],'ready')
        self.assertEqual(data['proof_sha256'],hashlib.sha256(proof.read_bytes()).hexdigest())
        contents=json.loads(proof.read_text())
        self.assertTrue(contents['running'])
        self.assertEqual(contents['approved_page_ids'],[1,2])
        self.assertNotIn('protected_token',proof.read_text())

    def test_duplicate_service_state_is_locked(self):
        _,_,state=self.service()
        client=self.ready()
        with self.assertRaises(dt.TransportError):ds.DevtoolsService(client,state)

    def test_idle_heartbeat_refreshes_only_local_liveness_without_mcp_call(self):
        server,remote,state=self.service()
        inv=remote.call_tool('list_pages',{})
        remote.authorize_page(1,inv);remote.authorize_page(2,inv)
        rpc_count=server.client._next_id
        last=server.client.last_receipt
        server._last_health_at=0
        server._heartbeat()
        self.assertEqual(server.client._next_id,rpc_count)
        self.assertIs(server.client.last_receipt,last)
        health=json.loads((state.parent/'devtools-transport-health.json').read_text())
        self.assertEqual(health['status'],'ready')
        with patch.object(server,'_health') as health_writer:
            server._heartbeat()
            health_writer.assert_not_called()


if __name__=='__main__':unittest.main()
