from __future__ import annotations

import copy
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from work_control import master_bridge_runner as runner


class FakeClient:
    def __init__(self, *, timeout=False, turn_start_timeout=False, missing_tools=False, wrong_thread=False):
        self.calls, self.errors, self.notifications = [], [], []
        self.on_notification = lambda message: None
        self.timeout = timeout
        self.turn_start_timeout = turn_start_timeout
        self.missing_tools = missing_tools
        self.wrong_thread = wrong_thread
        self.closed = False
        self.tool_result = {"content": [{"type": "text", "text": "actual test fixture response"}], "structuredContent": {"fixture": True}}

    def notify(self, method, params=None):
        self.calls.append((method, params))

    def call(self, method, params, deadline):
        self.calls.append((method, copy.deepcopy(params)))
        if method == "initialize":
            return {"userAgent": "fixture"}
        if method == "thread/start":
            return {"thread": {"id": "owned-thread"}}
        if method == "mcpServerStatus/list":
            return {"data": [{"name": "cua_repl", "runtimeStatus": "connected", "tools": {} if self.missing_tools else {"js": {}, "turn_ended": {}}}]}
        if method == "turn/start":
            self.on_notification({"method": "turn/started", "params": {"threadId": "owned-thread", "turn": {"id": "owned-turn"}}})
            if self.turn_start_timeout:
                raise TimeoutError("fixture response timeout")
            self.notifications = [
                {"method": "item/completed", "params": {"threadId": "other-thread" if self.wrong_thread else "owned-thread", "turnId": "owned-turn", "item": {
                    "type": "mcpToolCall", "id": "call1", "server": "cua_repl", "tool": "js", "status": "completed",
                    "arguments": {"code": "await cua.getState();"}, "result": self.tool_result, "error": None}}},
                {"method": "item/completed", "params": {"threadId": "owned-thread", "turnId": "owned-turn", "item": {
                    "type": "agentMessage", "id": "answer1", "phase": "final_answer", "text": '{"status":"blocked","answer":"","reason":"fixture","source":null,"observed_at":"date"}'}}},
                {"method": "thread/tokenUsage/updated", "params": {"threadId": "owned-thread", "turnId": "owned-turn",
                    "tokenUsage": {"last": {"inputTokens": 113, "outputTokens": 29, "cachedInputTokens": 70}}}},
                {"method": "turn/completed", "params": {"threadId": "owned-thread", "turn": {"id": "owned-turn", "status": "completed"}}},
            ]
            return {"turn": {"id": "owned-turn"}}
        if method == "turn/interrupt":
            self.on_notification({"method": "turn/completed", "params": {"threadId": "owned-thread", "turn": {"id": "owned-turn", "status": "interrupted"}}})
            return {}
        if method == "mcpServer/tool/call":
            # Cleanup is a parent control call, not a fabricated model tool item.
            self.on_notification({"method": "item/completed", "params": {"threadId": "owned-thread", "turnId": "owned-turn", "item": {
                "type": "mcpToolCall", "id": "cleanup1", "server": "cua_repl", "tool": "turn_ended", "status": "completed"}}})
            return {"content": [], "isError": False}
        raise AssertionError(method)

    def receive(self, deadline):
        if self.timeout:
            self.timeout = False
            raise TimeoutError("fixture deadline")
        self.on_notification(self.notifications.pop(0))

    def close(self):
        self.closed = True


class PrivateCourierRunnerTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parents[1])
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        schema = self.root / "schema.json"
        schema.write_text('{"type":"object"}', encoding="utf-8")
        self.final = self.root / "final.json"
        self.command = ["codex", "exec", "--ephemeral", "--skip-git-repo-check", "-C", str(self.root), "-s", "read-only",
            "-c", 'model_reasoning_effort="low"', "-c", "mcp_servers.cua_repl.enabled=true",
            "--json", "--color", "never", "--output-schema", str(schema), "--output-last-message", str(self.final),
            "-m", "gpt-5.6-sol", "-"]

    def execute(self, client):
        return runner.run_supervised(self.command, cwd=str(self.root), env={"CODEX_HOME": "selected-home"},
            stdin_text="explicit bounded fixture", timeout=90, client_factory=lambda *args, **kwargs: client)

    def test_normal_completion_cleans_same_owned_channel_and_preserves_actual_events(self):
        client = FakeClient()
        result = self.execute(client)
        self.assertEqual(result.returncode, 0)
        events = [json.loads(line) for line in result.stdout.splitlines()]
        tools = [event["item"] for event in events if event.get("item", {}).get("type") == "mcp_tool_call"]
        self.assertEqual(len(tools), 1)
        self.assertEqual(tools[0]["result"], client.tool_result)
        self.assertEqual(tools[0]["arguments"], {"code": "await cua.getState();"})
        self.assertEqual(json.loads(self.final.read_text())["reason"], "fixture")
        cleanup = next(params for method, params in client.calls if method == "mcpServer/tool/call")
        self.assertEqual(cleanup, {"threadId": "owned-thread", "server": "cua_repl", "tool": "turn_ended",
            "arguments": {"hook_event_name": "Stop", "session_id": "owned-thread", "turn_id": "owned-turn"}})
        self.assertEqual(events[-1]["cleanup"], "acknowledged")
        completed = next(event for event in events if event["type"] == "turn.completed")
        self.assertEqual(completed["usage"], {"input_tokens": 113, "output_tokens": 29, "cached_input_tokens": 70})
        self.assertTrue(client.closed)
        self.assertFalse(any(method == "turn/interrupt" for method, params in client.calls))

    def test_deadline_interrupts_owned_turn_then_cleans_before_close(self):
        client = FakeClient(timeout=True)
        result = self.execute(client)
        self.assertEqual(result.returncode, 124)
        methods = [method for method, _ in client.calls]
        self.assertLess(methods.index("turn/interrupt"), methods.index("mcpServer/tool/call"))
        params = next(params for method, params in client.calls if method == "turn/interrupt")
        self.assertEqual(params, {"threadId": "owned-thread", "turnId": "owned-turn"})
        cleanup = next(params for method, params in client.calls if method == "mcpServer/tool/call")
        self.assertEqual(cleanup["arguments"]["hook_event_name"], "Interrupt")
        self.assertFalse(self.final.exists())
        self.assertTrue(client.closed)

    def test_turn_start_notification_supplies_owned_identity_after_response_timeout(self):
        client = FakeClient(turn_start_timeout=True)
        result = self.execute(client)
        self.assertEqual(result.returncode, 124)
        self.assertEqual(len([method for method, _ in client.calls if method == "turn/start"]), 1)
        self.assertTrue(any(method == "turn/interrupt" for method, _ in client.calls))
        metadata = json.loads(result.stdout.splitlines()[-1])
        self.assertEqual(metadata["turn_id"], "owned-turn")

    def test_missing_cua_catalog_stops_before_any_paid_turn_or_cleanup(self):
        client = FakeClient(missing_tools=True)
        result = self.execute(client)
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(any(method in {"turn/start", "mcpServer/tool/call"} for method, _ in client.calls))
        self.assertFalse(json.loads(result.stdout.splitlines()[-1])["model_started"])
        self.assertTrue(client.closed)

    def test_foreign_event_rejected_and_only_owned_context_interrupted(self):
        client = FakeClient(wrong_thread=True)
        result = self.execute(client)
        self.assertNotEqual(result.returncode, 0)
        self.assertNotIn('"thread_id": "other-thread"', result.stdout)
        params = next(params for method, params in client.calls if method == "turn/interrupt")
        self.assertEqual(params["threadId"], "owned-thread")

    def test_metadata_probe_never_creates_thread_turn_or_browser_call(self):
        client = FakeClient()
        result = runner.metadata_probe(["codex", "app-server", "--listen", "stdio://"], cwd=str(self.root), env={},
            client_factory=lambda *args, **kwargs: client)
        self.assertTrue(result["initialized"])
        self.assertEqual([method for method, _ in client.calls], ["initialize", "initialized", "mcpServerStatus/list"])
        self.assertTrue(client.closed)

    def test_thread_preflight_requires_owned_runtime_without_model_or_browser(self):
        client = FakeClient()
        result = runner.thread_metadata_probe(["codex", "app-server", "--listen", "stdio://"],
            cwd=str(self.root), env={}, model="gpt-5.6-sol", client_factory=lambda *args, **kwargs: client)
        self.assertEqual(result["cua_status"], "connected")
        self.assertEqual(result["cua_tools"], ["js", "turn_ended"])
        self.assertFalse(result["model_started"])
        self.assertFalse(result["browser_called"])
        self.assertEqual([method for method, _ in client.calls], ["initialize", "initialized", "thread/start", "mcpServerStatus/list"])
        inventory = client.calls[-1][1]
        self.assertEqual(inventory["threadId"], "owned-thread")
        self.assertTrue(client.closed)

    def test_thread_preflight_missing_catalog_returns_reason_without_model(self):
        client = FakeClient(missing_tools=True)
        result = runner.thread_metadata_probe(["codex", "app-server", "--listen", "stdio://"],
            cwd=str(self.root), env={}, client_factory=lambda *args, **kwargs: client)
        self.assertIn("lacks js or turn_ended", result["error"])
        self.assertFalse(any(method in {"turn/start", "mcpServer/tool/call"} for method, _ in client.calls))
        self.assertTrue(client.closed)

    def test_command_keeps_overrides_model_schema_and_rejects_bypass(self):
        spec = runner.command_spec(self.command)
        self.assertEqual(spec["model"], "gpt-5.6-sol")
        self.assertEqual(spec["effort"], "low")
        self.assertEqual(spec["argv"][1:4], ["app-server", "--listen", "stdio://"])
        self.assertIn("mcp_servers.cua_repl.enabled=true", spec["argv"])
        with self.assertRaises(runner.CourierError):
            runner.command_spec(self.command + ["--dangerously-bypass-hook-trust"])

    def test_late_usage_updates_actual_completed_event_without_fabricating_missing_counts(self):
        trace = runner.EventTrace()
        trace.thread_id = "owned-thread"
        trace.bind_turn("owned-turn")
        trace.notification({"method": "turn/completed", "params": {"threadId": "owned-thread", "turn": {"id": "owned-turn", "status": "completed"}}})
        self.assertNotIn("usage", trace.events[-1])
        trace.model_phase = False
        trace.notification({"method": "thread/tokenUsage/updated", "params": {"threadId": "owned-thread", "turnId": "owned-turn",
            "tokenUsage": {"last": {"inputTokens": 12, "outputTokens": 7}}}})
        self.assertEqual(trace.events[-1]["usage"], {"input_tokens": 12, "output_tokens": 7})


if __name__ == "__main__":
    unittest.main()
