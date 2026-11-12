"""Local slash commands stop inference, open once and preserve ordinary hooks."""
import importlib.util
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

ROOT=Path(__file__).resolve().parents[1]
spec=importlib.util.spec_from_file_location('native_command_test',ROOT/'templates/project-cli-kit/native_command_hook.py')
native=importlib.util.module_from_spec(spec);spec.loader.exec_module(native)
spec2=importlib.util.spec_from_file_location('local_command_install_test',ROOT/'scripts/install_local_commands.py')
installer=importlib.util.module_from_spec(spec2);spec2.loader.exec_module(installer)


class NativeCommandTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.root=Path(self.temp.name);self.spawned=[]
        self.payload={'lastUserInput':'/command','conversationId':'own'}
        self.row={'source':'USER_EXPLICIT','type':'USER_INPUT','status':'DONE','step_index':3,
                  'created_at':'current','content':'<USER_REQUEST>\n/command\n</USER_REQUEST>\n<USER_SETTINGS_CHANGE>metadata</USER_SETTINGS_CHANGE>'}
        self.front=SimpleNamespace(_scope=lambda *_:{'transcript':self.root/'transcript','session_key':'own','activation':0},
                                  _tail_rows=lambda *_:[self.row],_stamp=lambda _:1,
                                  _atomic=lambda p,v:p.write_text(json.dumps(v),encoding='utf-8'))
        for target,kwargs in [('resolve',{'return_value':({'id':'fixture'},self.root,self.root)}),('load_frontdoor',{'return_value':self.front})]:
            active=patch.object(native,target,**kwargs);active.start();self.addCleanup(active.stop)

    def call(self):
        def spawn(argv,**kwargs):
            self.spawned.append((argv,kwargs));return SimpleNamespace(pid=123)
        return native.local(self.payload,self.root/'project-descriptor.json',spawn=spawn)

    def test_command_opens_scrollable_menu_before_model_without_injected_tool(self):
        result=self.call()
        self.assertEqual(result['terminationBehavior'],'terminate')
        self.assertTrue(all(set(row)=={'ephemeralMessage'} for row in result['injectSteps']))
        argv,kwargs=self.spawned[0]
        self.assertEqual(argv[-2:],['--action','manual'])
        self.assertIn('--gui-worker',argv);self.assertNotIn('shell',kwargs)
        self.assertEqual(kwargs['stdin'],subprocess.DEVNULL)
        receipt=json.loads(next((self.root/'runtime/local-commands').glob('*.json')).read_text())
        self.assertEqual(receipt['model_calls'],0);self.assertEqual(receipt['state'],'process_started')

    def test_duplicate_native_invocation_never_opens_second_menu(self):
        self.call();self.call();self.assertEqual(len(self.spawned),1)

    def test_quoted_or_ordinary_messages_are_never_commands(self):
        for text in ('hola','explain /command','> /command','/commander','the tool said /command'):
            self.payload['lastUserInput']=text
            self.assertIsNone(self.call())
        self.assertEqual(self.spawned,[])

    def test_invalid_option_stops_without_ai_fallback(self):
        self.payload['lastUserInput']='/command unknown'
        self.assertEqual(self.call()['terminationBehavior'],'terminate');self.assertEqual(self.spawned,[])

    def test_transcript_mismatch_fails_closed(self):
        self.row['content']='<USER_REQUEST>\nsomething else\n</USER_REQUEST>\n'
        self.assertEqual(self.call()['terminationBehavior'],'terminate');self.assertEqual(self.spawned,[])

    def test_stale_or_truncated_input_is_not_replayed(self):
        self.row['truncated_fields']=['content']
        self.assertEqual(self.call()['terminationBehavior'],'terminate');self.assertEqual(self.spawned,[])

    def test_command_already_processed_by_model_is_not_replayed(self):
        self.front._tail_rows=lambda *_:[self.row,{'source':'MODEL','step_index':4}]
        self.assertEqual(self.call()['terminationBehavior'],'terminate');self.assertEqual(self.spawned,[])

    def test_scope_failure_stops_without_spawning(self):
        self.front._scope=lambda *_:(_ for _ in ()).throw(ValueError('wrong session'))
        self.assertEqual(self.call()['terminationBehavior'],'terminate');self.assertEqual(self.spawned,[])

    def test_auto_is_only_from_exact_human_command(self):
        self.payload['lastUserInput']='/command auto';self.row['content']='/command auto'
        self.call();self.assertEqual(self.spawned[0][0][-1],'auto')

    def test_ordinary_hook_payload_is_forwarded_byte_for_byte(self):
        old=self.root/'project_director_hook.py'
        old.write_text('import sys; sys.stdout.buffer.write(sys.stdin.buffer.read())',encoding='utf-8')
        raw=b'{ "lastUserInput": "hola", "unicode": "test" }'
        # Exercise the executable's main and subprocess forwarding, not a mock of it.
        import io
        output=io.BytesIO();errors=io.BytesIO()
        with patch.object(sys,'argv',['hook','--descriptor','descriptor']),patch.object(sys,'stdin',SimpleNamespace(buffer=io.BytesIO(raw))),patch.object(sys,'stdout',SimpleNamespace(buffer=output)),patch.object(sys,'stderr',SimpleNamespace(buffer=errors)):
            self.assertEqual(native.main(),0)
        self.assertEqual(output.getvalue(),raw);self.assertEqual(errors.getvalue(),b'')


class InstallationTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.root=Path(self.temp.name)
        if sys.platform=='win32':
            import ctypes
            buffer=ctypes.create_unicode_buffer(32768)
            ctypes.windll.kernel32.GetShortPathNameW(str(self.root),buffer,len(buffer))
            self.root=Path(buffer.value)
        self.control=self.root/'control';self.scope=self.control/'projects/fixture'
        self.release=self.scope/'releases/test';self.release.mkdir(parents=True)
        self.workspace=self.root/'workspace';(self.workspace/'.agents').mkdir(parents=True)
        self.descriptor=self.scope/'project-descriptor.json'
        data=json.dumps({'id':'fixture','root':str(self.workspace),'control_root_ref':str(self.control)}).encode()
        self.descriptor.write_bytes(data);(self.release/'project-descriptor.json').write_bytes(data)
        manifest=json.dumps({'files':[{'path':'project-descriptor.json','sha256':hashlib.sha256(data).hexdigest()}]}).encode()
        (self.release/'release-manifest.json').write_bytes(manifest)
        (self.scope/'controller-binding.json').write_text(json.dumps({'release_dir':str(self.release),'manifest_path':str(self.release/'release-manifest.json'),'manifest_sha256':hashlib.sha256(manifest).hexdigest()}))
        self.hooks=self.workspace/'.agents/hooks.json'
        self.original={'unrelated':{'Stop':[]},'project-director-continuity':{
            'PreInvocation':[{'type':'command','command':'old','timeout':4}],
            'PostToolUse':[{'opaque':'unchanged'}],'Stop':[{'command':'preserve'}]}}
        self.hooks.write_text(json.dumps(self.original))

    def test_install_only_preinvocation_preserves_other_hooks_and_binding(self):
        before=(self.scope/'controller-binding.json').read_bytes()
        result=installer.install(self.control,['fixture'],self.root/'backup',apply=True,python='python')
        after=json.loads(self.hooks.read_text())
        self.assertTrue(result['applied']);self.assertEqual(result['restarted_sessions'],0)
        self.assertEqual(after['unrelated'],self.original['unrelated'])
        for name in ('Stop','PostToolUse'):
            self.assertEqual(after['project-director-continuity'][name],self.original['project-director-continuity'][name])
        self.assertEqual((self.scope/'controller-binding.json').read_bytes(),before)
        self.assertIn('native_command_hook.py',after['project-director-continuity']['PreInvocation'][0]['command'])
        self.assertEqual(json.loads((self.root/'backup/000-hooks.json.before').read_text()),self.original)

    def test_tampered_payload_is_rejected_before_live_hook_changes(self):
        (self.release/'project-descriptor.json').write_text('tampered')
        before=self.hooks.read_bytes()
        with self.assertRaises(ValueError):installer.install(self.control,['fixture'],self.root/'backup',apply=True,python='python')
        self.assertEqual(self.hooks.read_bytes(),before);self.assertFalse((self.root/'backup').exists())

    def test_plan_is_readonly(self):
        before=self.hooks.read_bytes()
        result=installer.install(self.control,['fixture'],self.root/'backup',python='python')
        self.assertFalse(result['applied']);self.assertEqual(before,self.hooks.read_bytes())
        self.assertFalse(Path(result['handler']).exists())


if __name__=='__main__':unittest.main()
