from __future__ import annotations

import base64
import copy
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from work_control import codex_accounts, resource_balancer
from work_control.config import ConfigError


class CodexAccountTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parents[1])
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.local = self.root / "local"
        self.source = self.root / "source"
        for root in (self.local, self.source):
            (root / "config").mkdir(parents=True)
        self.environment = patch.dict(os.environ, {
            "AI_CONTROL_ROOT": str(self.local),
            "AI_CONTROL_CONFIG_SOURCE_ROOT": str(self.source),
        }, clear=True)
        self.environment.start()
        self.addCleanup(self.environment.stop)

    def account(self, logical="personal", **changes):
        home = self.root / ("home-" + logical)
        home.mkdir(exist_ok=True)
        return {
            "id": logical, "pool": "openai_" + logical, "home": str(home),
            "enabled": True, "expected_account_id": "workspace-" + logical,
            "expected_email": logical + "@example.test", **changes,
        }

    def write_config(self, *accounts, root=None):
        path = (root or self.source) / "config" / "codex-accounts.json"
        path.write_text(json.dumps({"version": 1, "accounts": {
            row["id"]: {key: value for key, value in row.items() if key != "id"}
            for row in accounts
        }}), encoding="utf-8")
        return path

    def write_login(self, account, *, email=None, workspace=None):
        claims = {
            "email": email or account["expected_email"], "sub": "synthetic-user",
            "https://api.openai.com/auth": {
                "chatgpt_account_id": workspace or account["expected_account_id"],
            },
        }
        body = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip("=")
        path = Path(account["home"]) / "auth.json"
        path.write_text(json.dumps({"auth_mode": "chatgpt", "tokens": {
            "id_token": "synthetic." + body + ".unsigned",
            "access_token": "synthetic-access-value",
            "refresh_token": "synthetic-refresh-value",
            "account_id": workspace or account["expected_account_id"],
        }}), encoding="utf-8")
        return path

    def snapshot(self, account, used=20):
        return {
            "account": {"account": {
                "type": "chatgpt", "email": account["expected_email"],
                "accountId": account["expected_account_id"], "planType": "test-plan",
            }},
            "rate_limits": {
                "accountId": account["expected_account_id"],
                "ordinaryUsageAllowed": True,
                "rateLimits": {"primary": {"usedPercent": used,
                    "windowDurationMins": 300, "resetsAt": 1900000000}},
            },
            "models": {"data": [{"id": "synthetic-model"}]},
        }

    def test_shared_accounts_are_read_in_place_and_local_override_wins(self):
        personal = self.account()
        source_path = self.write_config(personal)
        original = source_path.read_bytes()
        self.assertTrue(codex_accounts.accounts_configured())
        self.assertEqual(codex_accounts.get_account("personal")["home"], personal["home"])
        self.assertFalse((self.local / "config" / "codex-accounts.json").exists())
        enterprise = self.account("enterprise")
        self.write_config(enterprise, root=self.local)
        self.assertEqual([row["id"] for row in codex_accounts.load_accounts()], ["enterprise"])
        self.assertEqual(source_path.read_bytes(), original)

    def test_unconfigured_routes_keep_legacy_behavior(self):
        routing = {"profiles": {"codex": {"agent": "codex"}}}
        self.assertFalse(codex_accounts.accounts_configured())
        self.assertIs(codex_accounts.expand_routing(routing), routing)

    def test_expansion_preserves_quality_and_does_not_mutate_routing(self):
        self.write_config(self.account(), self.account("enterprise", enabled=False))
        routing = {"profiles": {
            "codex": {"agent": "codex", "pool": "openai", "quality_tier": 5,
                      "model": "synthetic-model", "effort": "high", "certified": True},
            "other": {"agent": "other", "pool": "other"},
        }, "modes": {"review": [{"profile": "codex", "weight": 3}, {"profile": "other"}]}}
        original = copy.deepcopy(routing)
        expanded = codex_accounts.expand_routing(routing)
        self.assertEqual(routing, original)
        self.assertNotIn("codex", expanded["profiles"])
        scoped = expanded["profiles"]["codex--personal"]
        self.assertEqual(scoped["pool"], "openai_personal")
        self.assertEqual(scoped["account_binding_id"], "workspace-personal")
        self.assertEqual(scoped["account_binding_email"], "personal@example.test")
        for key in ("model", "effort", "certified", "quality_tier"):
            self.assertEqual(scoped[key], routing["profiles"]["codex"][key])
        self.assertFalse(expanded["profiles"]["codex--enterprise"]["enabled"])
        self.assertEqual(expanded["modes"]["review"], [
            {"profile": "codex--personal", "weight": 3},
            {"profile": "codex--enterprise", "weight": 3}, {"profile": "other"},
        ])

    def test_missing_binding_or_duplicate_identity_disables_accounts(self):
        personal = self.account()
        for duplicate in (
            self.account("enterprise", home=personal["home"]),
            self.account("enterprise", expected_account_id=personal["expected_account_id"],
                         expected_email=personal["expected_email"].upper()),
        ):
            with self.subTest(duplicate=duplicate["home"]):
                self.write_config(personal, duplicate)
                self.assertTrue(all(row["enabled"] is False for row in codex_accounts.load_accounts()))
                with self.assertRaises(ConfigError):
                    codex_accounts.get_account("personal")
        self.write_config(self.account(expected_email="invalid"))
        self.assertFalse(codex_accounts.load_accounts()[0]["enabled"])

    def test_account_pool_or_relative_home_is_rejected(self):
        for changes in ({"pool": "openai"}, {"home": "relative-home"}):
            with self.subTest(changes=changes):
                self.write_config(self.account(**changes))
                with self.assertRaises(ConfigError):
                    codex_accounts.load_accounts()

    def test_identity_returns_only_bound_metadata(self):
        account = self.account()
        auth = self.write_login(account, email="PERSONAL@example.test")
        original = auth.read_bytes()
        self.assertEqual(codex_accounts.read_identity(account), {
            "account_id": "workspace-personal", "user_id": "synthetic-user",
            "email": "personal@example.test",
        })
        self.assertEqual(auth.read_bytes(), original)

    def test_wrong_workspace_email_or_user_is_rejected(self):
        account = self.account()
        for changes in ({"workspace": "another-workspace"}, {"email": "other@example.test"}):
            with self.subTest(changes=changes):
                self.write_login(account, **changes)
                with self.assertRaises(ConfigError):
                    codex_accounts.read_identity(account)
        self.write_login(account)
        with self.assertRaises(ConfigError):
            codex_accounts.read_identity(dict(account, expected_user_id="another-user"))

    def test_scoped_environment_strips_competing_auth_without_mutating_parent(self):
        base = {key: "synthetic-secret" for key in codex_accounts.AUTH_OVERRIDES}
        base.update(CODEX_EXTERNAL_AUTH_TEST="synthetic", PATH="safe-path", CODEX_HOME="old-home")
        original = dict(base)
        account = self.account()
        result = codex_accounts.account_environment(account, base)
        self.assertEqual(result, {"PATH": "safe-path", "CODEX_HOME": account["home"]})
        self.assertEqual(base, original)

    def test_managed_workload_identity_cannot_be_silently_replaced(self):
        for key in ("OPENAI_IDENTITY_TOKEN_FILE", "OPENAI_FEDERATION_RULE_ID", "OPENAI_WORKLOAD_IDENTITY_TEST"):
            with self.subTest(key=key), self.assertRaises(ConfigError):
                codex_accounts.account_environment(self.account(), {key: "synthetic"})

    def test_snapshot_requires_matching_service_identity_and_quota_owner(self):
        account = self.account()
        self.write_login(account)
        snapshot = self.snapshot(account)
        verified = codex_accounts.validate_snapshot(account, snapshot)
        self.assertTrue(verified["account_verified"])
        self.assertEqual(verified["account_pool_id"], "personal")
        for target, key, value in (
            ("account", "type", "apiKey"), ("account", "email", "other@example.test"),
            ("account", "accountId", "another-workspace"),
            ("rate_limits", "accountId", "another-workspace"),
        ):
            with self.subTest(target=target, key=key):
                invalid = copy.deepcopy(snapshot)
                destination = invalid["account"]["account"] if target == "account" else invalid[target]
                destination[key] = value
                with self.assertRaises(ConfigError):
                    codex_accounts.validate_snapshot(account, invalid)

    def test_refresh_queries_each_bound_pool_and_blocks_aggregate(self):
        accounts = [self.account(), self.account("enterprise")]
        self.write_config(*accounts)
        for account in accounts:
            self.write_login(account)
        data = {"pools": {"openai": {"status": "green", "remaining_percent": 100}}}
        def snapshot_for(*, account):
            return self.snapshot(account, used=20 if account["id"] == "personal" else 60)
        with patch.object(resource_balancer, "_codex_app_server_snapshot", side_effect=snapshot_for) as probe:
            result = resource_balancer._refresh_codex(data)
        self.assertEqual(probe.call_count, 2)
        self.assertEqual(set(result["accounts"]), {"personal", "enterprise"})
        self.assertFalse(data["pools"]["openai"]["available"])
        self.assertEqual(data["pools"]["openai"]["status"], "blocked")
        self.assertEqual(data["pools"]["openai_personal"]["remaining_percent"], 80)
        self.assertEqual(data["pools"]["openai_enterprise"]["remaining_percent"], 40)
        self.assertTrue(data["pools"]["openai_personal"]["account_verified"])

    def test_failed_binding_blocks_only_its_pool_and_disabled_pool_is_not_probed(self):
        personal = self.account()
        enterprise = self.account("enterprise", enabled=False)
        self.write_config(personal, enterprise)
        self.write_login(personal)
        snapshot = self.snapshot(personal)
        snapshot["rate_limits"]["accountId"] = "another-workspace"
        data = {"pools": {"openai_personal": {"remaining_percent": 100, "status": "green"}}}
        with patch.object(resource_balancer, "_codex_app_server_snapshot", return_value=snapshot) as probe:
            resource_balancer._refresh_codex(data)
        probe.assert_called_once()
        for pool in ("openai_personal", "openai_enterprise"):
            self.assertFalse(data["pools"][pool]["available"])
            self.assertFalse(data["pools"][pool]["account_verified"])

    def test_changed_account_never_inherits_previous_quota(self):
        account = self.account()
        self.write_login(account)
        snapshot = self.snapshot(account)
        snapshot["rate_limits"].pop("rateLimits")
        data = {"pools": {account["pool"]: {
            "account_id": "old-workspace", "account_email": "old@example.test",
            "remaining_percent": 99, "reset_at": 1900000000,
        }}}
        with patch.object(resource_balancer, "_codex_app_server_snapshot", return_value=snapshot):
            resource_balancer._refresh_codex_account(data, account)
        self.assertIsNone(data["pools"][account["pool"]]["remaining_percent"])
        self.assertEqual(data["pools"][account["pool"]]["account_id"], "workspace-personal")

    def test_invalid_configuration_blocks_all_codex_pools_without_probe(self):
        self.write_config(self.account(pool="wrong-pool"))
        data = {"pools": {}}
        with patch.object(resource_balancer, "_codex_app_server_snapshot") as probe:
            resource_balancer._refresh_codex(data)
        probe.assert_not_called()
        self.assertTrue(all(row["status"] == "blocked" for row in data["pools"].values()))

    def test_app_server_probe_uses_scoped_environment_and_metadata_only(self):
        account = self.account()
        self.write_login(account)
        snapshot = self.snapshot(account)
        responses = [
            {"id": 1, "result": {}}, {"id": 4, "result": snapshot["account"]},
            {"id": 2, "result": snapshot["rate_limits"]},
        ]
        process = Mock(stdin=Mock(), stdout=io.StringIO("\n".join(map(json.dumps, responses))),
                       stderr=io.StringIO(""))
        process.poll.return_value = None
        with (
            patch.dict(os.environ, {"OPENAI_API_KEY": "synthetic-secret"}),
            patch.object(resource_balancer, "_codex_app_server_command", return_value=["synthetic-codex", "app-server"]),
            patch.object(resource_balancer.subprocess, "Popen", return_value=process) as popen,
        ):
            result = resource_balancer._codex_app_server_snapshot(account=account, identity_only=True)
        environment = popen.call_args.kwargs["env"]
        self.assertEqual(environment["CODEX_HOME"], account["home"])
        self.assertNotIn("OPENAI_API_KEY", environment)
        self.assertIn('cli_auth_credentials_store="file"', popen.call_args.args[0])
        self.assertIn('forced_login_method="chatgpt"', popen.call_args.args[0])
        requests = [json.loads(call.args[0]) for call in process.stdin.write.call_args_list]
        self.assertEqual([request["method"] for request in requests], [
            "initialize", "initialized", "account/read", "account/rateLimits/read",
        ])
        self.assertEqual(requests[2]["params"], {"refreshToken": False})
        self.assertTrue(codex_accounts.validate_snapshot(account, result)["account_verified"])
        process.terminate.assert_called_once()

    def test_invalid_local_identity_prevents_process_launch(self):
        account = self.account()
        self.write_login(account, workspace="another-workspace")
        with (
            patch.object(resource_balancer, "_codex_app_server_command", return_value=["synthetic-codex"]),
            patch.object(resource_balancer.subprocess, "Popen") as popen,
            self.assertRaises(ConfigError),
        ):
            resource_balancer._codex_app_server_snapshot(account=account)
        popen.assert_not_called()


if __name__ == "__main__":
    unittest.main()
