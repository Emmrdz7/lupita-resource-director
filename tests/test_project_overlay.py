from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from work_control.config import (
    ConfigError,
    get_project,
    load_projects,
    normalize_project,
    project_memory_dir,
    project_root,
    set_project_enabled,
)
from work_control.router import _runtime_excluded_pools
from work_control import router
from work_control import resource_balancer


class ProjectOverlayTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(
            dir=Path(__file__).resolve().parents[1]
        )
        self.root = Path(self.temp.name)
        self.control = self.root / "control"
        self.config = self.control / "config"
        self.config.mkdir(parents=True)
        self.workspace = self.root / "LupItA-Workspace"
        self.workspace.mkdir()
        self.memory = self.root / "private-state" / "memory"
        self.overlay = self.root / "projects-overlay.json"
        (self.config / "projects.json").write_text(
            json.dumps({"rpminc": {"root": "RPM", "enabled": True}}),
            encoding="utf-8",
        )
        self.environment = patch.dict(
            os.environ,
            {
                "AI_CONTROL_ROOT": str(self.control),
                "AI_CONTROL_PROJECTS_OVERLAY": str(self.overlay),
                "AI_CONTROL_MEMORY_ROOT": str(self.memory),
                "LUPITA_WORKSPACE": str(self.workspace),
            },
            clear=False,
        )
        self.environment.start()
        self.addCleanup(self.environment.stop)
        self.addCleanup(self.temp.cleanup)

    def write_overlay(self, payload: dict[str, object]) -> None:
        self.overlay.write_text(json.dumps(payload), encoding="utf-8")

    def test_overlay_adds_lupita_without_replacing_central_projects(self) -> None:
        self.write_overlay(
            {
                "lupita": {
                    "root": "${LUPITA_WORKSPACE}",
                    "memory": "${AI_CONTROL_MEMORY_ROOT}/lupita",
                    "enabled": True,
                }
            }
        )
        self.assertEqual(set(load_projects()), {"rpminc", "lupita"})
        self.assertEqual(get_project("LupItA")[0], "lupita")
        self.assertEqual(project_root("lupita"), self.workspace.resolve())
        self.assertEqual(
            project_memory_dir("lupita"), (self.memory / "lupita").resolve()
        )

    def test_overlay_cannot_replace_central_project(self) -> None:
        self.write_overlay({"rpminc": {"root": "wrong", "enabled": False}})
        with self.assertRaisesRegex(ConfigError, "may not replace central project"):
            load_projects()

    def test_overlay_enable_change_leaves_central_document_untouched(self) -> None:
        self.write_overlay({"lupita": {"root": "local", "enabled": True}})
        central = self.config / "projects.json"
        original_central = central.read_bytes()

        set_project_enabled("LupItA", False)

        self.assertEqual(central.read_bytes(), original_central)
        self.assertFalse(load_projects()["lupita"]["enabled"])
        self.assertEqual(set(json.loads(self.overlay.read_text())), {"lupita"})
        set_project_enabled("lupita", True)
        self.assertTrue(load_projects()["lupita"]["enabled"])
        self.assertEqual(central.read_bytes(), original_central)

    def test_central_enable_change_does_not_copy_or_change_overlay(self) -> None:
        self.write_overlay({"lupita": {"root": "local", "enabled": True}})
        original_overlay = self.overlay.read_bytes()

        set_project_enabled("rpm", False)

        self.assertEqual(self.overlay.read_bytes(), original_overlay)
        central = json.loads((self.config / "projects.json").read_text())
        self.assertEqual(set(central), {"rpminc"})
        self.assertFalse(load_projects()["rpminc"]["enabled"])

    def test_ambiguous_overlay_enable_change_writes_neither_document(self) -> None:
        self.write_overlay({"rpminc": {"root": "local", "enabled": True}})
        central = self.config / "projects.json"
        original_central = central.read_bytes()
        original_overlay = self.overlay.read_bytes()

        with self.assertRaisesRegex(ConfigError, "may not replace central project"):
            set_project_enabled("rpm", False)

        self.assertEqual(central.read_bytes(), original_central)
        self.assertEqual(self.overlay.read_bytes(), original_overlay)

    def test_memory_must_stay_inside_configured_memory_root(self) -> None:
        self.write_overlay(
            {
                "lupita": {
                    "root": "${LUPITA_WORKSPACE}",
                    "memory": str(self.root / "outside"),
                    "enabled": True,
                }
            }
        )
        with self.assertRaisesRegex(ConfigError, "Unsafe memory path"):
            project_memory_dir("lupita")

    def test_project_names_are_slugs_and_still_require_configuration(self) -> None:
        self.assertEqual(normalize_project("new-project_2"), "new-project_2")
        with self.assertRaisesRegex(ConfigError, "Invalid project identifier"):
            normalize_project("outside project")
        self.write_overlay({})
        with self.assertRaisesRegex(ConfigError, "not configured"):
            get_project("new-project_2")

    def test_runtime_pool_exclusions_are_scoped_environment_policy(self) -> None:
        with patch.dict(os.environ, {"AI_CONTROL_EXCLUDED_POOLS": " GitLab ,other "}):
            self.assertEqual(_runtime_excluded_pools(), {"gitlab", "other"})

    def test_master_route_never_selects_excluded_gitlab_pool(self) -> None:
        routing = {
            "modes": {"review": [{"profile": "duo"}, {"profile": "codex"}]},
            "profiles": {
                "duo": {"agent": "glab-duo", "pool": "gitlab", "model": "duo", "enabled": True},
                "codex": {"agent": "codex", "pool": "openai", "model": "codex", "enabled": True},
            },
        }
        usage = {"pools": {"gitlab": {"status": "green"}, "openai": {"status": "green"}}}
        no_jev = {
            "applied": False,
            "economy_hint": False,
            "effective_mode": "review",
            "effective_complexity": "simple",
        }
        with (
            patch.dict(os.environ, {"AI_CONTROL_EXCLUDED_POOLS": "gitlab"}),
            patch.object(router, "evaluate_route_advice", return_value=no_jev),
            patch.object(router, "refresh_usage"),
            patch.object(router, "load_routing", return_value=routing),
            patch.object(router, "load_usage", return_value=usage),
            patch.object(router, "load_resource_config", return_value=None),
            patch.object(router, "load_launch", return_value={"execution_enabled": False}),
        ):
            result = router.select_route("lupita", "review", task="review", action="ask")
        self.assertEqual(result["selected"]["pool"], "openai")
        self.assertTrue(result["evaluated"][0]["excluded_by_runtime_policy"])

    def test_excluded_gitlab_pool_is_not_polled_for_usage(self) -> None:
        with (
            patch.dict(os.environ, {"AI_CONTROL_EXCLUDED_POOLS": "gitlab"}),
            patch.object(resource_balancer, "load_resource_config", return_value={"enabled": True}),
            patch.object(resource_balancer, "load_usage", return_value={"pools": {}}),
            patch.object(resource_balancer, "load_resource_ledger", return_value={"events": []}),
            patch.object(resource_balancer, "_refresh_antigravity", return_value={"updated": False}),
            patch.object(resource_balancer, "_refresh_codex", return_value={"updated": False}),
            patch.object(resource_balancer, "_refresh_gitlab") as refresh_gitlab,
            patch.object(resource_balancer, "save_usage"),
            patch.object(resource_balancer, "save_resource_ledger"),
        ):
            result = resource_balancer.refresh_usage()
        refresh_gitlab.assert_not_called()
        self.assertEqual(result["gitlab"]["reason"], "excluded by runtime policy")


if __name__ == "__main__":
    unittest.main()
