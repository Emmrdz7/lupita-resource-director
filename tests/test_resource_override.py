"""Real selection constraints, local menus and own-human hook; no provider calls."""
import importlib
import importlib.util
import json
from pathlib import Path
import sys
import tempfile
import unittest
import uuid
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
KIT = ROOT / 'templates/project-cli-kit'


class ResourceOverrideTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(); self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve(); self.config_dir = self.root/'config'
        self.package = 'resource_menu_fixture_' + uuid.uuid4().hex
        source = KIT/'src/work_control'
        spec = importlib.util.spec_from_file_location(self.package, source/'__init__.py', submodule_search_locations=[str(source)])
        module = importlib.util.module_from_spec(spec); sys.modules[self.package] = module; spec.loader.exec_module(module)
        self.config = importlib.import_module(self.package+'.config')
        self.override = importlib.import_module(self.package+'.resource_override')
        self.menu = importlib.import_module(self.package+'.resource_menu')
        self.front = importlib.import_module(self.package+'.frontdoor_dispatch')
        self.jd = importlib.import_module(self.package+'.jev_director')
        self.bridge = importlib.import_module(self.package+'.bridge_director')
        self.authority = importlib.import_module(self.package+'.authority')
        for target, name, value in [(self.config, 'config_dir', self.config_dir),
                                    (self.config, 'control_root', self.root),
                                    (self.override, 'config_dir', self.config_dir)]:
            mock = patch.object(target, name, return_value=value); mock.start(); self.addCleanup(mock.stop)
        mock = patch.object(self.menu, 'normalize_project', side_effect=lambda p:p); mock.start(); self.addCleanup(mock.stop)
        mock = patch.object(self.authority, 'worker_context', return_value=False); mock.start(); self.addCleanup(mock.stop)
        self.rows = [dict(profile='small-low',pool='openai_personal',agent='codex',model='small',effort='low'),
                     dict(profile='large-high',pool='antigravity_gemini',agent='agy',model='large',effort='high')]

    def write(self, worker=None, advisor='auto', project='fixture'):
        return self.override.write(project, worker or {'kind':'auto'}, advisor,
            eligible_workers=self.rows, eligible_advisors={'chatgpt-personal':{},'deepseek':{}})

    def loader(self, project):
        return {'project':project, 'workers':self.rows, 'advisors':{'deepseek':{},'chatgpt-personal':{}},
                'advisor_modes':{'deepseek':['chat'],'chatgpt-personal':['chat','pro','deep-research']},
                'state':self.override.read(project), 'state_error':None, 'cache_only':True}

    def test_initial_auto_is_read_only_and_six_projects_are_isolated(self):
        self.assertEqual(self.override.read('fixture')['worker'], {'kind':'auto'})
        self.assertFalse(self.root.joinpath('runtime').exists())
        projects = ('rpminc','personal','station','tcna','smurfit','lupita')
        for project in projects:
            self.write({'kind':'profile','value':'large-high'}, project=project)
        self.write(project='tcna')
        for project in projects:
            self.assertEqual(self.override.read(project)['worker']['kind'], 'auto' if project=='tcna' else 'profile')

    def test_pins_never_add_candidates_or_choose_another_pool(self):
        pin = self.write({'kind':'pool','value':'openai_personal'})
        self.assertEqual(self.override.constrain_workers(self.rows,pin), [self.rows[0]])
        with self.assertRaises(self.config.ConfigError):
            self.override.constrain_workers(self.rows[1:],pin)

    def test_retired_unknown_and_mismatched_preferences_fail_closed(self):
        for value in ('openai_enterprise', 'gitlab', '../elsewhere', 'missing'):
            with self.subTest(value=value), self.assertRaises(self.config.ConfigError):
                self.write({'kind':'pool','value':value})
        self.write()
        path = self.override.state_path('fixture')
        content = json.loads(path.read_text()); content['project']='another'
        path.write_text(json.dumps(content))
        with self.assertRaises(self.config.ConfigError): self.override.read('fixture')

    def test_delegate_cannot_modify_override(self):
        with patch.object(self.authority,'worker_context',return_value=True), self.assertRaises(self.config.ConfigError):
            self.write()
        self.assertFalse(self.override.state_path('fixture').exists())

    def test_audit_intent_and_state_share_revision_without_task_data(self):
        value=self.write({'kind':'profile','value':'small-low'})
        event=self.override.state_path('fixture').parent/'events'/(value['revision']+'.json')
        row=json.loads(event.read_text())
        self.assertEqual(row['applied_when_current_state_revision_matches'],value['revision'])
        self.assertNotIn('task',row); self.assertNotIn('credential',row)

    def test_advisor_constraint_has_no_none_escape_and_never_changes_dispatch(self):
        pin=self.write(advisor='deepseek')
        options=self.override.constrain_advisors({'deepseek':{},'chatgpt-personal':{}},pin)
        self.assertEqual(set(options),{'deepseek'})
        body={'state':{},'questions':{'dispatch':{'criteria':{'proceed':'yes','hold':'no'}},
            'advisor':{'criteria':{'none':'none','deepseek':'deep'},'instructions':'scope'}}}
        self.override.annotate_request(body,pin,advisor_question='advisor')
        self.assertEqual(set(body['questions']['advisor']['criteria']),{'deepseek'})
        self.assertEqual(set(body['questions']['dispatch']['criteria']),{'proceed','hold'})
        with self.assertRaises(self.config.ConfigError):self.override.constrain_advisors({},pin)

    def test_text_remote_list_select_status_and_auto_are_real_no_gui(self):
        with patch.object(self.menu,'catalog',side_effect=self.loader), patch.object(self.menu,'open_menu') as gui:
            with patch.object(self.menu,'apply_selection',wraps=self.menu.apply_selection):
                options=self.menu.command('fixture','list')['options']
                self.assertIn('model:large-high',{o['option'] for o in options})
                self.menu.command('fixture','model:large-high')
                self.menu.command('fixture','bridge:deepseek')
                saved=self.menu.command('fixture','status')['state']
                self.assertEqual(saved['worker']['value'],'large-high'); self.assertEqual(saved['advisor'],'deepseek')
                self.menu.command('fixture','auto')
                self.assertEqual(self.override.read('fixture')['worker'],{'kind':'auto'})
                self.assertEqual(self.override.read('fixture')['advisor'],'auto')
            gui.assert_not_called()

    def test_explicit_bridge_mode_is_persisted_enforced_and_reset_without_downgrade(self):
        with patch.object(self.menu,'catalog',side_effect=self.loader):
            options=self.menu.command('fixture','list')['options']
            self.assertIn('bridge:chatgpt-personal/pro',{row['option'] for row in options})
            self.menu.command('fixture','bridge:chatgpt-personal/pro')
            state=self.override.read('fixture')
            self.assertEqual(state['advisor'],'chatgpt-personal');self.assertEqual(state['advisor_mode'],'pro')
            body={'state':{},'questions':{'advisor':{'criteria':{'none':'none','chatgpt-personal':'gpt'},'instructions':''},
                'advisor_mode':{'criteria':{'chat':'chat','pro':'pro'},'instructions':''}}}
            self.override.annotate_request(body,state,advisor_question='advisor')
            self.assertEqual(set(body['questions']['advisor_mode']['criteria']),{'pro'})
            with self.assertRaises(self.config.ConfigError):self.menu.command('fixture','bridge:deepseek/pro')
            self.assertEqual(self.override.read('fixture')['advisor_mode'],'pro')
            self.menu.command('fixture','auto')
            self.assertEqual(self.override.read('fixture')['advisor_mode'],'auto')

    def test_real_tk_selector_applies_synthetic_choice_without_provider_or_visible_window(self):
        try:
            import tkinter as tk
            from tkinter import ttk
            root=tk.Tk();root.withdraw()
        except Exception as exc:
            self.skipTest('Tk unavailable: '+str(exc))
        def descendants(widget):
            for child in widget.winfo_children():
                yield child
                yield from descendants(child)
        errors=[]
        def pick():
            try:
                widgets=list(descendants(root))
                boxes=[w for w in widgets if isinstance(w,ttk.Combobox)]
                selected=next(i for i,value in enumerate(boxes[0]['values']) if 'large-high' in value)
                boxes[0].current(selected)
                next(w for w in widgets if isinstance(w,ttk.Button) and w.cget('text')=='Aplicar selección').invoke()
            except Exception as exc:
                errors.append(str(exc));root.destroy()
        root.after(100,pick);root.after(5000,root.destroy)
        with patch.object(self.menu,'catalog',side_effect=self.loader),patch.object(tk,'Tk',return_value=root):
            result=self.menu.open_menu('fixture')
        self.assertEqual(errors,[])
        self.assertEqual(result['status'],'saved')
        self.assertEqual(self.override.read('fixture')['worker']['value'],'large-high')

    def test_selection_rechecks_catalog_instead_of_stale_display(self):
        with self.assertRaises(self.config.ConfigError):
            self.menu.apply_selection('fixture',{'kind':'profile','value':'large-high'},'auto',
                loader=lambda p:{'workers':[self.rows[0]],'advisors':{}})
        self.assertFalse(self.override.state_path('fixture').exists())

    def test_native_hook_accepts_only_exact_commands_not_quoted_or_shell_injection(self):
        for text in ('/command','command list','/command auto','/command model:large-high','/command bridge:deepseek'):
            self.assertEqual(self.front.classify(text)['reason'],'local_resource_menu')
        for text in ('He said /command auto', '> /command auto','/command auto; exit','/command model:$(whoami)','/command 1','/command unknown'):
            self.assertIsNone(self.front.resource_command(text))
        context={'project':'fixture','scope':self.root/'projects/fixture','root':self.root/'workspace'}
        result=self.front._resource_menu_steps(context,'/command model:large-high')
        args=result['injectSteps'][1]['toolCall']['args']
        self.assertIn('model:large-high',args['CommandLine'])
        self.assertNotIn('BypassSandbox',args)
        self.assertEqual(args['Cwd'],str(context['root']))

    def test_jev_enforces_pin_after_operational_filter_without_paid_call_if_missing(self):
        self.write({'kind':'profile','value':'large-high'})
        with patch.object(self.jd.jev_router,'load_config',return_value={}), \
             patch.object(self.jd,'operational_candidates',return_value=[self.rows[0]]), \
             patch.object(self.jd.jev_router,'_send_request') as send:
            with self.assertRaises(self.config.ConfigError):
                self.jd.choose(project='fixture',task='test',mode='build',complexity='normal',
                    candidates=self.rows,usage={},resource_config={},shadow=self.rows[0])
            send.assert_not_called()

    def test_disabled_director_cannot_ignore_saved_user_selection(self):
        self.write({'kind':'profile','value':'large-high'})
        router=importlib.import_module(self.package+'.router')
        with patch.object(router,'normalize_project',return_value='fixture'), \
             patch.object(self.jd,'enabled',return_value=False), \
             patch.object(router,'load_resource_config') as read_resources, \
             patch.object(self.jd.jev_router,'_send_request') as send:
            with self.assertRaisesRegex(self.config.ConfigError,'requiere a Jev'):
                router.select_route('fixture','build',task='Synthetic repair')
        read_resources.assert_not_called();send.assert_not_called()

    def test_actual_jev_schema_trace_contains_only_pinned_worker_and_same_returned_model(self):
        chosen=self.write({'kind':'profile','value':'large-high'})
        response={'model':'synthetic-jev','answers':{
            'dispatch':{'choice':'proceed','confidence':.9},
            'resource':{'choice':'g0_v0','confidence':.9},
            'reason':{'choice':'capability'}},'usage':{'input_tokens':1,'output_tokens':1}}
        audit=importlib.import_module(self.package+'.service_telemetry')
        with patch.object(self.jd.jev_router,'load_config',return_value={}), \
             patch.object(self.jd,'operational_candidates',return_value=self.rows), \
             patch.object(self.jd,'learned_shadow',return_value=(self.rows[0],{})), \
             patch.object(self.jd,'learned_advisory_shadow',return_value={}), \
             patch.object(self.bridge,'advisory_catalog',return_value={'enabled':False,'advisors':{}}), \
             patch.object(self.jd,'_reserve'),patch.object(self.jd,'_write') as journal, \
             patch.object(audit,'record'),patch.object(self.jd.jev_router,'_send_request',return_value=response) as send:
            selected,_=self.jd.choose(project='fixture',task='Synthetic scoped repair',mode='build',complexity='normal',
                candidates=self.rows,usage={},resource_config={},shadow=self.rows[0])
        body=send.call_args.args[0]
        self.assertEqual(len(body['questions']['resource']['criteria']),1)
        self.assertEqual(body['state']['explicit_user_override']['revision'],chosen['revision'])
        self.assertEqual(selected['profile'],'large-high');self.assertEqual(selected['model'],'large')
        self.assertEqual(selected['effort'],'high');self.assertEqual(selected['pool'],'antigravity_gemini')
        self.assertEqual(selected['user_override']['revision'],chosen['revision'])
        self.assertEqual(journal.call_args.args[0]['selected_profile'],'large-high')

    def test_ui_catalog_does_not_call_jev_or_return_retired_resources(self):
        routing={'profiles':{r['profile']:{**r,'certified':True} for r in self.rows},
                 'modes':{'build':[{'profile':r['profile']} for r in self.rows]}}
        routing['profiles']['retired']={'profile':'retired','pool':'openai_enterprise','agent':'codex'}
        routing['modes']['build'].append({'profile':'retired'})
        codex=importlib.import_module(self.package+'.codex_accounts')
        balance=importlib.import_module(self.package+'.resource_balancer')
        quotas=importlib.import_module(self.package+'.quota_projection')
        with patch.object(self.menu,'load_routing',return_value=routing), \
             patch.object(self.menu,'load_usage',return_value={}), \
             patch.object(codex,'expand_routing',side_effect=lambda r:r), \
             patch.object(balance,'load_resource_config',return_value={}), \
             patch.object(quotas,'overlay_service_quotas',side_effect=lambda usage,**kwargs:usage), \
             patch.object(self.jd,'operational_candidates',side_effect=lambda rows,*args:rows), \
             patch.object(self.bridge,'advisory_catalog',return_value={'advisors':{'deepseek':{},'chatgpt-enterprise-premium':{}}}), \
             patch.object(self.jd.jev_router,'_send_request') as send:
            result=self.menu.catalog('fixture')
        self.assertEqual(len(result['workers']),2)
        self.assertEqual(set(result['advisors']),{'deepseek'})
        self.assertTrue(result['cache_only']); send.assert_not_called()

    def test_source_and_profile_implementations_are_identical(self):
        for module in ('resource_menu.py','resource_override.py'):
            expected=(KIT/'src/work_control'/module).read_bytes()
            for folder in ('src/work_control','profiles/personal/work_control','profiles/station/work_control'):
                self.assertEqual((ROOT/folder/module).read_bytes(),expected)


if __name__ == '__main__': unittest.main()
