import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
from work_control import master_advice
from work_control.config import ConfigError


class AdviceDispatchTests(unittest.TestCase):
    def setUp(self):
        self.contract = {'kind': 'browser_courier', 'advisor': 'deepseek',
                         'bridge_config_validated': True, 'installed_integrity': True,
                         'transport_config_validated': True, 'live_connection_checked': False,
                         'destination_identity_verified': False}
        preflight = patch.object(master_advice, '_courier_selection_contract', return_value=self.contract)
        self.preflight = preflight.start()
        self.addCleanup(preflight.stop)
        outcome = patch.object(master_advice, 'record_courier_outcome')
        self.outcome = outcome.start()
        self.addCleanup(outcome.stop)

    def test_jev_chooses_courier_and_context_is_advisory_data(self):
        routing = {'profiles': {'codex-a': {'agent': 'codex', 'pool': 'a'}, 'agy-b': {'agent': 'agy', 'pool': 'b'}},
                   'modes': {'review': [{'profile': 'codex-a'}, {'profile': 'agy-b'}]}}
        selected = {'account_pool_id': 'premium', 'model': 'selected-model', 'effort': 'low'}
        with patch.object(master_advice, 'assert_source_running'), \
             patch.object(master_advice, 'load_routing', return_value=routing), \
             patch.object(master_advice, 'expand_routing', side_effect=lambda data: data), \
             patch.object(master_advice, 'load_usage', return_value={}), \
             patch.object(master_advice, 'load_resource_config', return_value={}), \
             patch.object(master_advice.jev_director, 'choose', return_value=(selected, {})) as choose, \
             patch.object(master_advice, 'get_account', return_value={'home': '/selected/home'}), \
             patch.object(master_advice, 'MasterMemory') as memory, \
             patch.object(master_advice, 'MasterBridge') as bridge:
            memory.return_value.retrieve.return_value = {'available': True, 'context': 'Dated project context'}
            bridge.return_value.ask.return_value = {'status': 'RESPONSE_READY'}
            master_advice.ask(Path('.'), Path('.'), 'deepseek', 'Research an implementation', request_id='r')
        self.assertEqual([c['profile'] for c in choose.call_args.kwargs['candidates']], ['codex-a'])
        self.assertIsNone(choose.call_args.kwargs['shadow'])
        self.assertIs(choose.call_args.kwargs['allow_advisory'], False)
        self.assertEqual(choose.call_args.kwargs['selection_contract'], {**self.contract, 'operation': 'send_advice'})
        self.assertEqual(choose.call_args.kwargs['complexity'], 'complex')
        kwargs = bridge.return_value.ask.call_args.kwargs
        self.assertEqual(kwargs['courier_home'], '/selected/home')
        self.assertEqual(kwargs['courier_model'], 'selected-model')
        self.assertIn('Dated project context', bridge.return_value.ask.call_args.args[1])
        self.outcome.assert_called_once()
        self.assertEqual(self.outcome.call_args.kwargs['request_id'], 'r')
        self.assertEqual(self.outcome.call_args.kwargs['result'], {'status': 'RESPONSE_READY'})

    def test_jev_abstention_never_calls_browser_courier(self):
        with patch.object(master_advice, 'assert_source_running'), \
             patch.object(master_advice, 'load_routing', return_value={'profiles': {}, 'modes': {}}), \
             patch.object(master_advice, 'expand_routing', side_effect=lambda data: data), \
             patch.object(master_advice, 'load_usage', return_value={}), \
             patch.object(master_advice, 'load_resource_config', return_value={}), \
             patch.object(master_advice.jev_director, 'choose', side_effect=ConfigError('hold')), \
             patch.object(master_advice, 'MasterBridge') as bridge:
            with self.assertRaises(ConfigError):
                master_advice.ask(Path('.'), Path('.'), 'deepseek', 'Bounded task')
            bridge.assert_not_called()
            self.outcome.assert_not_called()

    def test_failed_local_preflight_stops_before_jev_or_browser(self):
        self.preflight.side_effect = ConfigError('Missing installed transport')
        with patch.object(master_advice, 'assert_source_running'), \
             patch.object(master_advice.jev_director, 'choose') as choose, \
             patch.object(master_advice, 'MasterBridge') as bridge:
            with self.assertRaisesRegex(ConfigError, 'Missing installed transport'):
                master_advice.ask(Path('.'), Path('.'), 'deepseek', 'Bounded task')
        choose.assert_not_called()
        bridge.assert_not_called()
        self.outcome.assert_not_called()

    def test_exception_records_reserved_request_once_and_preserves_original_error(self):
        selected = {'account_pool_id': 'premium', 'model': 'model', 'effort': 'low'}
        failure = TimeoutError('Courier response pending')
        self.outcome.side_effect = OSError('journal unavailable')
        with patch.object(master_advice, 'assert_source_running'), \
             patch.object(master_advice, 'load_routing', return_value={'profiles': {}, 'modes': {}}), \
             patch.object(master_advice, 'expand_routing', side_effect=lambda data: data), \
             patch.object(master_advice, 'load_usage', return_value={}), \
             patch.object(master_advice, 'load_resource_config', return_value={}), \
             patch.object(master_advice.jev_director, 'choose', return_value=(selected, {})), \
             patch.object(master_advice, 'get_account', return_value={'home': '/selected/home'}), \
             patch.object(master_advice, 'MasterMemory') as memory, \
             patch.object(master_advice, 'MasterBridge') as bridge:
            bridge.return_value.ask.side_effect = failure
            with self.assertRaises(TimeoutError) as caught:
                master_advice.ask(Path('.'), Path('.'), 'deepseek', 'Bounded task',
                                  request_id='reserved-request', include_context=False)
        self.assertIs(caught.exception, failure)
        memory.assert_not_called()
        bridge.return_value.ask.assert_called_once()
        self.outcome.assert_called_once()
        self.assertEqual(self.outcome.call_args.kwargs['request_id'], 'reserved-request')
        self.assertEqual(self.outcome.call_args.kwargs['error_type'], 'TimeoutError')
        self.assertIsNone(self.outcome.call_args.kwargs['result'])
        self.assertIn('OSError', failure.__notes__[0])


class CourierPreflightTests(unittest.TestCase):
    def test_local_validation_does_not_claim_connection_or_identity(self):
        with patch.object(master_advice, '_paths', return_value=(Path('fixture.json'), Path('runtime'))), \
             patch.object(master_advice, '_json', return_value={'advisors': {'deepseek': {'enabled': True}}}), \
             patch.object(master_advice, '_validate_config') as config, \
             patch.object(master_advice, '_integrity', return_value=True) as integrity, \
             patch.object(master_advice, '_desktop_cua_overrides', return_value=['validated']) as transport, \
             patch.object(master_advice, 'MasterBridge') as bridge:
            contract = master_advice._courier_selection_contract(Path('.'), Path('.'), 'deepseek')
        config.assert_called_once()
        integrity.assert_called_once()
        transport.assert_called_once()
        bridge.assert_not_called()
        self.assertTrue(contract['transport_config_validated'])
        self.assertIs(contract['live_connection_checked'], False)
        self.assertIs(contract['destination_identity_verified'], False)

    def test_disabled_destination_bad_integrity_or_missing_transport_fail_closed(self):
        for enabled, intact, error in ((False, True, None), (True, False, None),
                                       (True, True, ConfigError('transport unavailable'))):
            with self.subTest(enabled=enabled, intact=intact), \
                 patch.object(master_advice, '_paths', return_value=(Path('fixture.json'), Path('runtime'))), \
                 patch.object(master_advice, '_json', return_value={'advisors': {'deepseek': {'enabled': enabled}}}), \
                 patch.object(master_advice, '_validate_config'), \
                 patch.object(master_advice, '_integrity', return_value=intact), \
                 patch.object(master_advice, '_desktop_cua_overrides', side_effect=error):
                with self.assertRaises(ConfigError):
                    master_advice._courier_selection_contract(Path('.'), Path('.'), 'deepseek')
