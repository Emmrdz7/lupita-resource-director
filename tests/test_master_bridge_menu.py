from __future__ import annotations

import copy
import hashlib
import importlib.util
import json
from pathlib import Path
import shutil
import subprocess
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
from work_control import master_bridge_menu as menu

spec = importlib.util.spec_from_file_location('_master_menu_test_targets',
    Path(__file__).resolve().parents[1] / 'src/bridges/web_chat/web_chat_targets.py')
targets = importlib.util.module_from_spec(spec)
spec.loader.exec_module(targets)


class MasterBridgeMenuTests(unittest.TestCase):
    def setUp(self):
        self.name = 'emmrdz Cuenta personal'
        self.target = {'account_menus': [self.name, 'Own Business'], 'expected_email': 'emmanuel.rod.ar@gmail.com',
                       'workspace_name': 'Cuenta personal', 'workspace_kind': 'personal'}
        self.rows = [{'name': 'emmanuel.rod.ar@gmail.com', 'checkmarked': False},
                     {'name': 'Own Business', 'checkmarked': False},
                     {'name': 'Cuenta personal', 'checkmarked': True},
                     {'name': 'emmanuel.rod.ar@hotmail.com', 'checkmarked': False},
                     {'name': 'Own Business', 'checkmarked': False}]

    def test_short_exact_read_and_existing_legacy_are_the_only_exceptions(self):
        short = menu.account_menu_code(self.name)
        self.assertLess(len(short), 500)
        self.assertLess(len(short), len(targets.account_menu_code(self.name)))
        self.assertEqual(menu.account_menu_read(short, self.target, targets.account_menu_read), self.name)
        self.assertEqual(menu.account_menu_read(targets.account_menu_code(self.name), self.target, targets.account_menu_read), self.name)
        mutations = [short + 'fetch("https://example.invalid");', short.replace('innerText', 'textContent'),
                     short.replace('"href"', '"data-href"'), short.replace('exact:true', 'exact:false'),
                     short.replace('{8,64}', '*'), short.replace('.trim()', '.trim().toLowerCase()'),
                     'nodeRepl.write("fabricated rows");', menu.account_menu_code('Other account menu')]
        for mutation in mutations:
            with self.subTest(mutation=hashlib.sha256(mutation.encode()).hexdigest()):
                self.assertIsNone(menu.account_menu_read(mutation, self.target, targets.account_menu_read))

    def equivalent_reads(self):
        short = menu.account_menu_code(self.name)
        return [short.rstrip(';'), short.replace('nodeRepl.write(', 'nodeRepl . write (')
                .replace(',exact:true', ', exact : true').replace('.evaluate(e=>', '.evaluate( e => '),
                short.replace('"menu"', "'menu'").replace('"href"', "'href'"),
                short.replace('[role="menuitem"]', '[role=menuitem]'),
                short.replace("'[role=\"menuitem\"]'", '"[role=\'menuitem\']"')]

    def test_only_equivalent_whitespace_quotes_and_optional_semicolon_are_allowed(self):
        for code in self.equivalent_reads():
            with self.subTest(code_sha256=hashlib.sha256(code.encode()).hexdigest()):
                self.assertEqual(menu.account_menu_read(code, self.target), self.name)
                self.assertEqual(menu.operation_metadata(code, self.target)['read_code_syntax'], 'equivalent_short')
        # Exact logged failing final-read hash proves this regression is covered.
        no_semicolon = menu.account_menu_code(self.name).rstrip(';')
        self.assertEqual(hashlib.sha256(no_semicolon.encode()).hexdigest(),
                         'd488c2b6049b5bc9ff1c42dce788cba4804a5f35efa24a3d353f223c69c82788')

    def test_token_normalization_cannot_admit_added_or_changed_expressions(self):
        short = menu.account_menu_code(self.name)
        changes = [short + ';', short + '\nnodeRepl.write([]);', short.replace('nodeRepl.', 'nodeRepl/*comment*/.'),
                   short.replace('nodeRepl.', 'nodeRepl//comment\n.'), short.replace('"menu"', '`menu`'),
                   short.replace('"menu"', '"me"+"nu"'), short.replace('innerText', 'outerHTML'),
                   short.replace('[role="menuitem"]', '[role]'), short.replace('[role="menuitem"]', '[role="menuitem"],body'),
                   short.replace('||""', '||"forged"'), short.replace('checkmarked:', 'checkmarked:true||'),
                   short.replace('icons-[a-f0-9]', 'icons-[a-z0-9]'), short.replace('$/.test', '$/i.test'),
                   short.replace('e.querySelectorAll', 'document.querySelectorAll'), short.replace('.trim()', '.trim().slice(1)'),
                   short.replace('getAttribute("href")', 'getAttribute("href")||fetch("x")')]
        for code in changes:
            with self.subTest(code_sha256=hashlib.sha256(code.encode()).hexdigest()):
                self.assertIsNone(menu.account_menu_read(code, self.target))

    def test_rendered_receipt_still_requires_unique_mark_under_exact_member(self):
        self.assertEqual(targets.account_identity(self.rows, self.target)['account_email'], self.target['expected_email'])
        for variant in ['second_mark', 'wrong_member', 'wrong_workspace', 'checked_email', 'numeric_mark']:
            rows = copy.deepcopy(self.rows)
            if variant == 'second_mark': rows[4]['checkmarked'] = True
            if variant == 'wrong_member': rows[0]['name'] = 'emmanuel.rod.ar@hotmail.com'
            if variant == 'wrong_workspace': rows[2]['name'] = 'Own Business'
            if variant == 'checked_email': rows[2]['checkmarked'] = False; rows[0]['checkmarked'] = True
            if variant == 'numeric_mark': rows[2]['checkmarked'] = 1
            with self.subTest(variant=variant):
                self.assertIsNone(targets.account_identity(rows, self.target))
        body = '- menu ' + json.dumps(self.name) + ':\n' + '\n'.join(
            '  - menuitem ' + json.dumps(row['name']) for row in self.rows)
        self.assertEqual(targets.visible_menu_names(body, self.name), [row['name'] for row in self.rows])
        self.assertNotEqual(targets.visible_menu_names(body, self.name), [row['name'] for row in reversed(self.rows)])

    def test_diagnostics_are_fixed_labels_and_hashes_without_source_content(self):
        secret = 'PERSONAL-MESSAGE-THAT-MUST-NOT-BE-LOGGED'
        code = 'nodeRepl.write(await chatTab.playwright.domSnapshot() + ' + json.dumps(secret) + ');'
        result = menu.operation_metadata(code, self.target)
        self.assertEqual(result['kind'], 'full_dom_read')
        self.assertEqual(result['read_code_syntax'], 'noncanonical')
        self.assertEqual(result['code_sha256'], hashlib.sha256(code.encode()).hexdigest())
        self.assertNotIn(secret, json.dumps(result))
        self.assertNotIn('chatTab', json.dumps(result))
        self.assertEqual(menu.operation_metadata(menu.account_menu_code(self.name), self.target)['read_code_syntax'], 'exact_short')
        self.assertEqual(menu.operation_metadata(targets.account_menu_code(self.name), self.target,
                                                targets.account_menu_read)['read_code_syntax'], 'exact_legacy')
        canonical = menu.operation_metadata(menu.account_menu_code(self.name), self.target)
        equivalent = menu.operation_metadata(menu.account_menu_code(self.name).rstrip(';'), self.target)
        self.assertEqual(canonical['normalized_tokens_sha256'], equivalent['normalized_tokens_sha256'])
        self.assertNotEqual(canonical['code_sha256'], equivalent['code_sha256'])
        self.assertEqual(equivalent['canonical_match'], 'token_equal')
        self.assertFalse(equivalent['final_semicolon'])
        different = menu.operation_metadata(menu.account_menu_code(self.name).replace('innerText', 'outerHTML'), self.target)
        self.assertEqual(different['canonical_match'], 'different')
        self.assertEqual(different['first_mismatch']['observed_kind'], 'word')
        self.assertNotIn('outerHTML', json.dumps(different))
        self.assertNotIn(self.name, json.dumps(different))

    @unittest.skipUnless(shutil.which('node'), 'Node not installed for offline DOM fixture')
    def test_exact_short_js_executes_only_mock_rendered_rows_and_anchored_sprite(self):
        # Offline fixture, not a browser: exercises JS syntax and exact sprite
        # matching using only deterministic fake menu row objects.
        sprites = ['/cdn/assets/icons-6ebea97f8ec71b9f.svg#checkmark-lg-light-16',
                   'https://foreign.test/cdn/assets/icons-6ebea97f8ec71b9f.svg#checkmark-lg-light-16',
                   '/cdn/assets/icons-6ebea97f8ec71b9f.svg#other-icon',
                   '/cdn/assets/icons-NOTHEX.svg#checkmark-lg-light-16']
        for sprite, code in [(sprite, menu.account_menu_code(self.name)) for sprite in sprites] + [
                (sprites[0], code) for code in self.equivalent_reads()]:
            script = '''let captured;
const rows=JSON.parse(process.argv[1]),sprite=process.argv[2];
const fake={querySelectorAll:q=>{if(!['[role="menuitem"]',"[role='menuitem']",'[role=menuitem]'].includes(q))throw Error('selector');return rows.map(r=>({innerText:r.name,querySelectorAll:s=>{if(s!=='svg use')throw Error('icon selector');return r.checkmarked?[{getAttribute:a=>{if(a!=='href')throw Error('attribute');return sprite;}}]:[];}}));}};
const nodeRepl={write:value=>{captured=value;}};
const chatTab={playwright:{getByRole:(role,options)=>{if(role!=='menu'||options.name!=="emmrdz Cuenta personal"||options.exact!==true)throw Error('scope');return{evaluate:f=>f(fake)};}}};
(async()=>{''' + code + ''';process.stdout.write(captured);})().catch(e=>{process.stderr.write(String(e));process.exitCode=1;});'''
            process = subprocess.run([shutil.which('node'), '-e', script, json.dumps(self.rows), sprite],
                                     capture_output=True, text=True, timeout=5, check=True)
            observed = json.loads(process.stdout)
            self.assertEqual([row['name'] for row in observed], [row['name'] for row in self.rows])
            self.assertEqual(observed[2]['checkmarked'], sprite == sprites[0])
