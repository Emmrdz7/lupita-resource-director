"""Bounded courier diagnostics without retaining code or observed page content."""
from __future__ import annotations

import hashlib
import json
import re
from typing import Any, Callable

from browser_account_menu import operation_metadata


def tool_failed(item: dict) -> bool:
    result = item.get('result')
    return (item.get('status') != 'completed' or bool(item.get('error'))
            or isinstance(result, dict) and bool(result.get('isError')))


def _failure_category(item: dict) -> dict:
    # Error material is classified in memory only, never persisted verbatim.
    result = item.get('result')
    parts = [json.dumps(item.get('error'), ensure_ascii=False)] if item.get('error') else []
    # App-server promotes an MCP error to item.status='failed' and can omit
    # CallToolResult.isError while preserving the actual text in result.content.
    # The installed worker already reads that form for session ownership errors.
    content = result.get('content') if isinstance(result, dict) else None
    if tool_failed(item) and isinstance(content, list):
        parts.extend(block.get('text', '') for block in content
                     if isinstance(block, dict) and block.get('type') == 'text'
                     and isinstance(block.get('text'), str))
    text = '\n'.join(parts)[:65536]
    patterns = (
        ('session_busy', r'already.*(?:browser session|part of.*session)|controlled by another|ya.*sesión'),
        ('permission_denied', r'permission denied|access is denied|not permitted|not authorized|acceso denegado'),
        ('strict_locator_ambiguity', r'strict mode violation|resolved to [2-9][0-9]* elements|multiple elements|ambiguous locator'),
        ('syntax_error', r'\bSyntaxError\b|unexpected token|unterminated|missing [)\]}]'),
        ('reference_error', r'\bReferenceError\b|is not defined|before initialization'),
        ('unsupported_api', r'is not a function|unsupported (?:method|api)|unknown (?:method|api)|not supported'),
        ('authentication_required', r'authentication required|needs_user_auth|login required|sign.in required'),
        ('element_not_found', r'no (?:element|node).*found|element not found|resolved to 0 elements|locator.*not found'),
        ('timeout', r'\btimeout\b|timed out|deadline exceeded'),
        ('transport_closed', r'channel.*closed|connection.*closed|disconnected|transport.*closed'),
    )
    category = next((name for name, pattern in patterns if re.search(pattern, text, re.I | re.S)),
                    'unclassified_tool_error')
    return {'error_category': category, 'error_chars': len(text),
            'error_shape': {
                'status': item.get('status') if item.get('status') in {'completed', 'failed', 'in_progress'} else 'other',
                'error_field': bool(item.get('error')), 'result_object': isinstance(result, dict),
                'result_is_error': bool(result.get('isError')) if isinstance(result, dict) else False,
                'text_blocks': sum(isinstance(block, dict) and block.get('type') == 'text'
                    and isinstance(block.get('text'), str) for block in content) if isinstance(content, list) else 0},
            'error_sha256': hashlib.sha256(text.encode('utf-8')).hexdigest() if text else None}


def operation_diagnostics(events: list[dict], target: dict | None,
                          legacy_reader: Callable | None = None) -> dict[str, Any]:
    """Preserve successful ordinal compatibility and every attempted CUA error."""
    successful, failed = [], []
    attempted = success_count = failed_count = 0
    for event in events:
        item = event.get('item')
        if (event.get('type') != 'item.completed' or not isinstance(item, dict)
                or item.get('type') != 'mcp_tool_call' or item.get('server') != 'cua_repl'
                or item.get('tool') != 'js'):
            continue
        attempted += 1
        arguments = item.get('arguments')
        code = arguments.get('code', '') if isinstance(arguments, dict) else ''
        metadata = operation_metadata(code, target, legacy_reader)
        if tool_failed(item):
            failed_count += 1
            if len(failed) < 40:
                failed.append({'attempt_index': attempted, **metadata, **_failure_category(item)})
        else:
            success_count += 1
            if len(successful) < 40:
                successful.append({'call_index': success_count, 'attempt_index': attempted, **metadata})
    return {'courier_operations': successful, 'courier_failed_operations': failed,
            'courier_tool_counts': {'attempted': attempted, 'successful': success_count,
                                    'failed': failed_count, 'retained_limit_per_kind': 40}}


def account_navigation_prompt(request: dict) -> str:
    """Examples describe only opening observed enrolled menus, never switching."""
    target = request.get('target')
    if request.get('provider') != 'chatgpt' or not isinstance(target, dict):
        return ''
    names = target.get('account_menus')
    if not isinstance(names, list):
        return ''
    examples = '\n'.join('await chatTab.playwright.getByRole("menuitem", {name:'
        + json.dumps(name, ensure_ascii=False) + ',exact:true}).click();'
        for name in names if isinstance(name, str))
    close_examples = '\n'.join('await chatTab.playwright.getByRole("menu", {name:'
        + json.dumps(name, ensure_ascii=False) + ',exact:true}).press("Escape");'
        for name in names if isinstance(name, str))
    if not examples:
        return ''
    enterprise_hint = (
        'For this enterprise destination, an observed enrolled "emmrdz Cuenta personal" menuitem is the '
        'account-submenu trigger for the CURRENT session, not evidence that the requested enterprise account '
        'is missing. If that row is visible and its submenu is closed, expand that row with its exact '
        'configured click below BEFORE deciding whether the enterprise email/workspace is present. '
        if target.get('workspace_kind') == 'enterprise' and 'emmrdz Cuenta personal' in names else '')
    return ('\nMASTER ACCOUNT NAVIGATION: the outer profile menu and the account submenu are TWO levels. '
        'An outer menuitem with the account name is not the ordered account menu and does not prove identity. '
        'The OUTER profile menu does not show the email/workspace list by design; missing emails or a missing '
        'requested workspace THERE is NOT a blocker. Only the EXPANDED account submenu can establish their '
        'presence or absence. A configured account trigger visible in the outer menu must be expanded before '
        'judging account availability. Its displayed name may describe the current personal workspace even '
        'when the requested destination is enterprise. '
        + enterprise_hint +
        'Use this sequence only at a phase where the account protocol permits inspection: NEW before filling; '
        'RECOVERY or final inspection only AFTER the complete correlated answer and terminal control are visible. '
        'FIRST inspect which menus are ALREADY EXPANDED in the current full state; never blindly toggle the '
        'profile button or an already open account submenu. If the exact enrolled named account menu and its '
        'ordered rows are already visible, obtain a fresh standalone full DOM snapshot and then its exact '
        'account receipt DIRECTLY, with no opening clicks. During final inspection/recovery the complete '
        'correlated answer and terminal control must also be visible in that full snapshot. '
        'If only the OUTER profile menu is already expanded, open only its observed configured account '
        'menuitem; do not click the profile button again because that would collapse the menu. '
        'Only if neither menu is expanded should you open the observed profile button, then read a fresh '
        'full DOM snapshot. '
        'For the closed-submenu case ONLY, if the fresh DOM shows one of the configured account names as a menuitem, open that exact observed menuitem '
        'with the matching standalone call below. This opens a submenu; it does not select a member or workspace. '
        'Do not use hover or evaluate a closed submenu. Do not click a name absent from the current snapshot.\n'
        + examples + '\n'
        'Immediately read nodeRepl.write(await chatTab.playwright.domSnapshot()); as its own call. '
        'Only when the account menu and its ordered email/workspace rows are actually visible, run the supplied '
        'standalone account-receipt expression for that exact menu. Listing options alone is never proof. '
        'AFTER the checked receipt proves the enrolled email/workspace and BEFORE the single fill, close '
        'the still-observed account submenu with exactly ONE matching standalone named-MENU Escape call '
        'from below. Use role "menu", never "menuitem" or another role, and the exact menu name just '
        'observed. This Escape preserves the checked identity proof; any unrelated click invalidates it. '
        'Do not click a row or the page to dismiss the menus, and do not append another operation:\n'
        + close_examples + '\n'
        'This closing step applies only before NEW-mode filling; final verification and read-only recovery '
        'must leave the exact receipt as their final call. '
        'AFTER an authorized member/workspace switch in NEW mode, a loading view or temporarily absent profile '
        'button is a UI transition, not evidence that the account is absent. Before clicking the profile button '
        'again, use ONE bounded standalone wait for the previously observed profile button to become visible. '
        'Use only the exact button name already observed, choosing its matching documented call:\n'
        'await chatTab.playwright.getByRole("button", {name:"Abrir menú de perfil",exact:true}).waitFor({state:"visible",timeoutMs:45000});\n'
        'await chatTab.playwright.getByRole("button", {name:"Open profile menu",exact:true}).waitFor({state:"visible",timeoutMs:45000});\n'
        'After that one successful wait, obtain a fresh standalone '
        'nodeRepl.write(await chatTab.playwright.domSnapshot());. Only then reopen the observed profile and '
        'account menus and recheck the ordered rows and exact identity receipt before filling. Do not reuse '
        'the identity proof from before the switch. No arbitrary sleeps, repeated polling or repeated waits. '
        'This transition step never authorizes switching during read-only recovery. A wait error is a tool '
        'error and must stop this run under the following rule. '
        'The validator requires zero failed tool calls. At the FIRST tool error, stop all browser operations; '
        'do not retry even a read or menu-opening call, inspect further, open another tab or replay any fill/send. '
        'Return blocked with an empty answer if no text input or send was attempted; otherwise return '
        'unknown_effect with an empty answer. Never claim a successful receipt or delivery after a tool error.\n')
