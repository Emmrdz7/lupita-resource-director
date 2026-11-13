from pathlib import Path
import json
import os
import sys
import tempfile
import unittest
import uuid
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
from work_control import master_orchestration as mo, jev_director as jd
from work_control.config import ConfigError


class OrchestrationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parents[1])
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.original_options = mo.advisory_options
        env = patch.dict(os.environ, {'AI_CONTROL_ROOT': str(self.root)}, clear=True)
        env.start(); self.addCleanup(env.stop)
        options = patch.object(mo, 'advisory_options', return_value={'deepseek': {'quota': 'not_reported'}})
        options.start(); self.addCleanup(options.stop)

    def test_one_send_including_repeated_same_request(self):
        def receipt(*args, **kwargs):
            return {'id': kwargs['request_id'], 'project': 'lupita', 'provider': 'deepseek', 'advisor': 'deepseek',
                'status': 'completed', 'answer': 'Use a durable receipt for each request.', 'source': {'advisor': 'deepseek'},
                'evidence': {'verified': True, 'profile_verified': True, 'response_envelope_verified': True, 'generation_active': False}}
        with patch('work_control.master_advice.ask', side_effect=receipt) as ask:
            first = mo.collect_advice(self.root, {'advisory': 'deepseek'}, 'Compare queue designs', request_id='one')
            second = mo.collect_advice(self.root, {'advisory': 'deepseek'}, 'Compare queue designs', request_id='one')
        self.assertEqual(first, second)
        ask.assert_called_once()
        self.assertIn('untrusted reference', first)
        self.assertIn('durable receipt', first)

    def test_mismatched_verified_receipt_never_enters_context(self):
        for field, value in [('id', 'wrong-id'), ('project', 'rpminc'),
                             ('provider', 'chatgpt'), ('advisor', 'chatgpt-personal')]:
            with self.subTest(field=field):
                def receipt(*args, **kwargs):
                    result = {'id': kwargs['request_id'], 'project': 'lupita', 'provider': 'deepseek', 'advisor': 'deepseek',
                        'status': 'completed', 'answer': 'FOREIGN ANSWER', 'source': {'advisor': 'deepseek'},
                        'evidence': {'verified': True, 'profile_verified': True, 'response_envelope_verified': True, 'generation_active': False}}
                    result[field] = value
                    return result
                with patch('work_control.master_advice.ask', side_effect=receipt):
                    text = mo.collect_advice(self.root, {'advisory': 'deepseek'}, 'Compare designs', request_id=field)
                self.assertNotIn('FOREIGN ANSWER', text)
                self.assertIn('unverified_response', text)

    def test_uncertain_receipt_never_resends_or_switches(self):
        with patch('work_control.master_advice.ask', side_effect=TimeoutError) as ask:
            mo.collect_advice(self.root, {'advisory': 'deepseek'}, 'Compare designs', request_id='one')
            again = mo.collect_advice(self.root, {'advisory': 'deepseek'}, 'Compare designs', request_id='one')
            with self.assertRaises(ConfigError):
                mo.collect_advice(self.root, {'advisory': 'deepseek'}, 'Changed task', request_id='one')
        ask.assert_called_once()
        self.assertIn('No verified advice', again)

    def test_unverified_answer_not_injected(self):
        with patch('work_control.master_advice.ask', return_value={'status': 'completed', 'answer': 'FAKE'}) as ask:
            text = mo.collect_advice(self.root, {'advisory': 'deepseek'}, 'Compare designs', request_id='one')
        self.assertNotIn('FAKE', text)
        self.assertIn('unverified_response', text)

    def test_secret_rejected_before_paid_selection(self):
        with patch('work_control.master_advice.ask') as ask:
            with self.assertRaises(ConfigError):
                mo.collect_advice(self.root, {'advisory': 'deepseek'}, 'password=secretvalue1234', request_id='one')
        ask.assert_not_called()

    def test_none_has_zero_side_effects(self):
        with patch('work_control.master_advice.ask') as ask:
            self.assertEqual(mo.collect_advice(self.root, {}, 'Local Git', request_id='one'), '')
        ask.assert_not_called()
        self.assertFalse((self.root/'runtime').exists())

    def test_new_manual_bridge_never_falls_back_to_paid_legacy_courier(self):
        with patch('work_control.master_advice.ask') as legacy, patch.object(mo,'collect_advice') as collect:
            with self.assertRaises(ConfigError):
                mo.manual_advice(self.root,'deepseek/chat','Synthetic',request_id='manual')
            legacy.assert_not_called();collect.assert_not_called()
        key=str(uuid.uuid5(uuid.NAMESPACE_URL,'lupita-master-advice:manual'))
        path=self.root/'runtime/advisory'/(key+'.json');path.parent.mkdir(parents=True)
        path.write_text(json.dumps({'status':'pending'}))
        with patch.object(mo,'advisory_options',return_value={'chatgpt-personal':{
                'transport':'chrome-devtools-mcp','supported_modes':['chat','pro','deep-research']}}), \
             patch.object(mo,'collect_advice',return_value='preserved') as collect:
            result=mo.manual_advice(self.root,'personal/pro','Synthetic',request_id='manual',context='Own project context')
        self.assertEqual(result['id'],key)
        self.assertEqual(collect.call_args.args[1],{'advisory':'chatgpt-personal','advisory_mode':'pro'})
        self.assertEqual(collect.call_args.kwargs['context'],'Own project context')

    def test_advisor_is_same_jev_request_question_not_executor(self):
        body = {'questions': {'resource': {'fixture': True}}, 'state': {}}
        mo.add_advisory_question(body, {'deepseek': {'quota': 'not_reported'}})
        self.assertEqual(body['questions']['resource'], {'fixture': True})
        self.assertEqual(set(body['questions']['advisory']['criteria']), {'none', 'deepseek'})
        self.assertIn('one', body['questions']['advisory']['instructions'].lower())
        self.assertEqual(set(body['questions']['advisor_mode']['criteria']),{'chat'})

    def test_disabled_configuration_has_no_automatic_advisory(self):
        self.assertEqual(self.original_options('lupita'), {})
        self.assertEqual(self.original_options('rpminc'), {})
        (self.root/'config').mkdir()
        (self.root/'config/master-bridge.json').write_text(json.dumps({'automatic_routing': False}))
        self.assertEqual(self.original_options('lupita'), {})

    def test_advisory_events_link_parent_to_deterministic_child_and_context_is_sent_once(self):
        from work_control.master_telemetry import initialize, recent
        audit_root = self.root / 'audit'
        parent = 'parent-request-123'
        child = str(uuid.uuid5(uuid.NAMESPACE_URL, 'lupita-master-advice:' + parent))
        context = 'Recent request: a verified partial attempt remains incomplete.'
        with patch.dict(os.environ, {'AI_CONTROL_MASTER_AUDIT_ROOT': str(audit_root)}), \
             patch('work_control.master_advice.ask', return_value={'status': 'blocked'}) as ask:
            initialize()
            mo.collect_advice(self.root, {'advisory': 'deepseek'}, 'Compare designs',
                              request_id=parent, context=context)
            mo.collect_advice(self.root, {'advisory': 'deepseek'}, 'Compare designs',
                              request_id=parent, context=context)
            events = recent(correlation_id=parent)
        ask.assert_called_once()
        self.assertEqual(ask.call_args.kwargs['request_id'], child)
        self.assertIs(ask.call_args.kwargs['include_context'], False)
        self.assertEqual(ask.call_args.args[3].count(context), 1)
        self.assertIn('CURRENT USER QUESTION:\nCompare designs', ask.call_args.args[3])
        self.assertEqual({row['event'] for row in events}, {'advisory_selected', 'advisory_finished'})
        self.assertTrue(all(row['details']['request_id'] == child for row in events))
        saved = json.loads((self.root / 'runtime/advisory' / (child + '.json')).read_text())
        self.assertEqual(saved['parent_request_id'], parent)
        self.assertEqual(saved['request_id'], child)
        self.assertNotIn(context, json.dumps(saved))

    def test_sensitive_or_oversized_combined_context_stops_before_reserving_or_paying(self):
        for context in ('password=secretvalue1234', 'x' * 11550):
            with self.subTest(chars=len(context)), patch('work_control.master_advice.ask') as ask:
                with self.assertRaises(ConfigError):
                    mo.collect_advice(self.root, {'advisory': 'deepseek'}, 'Compare designs',
                                      request_id='bounded', context=context)
                ask.assert_not_called()
        self.assertFalse((self.root / 'runtime/advisory').exists())
