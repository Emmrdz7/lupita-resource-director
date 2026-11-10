import sys
from pathlib import Path
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src/bridges/web_chat"))
from devtools_browser import BrowserDriver, composer_value, node, response_text, payload_visible, toggle_value, terminal_control
from devtools_worker import NativeWorkerError


class VisibleNativeParsingTests(unittest.TestCase):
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

    def test_whole_sent_payload_is_required_not_only_uuid(self):
        payload = 'WEB_CHAT_REQUEST:fake\nall authorized context\nlast line'
        body = 'uid=1_0 RootWebArea "ChatGPT" url="https://chatgpt.com/"\n uid=1_1 "WEB_CHAT_REQUEST:fake"\n uid=1_2 "all authorized context"\n uid=1_3 "last line"'
        self.assertTrue(payload_visible(body, payload))
        self.assertFalse(payload_visible(body.replace('all authorized context', 'truncated'), payload))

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
        driver.click = lambda uid: 'uid=1_1 textbox "Mensaje a DeepSeek"\n uid=1_2 button'
        calls = []
        driver.call = lambda *args, **kwargs: calls.append((args, kwargs))
        with self.assertRaises(NativeWorkerError):
            driver.commit({}, 'Exact authorized payload')
        self.assertEqual(calls, [])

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


if __name__ == '__main__':
    unittest.main()
