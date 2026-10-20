"""Retirement must override old usage and receipts without hiding live pools."""
from __future__ import annotations

import importlib.util
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from work_control import master_panel


class RetiredPoolVisibilityTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.shared = self.root / "shared"
        self.config = self.shared / "config" / "codex-accounts.json"
        self.config.parent.mkdir(parents=True)
        self.private = self.root / "private"
        self.private.mkdir()

    def write(self, accounts):
        self.config.write_text(json.dumps({"accounts": accounts}), encoding="utf-8")

    def render_master(self):
        return master_panel.build_pool_panel(
            self.root, self.shared, private_root=self.private,
            now=2_000_000_000, color=False, bridge_snapshot={})

    def shared_module(self):
        path = Path(r"C:\AI-Control\statusline\usage_status.py")
        if not path.is_file():
            self.skipTest("Installed shared formatter is not present on this host")
        spec = importlib.util.spec_from_file_location("retirement_shared_footer", path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module

    def render_shared(self):
        module = self.shared_module()
        with patch.object(module, "CODEX_ACCOUNTS_PATH", self.config):
            return module.render_footer(
                {}, {}, {}, {}, {}, project="personal", color=False,
                jev_usage={}, jev_local_usage={}, now=2_000_000_000)

    def assert_remaining(self, output):
        self.assertIn("CODEX PERSONAL:", output)
        self.assertIn("BRIDGE GPT PERSONAL:", output)
        self.assertIn("BRIDGE DEEPSEEK:", output)
        self.assertIn("REMOTE CONTROL STATUS:", output)

    def test_both_renderers_hide_retired_enterprise_and_keep_unconnected_personal(self):
        self.write({"personal": {"enabled": True}, "enterprise": {"enabled": False},
                    "enterprise_standard": {"enabled": False}})
        for render in (self.render_master, self.render_shared):
            with self.subTest(renderer=render.__name__):
                output = render()
                self.assertNotIn("EMPRESA", output)
                self.assert_remaining(output)

    def test_single_retirement_keeps_other_account_and_its_bridge(self):
        self.write({"enterprise": {"enabled": False}, "enterprise_standard": {"enabled": True}})
        for render in (self.render_master, self.render_shared):
            with self.subTest(renderer=render.__name__):
                output = render()
                self.assertNotIn("EMPRESA PREMIUM", output)
                self.assertIn("CODEX EMPRESA STANDARD:", output)
                self.assertIn("BRIDGE GPT EMPRESA STANDARD:", output)
                self.assert_remaining(output)

    def test_missing_or_malformed_registry_does_not_claim_retirement(self):
        for content in (None, "broken", '{"accounts": []}', '{"accounts":{"enterprise":{"enabled":"false"}}}'):
            if content is not None:
                self.config.write_text(content, encoding="utf-8")
            for render in (self.render_master, self.render_shared):
                with self.subTest(content=content, renderer=render.__name__):
                    self.assertIn("CODEX EMPRESA PREMIUM:", render())

    def test_zero_codex_accounts_renders_without_fixed_index_or_empty_rows(self):
        self.write({key: {"enabled": False} for key in ("personal", "enterprise", "enterprise_standard")})
        for render in (self.render_master, self.render_shared):
            with self.subTest(renderer=render.__name__):
                output = render()
                self.assertNotIn("CODEX PERSONAL:", output)
                self.assertNotIn("EMPRESA", output)
                self.assertIn("BRIDGE GPT PERSONAL:", output)
                self.assertIn("BRIDGE DEEPSEEK:", output)
                self.assertNotIn("\n\n", output)


if __name__ == "__main__":
    unittest.main()
