from __future__ import annotations

import copy
import hashlib
import json
from pathlib import Path
import sys
import unittest
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from work_control import master_bridge_receipts as receipts


class MasterBridgeReceiptTests(unittest.TestCase):
    def setUp(self):
        self.identifier = str(uuid.uuid4())
        self.other = str(uuid.uuid4())
        self.extension = str(uuid.uuid4())
        self.config = {"allowed_projects": ["lupita"], "binding": {
            "browser_family": "chrome", "profile_name": "Rodrigo Emmanuel",
            "extension_instance_id": self.extension}, "advisors": {
            "deepseek": {"enabled": True, "provider": "deepseek", "resource_group": "deepseek"},
            "chatgpt-personal": {"enabled": True, "provider": "chatgpt", "resource_group": "chatgpt-personal",
                "expected_email": "owner@example.com", "workspace_name": "Cuenta personal", "workspace_kind": "personal",
                "account_menus": ["Accounts"]}}}
        self.fact = {"schema": 1, "project": "lupita", "id": self.identifier,
            "advisor": "deepseek", "send_verified": True, "source": {
                "provider": "codex-cua-extension", "extension_instance_id": self.extension,
                "tab_id": "original-tab", "url": "https://chat.deepseek.com/a/chat/s/" + self.other}}
        self.observation = {"full_state": True, "read_only": True,
            "observed_at": "2026-10-12T04:00:00+00:00", "source": {
                "provider": "codex-cua-extension", "browser_family": "chrome", "browser_id": "actual-browser",
                "profile_name": "Rodrigo Emmanuel", "extension_instance_id": self.extension,
                "tab_id": "observer-tab", "url": self.fact["source"]["url"]}, "body": self.body()}

    def envelope(self, answer="Bounded answer", identifier=None):
        identity = identifier or self.identifier
        return f"BEGIN_WEB_CHAT_RESPONSE:{identity}\n{answer}\nEND_WEB_CHAT_RESPONSE:{identity}"

    def body(self, envelopes=None, terminal='- button "Copy"'):
        return ("- generic: unrelated personal sidebar title\n"
                f"WEB_CHAT_REQUEST:{self.identifier}\n" + (envelopes or self.envelope()) + "\n" + terminal)

    def build(self, *, observation=None, fact=None, advisor="deepseek", **kwargs):
        return receipts.build_recovery_receipt(request_id=self.identifier, advisor=advisor,
            config=self.config, send_fact=fact or self.fact,
            observation=observation or self.observation, **kwargs)

    def test_compact_chatgpt_paragraph_preserves_a_complete_exact_uuid_pair(self):
        compact = f'- paragraph: BEGIN_WEB_CHAT_RESPONSE:{self.identifier} BRIDGE_LUPITA_OK END_WEB_CHAT_RESPONSE:{self.identifier}'
        observation = {**self.observation, 'body': self.body(envelopes=compact)}
        result = self.build(observation=observation)
        self.assertEqual(result['answer'], 'BRIDGE_LUPITA_OK')
        self.assertEqual(result['evidence']['response_envelope_count'], 1)
        self.assertEqual(result['evidence']['terminal_control'], 'Copy')

    def test_compact_envelope_rejects_wrong_closing_uuid_and_nested_markers(self):
        for answer, end in [('OK', self.other), (f'OK BEGIN_WEB_CHAT_RESPONSE:{self.identifier} bad', self.identifier)]:
            compact = f'- paragraph: BEGIN_WEB_CHAT_RESPONSE:{self.identifier} {answer} END_WEB_CHAT_RESPONSE:{end}'
            with self.subTest(answer=answer), self.assertRaises(receipts.ReceiptError):
                self.build(observation={**self.observation, 'body': self.body(envelopes=compact)})

    def gpt(self):
        fact, observation = copy.deepcopy(self.fact), copy.deepcopy(self.observation)
        fact["advisor"] = "chatgpt-personal"
        fact["source"]["url"] = observation["source"]["url"] = "https://chatgpt.com/c/" + self.other
        rows = [{"name": "owner@example.com", "checkmarked": False},
                {"name": "Cuenta personal", "checkmarked": True},
                {"name": "Add account", "checkmarked": False}]
        observation["identity_receipt"] = {"menu_name": "Accounts", "rows": rows}
        observation["body"] += '\n- menu "Accounts":\n  - menuitem "owner@example.com"\n  - menuitem "Cuenta personal"\n  - menuitem "Add account"'
        return fact, observation

    def test_single_envelope_minimal_receipt_keeps_actual_observer_and_original(self):
        result = self.build()
        self.assertEqual(result["answer"], "Bounded answer")
        self.assertEqual(result["body_sha256"], hashlib.sha256(self.observation["body"].encode()).hexdigest())
        self.assertEqual(result["provenance"], "mirror_visible_ui_recovery")
        self.assertEqual(result["tab_id"], "original-tab")
        self.assertEqual(result["original_tab_id"], "original-tab")
        self.assertEqual(result["observer_tab_id"], "observer-tab")
        self.assertEqual(result["source"]["tab_id"], "observer-tab")
        self.assertFalse(result["evidence"]["send_verified"])
        self.assertNotIn("unrelated personal sidebar title", json.dumps(result))
        self.assertNotIn("body", result)

    def test_two_identical_deepseek_envelopes_are_complete_recovery(self):
        observation = copy.deepcopy(self.observation)
        observation["body"] = self.body(self.envelope() + "\n- button \"Thought completed\"\n" + self.envelope())
        result = self.build(observation=observation)
        self.assertEqual(result["answer"], "Bounded answer")
        self.assertEqual(result["evidence"]["response_envelope_count"], 2)

    def test_deepseek_thinking_mentions_do_not_poison_anchored_final_text_nodes(self):
        thought = (f'- generic: We need answer using BEGIN_WEB_CHAT_RESPONSE:{self.identifier} '
                   f'and END_WEB_CHAT_RESPONSE:{self.identifier} as instructed, but this is reasoning.')
        final = '\n'.join('- text: ' + line for line in self.envelope('MASTER_BRIDGE_ACCEPTANCE_OK').splitlines())
        body = self.body(thought + '\n' + final, terminal='- button "Leer en voz alta"')
        result = self.build(observation={**self.observation, 'body': body})
        self.assertEqual(result['answer'], 'MASTER_BRIDGE_ACCEPTANCE_OK')
        self.assertEqual(result['evidence']['response_envelope_count'], 1)
        self.assertEqual(result['evidence']['terminal_control'], 'Leer en voz alta')
        self.assertEqual(receipts.response_from_state(body, self.identifier), 'MASTER_BRIDGE_ACCEPTANCE_OK')
        # A mention outside the closed answer is equally not a delimiter.
        after = body + f'\n- generic: Reasoning mentioned END_WEB_CHAT_RESPONSE:{self.identifier}'
        self.assertEqual(receipts.response_from_state(after, self.identifier), 'MASTER_BRIDGE_ACCEPTANCE_OK')

    def test_thinking_mentions_alone_never_become_an_answer(self):
        text = (f'- text: We will use BEGIN_WEB_CHAT_RESPONSE:{self.identifier} '
                f'not an answer END_WEB_CHAT_RESPONSE:{self.identifier}\n- button "Leer en voz alta"')
        self.assertIsNone(receipts.response_from_state(text, self.identifier))
        self.assertIsNone(receipts.terminal_control(text, self.identifier))
        with self.assertRaises(receipts.ReceiptError):
            self.build(observation={**self.observation, 'body': self.body(text)})

    def test_reasoning_prose_never_repairs_malformed_anchored_or_interior_markers(self):
        begin, end = f'BEGIN_WEB_CHAT_RESPONSE:{self.identifier}', f'END_WEB_CHAT_RESPONSE:{self.identifier}'
        thought = f'- generic: We should use {begin} in the actual final answer.\n'
        cases = ['BEGIN_WEB_CHAT_RESPONSE', 'BEGIN_WEB_CHAT_RESPONSE:',
                 'END_WEB_CHAT_RESPONSE:', 'BEGIN_WEB_CHAT_RESPONSE: malformed',
                 begin + '\nAn embedded ' + end + '\n' + end,
                 begin + '\nAnother ' + begin + '\n' + end]
        for invalid in cases:
            with self.subTest(invalid=invalid):
                text = thought + invalid + '\n' + self.envelope()
                self.assertIsNone(receipts.response_from_state(text, self.identifier))
                with self.assertRaises(receipts.ReceiptError):
                    self.build(observation={**self.observation, 'body': self.body(text)})
        valid = thought + self.envelope()
        # A control before the final envelope is not a terminal response proof.
        with self.assertRaises(receipts.ReceiptError):
            self.build(observation={**self.observation,
                'body': self.body('- button "Leer en voz alta"\n' + valid, terminal='')})

    def test_wrapper_removal_preserves_visible_answer_text(self):
        observation = copy.deepcopy(self.observation)
        observation["body"] = "\n".join("- paragraph: " + line for line in self.body().splitlines()[:-1]) + '\n- tooltip "Copiar"'
        self.assertEqual(self.build(observation=observation)["answer"], "Bounded answer")

    def test_flattened_user_prompt_row_keeps_exact_request_uuid_boundary(self):
        observation = copy.deepcopy(self.observation)
        row = json.dumps("WEB_CHAT_REQUEST:" + self.identifier + " Responde únicamente la consulta acotada", ensure_ascii=False)
        observation["body"] = '- generic: ' + row + "\n" + self.envelope() + '\n- button "Copy"'
        self.assertEqual(self.build(observation=observation)["answer"], "Bounded answer")

    def test_conflicting_duplicate_or_interior_whitespace_cannot_complete(self):
        for answer in ("Different answer", "Bounded  answer"):
            with self.subTest(answer=answer):
                observation = copy.deepcopy(self.observation)
                observation["body"] = self.body(self.envelope() + "\n" + self.envelope(answer))
                with self.assertRaises(receipts.ReceiptError):
                    self.build(observation=observation)

    def test_partial_nested_extra_or_misordered_markers_fail_closed(self):
        begin = f"BEGIN_WEB_CHAT_RESPONSE:{self.identifier}"
        end = f"END_WEB_CHAT_RESPONSE:{self.identifier}"
        cases = [begin + "\nanswer", end + "\n" + self.envelope(),
                 begin + "\n" + self.envelope() + "\n" + end,
                 self.envelope() + "\n" + end, self.envelope() + "\n" + begin,
                 self.envelope() + "\nBEGIN_WEB_CHAT_RESPONSE:",
                 begin + "\nanswer\ntruncated " + end]
        for text in cases:
            with self.subTest(text=text):
                observation = copy.deepcopy(self.observation)
                observation["body"] = self.body(text)
                with self.assertRaises(receipts.ReceiptError):
                    self.build(observation=observation)
                self.assertIsNone(receipts.response_from_state(text, self.identifier))

    def test_foreign_envelope_uuid_and_request_substring_are_rejected(self):
        cases = [self.body(self.envelope(identifier=self.other)),
                 self.observation["body"].replace("WEB_CHAT_REQUEST:" + self.identifier,
                    "WEB_CHAT_REQUEST:" + self.identifier + "-suffix"),
                 self.envelope() + '\n- button "Copy"']
        for text in cases:
            observation = copy.deepcopy(self.observation)
            observation["body"] = text
            with self.subTest(text=text), self.assertRaises(receipts.ReceiptError):
                self.build(observation=observation)

    def test_uuid_is_canonical_and_send_fact_is_exact(self):
        for identity in (self.identifier.upper(), "{" + self.identifier + "}", self.identifier.replace("-", ""), self.identifier + "\n"):
            with self.subTest(identity=identity), self.assertRaises(receipts.ReceiptError):
                receipts.build_recovery_receipt(request_id=identity, advisor="deepseek", config=self.config,
                    send_fact=self.fact, observation=self.observation)
        for key, value in (("id", self.other), ("advisor", "chatgpt-personal"), ("project", "personal"), ("send_verified", False)):
            fact = {**self.fact, key: value}
            with self.subTest(field=key), self.assertRaises(receipts.ReceiptError):
                self.build(fact=fact)

    def test_url_origin_port_and_original_path_must_match(self):
        url = self.fact["source"]["url"]
        for other in (url.replace("https:", "http:"), url.replace("chat.deepseek.com", "chat.deepseek.com.evil.test"),
                      url.replace("chat.deepseek.com", "attacker@chat.deepseek.com"),
                      url.replace("chat.deepseek.com", "chat.deepseek.com:8443"), url + "/extra", url.replace("/a/chat/", "/a/%63hat/")):
            observation = copy.deepcopy(self.observation)
            observation["source"]["url"] = other
            with self.subTest(url=other), self.assertRaises(receipts.ReceiptError):
                self.build(observation=observation)

    def test_extension_profile_and_original_handle_cannot_be_substituted(self):
        for key, value in (("extension_instance_id", str(uuid.uuid4())), ("profile_name", "Other profile"),
                           ("browser_family", "edge"), ("provider", "invented"), ("tab_id", "")):
            observation = copy.deepcopy(self.observation)
            observation["source"][key] = value
            with self.subTest(field=key), self.assertRaises(receipts.ReceiptError):
                self.build(observation=observation)
        observation = {**self.observation, "original_tab_id": "another-original"}
        with self.assertRaises(receipts.ReceiptError):
            self.build(observation=observation)
        fact = copy.deepcopy(self.fact)
        fact["source"]["extension_instance_id"] = str(uuid.uuid4())
        with self.assertRaises(receipts.ReceiptError):
            self.build(fact=fact)

    def test_copy_is_a_control_after_last_envelope_and_no_generation(self):
        cases = [self.body(terminal="The answer mentions Copy."),
                 '- button "Copy"\n' + self.body(terminal=""),
                 self.body(self.envelope() + '\n- button "Copy"\n' + self.envelope(), terminal=""),
                 self.body(terminal='- button "Copy"\n- button "Stop generating"'),
                 self.body(terminal='- button "Copy"\n- status "Pensando"')]
        for text in cases:
            observation = {**self.observation, "body": text}
            with self.subTest(text=text), self.assertRaises(receipts.ReceiptError):
                self.build(observation=observation)
        observation = {**self.observation, "body": self.body(self.envelope("Thinking is a topic, not an active control."))}
        self.assertIn("Thinking is a topic", self.build(observation=observation)["answer"])

    def test_control_only_callback_retains_installed_worker_optional_signature(self):
        self.assertEqual(receipts.terminal_control('- button "Copy"'), "Copy")
        self.assertIsNone(receipts.terminal_control("The answer mentions Copy."))

    def test_snapshot_diffs_truncation_or_send_are_never_receipts(self):
        for key, value in (("full_state", False), ("is_diff", True), ("truncated", True),
                           ("submitted", True), ("read_only", False)):
            with self.subTest(field=key), self.assertRaises(receipts.ReceiptError):
                self.build(observation={**self.observation, key: value})

    def test_gpt_requires_actual_checkmark_not_source_claims(self):
        fact, observation = self.gpt()
        observation.pop("identity_receipt")
        observation["source"].update(account_email="owner@example.com", workspace_name="Cuenta personal")
        observation.update(account_verified=True, workspace_verified=True)
        with self.assertRaises(receipts.ReceiptError):
            self.build(advisor="chatgpt-personal", fact=fact, observation=observation)

    def test_gpt_identity_receipt_is_grounded_in_same_snapshot(self):
        fact, observation = self.gpt()
        result = self.build(advisor="chatgpt-personal", fact=fact, observation=observation)
        self.assertEqual(result["source"]["account_email"], "owner@example.com")
        self.assertEqual(result["source"]["workspace_name"], "Cuenta personal")
        self.assertTrue(result["evidence"]["account_verified"])
        self.assertTrue(result["evidence"]["workspace_verified"])
        self.assertEqual(result["evidence"]["workspace"]["control"]["checkmark"], "visible_svg")

    def test_gpt_wrong_member_workspace_multiple_marks_or_ungrounded_rows_fail(self):
        changes = [("wrong-member", lambda o: o["identity_receipt"]["rows"][0].update(name="other@example.com")),
                   ("wrong-workspace", lambda o: o["identity_receipt"]["rows"][1].update(name="Business")),
                   ("multiple-marks", lambda o: o["identity_receipt"]["rows"][2].update(checkmarked=True)),
                   ("not-bool", lambda o: o["identity_receipt"]["rows"][1].update(checkmarked=1)),
                   ("source-contradiction", lambda o: o["source"].update(account_email="other@example.com")),
                   ("menu-missing", lambda o: o.update(body=self.body())),
                   ("row-order", lambda o: o["identity_receipt"]["rows"].reverse())]
        for case, alter in changes:
            fact, observation = self.gpt()
            alter(observation)
            with self.subTest(case=case), self.assertRaises(receipts.ReceiptError):
                self.build(advisor="chatgpt-personal", fact=fact, observation=observation)

    def test_optional_installed_identity_validator_can_only_strengthen(self):
        fact, observation = self.gpt()
        with self.assertRaises(receipts.ReceiptError):
            self.build(advisor="chatgpt-personal", fact=fact, observation=observation,
                       identity_validator=lambda *_: None)


if __name__ == "__main__":
    unittest.main()
