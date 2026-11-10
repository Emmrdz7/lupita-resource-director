"""Native bridge lifecycle: synthetic driver only, no browser/provider calls."""
import json
from pathlib import Path
import sys
import tempfile
import unittest
import uuid
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src/bridges/web_chat"))
import devtools_worker as worker


class FakeDriver:
    sends = 0
    preparations = 0
    fail_send = False
    bad_composer = False
    observed_status = "completed"

    def __init__(self, config, request):
        self.config, self.request = config, request
        self.source = {"provider": worker.TRANSPORT, "browser_family": "chrome", "profile_name": "Personal profile",
                       "transport_session_id": "native-session", "profile_evidence_sha256": "a" * 64,
                       "advisor": request["advisor"], "account_email": request["target"]["expected_email"],
                       "workspace_name": request["target"]["workspace_name"], "resource_group": request["target"]["resource_group"],
                       "tab_id": "7", "url": "https://chatgpt.com/"}

    def prepare(self, payload):
        type(self).preparations += 1
        return {"source": self.source, "account_verified": True, "mode_verified": True,
                "composer_text": "altered" if self.bad_composer else payload, "evidence_sha256": "b" * 64}

    def check_prepared(self, state, payload):
        return self.prepare(payload)

    def commit(self, state, payload):
        type(self).sends += 1
        if self.fail_send:
            raise RuntimeError("connection lost after click")
        return self.observe(state, payload)

    def observe(self, state, payload):
        return {"status": self.observed_status, "source": self.source,
                "answer": "Verified synthetic answer" if self.observed_status == "completed" else "",
                "evidence": {"verified": self.observed_status == "completed", "send_verified": True, "context_match": True}}

    def close(self):
        return {"transport": worker.TRANSPORT, "synthetic_test": True}


class NativeWorkerTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.config = {"transport": worker.TRANSPORT, "runtime_dir": self.temp.name, "allowed_projects": ["smurfit"],
                       "binding": {"browser_family": "chrome", "profile_name": "Personal profile", "extension_instance_id": "legacy-enrollment-not-native-evidence"},
                       "devtools": {"session_id": "native-session", "profile_evidence_sha256": "a" * 64},
                       "advisors": {"chatgpt-personal": {"enabled": True, "expected_email": "test@example.invalid",
                           "identity_controls": [{"role": "menuitem", "name": "Personal", "selected": True}], "account_menus": ["Account"]}},
                       "timeout_seconds": 60}
        self.request = {"id": str(uuid.uuid4()), "provider": "chatgpt", "advisor": "chatgpt-personal", "project": "smurfit",
                        "prompt": "Only synthetic test text.", "requested_mode": "chat", "deep_think": False}
        FakeDriver.sends, FakeDriver.preparations = 0, 0
        FakeDriver.fail_send, FakeDriver.bad_composer, FakeDriver.observed_status = False, False, "completed"

    def run_native(self, phase="send", request=None):
        return worker.run(request or self.request, self.config, phase=phase, driver_factory=FakeDriver)

    def commit_request(self, prepared):
        return {**self.request, "preparation_confirmation": {"preparation_sha256": prepared["pending_action"]["preparation_sha256"], "request_payload_hash": "c" * 64}}

    def test_prepare_commit_complete_and_never_send_twice(self):
        prepared = self.run_native()
        self.assertEqual(prepared["status"], "prepared", prepared)
        self.assertEqual(FakeDriver.sends, 0)
        committed = self.run_native("commit", self.commit_request(prepared))
        self.assertEqual(committed["status"], "completed", committed)
        self.assertEqual(committed["source"]["provider"], worker.TRANSPORT)
        again = self.run_native("commit", self.commit_request(prepared))
        self.assertEqual(again["status"], "completed")
        self.assertEqual(FakeDriver.sends, 1)

    def test_uncertain_send_can_only_be_observed(self):
        prepared = self.run_native()
        packet = self.commit_request(prepared)
        FakeDriver.fail_send = True
        self.assertEqual(self.run_native("commit", packet)["status"], "unknown_effect")
        FakeDriver.fail_send = False
        self.assertEqual(self.run_native("commit", packet)["status"], "completed")
        self.assertEqual(FakeDriver.sends, 1)

    def test_other_job_cannot_reuse_anchor_while_pending(self):
        self.assertEqual(self.run_native()["status"], "prepared")
        different = {**self.request, "id": str(uuid.uuid4())}
        self.assertEqual(self.run_native(request=different)["status"], "blocked")
        self.assertEqual(FakeDriver.preparations, 1)

    def test_full_composer_mismatch_prevents_send(self):
        FakeDriver.bad_composer = True
        self.assertEqual(self.run_native()["status"], "blocked")
        self.assertEqual(FakeDriver.sends, 0)

    def test_wrong_preparation_hash_prevents_send(self):
        prepared = self.run_native()
        packet = self.commit_request(prepared)
        packet["preparation_confirmation"]["preparation_sha256"] = "d" * 64
        self.assertEqual(self.run_native("commit", packet)["status"], "blocked")
        self.assertEqual(FakeDriver.sends, 0)

    def test_historical_uncertainty_is_not_replayed(self):
        self.config["devtools"]["blocked_request_ids"] = [self.request["id"]]
        self.assertEqual(self.run_native()["status"], "blocked")
        self.assertEqual(FakeDriver.preparations, 0)

    def test_pro_not_silently_downgraded_to_chat(self):
        self.request["requested_mode"] = "pro"
        self.assertEqual(self.run_native()["status"], "blocked")
        self.assertEqual(FakeDriver.preparations, 0)

    def test_explicitly_enabled_pro_still_requires_observed_pro_selection(self):
        self.request['requested_mode'] = 'pro'
        self.config['devtools']['enabled_modes'] = {'chatgpt': ['chat', 'pro']}
        self.assertEqual(self.run_native()['status'], 'blocked')
        self.assertEqual(FakeDriver.sends, 0)

    def test_research_plan_start_is_separate_durable_once_only_action(self):
        self.request['requested_mode'] = 'deep-research'
        self.config['devtools']['enabled_modes'] = {'chatgpt': ['chat', 'deep-research']}
        plan = {'kind': 'confirm_research_plan', 'plan_text': 'Research only the supplied synthetic public objective.',
                'control_name': 'Start research'}
        plan['plan_sha256'] = worker.digest(plan['plan_text'])
        class ResearchDriver(FakeDriver):
            starts = 0
            def prepare(this, payload):
                return {**super().prepare(payload), 'selected_mode': 'deep-research'}
            def commit(this, state, payload):
                type(this).sends += 1
                return {'status': 'action_required', 'answer': '', 'source': this.source,
                        'pending_action': plan,
                        'evidence': {'context_match': True, 'send_verified': True, 'plan_observed': True}}
            def check_plan(this, state, payload):
                return {'plan': plan, 'account_verified': True, 'mode_verified': True,
                        'context_match': True, 'source': this.source}
            def confirm_plan(this, state, payload):
                type(this).starts += 1
                raise RuntimeError('Connection lost after Start research')
        prepared = worker.run(self.request,self.config,phase='send',driver_factory=ResearchDriver)
        self.assertEqual(prepared['status'], 'prepared', prepared)
        committed = worker.run(self.commit_request(prepared),self.config,phase='commit',driver_factory=ResearchDriver)
        self.assertEqual(committed['status'], 'action_required', committed)
        confirmation = {**self.request, 'plan_confirmation': {'plan_sha256': plan['plan_sha256'], 'request_payload_hash': 'c'*64}}
        first = worker.run(confirmation,self.config,phase='confirm_plan',driver_factory=ResearchDriver)
        self.assertEqual(first['status'], 'unknown_effect', first)
        second = worker.run(confirmation,self.config,phase='confirm_plan',driver_factory=ResearchDriver)
        self.assertEqual(second['status'], 'completed', second)
        self.assertEqual(ResearchDriver.starts, 1)
        self.assertEqual(ResearchDriver.sends, 1)

    def test_research_plan_requires_original_dossier_hash(self):
        self.request['requested_mode'] = 'deep-research'
        self.config['devtools']['enabled_modes'] = {'chatgpt': ['deep-research']}
        request = {**self.request, 'plan_confirmation': {'plan_sha256':'a'*64, 'request_payload_hash':'c'*64}}
        result = worker.run(request,self.config,phase='confirm_plan',driver_factory=FakeDriver)
        self.assertEqual(result['status'], 'blocked')
        self.assertEqual(FakeDriver.sends, 0)

    def test_native_source_never_uses_legacy_extension_identity(self):
        prepared = self.run_native()
        source = prepared["source"]
        self.assertNotIn("extension_instance_id", source)
        self.assertTrue(worker.source_matches(source, self.config))
        self.assertFalse(worker.source_matches({**source, "provider": "codex-cua-extension"}, self.config))
        self.assertFalse(worker.source_matches({**source, "transport_session_id": "different"}, self.config))

    def test_provider_phase_is_exclusive(self):
        root = worker._runtime(self.config)
        guard = worker._PhaseLock(root / "chatgpt.phase.lock")
        try:
            result = self.run_native()
            self.assertEqual(result["status"], "blocked")
            self.assertEqual(FakeDriver.preparations, 0)
        finally:
            guard.close()

    def test_client_300_second_cap_preserves_180_second_research_phase(self):
        self.config["timeout_seconds"] = 300
        self.request["timeout_seconds"] = 180
        self.assertEqual(self.run_native()["status"], "prepared")

    def test_legacy_tab_reference_cannot_be_replayed_as_new_native_send(self):
        self.request["tab_id"] = "old-tab"
        self.assertEqual(self.run_native()["status"], "blocked")
        self.assertEqual(FakeDriver.preparations, 0)

    def test_deepseek_keyboard_envelope_has_no_submit_characters(self):
        self.request.update(provider='deepseek', prompt='Keep complete\nmultiline\r\nbrief\twith "quotes"')
        value = worker.send_text(self.request)
        self.assertFalse(any(char in value for char in '\r\n\t'))
        envelope = json.loads(value.split(' ', 1)[1])
        self.assertEqual(envelope['brief'], self.request['prompt'])
        self.assertEqual(envelope['request_uuid'], self.request['id'])

    def retirement_fixture(self, *, extra_key=None):
        self.config['devtools']['anchors'] = {'deepseek': {'display_name': 'Synthetic User'}}
        root = worker._runtime(self.config)
        identity = self.request['id']
        receipt_path = root / (identity + '.synthetic.receipts.json')
        snapshot = 'uid=1_0 RootWebArea "DeepSeek" url="https://chat.deepseek.com/"\n uid=1_1 textbox "Mensaje a DeepSeek"\n uid=1_2 "Synthetic User"'
        record = lambda name, args, body='': {'request_json': json.dumps({'jsonrpc':'2.0','id':1,'method':'tools/call','params':{'name':name,'arguments':args}}), 'response_json':json.dumps({'jsonrpc':'2.0','id':1,'result':{'content':[{'type':'text','text':body}]}})}
        rows = [record('take_snapshot', {'pageId':2}, snapshot), record('click', {'pageId':2,'uid':'1_2'}), record('take_snapshot', {'pageId':2}, snapshot)]
        if extra_key:
            rows.append(record('press_key', {'pageId':2,'key':extra_key}))
        receipt_path.write_text(json.dumps({'records':rows}), encoding='utf-8')
        last = {'id':identity,'provider':'deepseek','status':'blocked','phase':'commit','evidence':{'phase_send_count':0,'phase_fill_count':0},'diagnostics':{'native_transport':{'receipt_path':str(receipt_path),'receipt_sha256':'a'*64}}}
        state = {'transport':worker.TRANSPORT,'contract_hash':'b'*64,'last_result':last,'resume':{'prepared':True,'submission_attempt_verified':False,'submission_observed':False}}
        (root/(identity+'.state.json')).write_text(json.dumps(state), encoding='utf-8')
        (root/'deepseek.owner.json').write_text(json.dumps({'id':identity,'contract_hash':'b'*64}), encoding='utf-8')
        return root, identity

    def test_retire_proved_zero_send_keeps_historical_state_and_receipt(self):
        root, identity = self.retirement_fixture()
        original = (root/(identity+'.state.json')).read_bytes()
        with patch('devtools_receipts.validate_native_receipt', return_value=True):
            result = worker.abandon_before_send(identity,self.config,expected_receipt_sha256='a'*64,reason='Synthetic profile-cleared draft, no send')
        self.assertTrue(result['owner_released'])
        self.assertEqual((root/(identity+'.state.json')).read_bytes(),original)
        self.assertTrue((root/(identity+'.synthetic.receipts.json')).exists())
        self.assertTrue((root/(identity+'.abandoned-before-send.json')).exists())

    def test_retirement_refuses_any_enter_or_unverified_receipt(self):
        root, identity = self.retirement_fixture(extra_key='Enter')
        with patch('devtools_receipts.validate_native_receipt', return_value=True), self.assertRaises(worker.NativeWorkerError):
            worker.abandon_before_send(identity,self.config,expected_receipt_sha256='a'*64,reason='Synthetic')
        self.assertTrue((root/'deepseek.owner.json').exists())


if __name__ == "__main__":
    unittest.main()
