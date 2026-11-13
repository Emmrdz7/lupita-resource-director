import json
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
from work_control.master_bridge_diagnostics import account_navigation_prompt, operation_diagnostics


def event(code, *, status='completed', error=None, result=None, event_type='item.completed'):
    return {'type': event_type, 'item': {'id': 'ephemeral-id', 'type': 'mcp_tool_call',
        'server': 'cua_repl', 'tool': 'js', 'status': status, 'arguments': {'code': code},
        'error': error, 'result': result}}


class CourierDiagnosticsTests(unittest.TestCase):
    def test_appserver_failed_status_reads_content_when_is_error_flag_is_absent(self):
        # App-server supplies failed status and textual MCP error but can omit
        # CallToolResult.isError. This is also what the installed busy-tab gate reads.
        result = operation_diagnostics([event('await cua.getTab("observed", {browser: chatBrowser.browserId});',
            status='failed', result={'content': [{'type': 'text',
                'text': 'Tab is controlled by another browser session. PRIVATE_SESSION_LABEL'}]}, error=None)], {})
        row = result['courier_failed_operations'][0]
        self.assertEqual(row['error_category'], 'session_busy')
        self.assertGreater(row['error_chars'], 0)
        self.assertEqual(row['error_shape'], {'status': 'failed', 'error_field': False,
            'result_object': True, 'result_is_error': False, 'text_blocks': 1})
        self.assertNotIn('PRIVATE_SESSION_LABEL', json.dumps(result))
        self.assertEqual(result['courier_tool_counts']['failed'], 1)

    def test_failed_result_with_no_content_remains_diagnostic_without_exception(self):
        result = operation_diagnostics([event('', status='failed', result={'content': None})], {})
        row = result['courier_failed_operations'][0]
        self.assertEqual(row['error_category'], 'unclassified_tool_error')
        self.assertEqual(row['error_shape']['text_blocks'], 0)
        self.assertIsNone(row['error_sha256'])

    def test_failed_calls_preserve_attempt_ordinals_without_contaminating_success_indices(self):
        rows = [event('await cua.getState();', event_type='item.started'),
                event('await cua.getState();'),
                event('await chatTab.unknown();', status='failed', error={'message': 'unknown is not a function'}),
                event('nodeRepl.write(await chatTab.playwright.domSnapshot());'),
                event('await chatTab.getAXState();', result={'isError': True,
                      'content': [{'type': 'text', 'text': 'Timeout while observing private-title'}]})]
        result = operation_diagnostics(rows, {})
        self.assertEqual(result['courier_tool_counts'], {'attempted': 4, 'successful': 2,
                         'failed': 2, 'retained_limit_per_kind': 40})
        self.assertEqual([row['call_index'] for row in result['courier_operations']], [1, 2])
        self.assertEqual([row['attempt_index'] for row in result['courier_operations']], [1, 3])
        self.assertEqual([row['attempt_index'] for row in result['courier_failed_operations']], [2, 4])
        self.assertEqual([row['error_category'] for row in result['courier_failed_operations']],
                         ['unsupported_api', 'timeout'])
        encoded = json.dumps(result)
        self.assertNotIn('private-title', encoded)
        self.assertNotIn('unknown is not', encoded)
        self.assertNotIn('await chatTab', encoded)
        self.assertNotIn('ephemeral-id', encoded)

    def test_error_classification_is_fixed_labels_and_never_retains_private_text(self):
        cases = {'session_busy': 'This tab is controlled by another browser session',
                 'permission_denied': 'Access is denied',
                 'strict_locator_ambiguity': 'strict mode violation resolved to 2 elements',
                 'syntax_error': 'SyntaxError: unexpected token',
                 'reference_error': 'ReferenceError: chatTab is not defined',
                 'unsupported_api': 'hover is not a function',
                 'authentication_required': 'authentication required',
                 'element_not_found': 'locator target not found',
                 'timeout': 'operation timed out',
                 'transport_closed': 'connection closed',
                 'unclassified_tool_error': 'unrecognized failure'}
        for category, message in cases.items():
            with self.subTest(category=category):
                raw = message + ' SENSITIVE@example.test PRIVATE_PAGE_TEXT'
                result = operation_diagnostics([event('private-code', status='failed', error=raw)], {})
                row = result['courier_failed_operations'][0]
                self.assertEqual(row['error_category'], category)
                self.assertEqual(len(row['error_sha256']), 64)
                self.assertNotIn('SENSITIVE', json.dumps(result))
                self.assertNotIn('PRIVATE_PAGE', json.dumps(result))
                self.assertNotIn('private-code', json.dumps(result))

    def test_bounded_storage_keeps_true_counts_and_non_cua_items_are_ignored(self):
        other = event('private')
        other['item']['server'] = 'other-server'
        rows = [event('', status='failed') for _ in range(45)] + [event('') for _ in range(44)] + [other]
        result = operation_diagnostics(rows, {})
        self.assertEqual(len(result['courier_failed_operations']), 40)
        self.assertEqual(len(result['courier_operations']), 40)
        self.assertEqual(result['courier_tool_counts']['attempted'], 89)
        self.assertEqual(result['courier_tool_counts']['failed'], 45)
        self.assertEqual(result['courier_tool_counts']['successful'], 44)
        self.assertIsNone(result['courier_failed_operations'][0]['error_sha256'])

    def test_submenu_example_is_exact_configured_click_and_retains_phase_restrictions(self):
        request = {'provider': 'chatgpt', 'target': {'account_menus': ['emmrdz Cuenta personal']}}
        prompt = account_navigation_prompt(request)
        self.assertIn('await chatTab.playwright.getByRole("menuitem", {name:"emmrdz Cuenta personal",exact:true}).click();', prompt)
        self.assertIn('TWO levels', prompt)
        self.assertIn('RECOVERY or final inspection only AFTER', prompt)
        self.assertIn('does not select a member or workspace', prompt)
        self.assertIn('Do not use hover or evaluate a closed submenu', prompt)
        self.assertIn('Do not click a name absent from the current snapshot', prompt)
        self.assertIn('never proof', prompt)
        self.assertIn('At the FIRST tool error, stop all browser operations', prompt)
        self.assertIn('do not retry even a read or menu-opening call', prompt)
        self.assertIn('unknown_effect with an empty answer', prompt)
        self.assertNotIn('correct only the observed', prompt)
        self.assertEqual(account_navigation_prompt({'provider': 'deepseek', 'target': request['target']}), '')
        self.assertEqual(account_navigation_prompt({'provider': 'chatgpt', 'target': {}}), '')

    def test_enterprise_presence_is_decided_only_after_expanding_observed_personal_trigger(self):
        request = {'provider': 'chatgpt', 'target': {'workspace_kind': 'enterprise',
            'account_menus': ['Own Business', 'emmrdz Cuenta personal']}}
        prompt = account_navigation_prompt(request)
        self.assertIn('The OUTER profile menu does not show the email/workspace list by design', prompt)
        self.assertIn('requested workspace THERE is NOT a blocker', prompt)
        self.assertIn('Only the EXPANDED account submenu can establish their presence or absence', prompt)
        self.assertIn('expand that row with its exact configured click below BEFORE deciding', prompt)
        self.assertIn('await chatTab.playwright.getByRole("menuitem", {name:"emmrdz Cuenta personal",exact:true}).click();', prompt)
        self.assertIn('Do not click a name absent from the current snapshot', prompt)
        self.assertIn('Listing options alone is never proof', prompt)
        self.assertIn('At the FIRST tool error, stop all browser operations', prompt)

    def test_authorized_workspace_transition_waits_once_then_refreshes_identity(self):
        prompt = account_navigation_prompt({'provider': 'chatgpt', 'target': {
            'workspace_kind': 'enterprise', 'account_menus': ['emmrdz Cuenta personal']}})
        self.assertIn('AFTER an authorized member/workspace switch in NEW mode', prompt)
        self.assertIn('is a UI transition, not evidence that the account is absent', prompt)
        self.assertIn('previously observed profile button', prompt)
        self.assertIn('getByRole("button", {name:"Abrir menú de perfil",exact:true}).waitFor({state:"visible",timeoutMs:45000});', prompt)
        self.assertIn('getByRole("button", {name:"Open profile menu",exact:true}).waitFor({state:"visible",timeoutMs:45000});', prompt)
        self.assertIn('After that one successful wait, obtain a fresh standalone nodeRepl.write', prompt)
        self.assertIn('Do not reuse the identity proof from before the switch', prompt)
        self.assertIn('No arbitrary sleeps, repeated polling or repeated waits', prompt)
        self.assertIn('never authorizes switching during read-only recovery', prompt)
        self.assertIn('A wait error is a tool error and must stop this run', prompt)

    def test_presend_menu_close_uses_exact_named_menu_escape_only(self):
        prompt = account_navigation_prompt({'provider': 'chatgpt', 'target': {
            'account_menus': ['Own Business', 'emmrdz Cuenta personal']}})
        for name in ('Own Business', 'emmrdz Cuenta personal'):
            self.assertIn('await chatTab.playwright.getByRole("menu", {name:'
                + json.dumps(name) + ',exact:true}).press("Escape");', prompt)
        self.assertIn('Use role "menu", never "menuitem" or another role', prompt)
        self.assertIn('any unrelated click invalidates it', prompt)
        self.assertIn('do not append another operation', prompt)
        self.assertIn('final verification and read-only recovery must leave the exact receipt as their final call', prompt)

    def test_open_menus_are_inspected_without_blind_toggle_during_recovery(self):
        prompt = account_navigation_prompt({'provider': 'chatgpt', 'tab_id': 'observed-existing-tab',
            'target': {'account_menus': ['emmrdz Cuenta personal']}})
        self.assertIn('FIRST inspect which menus are ALREADY EXPANDED', prompt)
        self.assertIn('never blindly toggle the profile button or an already open account submenu', prompt)
        self.assertIn('account receipt DIRECTLY, with no opening clicks', prompt)
        self.assertIn('correlated answer and terminal control must also be visible in that full snapshot', prompt)
        self.assertIn('If only the OUTER profile menu is already expanded, open only its observed configured account menuitem', prompt)
        self.assertIn('do not click the profile button again because that would collapse the menu', prompt)
        self.assertIn('Only if neither menu is expanded should you open the observed profile button', prompt)
        self.assertIn('At the FIRST tool error, stop all browser operations', prompt)


if __name__ == '__main__':
    unittest.main()
