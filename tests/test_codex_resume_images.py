"""Exercise the real bounded stdio transport with persisted image-heavy history."""
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest

ROOT=Path(__file__).resolve().parents[1]
spec=importlib.util.spec_from_file_location('resume_images_transport',ROOT/'scripts/codex_conversation.py')
transport=importlib.util.module_from_spec(spec);spec.loader.exec_module(transport)

SERVER=r'''
import json,sys
from pathlib import Path
root=Path.cwd()
history=json.loads((root/'provider-history.json').read_text())
for line in sys.stdin:
 value=json.loads(line);method=value.get('method');identity=value.get('id');params=value.get('params',{})
 if method=='initialized':continue
 with (root/'requests.jsonl').open('a',encoding='utf-8') as log:
  log.write(json.dumps({'method':method,'params':params})+'\n')
 result={}
 if method=='thread/resume':
  assert params['threadId']=='thread-own'
  result={'thread':{'id':'thread-own','cwd':str(root),'turns':[] if params.get('excludeTurns') else history['turns']}}
 elif method=='turn/start':result={'turn':{'id':'turn-new','status':'inProgress'}}
 if identity is not None:print(json.dumps({'id':identity,'result':result}),flush=True)
 if method=='turn/start':
  # Model context remains on the server; a metadata-only reply did not delete it.
  message={'id':'answer','type':'agentMessage','text':history['prior_context']}
  print(json.dumps({'method':'item/completed','params':{'threadId':'thread-own','turnId':'turn-new','item':message}}),flush=True)
  print(json.dumps({'method':'turn/completed','params':{'threadId':'thread-own','turn':{'id':'turn-new','status':'completed'}}}),flush=True)
'''


class ImageHistoryResumeTests(unittest.TestCase):
    def test_large_history_reply_is_omitted_without_resetting_context_or_replaying(self):
        with tempfile.TemporaryDirectory() as folder:
            root=Path(folder).resolve();server=root/'server.py'
            server.write_text(SERVER,encoding='utf-8')
            history=root/'provider-history.json'
            history.write_text(json.dumps({'prior_context':'retained-video-analysis',
                'turns':[{'id':'turn-old','items':[{'type':'mcpToolCall','result':{
                    'content':[{'type':'image','mimeType':'image/png','data':'A'*(5*1024*1024)}]}}]}]}),encoding='utf-8')
            before=hashlib.sha256(history.read_bytes()).hexdigest()
            state=root/'conversation.json'
            original={'schema':1,'project':'tcna','root':str(root),'account_binding':'personal-own',
                'thread_id':'thread-own','pending_turn':{'turn_id':'turn-old','phase':'completed'},
                'thread_start_unknown':False}
            state.write_text(json.dumps(original),encoding='utf-8')

            # Reproduce the old behavior. Keep the 4 MiB limit: no unbounded reads.
            old=transport.Client([sys.executable,'-u',str(server)],root,dict(os.environ),root/'logs').start()
            try:
                with self.assertRaisesRegex(transport.TransportError,'Oversized RPC frame'):
                    old.request('thread/resume',{'threadId':'thread-own'},timeout=3)
            finally:old.close()

            client=transport.Client([sys.executable,'-u',str(server)],root,dict(os.environ),root/'logs').start()
            try:
                conversation=transport.Conversation(client,'tcna',root,state,'personal-own')
                self.assertEqual(conversation.ensure_thread({}, {'model':'gpt-6-astra'}),'thread-own')
                self.assertEqual(conversation.state['pending_turn'],original['pending_turn'])
                result=conversation.turn({'input':[{'type':'text','text':'one new request'}]},timeout=3)
                self.assertEqual(result['final_text'],'retained-video-analysis')
                self.assertEqual(result['status'],'completed')
            finally:client.close()
            calls=[json.loads(line) for line in (root/'requests.jsonl').read_text().splitlines()]
            resumes=[call['params'] for call in calls if call['method']=='thread/resume']
            self.assertEqual(len(resumes),2)
            self.assertIs(resumes[-1]['excludeTurns'],True)
            self.assertNotIn('thread/start',[call['method'] for call in calls])
            self.assertEqual(sum(call['method']=='turn/start' for call in calls),1)
            self.assertEqual(hashlib.sha256(history.read_bytes()).hexdigest(),before)
            self.assertEqual(json.loads(state.read_text())['thread_id'],'thread-own')


if __name__=='__main__':unittest.main()
