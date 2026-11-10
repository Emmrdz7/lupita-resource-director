"""End-to-end durable reconnect with synthetic stdio MCP, never real Chrome."""
from dataclasses import replace
from datetime import datetime,timezone,timedelta
import json
import threading
from unittest.mock import Mock,patch
import unittest

import test_devtools_profile as fixtures
import devtools_profile as profile
import devtools_transport as transport
import devtools_service as service
import devtools_launcher as launcher


class ReconnectTests(fixtures.ProfileMarkerTests):
    def server(self,client,binding_state=None,launch_config=None):
        server=service.DevtoolsService(client,self.root/'service.json',binding_state=binding_state,launch_config=launch_config)
        thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
        def stop():
            if thread.is_alive():server.server.shutdown();thread.join(5)
            server.close()
        self.addCleanup(stop)
        return server,service.RemoteMCP(self.root/'service.json'),stop

    def enrolled(self):
        client=self.client();server,remote,stop=self.server(client)
        inv=remote.call_tool('list_pages',{})
        remote.authorize_page(1,inv);remote.authorize_page(2,inv)
        reply=remote.enroll_profile_markers(self.binding.public(),{'chatgpt':1,'deepseek':2})
        self.assertEqual(reply['profile_binding_id'],self.binding.binding_id)
        return server,remote,stop

    def config(self,session='old'):
        cfg=self.root/'config.json'
        value={'transport':'chrome-devtools-mcp','enabled':True,'expected_profile':'Personal',
            'enrollment':self.enrollment.__dict__}
        cfg.write_text(json.dumps(value))
        return {'binding':{'profile_name':'Personal'},'devtools':{
            'state_file':str(self.root/'service.json'),'service_config_file':str(cfg),
            'profile_binding_id':self.binding.binding_id,'profile_marker_sha256':self.binding.marker_sha256,
            'profile_evidence_sha256':'a'*64,'session_id':session,
            'anchors':{'chatgpt':{'page_id':1},'deepseek':{'page_id':2}}}}

    def test_service_restart_recovers_exact_binding_and_new_ids_without_context_or_send(self):
        first,remote,stop=self.enrolled();old=remote.session_id;stop()
        saved=service.load_profile_binding_state(self.root/'service.json')
        enrollment=replace(self.enrollment,verified_at=(datetime.now(timezone.utc)-timedelta(days=100)).isoformat())
        client=self.client(shift=40,binding=self.binding,enrollment=enrollment)
        server,remote,stop=self.server(client,saved)
        server.reconnect_owned_routes()
        native=launcher.resolve_service_binding(self.config(old),start=False)
        self.assertNotEqual(native['session_id'],old)
        self.assertEqual(native['anchors']['chatgpt']['page_id'],41)
        self.assertEqual(native['anchors']['deepseek']['page_id'],42)
        self.assertEqual(client.enrollment.verified_at,enrollment.verified_at)
        for provider,claim in native['binding_proofs'].items():
            profile.validate_claim(claim,binding_id=self.binding.binding_id,marker_sha256=self.binding.marker_sha256,
                evidence_sha256='a'*64,session_id=remote.session_id,provider=provider)
        log=server.log.read_text()
        self.assertNotIn('type_text',log);self.assertNotIn('press_key',log)

    def test_partial_installation_journal_preserves_same_marker_and_can_resume_fresh(self):
        client=self.client();server,remote,stop=self.server(client)
        inv=remote.call_tool('list_pages',{});remote.authorize_page(1,inv);remote.authorize_page(2,inv)
        original=client.enroll_owned_marker
        def partial(page,*args,**kwargs):
            if page==2:raise transport.TransportError('synthetic interruption before second install')
            return original(page,*args,**kwargs)
        with patch.object(client,'enroll_owned_marker',side_effect=partial):
            with self.assertRaises(transport.TransportError):remote.enroll_profile_markers(self.binding.public(),{'chatgpt':1,'deepseek':2})
        saved=service.load_profile_binding_state(self.root/'service.json')
        self.assertEqual(saved['state'],'prepared')
        self.assertIn('protocol_receipt',saved['routes']['chatgpt'])
        self.assertEqual(json.loads(self.store.read_text())['chatgpt'],self.binding.marker_text())
        stop()
        client=self.client(shift=40,binding=self.binding)
        server,remote,stop=self.server(client,saved)
        inv=remote.call_tool('list_pages',{})
        remote.enroll_profile_markers(self.binding.public(),{'chatgpt':41,'deepseek':42})
        self.assertEqual(service.load_profile_binding_state(self.root/'service.json')['state'],'enrolled')

    def test_reopen_launches_only_missing_saved_page_then_checks_own_marker(self):
        server,remote,stop=self.enrolled()
        (self.root/'pages.json').write_text(json.dumps({'1':self.enrollment.allowed_page_urls[0]}))
        server.launch_config={'synthetic':True}
        def reopen(config,binding,urls):
            self.assertEqual(urls,[self.enrollment.allowed_page_urls[1]])
            (self.root/'pages.json').write_text(json.dumps({'1':self.enrollment.allowed_page_urls[0],'2':urls[0]}))
            return {'method':'synthetic_launch','profile_proven':False}
        with patch.object(profile,'chrome_process_running',return_value=True),patch.object(profile,'launch_dedicated_profile_urls',side_effect=reopen) as opened:
            result=remote.reconnect_profile(reopen=True)
            self.assertEqual(set(result['routes']),{'chatgpt','deepseek'});self.assertEqual(opened.call_count,1)
            remote.reconnect_profile(reopen=True);self.assertEqual(opened.call_count,1)

    def test_wrong_binding_cannot_adopt_running_session(self):
        server,remote,stop=self.enrolled()
        config=self.config();config['devtools']['profile_marker_sha256']='b'*64
        with self.assertRaises(transport.TransportError):launcher.resolve_service_binding(config,start=False)

    def test_live_owned_page_navigation_is_preserved_before_saved_home_reopen(self):
        server,remote,stop=self.enrolled()
        final='https://chatgpt.com/c/real-current-job'
        (self.root/'pages.json').write_text(json.dumps({'1':final,'2':self.enrollment.allowed_page_urls[1]}))
        server.launch_config={'synthetic':True}
        with patch.object(profile,'chrome_process_running',return_value=True),patch.object(profile,'launch_dedicated_profile_urls') as opened:
            result=remote.reconnect_profile(reopen=True)
        opened.assert_not_called()
        self.assertEqual(result['routes']['chatgpt']['page_id'],1)
        self.assertEqual(result['routes']['chatgpt']['url'],final)
        saved=service.load_profile_binding_state(self.root/'service.json')
        self.assertEqual(saved['routes']['chatgpt']['resume_url'],final)
        stop()
        (self.root/'pages.json').write_text(json.dumps({'41':final,'42':self.enrollment.allowed_page_urls[1]}))
        client=self.client(shift=40,binding=self.binding)
        server,remote,stop=self.server(client,saved)
        result=remote.reconnect_profile()
        self.assertEqual(result['routes']['chatgpt']['page_id'],41)
        self.assertEqual(result['routes']['chatgpt']['url'],final)

    def test_pending_job_original_owned_page_takes_priority_over_later_home_anchor(self):
        server,remote,stop=self.enrolled()
        final='https://chatgpt.com/c/real-current-job'
        (self.root/'pages.json').write_text(json.dumps({'1':final,'2':self.enrollment.allowed_page_urls[1],
            '99':self.enrollment.allowed_page_urls[0]}))
        server.client.call_tool('list_pages',{})
        claim,_=server.client.read_owned_marker(99)
        server.routes['chatgpt']=claim;server._save_binding()
        result=remote.reconnect_profile(preferred={'chatgpt':{'session_id':remote.session_id,'page_id':1}})
        self.assertEqual(result['routes']['chatgpt']['page_id'],1)
        self.assertEqual(result['routes']['chatgpt']['url'],final)
        with self.assertRaises(transport.TransportError):
            remote.reconnect_profile(preferred={'chatgpt':{'session_id':remote.session_id,'page_id':10000}})

    def test_claim_rejects_changed_actual_marker_wire_result(self):
        server,remote,stop=self.enrolled()
        claim=json.loads(json.dumps(server.routes['chatgpt']))
        claim['protocol_receipt']['response_json']=claim['protocol_receipt']['response_json'].replace(self.binding.profile_id,'f'*64)
        with self.assertRaises(ValueError):profile.validate_claim(claim,binding_id=self.binding.binding_id,
            marker_sha256=self.binding.marker_sha256,evidence_sha256='a'*64,session_id=remote.session_id,provider='chatgpt')

    def test_dead_service_with_durable_original_proof_can_start_without_forging_timestamp(self):
        server,remote,stop=self.enrolled();stop()
        cfg=self.config()['devtools'];path=self.root/'config.json'
        value=json.loads(path.read_text());value['enrollment']['verified_at']=(datetime.now(timezone.utc)-timedelta(days=100)).isoformat()
        path.write_text(json.dumps(value));before=path.read_bytes()
        child=Mock(pid=99999999);child.poll.return_value=None;spawn=Mock(return_value=child)
        result=launcher.ensure_service(path,self.root/'service.json',start=True,wait_seconds=0,popen=spawn)
        self.assertEqual(result['status'],'service_starting');self.assertEqual(spawn.call_count,1)
        self.assertEqual(path.read_bytes(),before)


if __name__=='__main__':unittest.main()
