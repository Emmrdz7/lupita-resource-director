"""Native delivery needs preserved wire evidence, not CUA-shaped success flags."""
from copy import deepcopy
from datetime import datetime, timezone
import hashlib
import importlib
import importlib.util
import json
from pathlib import Path
import shutil
import time
import unittest
from unittest.mock import patch
import uuid

from tests import test_project_bridge_orchestration as fixtures


SOURCE = Path(__file__).resolve().parents[1] / 'src/bridges/web_chat/devtools_receipts.py'
spec = importlib.util.spec_from_file_location('tested_native_receipts', SOURCE)
receipts = importlib.util.module_from_spec(spec)
spec.loader.exec_module(receipts)


class NativeBridgeReceiptTests(unittest.TestCase):
    def setUp(self):
        self.fixture = fixtures.ProjectBridgeOrchestrationTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.root, self.bridge = self.fixture.bridge_root, self.fixture.bridge
        self.research = importlib.import_module(self.fixture.package + '.bridge_research')
        self.config = deepcopy(self.fixture.target)
        self.config.update(transport='chrome-devtools-mcp', runtime_dir=str(self.root / 'runtime/worker'),
            devtools={'session_id': str(uuid.uuid4()), 'profile_evidence_sha256': 'a' * 64,
                      'state_file': str(self.root / 'runtime/service/session.json')})
        self.config['binding'].pop('extension_instance_id')
        shutil.copyfile(SOURCE, self.root / SOURCE.name)
        (self.root / 'manifest.json').write_text(json.dumps({'files': [
            {'path': SOURCE.name, 'sha256': hashlib.sha256(SOURCE.read_bytes()).hexdigest()}]}))
        self.identifier = str(uuid.uuid4())
        self.current = datetime.now(timezone.utc).isoformat()
        self.raw = {'id': self.identifier, 'project': 'tcna', 'provider': 'chatgpt',
            'advisor': 'chatgpt-personal', 'requested_mode': 'chat', 'status': 'completed',
            'source': {'provider': 'chrome-devtools-mcp', 'browser_family': 'chrome',
                'profile_name': 'Synthetic', 'transport_session_id': self.config['devtools']['session_id'],
                'profile_evidence_sha256': 'a' * 64, 'advisor': 'chatgpt-personal', 'tab_id': '7',
                'url': 'https://chatgpt.com/c/synthetic', 'workspace_name': 'Personal',
                'account_email': 'fixture@example.invalid'},
            'evidence': {'verified': True, 'profile_verified': True, 'mode_verified': True,
                'account_verified': True, 'context_match': True, 'send_verified': True,
                'request_id': self.identifier, 'requested_mode': 'chat'},
            'answer': 'Synthetic complete answer.', 'resume': {'contract_hash': 'b' * 64}}
        self.snapshot = ('uid=1_0 RootWebArea "ChatGPT" url="https://chatgpt.com/c/synthetic"\n'
            f'uid=1_1 StaticText "BEGIN_WEB_CHAT_RESPONSE:{self.identifier}"\n'
            'uid=1_2 StaticText "Synthetic complete answer."\n'
            f'uid=1_3 StaticText "END_WEB_CHAT_RESPONSE:{self.identifier}"\nuid=1_4 button "Copy"')

    def write_receipt(self, phase='observe', suffix='fixture'):
        path = Path(self.config['runtime_dir']) / 'devtools-worker' / (self.identifier + '.' + suffix + '.receipts.json')
        path.parent.mkdir(parents=True, exist_ok=True)
        bundle = {'schema': 1, 'transport': 'chrome-devtools-mcp', 'request_id': self.identifier,
            'contract_hash': self.raw['resume']['contract_hash'], 'phase': phase, 'session_id': self.config['devtools']['session_id'],
            'profile_evidence_sha256': 'a' * 64, 'source': self.raw['source'],
            'result': receipts.result_payload(self.raw), 'records': [{
                'session_id': self.config['devtools']['session_id'], 'profile_evidence_sha256': 'a' * 64,
                'observed_at': self.current,
                'request_json': json.dumps({'jsonrpc': '2.0', 'id': 1, 'method': 'tools/call',
                    'params': {'name': 'take_snapshot', 'arguments': {'pageId': 7}}}),
                'response_json': json.dumps({'jsonrpc': '2.0', 'id': 1,
                    'result': {'content': [{'type': 'text', 'text': self.snapshot}]}})}]}
        for index,snapshot in enumerate(getattr(self,'extra_snapshots',[]),2):
            record=deepcopy(bundle['records'][0]);request=json.loads(record['request_json']);request['id']=index
            response=json.loads(record['response_json']);response['id']=index;response['result']['content'][0]['text']=snapshot
            record.update(request_json=json.dumps(request),response_json=json.dumps(response));bundle['records'].append(record)
        path.write_text(json.dumps(bundle), encoding='utf-8')
        sha = hashlib.sha256(path.read_bytes()).hexdigest()
        self.raw['evidence']['native_receipt_sha256'] = sha
        self.raw['diagnostics'] = {'native_transport': {'transport': 'chrome-devtools-mcp',
            'session_id': self.config['devtools']['session_id'], 'request_id': self.identifier,
            'phase': phase, 'receipt_path': str(path), 'receipt_sha256': sha}}
        return path, bundle

    def valid(self):
        return receipts.validate_native_receipt(self.raw, self.config, bridge_root=self.root)

    def test_real_shaped_correlated_wire_file_allows_delivery_but_not_factual_verification(self):
        self.write_receipt()
        self.assertTrue(self.valid())
        result = self.research._receipt(self.raw, 'tcna', 'chatgpt-personal', self.identifier, self.config, self.root)
        self.assertEqual('ready', result['status'])
        self.assertFalse(result['verified'])
        self.assertEqual(1, result['activity']['responses_completed'])
        request = {'request_id': self.identifier, 'project': 'tcna', 'provider': 'chatgpt', 'advisor': 'chatgpt-personal'}
        self.assertEqual('ready', self.bridge._validated_result(self.raw, request, self.config, 1, self.root)['status'])

    def test_success_flags_without_file_or_with_altered_file_never_certify(self):
        self.assertFalse(self.valid())
        path, _ = self.write_receipt()
        path.write_bytes(path.read_bytes() + b' ')
        self.assertFalse(self.valid())
        self.assertEqual('unknown_effect', self.research._receipt(self.raw, 'tcna', 'chatgpt-personal', self.identifier, self.config, self.root)['status'])

    def test_fragmented_native_markers_require_adjacent_assistant_nodes(self):
        self.snapshot=('uid=1_0 RootWebArea "ChatGPT" url="https://chatgpt.com/c/synthetic"\n'
            'uid=59_8 heading "ChatGPT dijo:" level="4"\n'
            'uid=59_9 "BEGIN_WEB_CHAT_RESPONSE"\nuid=59_10 ":'+self.identifier+'"\n'
            'uid=59_12 "Synthetic complete answer."\n'
            'uid=59_15 "END_WEB_CHAT_RESPONSE"\nuid=59_16 ":'+self.identifier+'"\n'
            'uid=59_17 button "Copiar"\nuid=59_19 textbox "Pregunta a ChatGPT"')
        self.write_receipt();self.assertTrue(self.valid())
        self.snapshot=self.snapshot.replace('ChatGPT dijo:','Tú dijiste:')
        self.write_receipt();self.assertFalse(self.valid())

    def test_readonly_precommit_proof_never_certifies_modes_or_any_send(self):
        self.config['devtools']['enabled_modes']={'chatgpt':['chat','deep-research']}
        self.raw.update(status='blocked',phase='commit',answer='',requested_mode='deep-research')
        self.raw['evidence'].update(requested_mode='deep-research',phase_fill_count=0,phase_send_count=0,phase_plan_start_count=0)
        self.snapshot=('uid=1_0 RootWebArea "ChatGPT" url="https://chatgpt.com/c/synthetic"\n'
            'uid=1_2 textbox "Pregunta a ChatGPT" value="WEB_CHAT_REQUEST:'+self.identifier+'"')
        self.write_receipt(phase='commit')
        self.assertFalse(self.valid())
        self.assertTrue(receipts.validate_native_receipt(self.raw,self.config,bridge_root=self.root,_allow_readonly_block=True))
        self.raw['evidence']['phase_send_count']=1;self.write_receipt(phase='commit')
        self.assertFalse(receipts.validate_native_receipt(self.raw,self.config,bridge_root=self.root,_allow_readonly_block=True))

    def test_pro_requires_real_power_selection_not_only_requested_mode(self):
        self.config['devtools']['enabled_modes'] = {'chatgpt':['chat','pro']}
        self.raw['requested_mode'] = 'pro'
        self.raw['evidence']['requested_mode'] = 'pro'
        self.write_receipt()
        self.assertFalse(self.valid())
        self.snapshot += '\nuid=1_8 menuitem "Potencia" description="Pro, 5 de 5. Usa las teclas de flecha izquierda y derecha para ajustar la potencia." focusable focused keyshortcuts="ArrowLeft ArrowRight"'
        self.raw['evidence'].update(selected_mode='pro', mode_selection={'mode':'pro', 'kind':'native_power_menu',
            'label':'Pro', 'value':5, 'observation_sha256':hashlib.sha256(self.snapshot.encode()).hexdigest()})
        self.write_receipt()
        self.assertTrue(self.valid())
        self.snapshot = self.snapshot.replace('Pro, 5 de 5.', 'Alta, 3 de 5.')
        self.raw['evidence']['mode_selection']['observation_sha256'] = hashlib.sha256(self.snapshot.encode()).hexdigest()
        self.write_receipt()
        self.assertFalse(self.valid())

    def test_research_collection_references_only_its_own_immutable_mode_preparation(self):
        self.config['devtools']['enabled_modes'] = {'chatgpt':['chat','deep-research']}
        final_snapshot = self.snapshot
        self.raw['requested_mode'] = 'deep-research'
        self.raw['evidence']['requested_mode'] = 'deep-research'
        self.raw.update(status='prepared', answer='')
        self.snapshot = ('uid=1_0 RootWebArea "ChatGPT" url="https://chatgpt.com/c/synthetic"\n'
            ' uid=1_1 textbox "Pregunta a ChatGPT" value="WEB_CHAT_REQUEST:' + self.identifier + '\nInvestigación avanzada "\n'
            '  uid=1_2 image "Investigación avanzada" url="https://chatgpt.com/images/ecosystem/apps/deep_research_app/icon.png"')
        selection = {'mode':'deep-research', 'kind':'native_research_chip', 'label':'Investigación avanzada',
                     'observation_sha256':hashlib.sha256(self.snapshot.encode()).hexdigest()}
        self.raw['evidence'].update(selected_mode='deep-research', mode_selection=selection)
        self.write_receipt(phase='send', suffix='preparation')
        self.assertTrue(self.valid())
        reference = deepcopy(self.raw['diagnostics']['native_transport'])
        self.raw.update(status='completed', answer='Synthetic complete answer.')
        self.raw['evidence']['mode_preparation_proof'] = reference
        self.snapshot = (final_snapshot.split('\n',1)[0]+'\nuid=2_0 button "Cerrar visualizador"\n'
            'uid=2_1 Iframe "Investigación avanzada"\n  uid=2_2 button "Exportar"\n  uid=2_3 button "Fuentes y actividad"\n'
            '\n'.join('  '+line for line in final_snapshot.split('\n')[1:]))
        terminal=(final_snapshot.split('\n',1)[0]+'\nuid=3_1 Iframe "Investigación avanzada"\n'
            '  uid=3_2 "Investigación completada en 2m · "\n  uid=3_3 button "Ampliar"\n'
            '  uid=3_4 button "BEGIN_WEB_CHAT_RESPONSE:'+self.identifier+' Preview"')
        self.extra_snapshots=[terminal]
        self.raw['evidence'].update(research_delivery={'terminal_snapshot_sha256':hashlib.sha256(terminal.encode()).hexdigest(),
            'expanded_snapshot_sha256':hashlib.sha256(self.snapshot.encode()).hexdigest(),
            'report_sha256':hashlib.sha256(self.raw['answer'].encode()).hexdigest()},
            factual_verification=False,quality_flags=['factual_accuracy_not_verified'])
        self.write_receipt()
        self.assertTrue(self.valid())
        self.raw['evidence']['mode_preparation_proof']['receipt_sha256'] = 'd'*64
        self.write_receipt()
        self.assertFalse(self.valid())

    def test_cross_session_profile_account_result_and_path_rejected(self):
        self.write_receipt()
        original = deepcopy(self.raw)
        for key, value in [('transport_session_id', 'wrong'), ('profile_name', 'Other'),
                           ('account_email', 'other@example.invalid'), ('provider', 'codex-cua-extension')]:
            self.raw = deepcopy(original);self.raw['source'][key] = value
            self.assertFalse(self.valid(), key)
        self.raw = deepcopy(original);self.raw['answer'] = 'Unobserved replacement answer'
        self.assertFalse(self.valid())
        self.raw = deepcopy(original);self.raw['diagnostics']['native_transport']['receipt_path'] = str(self.root / 'outside.json')
        self.assertFalse(self.valid())

    def test_missing_same_snapshot_markers_and_wrong_rpc_correlation_rejected(self):
        self.snapshot = self.snapshot.replace('END_WEB_CHAT_RESPONSE:', 'NOT_THE_END:')
        self.write_receipt()
        self.assertFalse(self.valid())
        self.snapshot += '\nEND_WEB_CHAT_RESPONSE:' + self.identifier
        path, bundle = self.write_receipt()
        reply = json.loads(bundle['records'][0]['response_json']);reply['id'] = 999
        bundle['records'][0]['response_json'] = json.dumps(reply)
        path.write_text(json.dumps(bundle), encoding='utf-8')
        sha = hashlib.sha256(path.read_bytes()).hexdigest()
        self.raw['evidence']['native_receipt_sha256'] = sha
        self.raw['diagnostics']['native_transport']['receipt_sha256'] = sha
        self.assertFalse(self.valid())

    def test_prepared_commit_requires_native_proof_and_sealed_verifier(self):
        self.raw.update(status='prepared', answer='')
        self.raw['evidence'].update(verified=False, send_verified=False, prepared=True, preparation_verified=True)
        self.raw['pending_action'] = {'kind': 'commit_prepared_request', 'preparation_sha256': 'c' * 64}
        self.snapshot += '\nuid=1_6 textbox value="WEB_CHAT_REQUEST:' + self.identifier + '"'
        self.assertIsNone(self.research._commit_hash(self.raw, 'tcna', 'chatgpt-personal', self.identifier, self.config, self.root))
        self.write_receipt()
        self.assertEqual('c' * 64, self.research._commit_hash(self.raw, 'tcna', 'chatgpt-personal', self.identifier, self.config, self.root))
        (self.root / SOURCE.name).write_bytes(SOURCE.read_bytes() + b'\n')
        self.assertIsNone(self.research._commit_hash(self.raw, 'tcna', 'chatgpt-personal', self.identifier, self.config, self.root))

    def health(self, *, age=0):
        observed = datetime.fromtimestamp(time.time() - age, timezone.utc).isoformat()
        base = Path(self.config['devtools']['state_file']).parent
        proof = base / 'devtools-health' / 'fixture.json';proof.parent.mkdir(parents=True, exist_ok=True)
        payload = {'schema': 1, 'transport': 'chrome-devtools-mcp', 'observed_at': observed,
            'evidence_source': 'chrome_devtools_mcp_service', 'profile_name': 'Synthetic',
            'profile_evidence_sha256': 'a' * 64, 'session_id': self.config['devtools']['session_id'],
            'running': True, 'approved_page_ids': [7, 8], 'last_protocol_receipt': {
                'transport': 'chrome-devtools-mcp', 'session_id': self.config['devtools']['session_id'],
                'profile_evidence_sha256': 'a' * 64, 'method': 'tools/call', 'tool': 'list_pages',
                'rpc_error': False, 'tool_error': False, 'request_sha256': 'b' * 64,
                'response_sha256': 'c' * 64, 'observed_at': observed}}
        proof.write_text(json.dumps(payload))
        row = {k: payload[k] for k in ('schema', 'observed_at', 'evidence_source', 'profile_name',
                                      'profile_evidence_sha256', 'session_id')}
        row.update(status='ready', proof_path=str(proof), proof_sha256=hashlib.sha256(proof.read_bytes()).hexdigest())
        (base / 'devtools-transport-health.json').write_text(json.dumps(row))
        return proof

    def test_native_health_uses_actual_separate_file_and_preserves_work_denial(self):
        legacy = self.root / 'runtime/transport-health.json';legacy.parent.mkdir(parents=True)
        legacy.write_text(json.dumps({'schema': 1, 'status': 'browser_access_disabled',
            'evidence_source': 'cua_get_state', 'proof_sha256': 'f' * 64, 'observed_at': self.current}))
        before = legacy.read_bytes()
        self.assertEqual('native_transport_unverified', self.bridge.transport_health(self.root, config=self.config)['status'])
        self.health()
        native = self.bridge.transport_health(self.root, config=self.config)
        self.assertEqual('ready', native['status']);self.assertTrue(native['fresh'])
        (self.root / 'tcna.json').write_text(json.dumps(self.config))
        catalog = self.bridge.advisory_catalog('tcna', 'plan', root=self.root,
            policy_path=self.fixture.config_dir / 'bridge-director.json')
        self.assertTrue(catalog['enabled'])
        self.assertEqual(['chat'], catalog['supported_modes'])
        self.assertEqual('browser_access_disabled', self.bridge.transport_health(self.root)['status'])
        self.assertEqual(before, legacy.read_bytes())
        self.health(age=901)
        self.assertFalse(self.bridge.transport_health(self.root, config=self.config)['fresh'])

    def test_native_missing_tampered_or_wrong_session_health_does_not_add_advisors(self):
        kwargs = dict(project='tcna', task_kind='research', complexity='complex', mode='plan',
                      policy=self.fixture.policy, config=self.config)
        self.assertEqual('native_transport_not_verified', self.bridge.plan_advice(**kwargs)['reason'])
        proof = self.health();proof.write_bytes(proof.read_bytes() + b' ')
        self.assertEqual('native_transport_unverified', self.bridge.transport_health(self.root, config=self.config)['status'])
        self.health();self.config['devtools']['session_id'] = 'other-session'
        self.assertEqual('native_transport_unverified', self.bridge.transport_health(self.root, config=self.config)['status'])

    def test_footer_all_five_projects_uses_native_health_without_inventing_counts(self):
        path = Path(__file__).resolve().parents[1] / 'templates/project-cli-kit/statusline/usage_status.py'
        spec = importlib.util.spec_from_file_location('tested_native_footer', path)
        footer = importlib.util.module_from_spec(spec);spec.loader.exec_module(footer)
        projects = ('rpminc', 'personal', 'station', 'tcna', 'smurfit')
        for project in projects:
            (self.root / (project + '.json')).write_text(json.dumps({**self.config, 'allowed_projects': [project]}))
        self.health()
        old = self.root / 'runtime/transport-health.json'
        old.write_text(json.dumps({'schema': 1, 'status': 'browser_access_disabled',
            'evidence_source': 'cua_get_state', 'observed_at': self.current, 'proof_sha256': 'f' * 64}))
        counters = {'sources': {'chatgpt_personal': {'requests_submitted': 9000, 'responses_completed': 8999}},
                    'projects': {project: {'sources': {'chatgpt_personal': {
                        'requests_submitted': 2, 'responses_completed': 1}}} for project in projects}}
        (self.root / 'runtime/usage-status.json').write_text(json.dumps(counters))
        snapshot = footer.bridge_snapshot(self.root)
        self.assertEqual(set(projects), set(snapshot['transport_health_by_project']))
        for project in projects:
            with patch.object(footer, 'disabled_accounts', return_value={'enterprise', 'enterprise_standard'}):
                rendered = footer.render_footer({}, {}, {}, {}, snapshot, project=project, color=False, jev_usage={})
            row = next(line for line in rendered.splitlines() if line.startswith('BRIDGE GPT PERSONAL:'))
            self.assertIn('consultas enviadas: 2 | respuestas: 1', row)
            self.assertNotIn('9000', row)
            self.assertNotIn('permiso Work', row)
            self.assertNotIn('CONECTADO', row)  # Process health is not account/delivery evidence.
        self.health(age=901)
        refreshed = footer.bridge_snapshot(self.root)
        with patch.object(footer, 'disabled_accounts', return_value={'enterprise', 'enterprise_standard'}):
            stale = footer.render_footer({}, {}, {}, {}, refreshed, project='smurfit', color=False, jev_usage={})
        self.assertIn('conexión Chrome pendiente de revalidar', stale)
        self.assertNotIn('permiso Work', stale)


if __name__ == '__main__':
    unittest.main()
