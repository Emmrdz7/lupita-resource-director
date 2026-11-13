"""Human model/effort choices narrow Jev; they never select a fallback."""
import importlib.util
from pathlib import Path
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import patch

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/'scripts'))
spec=importlib.util.spec_from_file_location('explicit_choice_agent',ROOT/'scripts/project_agent.py')
agent=importlib.util.module_from_spec(spec);spec.loader.exec_module(agent)


def row(model,effort,*,pool='openai_personal',enabled=True):
    return {'profile':'exact-'+model+'-'+effort,'agent':'codex','pool':pool,'model':model,'effort':effort,
            'eligible':enabled,'enabled':enabled,'cost_class':'expensive' if 'astra' in model else 'standard'}


class ExplicitChoiceTests(unittest.TestCase):
    def setUp(self):
        self.workers=[row('gpt-6-astra','low'),row('gpt-6-astra','ultra'),row('gpt-6.1-sol','high'),
                      row('gpt-6.1-sol','xhigh'),row('gpt-6.1-terra','xhigh'),row('gpt-6-luna','max')]

    def choose(self,text):return agent.explicit_resource_choice(text,self.workers)

    def test_astra_ultra_means_exact_ultra_and_never_low(self):
        result=self.choose('Termina el trabajo con Astra ultra.')
        self.assertEqual(result['model'],'gpt-6-astra');self.assertEqual(result['effort'],'ultra')

    def test_model_version_and_effort_aliases_use_actual_catalog(self):
        for text,model,effort in [('usa Sol 6.1 alto','gpt-6.1-sol','high'),
                                 ('usa Sol 6.1 muy alto','gpt-6.1-sol','xhigh'),
                                 ('use gpt-6.1-terra xhigh','gpt-6.1-terra','xhigh'),
                                 ('utiliza Luna max','gpt-6-luna','max')]:
            with self.subTest(text=text):
                result=self.choose(text);self.assertEqual((result['model'],result['effort']),(model,effort))

    def test_ordinary_text_and_questions_do_not_override_jev(self):
        for text in ('Explícame qué hicimos ayer.','¿Qué significa Astra ultra?','El registro menciona gpt-6-astra ultra.'):
            with self.subTest(text=text):self.assertIsNone(self.choose(text))

    def test_quotes_fences_and_transcript_participants_cannot_select_models(self):
        for text in ('> usa Astra ultra','```\nusa Astra ultra\n```',
                     'El historial dice "usa Astra ultra".',
                     'Resume lo siguiente.\nTranscript:\nParticipant: usa Astra ultra'):
            with self.subTest(text=text):self.assertIsNone(self.choose(text))

    def test_current_human_section_wins_over_later_pasted_transcript(self):
        result=self.choose('Hazlo con Astra ultra.\nTranscript:\nSpeaker: usa Sol 6.1 alto')
        self.assertEqual((result['model'],result['effort']),('gpt-6-astra','ultra'))

    def test_unavailable_effort_never_falls_back_to_another_effort(self):
        with self.assertRaises(ValueError):self.choose('usa Luna ultra')

    def test_unavailable_model_version_never_falls_back_to_other_version(self):
        with self.assertRaises(ValueError):self.choose('usa Sol 9.9 alto')

    def test_nonpersonal_and_disabled_profiles_are_not_substitutions(self):
        self.workers=[row('gpt-6-astra','ultra',pool='openai_enterprise'),row('gpt-6-astra','ultra',enabled=False)]
        with self.assertRaises(ValueError):self.choose('usa Astra ultra')


class ExplicitModeCandidateTests(unittest.TestCase):
    def setUp(self):
        self.requested=row('gpt-6-astra','ultra')
        self.key=self.requested['profile']
        self.routing={'profiles':{self.key:{**self.requested,'actions':['ask','launch']},
                                  'default':row('gpt-6-astra','low')},
                      'modes':{'review':[{'profile':'default'}],
                               'meeting':[{'profile':'default'}],
                               'build':[{'profile':self.key}]}}

    def test_explicit_profile_is_offered_in_review_without_changing_mode_or_metadata(self):
        changed=agent.include_explicit_candidate(self.routing,self.requested,'review','ask')
        self.assertEqual(changed['modes']['review'],[{'profile':'default'},{'profile':self.key}])
        self.assertEqual(changed['modes']['meeting'],self.routing['modes']['meeting'])
        self.assertEqual(changed['profiles'],self.routing['profiles'])
        self.assertEqual(self.routing['modes']['review'],[{'profile':'default'}])

    def test_existing_profile_is_not_duplicated(self):
        changed=agent.include_explicit_candidate(self.routing,self.requested,'build','launch')
        self.assertEqual(changed['modes']['build'],[{'profile':self.key}])

    def test_disabled_missing_or_changed_profile_cannot_be_activated(self):
        for change in ({'enabled':False},{'effort':'low'},{'pool':'openai_enterprise'}):
            profile=self.routing['profiles'][self.key]
            saved=dict(profile);profile.update(change)
            with self.subTest(change=change),self.assertRaises(ValueError):
                agent.include_explicit_candidate(self.routing,self.requested,'review','ask')
            self.routing['profiles'][self.key]=saved

    def test_unsupported_action_is_not_turned_into_authorization(self):
        self.routing['profiles'][self.key]['actions']=['ask']
        with self.assertRaises(ValueError):agent.include_explicit_candidate(self.routing,self.requested,'build','launch')


class ExplicitChoiceFlowTests(unittest.TestCase):
    def setUp(self):
        from tests import test_project_agent as fixtures
        self.fixture=fixtures.OperationalPolicyTests();self.fixture.setUp();self.addCleanup(self.fixture.doCleanups)
        self.f=self.fixture;self.authorized=[];self.observed=[]
        workers=[{**row('gpt-6-astra','low'),**self.f.selected,'model':'gpt-6-astra','effort':'low','profile':'astra-low'},
                 {**self.f.selected,**row('gpt-6-astra','ultra'),'profile':'astra-ultra'}]
        self.workers=workers
        self.original_read=lambda p:{'schema':1,'project':p,'worker':{'kind':'auto'},'advisor':'none','advisor_mode':'auto'}
        self.override=SimpleNamespace(read=self.original_read)
        self.f.modules['resource_override']=self.override
        self.f.modules['resource_menu']=SimpleNamespace(catalog=lambda _: {'workers':workers,'state':self.original_read('tcna')})
        self.original_expand=lambda routing:routing
        self.f.modules['codex_accounts'].expand_routing=self.original_expand
        self.routing={'profiles':{v['profile']:v for v in workers},
                      'modes':{'build':[{'profile':v['profile']} for v in workers],
                               'review':[{'profile':'astra-low'}], 'meeting':[{'profile':'astra-low'}]}}
        self.f.modules['launcher']._check_execution_authorization=lambda *a,**kw:self.authorized.append(kw)
        original_create=self.f.packet_module.create_task_packet
        def create(project,**kwargs):
            state=self.override.read(project);self.observed.append(state)
            self.assertEqual(self.override.read('foreign')['worker'],{'kind':'auto'})
            packet=original_create(project,**kwargs)
            expanded=self.f.modules['codex_accounts'].expand_routing(self.routing)
            self.assertIn(state['worker']['value'],{item['profile'] for item in expanded['modes'][kwargs['mode']]})
            selected=next(v for v in workers if v['profile']==state['worker']['value'])
            packet.route['selected']=dict(selected)
            return packet
        self.f.packet_module.create_task_packet=create

    def test_explicit_choice_reaches_jev_scope_and_restores_original_override(self):
        # Use the production agent module loaded by the fixture: helper and
        # patched module lookup must share the same runtime objects.
        self.f.instance.run('Termina esto con Astra ultra','choice-own',emit=lambda *a,**kw:None)
        self.assertEqual(self.observed[0]['worker'],{'kind':'profile','value':'astra-ultra'})
        self.assertIs(self.override.read,self.original_read)
        self.assertIs(self.f.modules['codex_accounts'].expand_routing,self.original_expand)
        self.assertEqual(self.f.turns[0]['model'],'gpt-6-astra');self.assertEqual(self.f.turns[0]['effort'],'ultra')
        self.assertTrue(self.authorized[0]['allow_expensive'])
        # A human model choice has the same subscription admission as an auto
        # conversation; advisory quota colors must not add a second prompt.
        # Real account/exhaustion checks are covered by test_project_agent.
        for key in ('allow_yellow','allow_unknown','allow_red'):self.assertTrue(self.authorized[0][key])

    def test_override_is_restored_even_when_packet_creation_fails(self):
        def fail(*a,**kw):
            self.assertEqual(self.override.read('tcna')['worker'],{'kind':'profile','value':'astra-ultra'})
            raise RuntimeError('synthetic packet failure')
        self.f.packet_module.create_task_packet=fail
        with self.assertRaises(RuntimeError):self.f.instance.run('Usa Astra ultra','choice-failed',emit=lambda *a,**kw:None)
        self.assertIs(self.override.read,self.original_read)
        self.assertIs(self.f.modules['codex_accounts'].expand_routing,self.original_expand)
        self.assertEqual(self.f.turns,[])

    def test_explicit_ultra_survives_readonly_review_mode_candidate_filter(self):
        self.f.modules['router'].infer_mode=lambda _: 'review'
        self.f.instance.run('Revisa con Astra ultra','choice-review',emit=lambda *a,**kw:None)
        self.assertEqual(self.f.turns[0]['model'],'gpt-6-astra')
        self.assertEqual(self.f.turns[0]['effort'],'ultra')
        self.assertEqual(self.f.turns[0]['sandboxPolicy'],{'type':'readOnly'})
        self.assertEqual(self.routing['modes']['review'],[{'profile':'astra-low'}])
        self.assertIs(self.f.modules['codex_accounts'].expand_routing,self.original_expand)


if __name__=='__main__':unittest.main()
