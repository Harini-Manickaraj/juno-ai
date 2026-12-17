"""Unit tests for per-agent step/token/cost tracing and Claude-Code-style slash commands."""

from __future__ import annotations

from pathlib import Path
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient
from google.genai import types

from harness.loop import AgenticSDLC
from harness.planner import TaskGraph, TaskNode
from server.slash_commands import execute_slash_command, parse_slash_command
from tests._helpers import IsolatedWorkspaceTestCase, _mock_fn_response
import tools
import web_server


def _mock_text_with_usage(text: str, prompt_tokens: int, output_tokens: int) -> types.GenerateContentResponse:
    part = types.Part.from_text(text=text)
    return types.GenerateContentResponse(
        candidates=[types.Candidate(content=types.Content(role="model", parts=[part]))],
        usage_metadata=types.GenerateContentResponseUsageMetadata(
            prompt_token_count=prompt_tokens,
            candidates_token_count=output_tokens,
            total_token_count=prompt_tokens + output_tokens,
        ),
    )


def _mock_fn_with_usage(
    fn_name: str,
    args: dict,
    prompt_tokens: int,
    output_tokens: int,
) -> types.GenerateContentResponse:
    part = types.Part(function_call=types.FunctionCall(name=fn_name, args=args))
    return types.GenerateContentResponse(
        candidates=[types.Candidate(content=types.Content(role="model", parts=[part]))],
        usage_metadata=types.GenerateContentResponseUsageMetadata(
            prompt_token_count=prompt_tokens,
            candidates_token_count=output_tokens,
            total_token_count=prompt_tokens + output_tokens,
        ),
    )


class TestTraceAndSlashCommands(IsolatedWorkspaceTestCase):
    """Tests for per-agent trace metrics, `/api/factory/trace/{session_id}`, and slash commands."""

    def test_per_agent_token_cost_trace_and_session_endpoint(self):
        client = TestClient(web_server.app)
        headers = self._auth_headers()

        def fake_call_gemini(self_agent, client_arg, contents, tool_config):
            self_agent._last_model_used = "gemini-3.8-flash"
            if self_agent.role == "Product Analyst":
                if len(contents) == 1:
                    return _mock_fn_with_usage(
                        "write_file",
                        {"file_path": ".factory/01_requirements.md", "content": "# Req\n- FR-1: Add\n"},
                        1000,
                        200,
                    )
                return _mock_text_with_usage("Requirements ready.", 400, 100)
            if self_agent.role == "System Architect":
                if len(contents) == 1:
                    return _mock_fn_with_usage(
                        "write_file",
                        {"file_path": ".factory/03_tasks.md", "content": "# Tasks\n- FR-1: calc.py\n"},
                        1200,
                        250,
                    )
                return _mock_text_with_usage("Architecture ready.", 500, 100)
            if self_agent.role == "Senior Developer":
                has_code = (tools.WORKSPACE_DIR / "calc.py").exists()
                has_test = (tools.WORKSPACE_DIR / "test_calc.py").exists()
                if not has_code:
                    return _mock_fn_with_usage(
                        "write_file",
                        {"file_path": "calc.py", "content": "def add(a, b):\n    return a + b\n"},
                        1500,
                        300,
                    )
                if not has_test:
                    return _mock_fn_with_usage(
                        "write_file",
                        {
                            "file_path": "test_calc.py",
                            "content": (
                                "import unittest\nfrom calc import add\n"
                                "class T(unittest.TestCase):\n"
                                '    def test_fr_1_add(self):\n        """FR-1"""\n        self.assertEqual(add(1, 2), 3)\n'
                            ),
                        },
                        1600,
                        350,
                    )
                return _mock_text_with_usage("Implemented calc.py and test_calc.py.", 600, 100)
            if self_agent.role == "Technical Writer":
                if len(contents) == 1:
                    return _mock_fn_with_usage(
                        "write_file",
                        {"file_path": "README.md", "content": "# Calc\nAdds integers.\n"},
                        800,
                        150,
                    )
                return _mock_text_with_usage("README written.", 300, 50)
            if self_agent.role == "Code Reviewer":
                if len(contents) == 1:
                    return _mock_fn_with_usage(
                        "write_file",
                        {"file_path": ".factory/06_review.md", "content": "## Blocking Findings\nNone.\n\n## Verdict\nAPPROVE\n"},
                        900,
                        180,
                    )
                return _mock_text_with_usage("Approved.", 300, 60)
            return _mock_text_with_usage("Done.", 100, 20)

        with patch.dict("os.environ", {"GEMINI_API_KEY": "dummy-key"}), patch(
            "agents.base_agent.SpecializedAgent._call_gemini", new=fake_call_gemini
        ):
            start_res = client.post(
                "/api/factory/start",
                headers=headers,
                json={"prompt": "Build calc.py", "execution_mode": "pipeline", "auto_approve_tests": True},
            )
            self.assertEqual(start_res.status_code, 200)
            session_id = start_res.json()["session_id"]

            deadline = time.monotonic() + 30.0
            while time.monotonic() < deadline:
                with web_server._SESSIONS_LOCK:
                    done = bool(web_server.SESSIONS.get(session_id, {}).get("done"))
                if done:
                    break
                time.sleep(0.05)
            self.assertTrue(done)

        trace_res = client.get(f"/api/factory/trace/{session_id}")
        self.assertEqual(trace_res.status_code, 200)
        body = trace_res.json()
        self.assertTrue(body["ok"])
        self.assertEqual(body["session_id"], session_id)
        self.assertEqual(body["status"], "completed")

        agents = body["agents"]
        roles = [a["agent_role"] for a in agents]
        self.assertEqual(
            roles,
            [
                "Product Analyst",
                "System Architect",
                "Senior Developer",
                "QA & Debugger",
                "Technical Writer",
                "Code Reviewer",
            ],
        )
        for entry in agents:
            for key in (
                "agent_role",
                "model",
                "steps",
                "input_tokens",
                "output_tokens",
                "estimated_cost_usd",
                "duration_s",
            ):
                self.assertIn(key, entry)

        analyst = agents[0]
        self.assertEqual(analyst["model"], "gemini-3.8-flash")
        self.assertEqual(analyst["steps"], 2)
        self.assertEqual(analyst["input_tokens"], 1400)
        self.assertEqual(analyst["output_tokens"], 300)
        self.assertGreater(analyst["estimated_cost_usd"], 0.0)

        totals = body["totals"]
        self.assertEqual(totals["steps"], sum(a["steps"] for a in agents))
        self.assertEqual(totals["input_tokens"], sum(a["input_tokens"] for a in agents))
        self.assertEqual(totals["output_tokens"], sum(a["output_tokens"] for a in agents))
        self.assertAlmostEqual(
            totals["estimated_cost_usd"],
            round(sum(a["estimated_cost_usd"] for a in agents), 6),
            places=6,
        )

        # Unknown session returns 404
        self.assertEqual(client.get("/api/factory/trace/missing-session-id").status_code, 404)

        # AgenticSDLC run also records a retrievable session trace
        def fake_agentic_gemini(self_harness, client_arg, system_prompt, contents, tool_decls):
            self_harness._last_model_used = "gemini-3.5-flash-lite"
            if len(contents) == 1:
                return _mock_fn_with_usage(
                    "write_artifact",
                    {"name": "plan.md", "content": "# Plan\n1. Build calc.\n"},
                    600,
                    120,
                )
            return _mock_fn_with_usage(
                "finish_turn",
                {"summary": "Plan drafted."},
                200,
                40,
            )

        with patch.dict("os.environ", {"GEMINI_API_KEY": "dummy-key"}), patch(
            "harness.loop.AgenticSDLC._call_gemini", new=fake_agentic_gemini
        ):
            ag_res = client.post(
                "/api/agentic/run",
                headers=headers,
                json={"prompt": "Plan calc", "mode": "plan_only", "max_steps": 6},
            )
        self.assertEqual(ag_res.status_code, 200)
        ag_body = ag_res.json()
        self.assertIn("trace", ag_body)
        self.assertIn("session_id", ag_body)
        ag_trace_res = client.get(f"/api/factory/trace/{ag_body['session_id']}")
        self.assertEqual(ag_trace_res.status_code, 200)
        self.assertEqual(ag_trace_res.json()["agents"][0]["agent_role"], "AgenticSDLC")
        self.assertEqual(ag_trace_res.json()["totals"]["input_tokens"], 800)
        self.assertEqual(ag_trace_res.json()["totals"]["output_tokens"], 160)

    def test_slash_commands_parsing_execution_and_demo_mode_safety(self):
        # Parser validation
        self.assertEqual(parse_slash_command("/help").name, "help")
        self.assertFalse(parse_slash_command("/help").mutating)
        self.assertFalse(parse_slash_command("/blast-radius core.py").mutating)
        self.assertTrue(parse_slash_command("/plan build auth").mutating)
        self.assertTrue(parse_slash_command("/test core.py").mutating)
        self.assertTrue(parse_slash_command("/rewind t1").mutating)

        for bad in ("", "plan build", "/", "/unknown cmd", "/plan", "/blast-radius"):
            with self.assertRaises(ValueError):
                parse_slash_command(bad)

        # Seed workspace with core.py + test_core.py + unrelated test_other.py
        (self._temp_dir / "core.py").write_text("def inc(x):\n    return x + 1\n", encoding="utf-8")
        (self._temp_dir / "test_core.py").write_text(
            "import unittest\nfrom core import inc\n"
            "class T(unittest.TestCase):\n"
            "    def test_inc(self): self.assertEqual(inc(1), 2)\n",
            encoding="utf-8",
        )
        (self._temp_dir / "test_other.py").write_text(
            "import unittest\n"
            "class TO(unittest.TestCase):\n"
            "    def test_fail_if_discovered(self): self.fail('should not run in targeted /test core.py')\n",
            encoding="utf-8",
        )

        client = TestClient(web_server.app)
        headers = self._auth_headers()

        # /help
        help_res = client.post("/api/slash", headers=headers, json={"command": "/help"})
        self.assertEqual(help_res.status_code, 200)
        self.assertEqual(help_res.json()["command"], "help")
        self.assertEqual(len(help_res.json()["commands"]), 5)

        # /blast-radius core.py
        br_res = client.post("/api/slash", headers=headers, json={"command": "/blast-radius core.py"})
        self.assertEqual(br_res.status_code, 200)
        self.assertEqual(br_res.json()["blast_radius"]["impacted_tests"], ["test_core.py"])

        # /blast-radius traversal blocked
        self.assertEqual(
            client.post("/api/slash", headers=headers, json={"command": "/blast-radius ../secret.py"}).status_code,
            403,
        )

        # /test core.py runs targeted impacted_tests only (test_core.py, NOT test_other.py)
        test_res = client.post("/api/slash", headers=headers, json={"command": "/test core.py"})
        self.assertEqual(test_res.status_code, 200)
        self.assertTrue(test_res.json()["passed"])
        self.assertEqual(test_res.json()["targets"], ["test_core.py"])

        # /test without arg runs discover (catches test_other.py failure cleanly with passed=False)
        full_test_res = client.post("/api/slash", headers=headers, json={"command": "/test"})
        self.assertEqual(full_test_res.status_code, 200)
        self.assertFalse(full_test_res.json()["passed"])
        self.assertEqual(full_test_res.json()["targets"], ["discover"])

        # /plan <goal> executes AgenticSDLC in plan_only=True
        plan_turns = [
            _mock_fn_response("write_artifact", {"name": "plan.md", "content": "# Plan\n1. Add dec.\n"}),
            _mock_fn_response("finish_turn", {"summary": "Drafted plan.md"}),
        ]
        p_idx = {"i": 0}

        def fake_plan_gemini(self_harness, client_arg, system_prompt, contents, tool_decls):
            resp = plan_turns[p_idx["i"]]
            p_idx["i"] += 1
            return resp

        with patch.dict("os.environ", {"GEMINI_API_KEY": "dummy-key"}), patch(
            "harness.loop.AgenticSDLC._call_gemini", new=fake_plan_gemini
        ):
            plan_res = client.post("/api/slash", headers=headers, json={"command": "/plan Add dec helper"})
        self.assertEqual(plan_res.status_code, 200)
        self.assertEqual(plan_res.json()["command"], "plan")
        self.assertEqual(plan_res.json()["status"], "awaiting_plan_approval")
        self.assertTrue((self._temp_dir / "plan.md").is_file())

        # /rewind [task_id] via TaskGraph checkpoints
        (self._temp_dir / "test_other.py").unlink()
        graph = TaskGraph(
            self._temp_dir,
            nodes=[
                TaskNode(id="t1", title="Step 1", target_files=["s1.py"]),
                TaskNode(id="t2", title="Step 2", depends_on=["t1"], target_files=["s2.py"]),
            ],
            goal="Rewind test",
        )
        rw_turns = [
            _mock_fn_response("write_code", {"path": "s1.py", "content": "S1 = 1\n"}),
            _mock_fn_response("finish_turn", {"summary": "t1"}),
            _mock_fn_response("write_code", {"path": "s2.py", "content": "S2 = 2\n"}),
            _mock_fn_response("finish_turn", {"summary": "t2"}),
        ]
        rw_idx = {"i": 0}

        def fake_rw_gemini(self_harness, client_arg, system_prompt, contents, tool_decls):
            resp = rw_turns[rw_idx["i"]]
            rw_idx["i"] += 1
            return resp

        with patch.dict("os.environ", {"GEMINI_API_KEY": "dummy-key"}), patch(
            "harness.loop.AgenticSDLC._call_gemini", new=fake_rw_gemini
        ):
            AgenticSDLC(self._temp_dir, mode="auto", max_steps=10, task_graph=graph).run("Rewind test")
        self.assertTrue((self._temp_dir / "s2.py").is_file())

        rewind_res = client.post("/api/slash", headers=headers, json={"command": "/rewind t1"})
        self.assertEqual(rewind_res.status_code, 200)
        self.assertEqual(rewind_res.json()["task_id"], "t1")
        self.assertTrue((self._temp_dir / "s1.py").is_file())
        self.assertFalse((self._temp_dir / "s2.py").exists())

        # JUNO_DEMO_MODE=1 blocks mutating slash commands via both POST /api/slash (403) and execute_slash_command
        with patch.dict(
            "os.environ",
            {"JUNO_DEMO_MODE": "1", "JUNO_APP_PASSWORD": "strong-app-password-99"},
        ):
            for mut_cmd in ("/plan Build app", "/test core.py", "/rewind t1"):
                res = client.post("/api/slash", headers=headers, json={"command": mut_cmd})
                self.assertEqual(res.status_code, 403, f"Expected 403 for {mut_cmd}")
                with self.assertRaises(PermissionError):
                    execute_slash_command(mut_cmd, workspace_dir=self._temp_dir)

            # Read-only slash commands remain safe via execute_slash_command & GET blast-radius
            self.assertTrue(execute_slash_command("/help", workspace_dir=self._temp_dir)["ok"])
            self.assertTrue(
                execute_slash_command("/blast-radius core.py", workspace_dir=self._temp_dir)["ok"]
            )

        # Verify UI elements for trace table & slash command autocomplete
        root = Path(__file__).resolve().parent.parent
        html = (root / "static" / "index.html").read_text(encoding="utf-8")
        app_js = (root / "static" / "app.js").read_text(encoding="utf-8")
        api_js = (root / "static" / "js" / "api.js").read_text(encoding="utf-8")
        for dom_id in ("agentTraceCard", "agentTraceBody", "agentTraceTotals", "slashMenu"):
            self.assertIn(dom_id, html)
            self.assertIn(dom_id, app_js)
        self.assertIn("/api/slash", api_js)
        self.assertIn("/api/factory/trace/", api_js)

        # Sanity check SimpleNamespace doesn't break extract_usage_tokens fallback
        from agents.base_agent import extract_usage_tokens
        in_t, out_t, tot_t = extract_usage_tokens(SimpleNamespace(total_token_count=250))
        self.assertEqual((in_t, out_t, tot_t), (250, 0, 250))


if __name__ == "__main__":
    unittest.main()
