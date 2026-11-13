"""AGY model eligibility and accounting are local, exact and provider-independent."""
import copy
import importlib
import importlib.util
import json
from pathlib import Path
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'src'))


def modules(folder, name):
    source = ROOT / folder
    if name not in sys.modules:
        spec = importlib.util.spec_from_file_location(name, source / '__init__.py', submodule_search_locations=[str(source)])
        module = importlib.util.module_from_spec(spec)
        sys.modules[name] = module
        spec.loader.exec_module(module)
    return lambda key: importlib.import_module(name + '.' + key)


class AgyResourceEntryTests(unittest.TestCase):
    def test_all_sources_keep_only_certified_generic_current_models_without_enabling_any(self):
        for folder, name in [('src/work_control', 'work_control'),
                             ('templates/project-cli-kit/src/work_control', '_agy_kit'),
                             ('profiles/personal/work_control', '_agy_personal'),
                             ('profiles/station/work_control', '_agy_station')]:
            with self.subTest(folder=folder):
                load = modules(folder, name)
                router, models = load('router'), load('agy_models')
                gate = SimpleNamespace(require_adapter_ready=lambda **kw: {'models': ['gemini-fixture-low']})
                base = {'agent': 'agy', 'pool': 'antigravity_gemini', 'model': 'gemini-fixture-low', 'effort': 'low', 'enabled': True}
                routing = {'profiles': {'current': base, 'disabled': {**base, 'enabled': False},
                    'wrong_pool': {**base, 'pool': 'antigravity_claude_gpt'},
                    'custom': {**base, 'agy_agent': 'flutter_a11y_agent'},
                    'retired': {**base, 'model': 'gemini-retired-low'},
                    'uncertified': {**base, 'model': 'gemini-uncertified-low'},
                    'codex': {'agent': 'codex', 'model': 'own-model', 'enabled': True}}, 'modes': {}}
                original = copy.deepcopy(routing)
                catalog = [{'id': 'gemini-fixture-low'}, {'id': 'gemini-uncertified-low'}]
                with patch.dict(sys.modules, {name + '.agy_controlled': gate}), \
                     patch.object(router, 'load_resource_config', return_value={}), \
                     patch.object(load('guard_state'), 'shared_root', return_value=ROOT/'fixture-control'), \
                     patch.object(models, 'load_catalog', return_value=catalog) as fetch:
                    result = router.filter_controlled_agy(routing, refresh=False)
                self.assertEqual(routing, original)
                self.assertTrue(result['profiles']['current']['enabled'])
                self.assertEqual(result['profiles']['codex'], original['profiles']['codex'])
                for key in ('disabled', 'custom', 'retired', 'uncertified', 'wrong_pool'):
                    self.assertFalse(result['profiles'][key]['enabled'], key)
                self.assertTrue(fetch.call_args.kwargs['cached_only'])

    def test_missing_certificate_does_not_probe_provider_or_remove_codex(self):
        load = modules('src/work_control', 'work_control')
        router, models = load('router'), load('agy_models')
        config = load('config')
        gate = SimpleNamespace(require_adapter_ready=lambda **kw: (_ for _ in ()).throw(config.ConfigError('not accepted')))
        routing = {'profiles': {'agy': {'agent': 'agy', 'model': 'gemini-fixture-low'}, 'codex': {'agent': 'codex'}}}
        with patch.dict(sys.modules, {'work_control.agy_controlled': gate}), patch.object(models, 'load_catalog') as fetch:
            result = router.filter_controlled_agy(routing)
        fetch.assert_not_called()
        self.assertFalse(result['profiles']['agy']['enabled'])
        self.assertEqual(result['profiles']['codex'], routing['profiles']['codex'])

    def test_retired_gpt_is_filtered_even_while_provider_still_advertises_it(self):
        accepted = ['gemini-fixture-low', 'claude-sonnet-5-5-medium', 'gpt-oss-120b-medium']
        for folder, name in [('src/work_control', 'work_control'),
                             ('templates/project-cli-kit/src/work_control', '_agy_kit'),
                             ('profiles/personal/work_control', '_agy_personal'),
                             ('profiles/station/work_control', '_agy_station')]:
            with self.subTest(folder=folder):
                load = modules(folder, name)
                router, models = load('router'), load('agy_models')
                gate = SimpleNamespace(require_adapter_ready=lambda **kw: {
                    'models': list(accepted), 'eligible_models': accepted[:2]})
                routing = {'profiles': {model: {'agent': 'agy', 'model': model,
                    'pool': 'antigravity_gemini' if model.startswith('gemini-') else 'antigravity_claude_gpt',
                    'enabled': True} for model in accepted}, 'modes': {}}
                routing['profiles']['codex'] = {'agent': 'codex', 'enabled': True}
                with patch.dict(sys.modules, {name + '.agy_controlled': gate}), \
                     patch.object(router, 'load_resource_config', return_value={}), \
                     patch.object(load('guard_state'), 'shared_root', return_value=ROOT/'fixture-control'), \
                     patch.object(models, 'load_catalog', return_value=[{'id': value} for value in accepted]):
                    result = router.filter_controlled_agy(routing, refresh=False)
                self.assertTrue(result['profiles'][accepted[0]]['enabled'])
                self.assertTrue(result['profiles'][accepted[1]]['enabled'])
                self.assertFalse(result['profiles'][accepted[2]]['enabled'])
                self.assertTrue(result['profiles']['codex']['enabled'])

    def test_normalized_completion_usage_is_measured_and_missing_is_unknown(self):
        load = modules('src/work_control', 'work_control')
        extract = load('resource_balancer')._extract_usage_metadata
        payload = {'type': 'turn.completed', 'turn_id': 'own-turn', 'usage': {'input_tokens': 15, 'output_tokens': 4}}
        for folder, name in [('templates/project-cli-kit/src/work_control', '_agy_kit'),
                             ('profiles/personal/work_control', '_agy_personal'),
                             ('profiles/station/work_control', '_agy_station')]:
            measured = modules(folder, name)('task_metrics').provider_tokens
            for parser in (lambda text: extract('agy', text).get('tokens', {}), lambda text: measured('agy', text)):
                with self.subTest(folder=folder):
                    value = parser(json.dumps({'type': 'tool.output', 'text': 'not accounting'}) + '\n' + json.dumps(payload))
                    self.assertEqual(value['input_tokens'], 15)
                    self.assertEqual(value['output_tokens'], 4)
                    self.assertEqual(parser(json.dumps({**payload, 'usage': {}})), {})
                    self.assertEqual(parser(json.dumps(payload) + '\n' + json.dumps(payload)), {})
                    self.assertEqual(parser(json.dumps({**payload, 'usage': {'input_tokens': float('inf')}})), {})


if __name__ == '__main__':
    unittest.main()
