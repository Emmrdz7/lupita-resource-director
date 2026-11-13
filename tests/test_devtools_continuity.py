"""UUID/draft/send continuity across transport restart, synthetic driver only."""
import json
from pathlib import Path
import unittest

import test_devtools_worker as fixtures
import devtools_worker as worker


class ContinuityDriver(fixtures.FakeDriver):
    session='first'
    wrong_account=False
    context_present=True
    def __init__(self,config,request):
        super().__init__(config,request)
        config['devtools']={**config['devtools'],'session_id':type(self).session}
        self.source.update(transport_session_id=type(self).session,tab_id='7' if type(self).session=='first' else '44',
            profile_binding_id=config['devtools']['profile_binding_id'])
        if type(self).wrong_account:self.source['account_email']='another@example.invalid'
    def check_resume(self,state,payload):
        if not type(self).context_present:raise worker.NativeWorkerError('exact context absent; never resend')
        return self.source


class DurableWorkerContinuityTests(unittest.TestCase):
    setUp=fixtures.NativeWorkerTests.setUp
    commit_request=fixtures.NativeWorkerTests.commit_request
    def setup_binding(self):
        self.config['devtools']['profile_binding_id']='f1111111-1111-4111-8111-111111111111'
        ContinuityDriver.session='first';ContinuityDriver.sends=0;ContinuityDriver.preparations=0
        ContinuityDriver.wrong_account=False;ContinuityDriver.fail_send=False;ContinuityDriver.context_present=True
    def run_phase(self,phase='send',request=None):
        return worker.run(request or self.request,self.config,phase=phase,driver_factory=ContinuityDriver)
    def test_prepared_draft_same_identity_can_commit_once_after_restart(self):
        self.setup_binding();prepared=self.run_phase();packet=self.commit_request(prepared)
        original_hash=packet['preparation_confirmation']['preparation_sha256']
        ContinuityDriver.session='second'
        result=self.run_phase('commit',packet)
        self.assertEqual(result['status'],'completed',result)
        self.assertEqual(ContinuityDriver.sends,1)
        state=json.loads((Path(self.temp.name)/'devtools-worker'/(self.request['id']+'.state.json')).read_text())
        self.assertEqual(state['resume']['preparation_sha256'],original_hash)
        self.assertEqual(state['resume']['tab_id'],'44')
        self.assertEqual(state['transport_history'][0]['previous_source']['transport_session_id'],'first')
        self.assertEqual(self.run_phase('commit',packet)['status'],'completed')
        self.assertEqual(ContinuityDriver.sends,1)
    def test_uncertain_send_is_only_observed_after_restart_no_new_send_or_uuid(self):
        self.setup_binding();prepared=self.run_phase();packet=self.commit_request(prepared)
        ContinuityDriver.fail_send=True
        self.assertEqual(self.run_phase('commit',packet)['status'],'unknown_effect')
        intent=Path(self.temp.name)/'devtools-worker'/(self.request['id']+'.commit-intent.json')
        before=intent.read_bytes();ContinuityDriver.fail_send=False;ContinuityDriver.session='second'
        result=self.run_phase('commit',packet)
        self.assertEqual(result['status'],'completed',result)
        self.assertEqual(result['id'],self.request['id']);self.assertEqual(intent.read_bytes(),before)
        self.assertEqual(ContinuityDriver.sends,1)
    def test_changed_identity_after_restart_blocks_commit(self):
        self.setup_binding();prepared=self.run_phase();packet=self.commit_request(prepared)
        ContinuityDriver.session='second';ContinuityDriver.wrong_account=True
        self.assertEqual(self.run_phase('commit',packet)['status'],'blocked')
        self.assertEqual(ContinuityDriver.sends,0)
    def test_unknown_old_send_without_full_context_stays_unknown(self):
        self.setup_binding();prepared=self.run_phase();packet=self.commit_request(prepared)
        ContinuityDriver.fail_send=True;self.run_phase('commit',packet)
        ContinuityDriver.fail_send=False;ContinuityDriver.session='second';ContinuityDriver.context_present=False
        result=self.run_phase('commit',packet)
        self.assertEqual(result['status'],'unknown_effect')
        self.assertEqual(ContinuityDriver.sends,1)


if __name__=='__main__':unittest.main()
