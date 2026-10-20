from __future__ import annotations

import json
import shutil
import subprocess
import sys
import unittest
import uuid
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from work_control import master_panel


class MasterPanelTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(__file__).resolve().parents[1] / ("panel-test-" + uuid.uuid4().hex)
        self.root.mkdir()
        self.addCleanup(shutil.rmtree, self.root, True)
        self.workspace = self.root / "workspace"
        self.private = self.workspace / "lupita" / ".lupita-state" / "runtime"
        self.shared = self.root / "shared"
        (self.private / "config").mkdir(parents=True)
        (self.private / "runtime").mkdir(parents=True)
        (self.shared / "config").mkdir(parents=True)
        (self.shared / "runtime").mkdir(parents=True)
        self.now = 2_000_000_000.0
        self.write(self.private / "config" / "usage.json", {"pools": {}})
        self.write(self.shared / "config" / "usage.json", {"pools": {}})

    @staticmethod
    def write(path: Path, value: object) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(value), encoding="utf-8")

    def codex_record(
        self,
        logical_id: str,
        remaining: float,
        observed: float,
        *,
        verified: bool = True,
    ) -> dict[str, object]:
        return {
            "account_verified": verified,
            "account_pool_id": logical_id,
            "observed_at": observed,
            "windows": [
                {
                    "window_minutes": 300,
                    "remaining_percent": remaining,
                    "resets_at": self.now + 3600,
                },
                {
                    "window_minutes": 10080,
                    "remaining_percent": remaining - 1,
                    "resets_at": self.now + 86400,
                },
            ],
        }

    def test_newest_verified_cache_wins_and_unverified_private_does_not(self) -> None:
        private = {"providers": {"openai_personal": self.codex_record(
            "personal", 81, self.now - 10
        )}}
        shared = {"providers": {"openai_personal": self.codex_record(
            "personal", 21, self.now - 100
        )}}
        selected = master_panel.select_provider_record(
            "openai_personal",
            private_cache=private,
            shared_cache=shared,
        )
        self.assertEqual(selected["_panel_source"], "runtime privado")
        self.assertEqual(selected["windows"][0]["remaining_percent"], 81)

        private["providers"]["openai_personal"] = self.codex_record(
            "personal", 99, self.now, verified=False
        )
        selected = master_panel.select_provider_record(
            "openai_personal",
            private_cache=private,
            shared_cache=shared,
        )
        self.assertEqual(selected["_panel_source"], "cache compartida")
        self.assertEqual(selected["windows"][0]["remaining_percent"], 21)

        shared["providers"]["openai_personal"] = self.codex_record(
            "personal", 42, self.now - 1
        )
        private["providers"]["openai_personal"] = self.codex_record(
            "personal", 80, self.now - 60
        )
        selected = master_panel.select_provider_record(
            "openai_personal",
            private_cache=private,
            shared_cache=shared,
        )
        self.assertEqual(selected["_panel_source"], "cache compartida")
        self.assertEqual(selected["windows"][0]["remaining_percent"], 42)

    def test_panel_excludes_other_project_bridge_counters_remote_url_and_obsidian(self) -> None:
        self.write(
            self.shared / "projects" / "other" / "runtime" / "resource-windows.json",
            {
                "providers": {
                    "openai_personal": self.codex_record(
                        "personal", 13, self.now - 1
                    )
                }
            },
        )
        self.write(
            self.shared / "runtime" / "remote-control.json",
            {
                "sessions": {
                    "other": {
                        "enabled": True,
                        "url": "https://example.test/not-lupita",
                    }
                }
            },
        )
        self.write(
            self.shared / "config" / "obsidian-bridge.json",
            {"enabled": True, "projects": {"other": "Other"}},
        )
        bridge = {
            "sources": {
                "chatgpt_personal": {
                    "verified": True,
                    "identity_connected": True,
                    "status": "ready",
                }
            },
            "projects": {
                "other": {
                    "allowed_sources": ["chatgpt_personal"],
                    "sources": {
                        "chatgpt_personal": {
                            "requests_submitted": 987,
                            "responses_completed": 654,
                        }
                    },
                }
            },
        }
        panel = master_panel.build_pool_panel(
            self.workspace,
            self.shared,
            private_root=self.private,
            now=self.now,
            color=False,
            bridge_snapshot=bridge,
        )
        self.assertIn("OBSIDIAN: SIN RUTA LUPITA", panel)
        self.assertIn("BRIDGE GPT PERSONAL: NO CONFIGURADO", panel)
        self.assertIn("consultas no informado", panel)
        self.assertNotIn("987", panel)
        self.assertNotIn("654", panel)
        self.assertNotIn("13.00%", panel)
        self.assertIn("REMOTE CONTROL STATUS: FALSE | URL:n/a", panel)
        self.assertNotIn("not-lupita", panel)

    def test_verified_project_bridge_counters_are_scoped_to_lupita(self) -> None:
        bridge = {
            "sources": {
                "chatgpt_personal": {
                    "verified": True,
                    "identity_connected": True,
                    "status": "ready",
                },
                "deepseek": {"verified": True, "status": "available"},
            },
            "projects": {
                "lupita": {
                    "allowed_sources": ["chatgpt_personal", "deepseek"],
                    "sources": {
                        "chatgpt_personal": {
                            "requests_submitted": 3,
                            "responses_completed": 2,
                        },
                        "deepseek": {
                            "requests_submitted": 1,
                            "responses_completed": 1,
                        },
                    },
                },
                "other": {
                    "sources": {
                        "chatgpt_personal": {
                            "requests_submitted": 900,
                            "responses_completed": 800,
                        }
                    }
                },
            },
        }
        panel = master_panel.build_pool_panel(
            self.workspace,
            self.shared,
            private_root=self.private,
            now=self.now,
            color=False,
            bridge_snapshot=bridge,
        )
        self.assertIn("BRIDGE GPT PERSONAL: CONFIGURADO | PRUEBA RECIENTE | consultas 3 | respuestas 2", panel)
        self.assertIn("BRIDGE DEEPSEEK: CONFIGURADO | PRUEBA RECIENTE | consultas 1 | respuestas 1", panel)
        self.assertNotIn("900", panel)

    def test_expired_receipt_is_not_reported_as_disconnected(self) -> None:
        snapshot = {"sources": {"deepseek": {"configured": True, "readiness": "receipt_stale",
                                              "verified": False, "verification_fresh": False}},
                    "projects": {"lupita": {"allowed_sources": ["deepseek"],
                        "sources": {"deepseek": {"requests_submitted": 1, "responses_completed": 1}}}}}
        text = "\n".join(master_panel._bridge_lines(snapshot, color=False))
        self.assertIn("BRIDGE DEEPSEEK: CONFIGURADO | VERIFICACIÓN VENCIDA | consultas 1 | respuestas 1", text)
        self.assertNotIn("NO CONECTADO", text)

    def test_unknown_effect_is_not_hidden_by_configured_bridge(self) -> None:
        snapshot = {"sources": {"deepseek": {"configured": True, "readiness": "unknown_effect"}},
                    "projects": {"lupita": {"allowed_sources": ["deepseek"], "sources": {}}}}
        text = "\n".join(master_panel._bridge_lines(snapshot, color=False))
        self.assertIn("BRIDGE DEEPSEEK: RESULTADO INCIERTO", text)

    def test_remote_requires_lupita_own_url_before_reporting_true(self) -> None:
        self.write(
            self.private / "runtime" / "remote-control.json",
            {"sessions": {"lupita": {"enabled": True, "connection_status": "starting"}}},
        )
        panel = master_panel.build_pool_panel(
            self.workspace,
            self.shared,
            private_root=self.private,
            now=self.now,
            color=False,
            bridge_snapshot={},
        )
        self.assertIn("REMOTE CONTROL STATUS: FALSE (STARTING) | URL:n/a", panel)

        self.write(
            self.private / "runtime" / "remote-control.json",
            {
                "sessions": {
                    "lupita": {
                        "enabled": True,
                        "connection_status": "connected",
                        "url": "https://example.test/lupita-only",
                    }
                }
            },
        )
        panel = master_panel.build_pool_panel(
            self.workspace,
            self.shared,
            private_root=self.private,
            now=self.now,
            color=False,
            bridge_snapshot={},
        )
        self.assertIn(
            "REMOTE CONTROL STATUS: TRUE | URL:https://example.test/lupita-only",
            panel,
        )

    def test_jev_separates_provider_totals_from_private_lupita_attempts(self) -> None:
        self.write(self.shared / "config" / "jev.json", {"enabled": True, "mode": "guarded"})
        self.write(
            self.shared / "runtime" / "jev-usage.json",
            {
                "schema_version": 1,
                "provider": "typesafe",
                "verified": True,
                "source": "https://console.typesafe.ai/usage",
                "observed_at": self.now - 30,
                "usage": {
                    "requests": 50,
                    "tokens": 1200,
                    "estimated_spend_usd": 0.25,
                },
                "balance": {"currency": "USD", "displayed_usd": 9.75},
            },
        )
        self.write(
            self.private / "jev" / "state.json",
            {"successful_calls": 2, "failed_calls": 1},
        )
        panel = master_panel.build_pool_panel(
            self.workspace,
            self.shared,
            private_root=self.private,
            now=self.now,
            color=False,
            bridge_snapshot={},
        )
        self.assertIn("JEV: modo GUARDED", panel)
        self.assertIn("proveedor global: 50 solicitudes", panel)
        self.assertIn("local lupita: 2 respuestas/3 intentos", panel)

    def test_repaint_is_offline_color_optional_and_does_not_mutate_caches(self) -> None:
        tracked = [
            self.private / "config" / "usage.json",
            self.shared / "config" / "usage.json",
        ]
        before = {path: (path.stat().st_mtime_ns, path.read_bytes()) for path in tracked}
        with (
            patch.object(subprocess, "run") as run,
            patch.object(subprocess, "Popen") as popen,
        ):
            first = master_panel.build_pool_panel(
                self.workspace,
                self.shared,
                private_root=self.private,
                now=self.now,
                color=False,
                bridge_snapshot={},
            )
            second = master_panel.build_pool_panel(
                self.workspace,
                self.shared,
                private_root=self.private,
                now=self.now,
                color=False,
                bridge_snapshot={},
            )
        run.assert_not_called()
        popen.assert_not_called()
        self.assertEqual(first, second)
        self.assertNotIn("\x1b[", first)
        self.assertIn("AGY GEMINI: 5h no informado", first)
        self.assertIn("CODEX PERSONAL: PENDIENTE DE VERIFICAR", first)
        self.assertEqual(
            before,
            {path: (path.stat().st_mtime_ns, path.read_bytes()) for path in tracked},
        )


if __name__ == "__main__":
    unittest.main()
