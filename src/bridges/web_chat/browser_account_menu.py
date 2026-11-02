"""Small exact read of rendered account rows, with metadata-only diagnostics.

The installed ordered-menu, unique-checkmark and exact-member validators remain
unchanged. This only avoids copying the long legacy SVG path into each JS call.
"""
from __future__ import annotations

import hashlib
import json
import re
from functools import lru_cache
from typing import Callable

SPRITE_PATTERN = r'^\/cdn\/assets\/icons-[a-f0-9]{8,64}\.svg#checkmark-lg-light-16$'


def _string_token(code: str, start: int) -> tuple[str, int] | None:
    quote, index, value = code[start], start + 1, []
    escapes = {'\\': '\\', "'": "'", '"': '"', '/': '/', 'n': '\n', 'r': '\r',
               't': '\t', 'b': '\b', 'f': '\f'}
    while index < len(code):
        char = code[index]
        if char == quote:
            return ''.join(value), index + 1
        if char in '\r\n' or ord(char) < 32:
            return None
        if char == '\\':
            index += 1
            if index >= len(code):
                return None
            char = code[index]
            if char == 'u':
                digits = code[index + 1:index + 5]
                if len(digits) != 4 or re.fullmatch('[a-fA-F0-9]{4}', digits) is None:
                    return None
                value.append(chr(int(digits, 16)))
                index += 5
                continue
            if char not in escapes:
                return None
            value.append(escapes[char])
        else:
            value.append(char)
        index += 1
    return None


def _expression_tokens(code: str) -> tuple | None:
    """Lex only the small expression vocabulary; never evaluate candidate JS.

    Comments, templates, added statements, changed names/operators and altered
    regexes cannot compare equal to the canonical token stream. This is not a
    general JavaScript parser or an authorization to evaluate arbitrary code.
    """
    if not isinstance(code, str) or len(code) > 12000:
        return None
    result, index = [], 0
    while index < len(code):
        char = code[index]
        if char in ' \t\r\n':
            index += 1
            continue
        if char in "'\"":
            parsed = _string_token(code, index)
            if parsed is None:
                return None
            value, index = parsed
            # These are the same one attribute selector, not arbitrary CSS.
            if value in ('[role="menuitem"]', "[role='menuitem']", '[role=menuitem]'):
                value = '[role="menuitem"]'
            result.append(('string', value))
            continue
        if char == '/':
            if code[index:index + 2] in {'//', '/*'}:
                return None
            start, index, in_class = index, index + 1, False
            while index < len(code):
                current = code[index]
                if current in '\r\n':
                    return None
                if current == '\\':
                    index += 2
                    continue
                if current == '[': in_class = True
                elif current == ']': in_class = False
                elif current == '/' and not in_class:
                    index += 1
                    result.append(('regex', code[start:index]))
                    break
                index += 1
            else:
                return None
            continue
        word = re.match(r'[A-Za-z_$][A-Za-z0-9_$]*|[0-9]+', code[index:])
        if word:
            result.append(('word', word.group()))
            index += len(word.group())
            continue
        operator = next((value for value in ('...', '=>', '||', '===') if code.startswith(value, index)), None)
        if operator:
            result.append(('operator', operator)); index += len(operator); continue
        if char in '.(){}[],:;':
            result.append(('punctuation', char)); index += 1; continue
        return None
    if result and result[-1] == ('punctuation', ';'):
        result.pop()
    return tuple(result)


@lru_cache(maxsize=64)
def _canonical_tokens(name: str) -> tuple | None:
    return _expression_tokens(account_menu_code(name))


def account_menu_code(name: str) -> str:
    return ('nodeRepl.write(JSON.stringify(await chatTab.playwright.getByRole("menu",{name:'
            + json.dumps(name, ensure_ascii=False) + ',exact:true}).evaluate(e=>[...e.querySelectorAll(\'[role="menuitem"]\')]'
            '.map(r=>({name:r.innerText.trim(),checkmarked:[...r.querySelectorAll("svg use")]'
            '.some(u=>/' + SPRITE_PATTERN + '/.test(u.getAttribute("href")||""))})))));')


def account_menu_read(code: str, target: dict, legacy_reader: Callable | None = None) -> str | None:
    if not isinstance(code, str) or not isinstance(target, dict):
        return None
    names = target.get('account_menus', [])
    if not isinstance(names, list):
        return None
    candidate = _expression_tokens(code)
    found = next((name for name in names if isinstance(name, str) and candidate is not None
                  and candidate == _canonical_tokens(name)), None)
    return found if found is not None else legacy_reader(code, target) if callable(legacy_reader) else None


def operation_metadata(code: str, target: dict | None = None, legacy_reader: Callable | None = None) -> dict:
    """Only fixed labels, length and digest; never retain arguments or UI text."""
    code = code if isinstance(code, str) else ''
    match = account_menu_read(code, target or {})
    if match is not None:
        kind, syntax = 'account_receipt', 'exact_short' if code.strip() == account_menu_code(match) else 'equivalent_short'
    elif callable(legacy_reader) and legacy_reader(code, target or {}) is not None:
        kind, syntax = 'account_receipt', 'exact_legacy'
    elif re.fullmatch(r'\s*nodeRepl\.write\(\s*await\s+chatTab\.playwright\.domSnapshot\(\s*\)\s*\)\s*;?\s*', code):
        kind, syntax = 'full_dom_read', 'exact'
    elif '.evaluate' in code and ('getByRole("menu"' in code or "getByRole('menu'" in code or 'querySelectorAll' in code):
        kind, syntax = 'account_receipt', 'noncanonical'
    elif 'domSnapshot' in code:
        kind, syntax = 'full_dom_read', 'noncanonical'
    elif 'nodeRepl.write' in code:
        kind, syntax = 'output_operation', 'not_an_exact_read'
    elif re.search(r'\.(?:fill|typeText|paste)\s*\(', code):
        kind, syntax = 'text_input', 'not_a_read'
    elif re.search(r'\.(?:click|press|pressKey)\s*\(', code):
        kind, syntax = 'ui_action', 'not_a_read'
    elif 'cua.getState' in code or 'cua.getBrowser' in code or 'cua.getTab' in code or 'cua.createBrowserTab' in code:
        kind, syntax = 'surface_selection', 'not_a_read'
    else:
        kind, syntax = 'other_operation', 'unclassified'
    result = {'kind': kind, 'read_code_syntax': syntax, 'code_chars': len(code),
              'code_sha256': hashlib.sha256(code.encode('utf-8')).hexdigest()}
    if kind == 'account_receipt':
        tokens = _expression_tokens(code)
        result.update(normalization_version=1, token_count=len(tokens) if tokens is not None else None,
                      final_semicolon=code.rstrip().endswith(';'),
                      canonical_match='byte_exact' if syntax == 'exact_short' else 'token_equal' if syntax == 'equivalent_short'
                                      else 'legacy_exact' if syntax == 'exact_legacy' else 'different' if tokens is not None else 'unparseable')
        # Hash the normal form without retaining literal menu names or code.
        result['normalized_tokens_sha256'] = (hashlib.sha256(json.dumps(tokens, ensure_ascii=False,
            separators=(',', ':')).encode('utf-8')).hexdigest() if tokens is not None else None)
        if tokens is not None and match is None and syntax != 'exact_legacy':
            names = (target or {}).get('account_menus', [])
            candidates = [_canonical_tokens(name) for name in names if isinstance(name, str)]
            candidates = [value for value in candidates if value is not None]
            if candidates:
                canonical = min(candidates, key=lambda value: sum(a != b for a, b in zip(tokens, value)) + abs(len(tokens) - len(value)))
                at = next((i for i, (a, b) in enumerate(zip(tokens, canonical)) if a != b), min(len(tokens), len(canonical)))
                result['first_mismatch'] = {'token_index': at,
                    'observed_kind': tokens[at][0] if at < len(tokens) else 'missing',
                    'expected_kind': canonical[at][0] if at < len(canonical) else 'end'}
    return result
