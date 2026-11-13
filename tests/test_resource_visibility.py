"""Real tree selection, observed catalog and live diagnostic output contracts."""
import contextlib
import importlib
import io
import json
import sqlite3
import subprocess
import sys
import unittest
from unittest.mock import patch
from tests import test_resource_override as fixtures


class VisibilityTests(unittest.TestCase):
    def setUp(self):
        self.fixture = fixtures.ResourceOverrideTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.f = self.fixture

    def test_manual_exact_command_and_short_work_route(self):
        self.assertEqual(self.f.front.resource_command('/command manual'), 'manual')
        self.assertEqual(self.f.front.classify('Que modelo conviene para investigar esta incidencia?')['kind'], 'delegate')
        self.assertEqual(self.f.front.classify('meeting mode, introduce me quickly')['kind'], 'gateway')
        self.assertEqual(self.f.front.classify('hola')['kind'], 'gateway')

    def test_report_shares_quota_and_distinguishes_assignments_from_results(self):
        with patch.object(self.f.menu, 'load_usage', return_value={'pools':{'openai_personal':{'remaining_percent':60}}}):
            value=self.f.menu.resource_report('fixture',data=self.f.loader('fixture'))
        self.assertEqual(value['pools']['openai_personal']['quota_scope'],'shared_pool')
        self.assertEqual(value['pools']['openai_personal']['models']['small'][0]['usage']['outcomes'],0)
        self.assertIn('deep-research',value['bridges']['chatgpt-personal']['modes'])

    def test_trace_is_structured_and_does_not_print_task_text(self):
        stream=io.StringIO()
        record={'decision_id':'abc','task_mode':'build','task':'PRIVATE DO NOT PRINT','user_override':{},'shadow_learning':{'examples':4}}
        with contextlib.redirect_stderr(stream):
            self.f.menu.decision_trace('fixture',self.f.rows,{},stage='catalog',record=record,advisors={'deepseek':{'supported_modes':['chat']}})
        self.assertIn('ejemplos compatibles con esta clase 4',stream.getvalue())
        self.assertIn('BRIDGE deepseek',stream.getvalue())
        self.assertNotIn('PRIVATE',stream.getvalue())

    def test_live_stderr_preserves_final_json(self):
        output=io.StringIO()
        with contextlib.redirect_stderr(output):
            result=self.f.front._run_visible([sys.executable,'-c','import sys; print("JEV STAGE",file=sys.stderr,flush=True); print("{\\"ok\\":true}")'],cwd=self.f.root,env=None,stdin=subprocess.DEVNULL,capture_output=True,text=True,timeout=10)
        self.assertEqual(json.loads(result.stdout),{'ok':True})
        self.assertIn('JEV STAGE',output.getvalue())

    def test_actual_transport_accepts_advisor_and_mode_questions_without_bypassing_validation(self):
        jr=importlib.import_module(self.f.package+'.jev_router')
        with patch.object(self.f.config,'project_descriptor',return_value={'id':'fixture'}):
            telemetry=importlib.import_module(self.f.package+'.jev_telemetry')
        names=['dispatch','resource','reason','advisor','advisor_mode']
        body={'state':{'project':'fixture'},'questions':{n:{'type':'choice','criteria':{'choice':'description'}} for n in names}}
        payload={'answers':{n:{'choice':'choice','confidence':0.8} for n in names},'model':'jev-1.14.0','usage':{}}
        completed=subprocess.CompletedProcess([],0,json.dumps({'ok':True,'payload':payload}),'')
        with patch.object(jr,'_root',return_value=self.f.root),patch.object(self.f.config,'normalize_project',side_effect=lambda p:p),patch.object(jr,'_admit',return_value='probe'),patch.object(jr,'_finish_attempt'),patch.object(jr,'_record_outcome'),patch.object(telemetry,'record_call'),patch.object(jr.subprocess,'run',return_value=completed) as worker:
            result=jr._send_request(body,{'request_total_timeout_seconds':10})
            self.assertEqual(result['answers']['advisor_mode']['choice'],'choice')
            self.assertEqual(worker.call_count,1)
            body['questions']['unexpected']={'type':'choice','criteria':{'x':'x'}}
            with self.assertRaises(jr.JevUnavailable):jr._send_request(body,{})
            self.assertEqual(worker.call_count,1)

    def test_real_scrollable_tree_applies_worker_and_bridge_without_typing(self):
        import tkinter as tk
        from tkinter import ttk
        try: root=tk.Tk()
        except tk.TclError: self.skipTest('No graphical display')
        errors=[]
        def visit(w):
            yield w
            for c in w.winfo_children():yield from visit(c)
        def pick():
            try:
                widgets=list(visit(root));tree=next(w for w in widgets if isinstance(w,ttk.Treeview))
                def descendants(parent=''):
                    for key in tree.get_children(parent):
                        yield key
                        yield from descendants(key)
                items=list(descendants())
                worker=next(k for k in items if tree.item(k,'text')=='high')
                advisor=next(k for k in items if tree.item(k,'text')=='deep-research')
                for key in (worker,advisor):
                    tree.selection_set(key);tree.event_generate('<<TreeviewSelect>>');root.update()
                next(w for w in widgets if isinstance(w,ttk.Button) and w['text']=='Aplicar selección').invoke()
            except Exception as e:errors.append(str(e));root.destroy()
        root.after(100,pick);root.after(5000,root.destroy)
        with patch.object(self.f.menu,'catalog',side_effect=self.f.loader),patch.object(tk,'Tk',return_value=root):
            value=self.f.menu.open_tree('fixture')
        self.assertFalse(errors,errors)
        self.assertEqual(value['state']['worker']['value'],'large-high')
        self.assertEqual(value['state']['advisor_mode'],'deep-research')


if __name__=='__main__':unittest.main()
