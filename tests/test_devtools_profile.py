from datetime import datetime,timezone,timedelta
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'src/bridges/web_chat'))
import devtools_profile as profile
import devtools_transport as transport

FAKE=r'''
import sys,json,re
from pathlib import Path
store=Path(sys.argv[1]); shift=int(sys.argv[2]); markers=json.loads(store.read_text()) if store.exists() else {}
urls={1+shift:'https://chatgpt.com/c/dedicated',2+shift:'https://chat.deepseek.com/a/chat/s/dedicated'}
for line in sys.stdin:
    q=json.loads(line)
    if 'id' not in q:continue
    method=q['method'];result={}
    if method=='initialize':result={'protocolVersion':'2024-11-05','capabilities':{'tools':{}},'serverInfo':{'name':'chrome_devtools','version':'1.12.0'}}
    elif method=='tools/list':result={'tools':[{'name':n,'inputSchema':{'type':'object'}} for n in ('list_pages','take_snapshot','evaluate_script','click','fill','type_text','press_key')]}
    elif method=='tools/call':
        p=q['params'];a=p['arguments'];name=p['name']
        if name=='list_pages':
            pages=store.with_name('pages.json')
            if pages.exists():urls={int(k):v for k,v in json.loads(pages.read_text()).items()}
            text='\n'.join(str(i)+': Advisor ('+u+')' for i,u in urls.items())
        elif name=='evaluate_script':
            key='chatgpt' if a['pageId']==1+shift else 'deepseek'
            if 'const expected=' in a['function']:
                expected=json.JSONDecoder().raw_decode(a['function'].split('const expected=',1)[1])[0]
                if markers.get(key) not in (None,expected):v={'status':'conflict'}
                else:
                    markers[key]=expected;store.write_text(json.dumps(markers));v={'status':'installed','value':markers[key],'url':urls[a['pageId']]}
            else:v={'marker':markers.get(key),'url':urls[a['pageId']]}
            text='Script ran\n```json\n'+json.dumps(v)+'\n```'
        else:text='real owned fixture UI'
        result={'content':[{'type':'text','text':text}]}
    print(json.dumps({'jsonrpc':'2.0','id':q['id'],'result':result}),flush=True)
'''

class ProfileMarkerTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        self.root=Path(self.tmp.name);self.fake=self.root/'mcp.py';self.fake.write_text(FAKE)
        self.store=self.root/'own-key.json'
        self.enrollment=transport.ProfileEnrollment('Personal','explicit authorization','a'*64,
            datetime.now(timezone.utc).isoformat(),True,('https://chatgpt.com/c/dedicated','https://chat.deepseek.com/a/chat/s/dedicated'))
        self.binding=profile.new_binding('Personal',transport.ORIGINS,'a'*64,'explicit marker authorization')

    def client(self,*,shift=0,binding=None,enrollment=None):
        client=transport.StdioMCP([sys.executable,str(self.fake),str(self.store),str(shift)],cwd=self.root,
            expected_profile='Personal',enrollment=enrollment or self.enrollment,marker_binding=binding)
        self.addCleanup(client.close);client.initialize();client.list_tools();return client

    def install(self):
        client=self.client();inv=client.call_tool('list_pages',{})
        client.authorize_page(1,inv);client.authorize_page(2,inv)
        a=client.enroll_owned_marker(1,self.binding);b=client.enroll_owned_marker(2,self.binding)
        self.assertTrue(profile.matches(a.result,self.binding,install=True))
        self.assertTrue(profile.matches(b.result,self.binding,install=True))
        client.close()

    def test_reconnect_uses_own_marker_with_changed_page_ids_without_refreshing_original_proof(self):
        self.install()
        old=transport.ProfileEnrollment('Personal','explicit authorization','a'*64,
            (datetime.now(timezone.utc)-timedelta(days=30)).isoformat(),True,self.enrollment.allowed_page_urls)
        client=self.client(shift=40,binding=self.binding,enrollment=old)
        inventory=client.call_tool('list_pages',{})
        with self.assertRaises(transport.TransportError):client.authorize_page(41,inventory)
        claims=client.rediscover_owned_pages({'chatgpt':old.allowed_page_urls[0],'deepseek':old.allowed_page_urls[1]})
        self.assertEqual(claims['chatgpt']['page_id'],41)
        self.assertEqual(claims['deepseek']['page_id'],42)
        self.assertEqual(claims['chatgpt']['evidence_source'],'lupita_owned_profile_marker')
        self.assertEqual(client.enrollment.verified_at,old.verified_at)
        self.assertIn('real owned',client.call_tool('take_snapshot',{'pageId':41}).result['content'][0]['text'])

    def test_wrong_profile_marker_never_grants_page_content(self):
        other=profile.new_binding('Personal',transport.ORIGINS,'a'*64,'another fixture')
        self.store.write_text(json.dumps({'chatgpt':other.marker_text(),'deepseek':other.marker_text()}))
        client=self.client(binding=self.binding);client.call_tool('list_pages',{})
        claim,receipt=client.read_owned_marker(1)
        self.assertIsNone(claim)
        with self.assertRaises(transport.TransportError):client.call_tool('take_snapshot',{'pageId':1})
        with self.assertRaises(transport.TransportError):client.rediscover_owned_pages({'chatgpt':self.enrollment.allowed_page_urls[0]})

    def test_no_marker_cannot_be_installed_during_unverified_reconnect(self):
        client=self.client(binding=self.binding);client.call_tool('list_pages',{})
        with self.assertRaises(transport.TransportError):client.enroll_owned_marker(1,self.binding)
        self.assertFalse(self.store.exists())

    def test_conflicting_existing_marker_is_never_overwritten(self):
        self.store.write_text(json.dumps({'chatgpt':'existing owned marker'}));before=self.store.read_bytes()
        client=self.client();inv=client.call_tool('list_pages',{});client.authorize_page(1,inv)
        with self.assertRaises(transport.TransportError):client.enroll_owned_marker(1,self.binding)
        self.assertEqual(before,self.store.read_bytes())

    def test_no_other_storage_key_or_arbitrary_evaluation_is_accepted(self):
        client=self.client(binding=self.binding);client.call_tool('list_pages',{})
        with self.assertRaises(transport.TransportError):client.call_tool('evaluate_script',{'pageId':1,'function':'() => localStorage.getItem("other_key")'})
        self.assertFalse(self.store.exists())

    def test_chrome_profile_launcher_refuses_missing_or_renamed_profiles(self):
        executable=self.root/'chrome.exe';executable.write_text('fixture')
        data=self.root/'User Data';(data/'Default').mkdir(parents=True)
        local=data/'Local State';local.write_text(json.dumps({'profile':{'info_cache':{'Default':{'name':'Personal'}}}}))
        cfg={'chrome_executable':str(executable),'user_data_dir':str(data),'profile_directory':'Default'}
        argv=profile.profile_launch_argv(cfg,self.binding,list(self.enrollment.allowed_page_urls))
        self.assertIn('--profile-directory=Default',argv)
        self.assertIn('--user-data-dir='+str(data),argv)
        local.write_text(json.dumps({'profile':{'info_cache':{'Default':{'name':'Another'}}}}))
        with self.assertRaises(ValueError):profile.profile_launch_argv(cfg,self.binding,list(self.enrollment.allowed_page_urls))
        with self.assertRaises(ValueError):profile.profile_launch_argv(cfg|{'profile_directory':'../escape'},self.binding,list(self.enrollment.allowed_page_urls))

if __name__=='__main__':unittest.main()
