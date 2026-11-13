import importlib.util
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import Mock,patch

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'scripts'))
import native_gateway_launcher as gateway


class NativeHistoryTests(unittest.TestCase):
    def test_copies_only_own_conversation_once_and_preserves_source(self):
        with tempfile.TemporaryDirectory() as folder:
            root=Path(folder);source=root/'source';target=root/'target'
            (source/'conversations').mkdir(parents=True)
            cid='948cbca9-e708-4f40-a817-8d5f333274cb'
            database=source/'conversations'/(cid+'.db')
            with closing(sqlite3.connect(database)) as db, db:
                db.execute('create table steps (idx integer, text text)')
                db.execute("insert into steps values (1,'original human context')")
            with closing(sqlite3.connect(source/'conversation_summaries.db')) as db, db:
                db.execute('create table conversation_summaries (conversation_id text, title text)')
                db.executemany('insert into conversation_summaries values (?,?)',[(cid,'Own'),('other','Other project')])
            brain=source/'brain'/cid;brain.mkdir(parents=True)
            (brain/'artifact.txt').write_text('original artifact')
            before=gateway.digest(database)
            result=gateway.copy_conversation(source,target,cid)
            self.assertEqual(result['steps_copied'],1)
            self.assertEqual(before,gateway.digest(database))
            with closing(sqlite3.connect(target/'conversation_summaries.db')) as db:
                self.assertEqual(db.execute('select * from conversation_summaries').fetchall(),[(cid,'Own')])
            self.assertEqual((target/'brain'/cid/'artifact.txt').read_text(),'original artifact')
            with self.assertRaisesRegex(ValueError,'never be overwritten'):
                gateway.copy_conversation(source,target,cid)

    def test_gateway_has_no_native_tools_and_hook_is_preexecution(self):
        text=gateway.agent_text()
        self.assertIn('tools: []',text);self.assertIn('inheritMcp: false',text)
        config=gateway.hook_config(Path('C:/scope/config/native-gateway.json'),Path('C:/tested-host'),Path('C:/Python/python.exe'))
        events=config['lupita-guarded-gateway']
        self.assertIn('PreToolUse',events);self.assertIn('PreInvocation',events)
        self.assertIn('PostInvocation',events)
        self.assertTrue(events['PostInvocation'][0]['command'].endswith('--event post-invocation'))
        self.assertNotIn('PostToolUse',events)
        self.assertTrue(events['PreInvocation'][0]['command'].endswith('--event pre-invocation'))

    def test_hook_commands_use_equivalent_short_paths_instead_of_literal_quotes(self):
        python=Path('C:/Users/Example User/Python/python.exe')
        with patch.object(gateway,'_windows_short_path',return_value='C:/Users/EXAMPL~1/Python/python.exe') as short:
            hooks=gateway.hook_config(Path('C:/scope/config/native-gateway.json'),Path('C:/host'),python)
            settings=gateway.native_settings(Path('C:/scope/config/native-gateway.json'),Path('C:/host'),python)
        commands=[hooks['lupita-guarded-gateway']['PreInvocation'][0]['command'],settings['statusLine']['command']]
        for command in commands:
            self.assertTrue(command.startswith('C:/Users/EXAMPL~1/Python/python.exe -B '))
            self.assertNotIn('"',command)
        self.assertEqual(short.call_count,2)
        with patch.object(gateway,'_windows_short_path',return_value='C:/Unsafe & Folder/python.exe'):
            with self.assertRaisesRegex(ValueError,'safely representable'):gateway.command_path(python)

    def test_suspended_start_uses_windows_flag_and_owned_child_is_reaped_on_registration_failure(self):
        self.assertEqual(gateway.CREATE_SUSPENDED,0x4)
        child=Mock();child.poll.return_value=None;job=Mock();lease=Mock()
        gateway.stop_owned_process(child,job,lease)
        job.close.assert_called_once();child.kill.assert_called_once();child.wait.assert_called_once_with(timeout=5)
        lease.close.assert_called_once()

    def test_job_close_failure_still_reaps_own_child_and_releases_runtime(self):
        child=Mock();child.poll.return_value=None;job=Mock();lease=Mock()
        job.close.side_effect=OSError('job unavailable')
        with self.assertRaises(OSError):gateway.stop_owned_process(child,job,lease)
        child.kill.assert_called_once();lease.close.assert_called_once()

    def test_exact_conversation_ownership_and_empty_summary_proof_are_rechecked(self):
        cid='948cbca9-e708-4f40-a817-8d5f333274cb'
        binding={'project':'tcna','conversation_id':cid}
        proof={'conversation_id':cid,'conversation_binding':'native_fresh_log','log_file':'old-owned.log'}
        record={'conversation_id':cid,'conversation_proof':proof}
        support=Mock()
        with tempfile.TemporaryDirectory() as folder:
            scope=Path(folder)/'scope';root=Path(folder)/'workspace'
            self.assertEqual(gateway.verify_own_conversation(binding,scope,root,support,record),proof)
            support.verify_registered_fresh_conversation.assert_not_called()
            support.verify_conversation.side_effect=ValueError('empty workspace_uris')
            gateway.verify_own_conversation(binding,scope,root,support,record)
            support.verify_registered_fresh_conversation.assert_called_once_with(cid,root.resolve(),scope/'runtime/remote-sessions/tcna',proof)
            with self.assertRaisesRegex(ValueError,'registry binding'):
                gateway.verify_own_conversation(binding,scope,root,support,{'conversation_id':'other'})
            with self.assertRaisesRegex(ValueError,'ownership'):
                gateway.verify_own_conversation(binding,scope,root,support,{'conversation_id':cid})
            support.verify_registered_fresh_conversation.side_effect=ValueError('foreign workspace evidence')
            with self.assertRaisesRegex(ValueError,'foreign workspace'):
                gateway.verify_own_conversation(binding,scope,root,support,record)

    def test_manifest_hash_rejects_modified_native_gateway(self):
        with tempfile.TemporaryDirectory() as folder:
            host=Path(folder)
            names=['native_gateway_hook.py','native_gateway_launcher.py','project_agent.py','guarded_tools.py']
            for name in names:(host/name).write_text('pass\n')
            gateway.write(host/'manifest.json',{'tests':'passed','kind':'prevention-console-host','files':{n:gateway.digest(host/n) for n in names}})
            gateway.verify_host(host)
            (host/'native_gateway_hook.py').write_text('changed\n')
            with self.assertRaisesRegex(ValueError,'integrity'):gateway.verify_host(host)


if __name__=='__main__':unittest.main()
