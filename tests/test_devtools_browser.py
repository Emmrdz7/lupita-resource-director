import sys
from pathlib import Path
import unittest
from unittest.mock import patch
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src/bridges/web_chat"))
from devtools_browser import BrowserDriver, composer_value, node, response_text, payload_visible, toggle_value, terminal_control, observed_power, research_chip, checked_composer,research_progress
from devtools_worker import NativeWorkerError,send_text
from devtools_transport import TransportError


class VisibleNativeParsingTests(unittest.TestCase):
    def test_completed_research_requires_full_expanded_report_and_retains_quality_limits(self):
        key='00000000-0000-4000-8000-000000000001';payload='WEB_CHAT_REQUEST:'+key+'\nComplete context'
        prefix='uid=1_0 RootWebArea "ChatGPT" url="https://chatgpt.com/c/own"\nuid=1_1 "'+payload+'"\n'
        composer='uid=1_9 textbox "Pregunta a ChatGPT" value="\n"\n'
        compact=(prefix+composer+'uid=2_0 Iframe "Investigación avanzada"\n'
            '  uid=2_1 "Investigación completada en 2m · "\n  uid=2_2 image "0"\n  uid=2_3 " citas"\n'
            '  uid=2_4 image "0"\n  uid=2_5 " búsquedas"\n  uid=2_6 button "Exportar"\n'
            '  uid=2_7 button "Ampliar"\n  uid=2_8 button "BEGIN_WEB_CHAT_RESPONSE:'+key+' Preview only"')
        expanded=(prefix+composer+'uid=3_0 button "Cerrar visualizador"\nuid=3_1 Iframe "Investigación avanzada"\n'
            '  uid=3_2 button "Exportar"\n  uid=3_3 button "Fuentes y actividad"\n'
            '  uid=3_4 "BEGIN_WEB_CHAT_RESPONSE:'+key+'"\n  uid=3_5 "Complete unverified research."\n'
            '  uid=3_6 "END_WEB_CHAT_RESPONSE:'+key+'"')
        driver=object.__new__(BrowserDriver);driver.request={'provider':'chatgpt','requested_mode':'deep-research','id':key,'timeout_seconds':30}
        driver.phase='observe';driver.restored_draft=False;driver.actual_ui_mode='chat';driver.deep_think_observed=None;driver.page_id=2
        observations=iter([expanded,compact,expanded,expanded]);driver.snapshot=lambda:next(observations)
        driver.identity=lambda:(expanded,'synthetic_account');driver.check_deep_think=lambda body:body;driver.source=lambda body:{'url':'https://chatgpt.com/c/own'}
        with patch.object(driver,'call') as call,patch('devtools_browser.time.sleep'):
            result=driver.observe({'evidence':{'fill_count':1}},payload)
        self.assertEqual(result['status'],'completed');self.assertEqual(result['answer'],'Complete unverified research.')
        self.assertEqual([row.args[1]['uid'] for row in call.call_args_list],['3_0','2_7'])
        self.assertEqual(result['evidence']['research_delivery']['citations_observed'],0)
        self.assertIn('provider_reported_zero_searches',result['evidence']['quality_flags'])
        self.assertIn('report_missing_source_urls',result['evidence']['quality_flags'])
        self.assertIs(result['evidence']['factual_verification'],False)
        text=send_text({'provider':'chatgpt','id':key,'prompt':'Own context','requested_mode':'deep-research'})
        self.assertIn('selected Deep Research tool',text)
        self.assertIn('Do not operate private connected apps',text)

    def test_every_research_snapshot_including_click_uses_verbose_chip_evidence(self):
        driver=object.__new__(BrowserDriver);driver.request={'requested_mode':'deep-research'};driver.page_id=10
        body='uid=1_0 RootWebArea "ChatGPT" url="https://chatgpt.com/"'
        with patch.object(driver,'refresh_inventory'), \
             patch.object(driver,'call',return_value=SimpleNamespace(result={'content':[{'type':'text','text':body}]})) as call:
            driver.snapshot();driver.click('1_1')
        snapshots=[item for item in call.call_args_list if item.args[0]=='take_snapshot']
        self.assertEqual(len(snapshots),2)
        self.assertTrue(all(item.args[1]['verbose'] is True for item in snapshots))

    def test_failed_new_chat_can_confirm_navigation_by_read_only_without_second_click(self):
        driver=object.__new__(BrowserDriver)
        driver.request={'provider':'chatgpt'};driver.page_id=10;driver.effect_started=False
        body=('uid=1_0 RootWebArea "ChatGPT" url="https://chatgpt.com/"\n'
              'uid=2_4 button "Chat" pressed\nuid=2_13 textbox "Pregunta a ChatGPT" multiline value="\n"\n'
              'uid=2_14 paragraph')
        with patch.object(driver,'click',side_effect=TransportError('MCP tool failed; effect is uncertain, no retry')) as click, \
             patch.object(driver,'snapshot',return_value=body) as read:
            self.assertEqual(driver.new_chat('1_18'),body)
        click.assert_called_once_with('1_18');read.assert_called_once()
        self.assertIs(driver.new_chat_recovery['click_repeated'],False)
        self.assertEqual(driver.new_chat_recovery['read_count'],1)
        for invalid in (body.replace('value="\n"','value="Keep my draft"'),
                        body.replace('https://chatgpt.com/','https://chatgpt.com/c/old'),
                        body.replace('"Chat" pressed','"Chat" disabled'),
                        body+'\nuid=3_1 heading "ChatGPT dijo:"'):
            with patch.object(driver,'click',side_effect=TransportError('MCP tool failed; effect is uncertain, no retry')) as click, \
                 patch.object(driver,'snapshot',return_value=invalid) as read,patch('devtools_browser.time.sleep'):
                with self.assertRaises(NativeWorkerError):driver.new_chat('1_18')
            click.assert_called_once();self.assertEqual(read.call_count,3)
        with patch.object(driver,'click',side_effect=TransportError('Unauthorized service session')), \
             patch.object(driver,'snapshot') as read:
            with self.assertRaises(TransportError):driver.new_chat('1_18')
        read.assert_not_called()

    def test_only_exact_unique_control_is_accepted(self):
        body = 'uid=1_0 RootWebArea "ChatGPT" url="https://chatgpt.com/"\n  uid=1_1 button "Send"\n'
        self.assertEqual(node(body, 'Send', 'button'), '1_1')
        with self.assertRaises(NativeWorkerError):
            node(body + '  uid=1_2 button "Send"\n', 'Send', 'button')

    def test_multiline_composer_value_must_be_entire(self):
        expected = 'Request\nParagraph "quoted"\nLast line'
        body = 'uid=1_1 textbox "Message" multiline value="' + expected + '"\n  uid=1_2 button "Send"'
        self.assertEqual(composer_value(body, '1_1', expected), expected)
        self.assertNotEqual(composer_value(body, '1_1', 'Request'), 'Request')

    def test_response_envelope_in_multiline_visible_node(self):
        key = '00000000-0000-4000-8000-000000000001'
        body = 'uid=1_0 RootWebArea "ChatGPT" url="https://chatgpt.com/"\n  uid=1_1 "BEGIN_WEB_CHAT_RESPONSE:' + key + '\nUseful answer\nEND_WEB_CHAT_RESPONSE:' + key + '"\n  uid=1_2 button "Copy"'
        self.assertEqual(response_text(body, key), 'Useful answer')

    def test_textbox_echo_is_not_a_response(self):
        key = '00000000-0000-4000-8000-000000000001'
        body = 'uid=1_1 textbox "Message" value="BEGIN_WEB_CHAT_RESPONSE:' + key + '\nEcho\nEND_WEB_CHAT_RESPONSE:' + key + '"'
        self.assertIsNone(response_text(body, key))

    def test_pro_adjacent_marker_fragments_require_exact_uuid_and_assistant_scope(self):
        key='00000000-0000-4000-8000-000000000001'
        body=('uid=59_8 heading "ChatGPT dijo:" level="4"\n'
              'uid=59_9 "BEGIN_WEB_CHAT_RESPONSE"\nuid=59_10 ":'+key+'"\n'
              'uid=59_11 LineBreak "\n"\nuid=59_12 "A checksum detects changes."\n'
              'uid=59_15 "END_WEB_CHAT_RESPONSE"\nuid=59_16 ":'+key+'"\n'
              'uid=59_17 button "Copiar"\nuid=57_19 textbox "Pregunta a ChatGPT" value="\n"')
        self.assertEqual(response_text(body,key),'A checksum detects changes.')
        self.assertEqual(terminal_control(body,'chatgpt',key),'assistant_copy_button_after_complete_envelope')
        self.assertIsNone(response_text(body.replace('ChatGPT dijo:','Tú dijiste:'),key))
        self.assertIsNone(response_text(body.replace('uid=59_10', 'uid=59_99 button "unrelated"\nuid=59_10'),key))
        self.assertIsNone(response_text(body.replace(key,'00000000-0000-4000-8000-000000000002'),key))

    def test_whole_sent_payload_is_required_not_only_uuid(self):
        payload = 'WEB_CHAT_REQUEST:fake\nall authorized context\nlast line'
        body = 'uid=1_0 RootWebArea "ChatGPT" url="https://chatgpt.com/"\n uid=1_1 "WEB_CHAT_REQUEST:fake"\n uid=1_2 "all authorized context"\n uid=1_3 "last line"'
        self.assertTrue(payload_visible(body, payload))
        self.assertFalse(payload_visible(body.replace('all authorized context', 'truncated'), payload))

    def test_verbose_user_json_is_reassembled_exactly_without_invented_spaces(self):
        payload='WEB_CHAT_REQUEST:fixture\n{"authorized":true,"path":"D:\\\\OWN"}'
        body=('uid=1_1 heading "Tú dijiste:"\nuid=1_2 "WEB_CHAT_REQUEST:fixture"\n'
            'uid=1_3 LineBreak "\n"\nuid=1_4 "{"authorized""\nuid=1_5 ":true"\n'
            'uid=1_6 ","path":"D:"\nuid=1_7 "\\"\nuid=1_8 "\\OWN"}"\n'
            'uid=1_9 button "Copiar mensaje"\nuid=1_10 heading "ChatGPT dijo:"')
        self.assertTrue(payload_visible(body,payload))
        self.assertFalse(payload_visible(body.replace(':true',':false'),payload))
        self.assertFalse(payload_visible(body.replace('Copiar mensaje','Copiar mensaje').replace('Tú dijiste:','Other'),payload))

    def test_research_autostart_and_running_are_not_final_chat_answers(self):
        frame='uid=1_1 Iframe "Investigación avanzada"\n  uid=1_2 RootWebArea "sandbox"\n'
        countdown=frame+'    uid=1_3 button "Empezar El plan empieza en 40 segundos."\nuid=1_4 heading "ChatGPT dijo:"'
        self.assertEqual(research_progress(countdown)['state'],'scheduled_auto_start')
        running=frame+'    uid=1_3 "Investigando…"\n    uid=1_4 button "Detener investigación"\nuid=1_5 heading "ChatGPT dijo:"'
        self.assertEqual(research_progress(running)['state'],'research_running')
        self.assertEqual(research_progress(frame+'uid=1_5 button "Copiar"')['state'],'research_panel_visible')

    def test_deepthink_reads_only_exact_boolean_output(self):
        result = {"content": [{"type": "text", "text": 'Script ran on page and returned:\n```json\n"false"\n```'}]}
        self.assertIs(toggle_value(result), False)
        result["content"][0]["text"] = 'The page says true but that is only prose'
        with self.assertRaises(NativeWorkerError):
            toggle_value(result)

    def test_gpt_terminal_control_follows_the_assistant_envelope(self):
        key = '00000000-0000-4000-8000-000000000001'
        body = 'uid=1_1 heading "ChatGPT dijo:"\nuid=1_2 "END_WEB_CHAT_RESPONSE:' + key + '"\nuid=1_3 button "Copiar"\nuid=1_4 "Respuesta completada"'
        self.assertEqual(terminal_control(body, 'chatgpt', key), 'assistant_copy_button_and_completion_status')
        self.assertIsNone(terminal_control(body.replace('button "Copiar"', 'button "Detener"'), 'chatgpt', key))

    def test_deepseek_restores_only_the_exact_draft_cleared_by_identity_check(self):
        driver = object.__new__(BrowserDriver)
        driver.config = {}
        driver.request = {'provider': 'deepseek'}
        driver.page_id = 2
        driver.restored_draft = False
        payload = 'Exact authorized payload'
        source = {'url': 'https://chat.deepseek.com/'}
        state = {'source': source}
        prefix = 'uid=1_0 RootWebArea "DeepSeek" url="https://chat.deepseek.com/"\n uid=1_1 textbox "Mensaje a DeepSeek"'
        full, empty = prefix + ' value="' + payload + '"\n uid=1_2 button', prefix + '\n uid=1_2 button'
        observations = iter([full, full])
        driver.snapshot = lambda: next(observations)
        driver.identity = lambda: (empty, 'fresh_masked_profile')
        driver.check_deep_think = lambda body: body
        driver.source = lambda body: source
        calls = []
        driver.call = lambda name, args: calls.append((name, args))
        def write(uid, value):
            calls.append(('type_text', {'pageId': 2, 'text': value}))
            return full
        driver.put_text = write
        result = driver.check_prepared(state, payload)
        self.assertEqual(result['composer_text'], payload)
        self.assertEqual(calls, [('type_text', {'pageId': 2, 'text': payload})])
        self.assertTrue(driver.restored_draft)

    def test_deepseek_real_input_has_no_implicit_submit_and_survives_focus(self):
        driver = object.__new__(BrowserDriver)
        driver.request, driver.page_id = {'provider': 'deepseek'}, 2
        payload = 'WEB_CHAT_REQUEST:fixture {"brief":"first\\nsecond"}'
        empty = 'uid=1_1 textbox "Mensaje a DeepSeek"\n uid=1_2 button'
        full = 'uid=1_1 textbox "Mensaje a DeepSeek" value="' + payload + '"\n uid=1_2 button'
        focus = iter([empty, full])
        driver.click = lambda uid: next(focus)
        driver.snapshot = lambda: full
        calls = []
        driver.call = lambda name, args, timeout=20: calls.append((name, args, timeout))
        self.assertEqual(driver.put_text('1_1', payload), full)
        self.assertEqual(calls, [('type_text', {'pageId': 2, 'text': payload}, 60),
                                 ('press_key', {'pageId': 2, 'key': 'Tab'}, 20)])
        for control in ('\n', '\r', '\t'):
            with self.assertRaises(NativeWorkerError):
                driver.put_text('1_1', 'unsafe' + control + 'input')
        self.assertEqual(len(calls), 2)

    def test_commit_refuses_enter_when_focusing_discards_draft(self):
        driver = object.__new__(BrowserDriver)
        driver.page_id, driver.composer_uid = 2, '1_1'
        driver.request = {'provider': 'deepseek'}
        driver.click = lambda uid: 'uid=1_1 textbox "Mensaje a DeepSeek"\n uid=1_2 button'
        calls = []
        driver.call = lambda *args, **kwargs: calls.append((args, kwargs))
        with self.assertRaises(NativeWorkerError):
            driver.commit({}, 'Exact authorized payload')
        self.assertEqual(calls, [])

    def test_chatgpt_commit_clicks_only_enabled_observed_send_without_enter(self):
        driver=object.__new__(BrowserDriver)
        driver.page_id,driver.composer_uid=2,'1_1'
        driver.request={'provider':'chatgpt','requested_mode':'pro'}
        payload='Exact authorized payload'
        body='uid=1_1 textbox "Pregunta a ChatGPT" value="'+payload+'"\nuid=1_2 button "Enviar"'
        driver.click=lambda uid:body
        calls=[];driver.call=lambda name,args:calls.append((name,args))
        driver.observe=lambda state,text:{'status':'pending'}
        self.assertEqual(driver.commit({},payload),{'status':'pending'})
        self.assertEqual(calls,[('click',{'pageId':2,'uid':'1_2'})])
        calls.clear();driver.click=lambda uid:body+' disabled'
        with self.assertRaises(NativeWorkerError):driver.commit({},payload)
        self.assertEqual(calls,[])

    def test_submit_tool_error_observes_same_job_without_repeating_send(self):
        driver=object.__new__(BrowserDriver);driver.page_id=2;driver.composer_uid='1_1'
        driver.request={'provider':'chatgpt','requested_mode':'pro'}
        payload='Exact authorized payload'
        driver.click=lambda uid:'uid=1_1 textbox "Pregunta a ChatGPT" value="'+payload+'"\nuid=1_2 button "Enviar"'
        with patch.object(driver,'call',side_effect=TransportError('MCP tool failed; effect is uncertain, no retry')) as call, \
             patch.object(driver,'observe',return_value={'status':'pending','evidence':{'send_verified':True}}) as observe:
            self.assertEqual(driver.commit({},payload)['status'],'pending')
        call.assert_called_once();observe.assert_called_once_with({},payload)
        self.assertEqual(driver.submit_attempts,1);self.assertIs(driver.submit_error['repeated'],False)

    def test_deepseek_final_answer_excludes_reasoning_marker_discussion(self):
        key = '00000000-0000-4000-8000-000000000001'
        begin, end = 'BEGIN_WEB_CHAT_RESPONSE:' + key, 'END_WEB_CHAT_RESPONSE:' + key
        body = ('uid=1_1 "Need first line exactly ' + begin + '. Last exactly ' + end + '. Good."\n'
                'uid=1_2 "' + begin + '"\nuid=1_3 LineBreak "\n"\n'
                'uid=1_4 "A checksum detects accidental changes in data."\nuid=1_5 LineBreak "\n"\n'
                'uid=1_6 "' + end + '"\nuid=1_7 button\nuid=1_8 button "Leer en voz alta"\n'
                'uid=1_9 textbox "Mensaje a DeepSeek" multiline')
        self.assertEqual(response_text(body, key), 'A checksum detects accidental changes in data.')
        self.assertEqual(terminal_control(body, 'deepseek', key), 'assistant_read_aloud_after_complete_envelope')
        self.assertIsNone(terminal_control(body.replace('button "Leer en voz alta"', 'button'), 'deepseek', key))
        self.assertIsNone(terminal_control(body.replace('button "Leer en voz alta"', 'button "Leer en voz alta" disabled'), 'deepseek', key))
        self.assertIsNone(response_text(body.split('uid=1_2')[0], key))

    def test_real_pro_power_menu_cannot_be_inferred_from_subscription_text(self):
        control = 'uid=1_2 menuitem "Potencia" description="Pro, 5 de 5. Usa las teclas de flecha izquierda y derecha para ajustar la potencia." focusable focused keyshortcuts="ArrowLeft ArrowRight"'
        self.assertEqual(observed_power(control), {'uid':'1_2', 'label':'Pro', 'value':5, 'focused':True})
        with self.assertRaises(NativeWorkerError):
            observed_power('uid=1_2 "Plan Pro"')
        with self.assertRaises(NativeWorkerError):
            observed_power(control.replace('5 de 5', '6 de 5'))

    def test_research_chip_must_be_inside_composer_and_preserve_full_dossier(self):
        payload = 'Complete authorized context'
        body = ('uid=1_1 textbox "Pregunta a ChatGPT" multiline value="' + payload + '\nInvestigación avanzada "\n'
                '  uid=1_2 image "Investigación avanzada" url="https://chatgpt.com/images/ecosystem/apps/deep_research_app/icon.png"\n'
                'uid=1_3 button "Enviar"')
        self.assertTrue(research_chip(body, '1_1'))
        self.assertEqual(checked_composer(body, '1_1', payload, 'deep-research'), payload)
        self.assertNotEqual(checked_composer(body, '1_1', 'Incomplete', 'deep-research'), 'Incomplete')
        with self.assertRaises(NativeWorkerError):
            checked_composer(body.replace('  uid=1_2', 'uid=1_2'), '1_1', payload, 'deep-research')


if __name__ == '__main__':
    unittest.main()
