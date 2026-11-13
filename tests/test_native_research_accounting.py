"""Native browser traffic is never charged to an imaginary Codex courier."""
from pathlib import Path
import sys
import unittest

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'src/bridges/web_chat'))
from research_broker import ResearchBroker


class NativeResearchAccountingTests(unittest.TestCase):
    def test_native_observation_has_no_model_courier_or_invented_web_quota(self):
        broker=object.__new__(ResearchBroker);broker.config={'transport':'chrome-devtools-mcp'}
        request={'advisor':'chatgpt-personal','provider':'chatgpt','requested_mode':'pro'}
        observed=broker._phase_observation(request,{'diagnostics':{'native_transport':{'receipt_sha256':'a'*64}},
            'evidence':{'phase_send_count':1},'usage':{'input_tokens':999}})
        self.assertEqual(observed['courier_resource'],'chrome-devtools-mcp')
        self.assertIs(observed['courier_launched'],False)
        self.assertIsNone(observed['usage_observation'])
        self.assertIsNone(observed['new_web_message'])
        self.assertEqual(observed['observed_submit_actions'],1)
        self.assertEqual(observed['evidence_sha256'],'a'*64)
        self.assertEqual(observed['web_quota'],'not_reported')

    def test_legacy_observation_preserves_real_reported_courier_usage(self):
        broker=object.__new__(ResearchBroker);broker.config={}
        result=broker._phase_observation({'advisor':'deepseek','provider':'deepseek','requested_mode':'chat'},
            {'diagnostics':{'courier_invocation':{'launched':True,'id':'real-turn'}},'usage':{'input_tokens':123}})
        self.assertEqual(result['courier_resource'],'codex_courier')
        self.assertIs(result['courier_launched'],True)
        self.assertEqual(result['usage_observation'],{'input_tokens':123})


if __name__=='__main__':unittest.main()
