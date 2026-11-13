from __future__ import annotations

import io
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from work_control import master


class MasterStartupTests(unittest.TestCase):
    def run_console(self, arguments, inputs):
        with tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parents[1]) as folder:
            workspace = Path(folder)
            state = workspace / "lupita" / ".lupita-state"
            state.mkdir(parents=True)
            default = state / "master-queue.json"
            default.write_text('{"schema":1,"jobs":[]}', encoding="utf-8")
            queue = Mock()
            queue.status_text.return_value = "COLA: fixture"
            with (
                patch.dict(os.environ, {"AI_CONTROL_AGENT_ACTIVE": "", "AI_CONTROL_ROOT": str(state)}),
                patch.object(master, "_configure_environment", return_value=(workspace / "director", workspace, workspace / "shared")),
                patch.object(master, "_prepare_project", return_value=("lupita", workspace, state / "memory")),
                patch.object(master, "_read_handoff", return_value=""),
                patch.object(master, "_call_director") as director,
                patch("work_control.master_panel.render_pool_panel"),
                patch('work_control.master_bridge.prepare_bridge'),
                patch('work_control.master_bridge.MasterBridge'),
                patch('work_control.master_remote.RemoteControl') as remote_factory,
                patch("work_control.master_queue.PersistentJobQueue", return_value=queue) as factory,
                patch("builtins.input", side_effect=inputs),
                patch("sys.stdout", new=io.StringIO()) as output,
            ):
                remote_factory.return_value.capture.side_effect = lambda stream: stream
                self.assertEqual(master.main(arguments), 0)
            return queue, director, factory.call_args, output.getvalue(), str(default)

    def test_normal_launch_restores_queue_without_starting_model_work(self):
        queue, director, args, output, default = self.run_console([], ["/queue", "/quit"])
        self.assertEqual(args.args[0], default)
        queue.continue_pending.assert_not_called()
        director.assert_not_called()
        self.assertIn("Pendientes recuperados", output)
        self.assertGreaterEqual(queue.status_text.call_count, 2)

    def test_natural_continue_uses_existing_queue_not_new_model_prompt(self):
        queue, director, _, _, _ = self.run_console([], ["continúa con los pendientes", "/quit"])
        queue.continue_pending.assert_called_once()
        director.assert_not_called()

    def test_explicit_queue_keeps_autorun_contract(self):
        queue, director, args, _, _ = self.run_console(["--queue", "explicit.json"], ["/quit"])
        self.assertEqual(args.args[0], "explicit.json")
        queue.continue_pending.assert_called_once()
        director.assert_not_called()


if __name__ == "__main__":
    unittest.main()
