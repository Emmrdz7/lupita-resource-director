from datetime import datetime, timezone, timedelta
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'src/bridges/web_chat'))
import devtools_launcher as launcher


class LauncherTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.root=Path(self.temp.name)
        self.config=self.root/'config.json';self.state=self.root/'service.json'
        self.value={'transport':'chrome-devtools-mcp','enabled':True,'expected_profile':'Personal',
            'enrollment':{'profile_name':'Personal','approval_reference':'explicit test authorization',
                'proof_sha256':'a'*64,'verified_at':datetime.now(timezone.utc).isoformat(),
                'browser_access_approved':True,'allowed_page_urls':['https://chatgpt.com/?test=1','https://chat.deepseek.com/?test=2']}}
        self.config.write_text(json.dumps(self.value))

    def client(self,session='owned-session',pages=(1,2)):
        client=Mock();client.status.return_value={'session_id':session,'transport':'chrome-devtools-mcp',
            'running':True,'approved_page_ids':list(pages)}
        return client

    def missing(self,*args):raise OSError('fixture service absent')

    def test_reuses_live_service_with_old_enrollment_without_starting_process(self):
        self.value['enrollment']['verified_at']=(datetime.now(timezone.utc)-timedelta(days=7)).isoformat()
        self.config.write_text(json.dumps(self.value));spawn=Mock()
        client=self.client()
        result=launcher.ensure_service(self.config,self.state,expected_session_id='owned-session',start=True,
            client_factory=lambda _:client,popen=spawn)
        self.assertTrue(result['ready']);spawn.assert_not_called();client.close.assert_called_once()
        self.assertEqual(result['browser_calls'],0);self.assertEqual(result['model_calls'],0)

    def test_changed_session_never_silently_rebinds_cli(self):
        spawn=Mock()
        result=launcher.ensure_service(self.config,self.state,expected_session_id='prior-session',start=True,
            client_factory=lambda _:self.client(),popen=spawn)
        self.assertEqual(result['reason'],'service_session_changed');self.assertFalse(result['ready'])
        spawn.assert_not_called()

    def test_stale_profile_cannot_autostart_or_refresh_itself(self):
        self.value['enrollment']['verified_at']=(datetime.now(timezone.utc)-timedelta(hours=1)).isoformat()
        self.config.write_text(json.dumps(self.value));before=self.config.read_bytes();spawn=Mock()
        result=launcher.ensure_service(self.config,self.state,start=True,client_factory=self.missing,popen=spawn)
        self.assertEqual(result['status'],'profile_reenrollment_required');spawn.assert_not_called()
        self.assertEqual(before,self.config.read_bytes())

    def test_check_only_never_launches_even_with_fresh_proof(self):
        spawn=Mock()
        result=launcher.ensure_service(self.config,self.state,client_factory=self.missing,popen=spawn)
        self.assertEqual(result['status'],'service_unavailable');spawn.assert_not_called()

    def test_fresh_launch_uses_fixed_module_hidden_and_no_shell(self):
        child=Mock(pid=1234);child.poll.return_value=None;spawn=Mock(return_value=child)
        result=launcher.ensure_service(self.config,self.state,start=True,wait_seconds=0,
            client_factory=self.missing,popen=spawn)
        self.assertEqual(result['status'],'service_starting')
        args,kwargs=spawn.call_args
        self.assertEqual(args[0][0],sys.executable)
        self.assertTrue(args[0][1].endswith('devtools_service.py'))
        self.assertNotIn('shell',kwargs)
        self.assertNotIn('token',json.dumps(result))
        again=launcher.ensure_service(self.config,self.state,start=True,wait_seconds=0,
            client_factory=self.missing,popen=spawn)
        self.assertEqual(again['status'],'profile_reenrollment_required');self.assertEqual(spawn.call_count,1)

    def test_running_without_verified_anchors_is_not_ready(self):
        result=launcher.ensure_service(self.config,self.state,start=True,
            client_factory=lambda _:self.client(pages=[]))
        self.assertEqual(result['reason'],'personal_anchors_not_enrolled');self.assertFalse(result['ready'])


if __name__=='__main__':unittest.main()
