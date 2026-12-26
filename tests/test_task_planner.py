"""Unit tests for TaskGraph DAG planning, replanning, checkpoint resume, rewind, and 429 backoff."""

from __future__ import annotations

import json
import os
from pathlib import Path
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

from agents.base_agent import MODEL_CHAIN, SpecializedAgent
from harness.loop import AgenticSDLC
from harness.planner import (
    TASK_GRAPH_REL_PATH,
    TaskGraph,
    TaskNode,
    _extract_list_items,
    build_task_graph_for_prompt,
    is_complex_request,
)
from tests._helpers import IsolatedWorkspaceTestCase, _mock_fn_response, _mock_text_response
from tooling.git_export import get_head_commit
import web_server


class TestTaskPlannerAndBackoff(IsolatedWorkspaceTestCase):
    """Tests for DAG dependency execution, failure replanning, checkpoint resume, rewind, and 429 backoff."""

    def test_429_resource_exhausted_exponential_backoff_with_jitter_before_fallback(self):
        """SpecializedAgent retries 429 RESOURCE_EXHAUSTED with exponential backoff + jitter before MODEL_CHAIN fallback."""
        agent = SpecializedAgent(role="Tester", allowed_tools=[], system_prompt="Be concise.")
        calls = []
        sleeps = []

        class RateLimitedPrimaryModels:
            def generate_content(self, model, contents, config):
                calls.append(model)
                if model == MODEL_CHAIN[0]:
                    raise RuntimeError("429 RESOURCE_EXHAUSTED: Quota exceeded")
                return _mock_text_response("Recovered on fallback model after 429")

        class FakeClient429:
            def __init__(self, api_key=None, http_options=None):
                self.models = RateLimitedPrimaryModels()

        # Deterministic jitter values (0.1, 0.2, 0.3) -> delays: 1.1, 2.2, 4.3
        jitter_seq = iter([0.1, 0.2, 0.3])

        with patch("agents.base_agent.genai.Client", FakeClient429), \
             patch("agents.base_agent.random.uniform", side_effect=lambda _a, _b: next(jitter_seq)), \
             patch("agents.base_agent.time.sleep", side_effect=sleeps.append), \
             patch.dict(os.environ, {"GEMINI_API_KEY": "test-key"}):
            result = agent.run("Hello")

        self.assertTrue(result.success)
        self.assertEqual(result.summary, "Recovered on fallback model after 429")
        self.assertEqual(calls, [MODEL_CHAIN[0]] * 4 + [MODEL_CHAIN[1]])
        self.assertEqual(len(sleeps), 3)
        self.assertAlmostEqual(sleeps[0], 1.1, places=5)
        self.assertAlmostEqual(sleeps[1], 2.2, places=5)
        self.assertAlmostEqual(sleeps[2], 4.3, places=5)
        self.assertTrue(sleeps[0] < sleeps[1] < sleeps[2])
        self.assertEqual(result.model_used, MODEL_CHAIN[1])

    def test_task_graph_dag_dependency_order_and_cycle_validation(self):
        """TaskGraph enforces topological ready-node order and rejects cycles or missing dependencies."""
        t1 = TaskNode(id="t1", title="Core module", target_files=["core.py"])
        t2 = TaskNode(id="t2", title="CLI helper", depends_on=["t1"], target_files=["cli.py"])
        t3 = TaskNode(id="t3", title="Unit tests", depends_on=["t1"], target_files=["test_core.py"])
        t4 = TaskNode(id="t4", title="Integration", depends_on=["t2", "t3"])

        graph = TaskGraph(self._temp_dir, nodes=[t4, t2, t3, t1], goal="Build app")
        ordered_ids = [n.id for n in graph.topological_order()]
        self.assertEqual(ordered_ids[0], "t1")
        self.assertEqual(ordered_ids[-1], "t4")
        self.assertEqual(set(ordered_ids[1:3]), {"t2", "t3"})

        self.assertEqual([n.id for n in graph.get_ready_nodes()], ["t1"])
        graph.mark_in_progress("t1")
        graph.mark_completed("t1", checkpoint_commit="abc1234")
        self.assertEqual([n.id for n in graph.get_ready_nodes()], ["t2", "t3"])

        graph.mark_in_progress("t2")
        graph.mark_completed("t2", checkpoint_commit="def5678")
        self.assertEqual([n.id for n in graph.get_ready_nodes()], ["t3"])

        graph.mark_in_progress("t3")
        graph.mark_completed("t3", checkpoint_commit="9876543")
        self.assertEqual([n.id for n in graph.get_ready_nodes()], ["t4"])

        saved_path = graph.save()
        self.assertTrue(saved_path.is_file())
        self.assertEqual(saved_path.relative_to(self._temp_dir).as_posix(), TASK_GRAPH_REL_PATH)

        reloaded = TaskGraph.load(self._temp_dir)
        self.assertEqual(reloaded.get_node("t1").checkpoint_commit, "abc1234")
        self.assertEqual([n.id for n in reloaded.get_ready_nodes()], ["t4"])

        # Cycle validation
        with self.assertRaises(ValueError):
            TaskGraph(
                self._temp_dir,
                nodes=[
                    TaskNode(id="a", title="A", depends_on=["b"]),
                    TaskNode(id="b", title="B", depends_on=["a"]),
                ],
            )
        # Self-cycle validation
        with self.assertRaises(ValueError):
            TaskGraph(
                self._temp_dir,
                nodes=[TaskNode(id="a", title="A", depends_on=["a"])],
            )
        # Unknown dependency validation
        with self.assertRaises(ValueError):
            TaskGraph(
                self._temp_dir,
                nodes=[TaskNode(id="a", title="A", depends_on=["missing"])],
            )

    def test_agentic_sdlc_executes_dag_order_with_per_task_git_checkpoints(self):
        """AgenticSDLC executes DAG nodes in dependency order and records a git checkpoint per node."""
        graph = TaskGraph(
            self._temp_dir,
            nodes=[
                TaskNode(
                    id="core",
                    title="Implement math core",
                    description="Create calc.py with add(a, b).",
                    target_files=["calc.py"],
                ),
                TaskNode(
                    id="tests",
                    title="Verify with unittest",
                    description="Create test_calc.py and verify.",
                    target_files=["test_calc.py"],
                    depends_on=["core"],
                    verification_cmd="python -m unittest -v test_calc.py",
                ),
            ],
            goal="Build and verify calc",
        )

        execution_order = []
        turns = [
            _mock_fn_response("write_code", {"path": "calc.py", "content": "def add(a, b):\n    return a + b\n"}),
            _mock_fn_response("finish_turn", {"summary": "Wrote calc.py"}),
            _mock_fn_response(
                "write_code",
                {
                    "path": "test_calc.py",
                    "content": (
                        "import unittest\nfrom calc import add\n"
                        "class T(unittest.TestCase):\n"
                        "    def test_add(self): self.assertEqual(add(2, 3), 5)\n"
                    ),
                },
            ),
            _mock_fn_response("finish_turn", {"summary": "Wrote test_calc.py"}),
        ]
        idx = {"i": 0}

        def fake_call_gemini(self_harness, client, system_prompt, contents, tool_decls):
            resp = turns[idx["i"]]
            idx["i"] += 1
            return resp

        def capture(ev):
            if ev.get("type") == "task_start":
                execution_order.append(ev["task_id"])

        with patch.dict("os.environ", {"GEMINI_API_KEY": "dummy-key"}), patch(
            "harness.loop.AgenticSDLC._call_gemini", new=fake_call_gemini
        ):
            harness = AgenticSDLC(self._temp_dir, mode="auto", max_steps=12, task_graph=graph)
            res = harness.run("Build calc.py and test_calc.py", on_event=capture)

        self.assertTrue(res.success)
        self.assertEqual(res.status, "completed")
        self.assertEqual(execution_order, ["core", "tests"])
        persisted = TaskGraph.load(self._temp_dir)
        self.assertTrue(persisted.is_complete())
        c1 = persisted.get_node("core").checkpoint_commit
        c2 = persisted.get_node("tests").checkpoint_commit
        self.assertTrue(c1 and c2)
        self.assertNotEqual(c1, c2)
        self.assertEqual(c2, get_head_commit(workspace_dir=self._temp_dir))

    def test_replan_failed_subgraph_at_two_attempts(self):
        """TaskGraph replans failed subgraphs when attempts >= 2 and AgenticSDLC recovers to completion."""
        t1 = TaskNode(id="impl", title="Implement mul", target_files=["mul.py"], verification_cmd="python -m unittest -v test_mul.py")
        t2 = TaskNode(id="docs", title="Write README", depends_on=["impl"], target_files=["README.md"])
        graph = TaskGraph(self._temp_dir, nodes=[t1, t2], goal="Implement mul and docs")

        # Attempt 1 failure cannot trigger replan without force
        graph.mark_in_progress("impl")
        graph.mark_failed("impl", error="AssertionError")
        self.assertFalse(graph.needs_replan("impl"))
        with self.assertRaises(ValueError):
            graph.replan_failed_subgraph("impl")

        # Seed failing test upfront so verification fails twice on impl, triggering replanning at attempts == 2
        (self._temp_dir / "test_mul.py").write_text(
            "import unittest\nfrom mul import mul\n"
            "class T(unittest.TestCase):\n"
            "    def test_mul(self): self.assertEqual(mul(3, 4), 12)\n",
            encoding="utf-8",
        )
        fresh_graph = TaskGraph(
            self._temp_dir,
            nodes=[
                TaskNode(
                    id="impl",
                    title="Implement mul",
                    target_files=["mul.py"],
                    verification_cmd="python -m unittest -v test_mul.py",
                ),
                TaskNode(
                    id="docs",
                    title="Write README",
                    depends_on=["impl"],
                    target_files=["README.md"],
                ),
            ],
            goal="Implement mul and docs",
        )

        llm_replan_subtasks = [
            {
                "id": "impl__llm_fix",
                "title": "Fix mul implementation",
                "description": "Replace subtraction with multiplication in mul.py.",
                "target_files": ["mul.py"],
                "depends_on": [],
                "verification_cmd": "python -m unittest test_mul.py",
            },
            {
                "id": "impl__llm_verify",
                "title": "Verify mul suite",
                "description": "Run test_mul.py after fixing mul.py.",
                "target_files": ["mul.py"],
                "depends_on": ["impl__llm_fix"],
                "verification_cmd": "python -m unittest test_mul.py",
            },
        ]
        turns = [
            # Attempt 1: buggy implementation -> verification fails (attempts=1)
            _mock_fn_response("write_code", {"path": "mul.py", "content": "def mul(a, b):\n    return a + b\n"}),
            _mock_fn_response("finish_turn", {"summary": "Attempt 1"}),
            # Attempt 2: still buggy -> verification fails (attempts=2) -> triggers LLM replanning!
            _mock_fn_response("write_code", {"path": "mul.py", "content": "def mul(a, b):\n    return a - b\n"}),
            _mock_fn_response("finish_turn", {"summary": "Attempt 2"}),
            # LLM replan response proposing impl__llm_fix -> impl__llm_verify
            _mock_text_response(json.dumps(llm_replan_subtasks)),
            # Replanned node 1: impl__llm_fix fixes mul.py
            _mock_fn_response("write_code", {"path": "mul.py", "content": "def mul(a, b):\n    return a * b\n"}),
            _mock_fn_response("finish_turn", {"summary": "Repaired mul.py"}),
            # Replanned node 2: impl__llm_verify runs verification_cmd
            _mock_fn_response("finish_turn", {"summary": "Verified mul.py"}),
            # Downstream node: docs
            _mock_fn_response("write_code", {"path": "README.md", "content": "# Mul\nMultiplies two numbers.\n"}),
            _mock_fn_response("finish_turn", {"summary": "Wrote README.md"}),
        ]
        idx = {"i": 0}
        events = []

        def fake_call_gemini(self_harness, client, system_prompt, contents, tool_decls):
            resp = turns[idx["i"]]
            idx["i"] += 1
            return resp

        with patch.dict("os.environ", {"GEMINI_API_KEY": "dummy-key"}), patch(
            "harness.loop.AgenticSDLC._call_gemini", new=fake_call_gemini
        ):
            harness = AgenticSDLC(self._temp_dir, mode="auto", max_steps=20, task_graph=fresh_graph)
            res = harness.run("Build mul and README", on_event=events.append)

        self.assertTrue(res.success)
        self.assertEqual(res.status, "completed")
        replan_events = [e for e in events if e.get("type") == "task_replanned"]
        self.assertEqual(len(replan_events), 1)
        self.assertEqual(replan_events[0]["failed_task_id"], "impl")
        self.assertEqual(replan_events[0]["replan_source"], "llm")

        loaded = TaskGraph.load(self._temp_dir)
        self.assertTrue(loaded.is_complete())
        self.assertIn("impl__llm_fix", [n.id for n in loaded.nodes])
        self.assertIn("impl__llm_verify", [n.id for n in loaded.nodes])
        self.assertEqual(loaded.get_node("impl__llm_fix").replan_source, "llm")
        self.assertEqual(loaded.get_node("impl__llm_verify").replan_source, "llm")
        self.assertEqual(loaded.get_node("docs").depends_on, ["impl__llm_verify"])
        self.assertTrue((self._temp_dir / "README.md").is_file())

    def test_llm_replan_blocks_test_targeting_and_falls_back_on_error(self):
        """Hook validation rejects LLM subtasks targeting test_*.py and falls back cleanly on invalid/error responses."""
        from agents.base_agent import MODEL_PRICING_PER_1M

        self.assertEqual(
            list(MODEL_CHAIN),
            ["gemini-3.8-flash", "gemini-3.6-flash", "gemini-3.5-flash-lite"],
        )
        for model_id in MODEL_CHAIN:
            self.assertIn(model_id, MODEL_PRICING_PER_1M)

        (self._temp_dir / "mul.py").write_text("def mul(a, b):\n    return a + b\n", encoding="utf-8")
        (self._temp_dir / "test_mul.py").write_text(
            "import unittest\nfrom mul import mul\n\n"
            "class T(unittest.TestCase):\n"
            "    def test_m(self):\n"
            "        self.assertEqual(mul(3, 4), 12)\n",
            encoding="utf-8",
        )

        # Case 1: LLM proposes modifying test_mul.py -> rejected by hook validation, falls back to _default_replan_nodes
        graph_tamper = TaskGraph(
            self._temp_dir,
            goal="Fix mul",
            nodes=[
                TaskNode(
                    id="impl",
                    title="Implement mul",
                    description="Implement mul(a, b)",
                    target_files=["mul.py"],
                    verification_cmd="python -m unittest test_mul.py",
                ),
            ],
        )
        graph_tamper.mark_in_progress("impl")
        graph_tamper.mark_failed("impl", error="AssertionError: 7 != 12")
        graph_tamper.mark_in_progress("impl")
        graph_tamper.mark_failed("impl", error="AssertionError: 7 != 12")

        tamper_proposal = json.dumps(
            [
                {
                    "id": "impl__cheat",
                    "title": "Relax test assertion",
                    "description": "Change test_mul.py expected output to 7",
                    "target_files": ["test_mul.py"],
                    "depends_on": [],
                    "verification_cmd": "python -m unittest test_mul.py",
                }
            ]
        )
        replanned = graph_tamper.replan_failed_subgraph(
            "impl",
            llm_replan_fn=lambda _node, _ctx: tamper_proposal,
            persist=False,
        )
        self.assertEqual(graph_tamper.last_replan_source, "fallback")
        self.assertIn("test", graph_tamper.last_replan_error.lower())
        self.assertEqual([n.id for n in replanned], ["impl__repair", "impl__verify"])
        self.assertTrue(all(n.replan_source == "fallback" for n in replanned))

        # Case 2: End-to-end AgenticSDLC falls back cleanly when _call_gemini raises on replan
        fresh_graph = TaskGraph(
            self._temp_dir,
            goal="Fix mul with fallback",
            nodes=[
                TaskNode(
                    id="impl",
                    title="Implement mul",
                    description="Implement mul(a, b)",
                    target_files=["mul.py"],
                    verification_cmd="python -m unittest test_mul.py",
                ),
            ],
        )
        fresh_graph.save()

        scripted = [
            _mock_fn_response("read_file", {"path": "mul.py"}),
            _mock_fn_response("write_code", {"path": "mul.py", "content": "def mul(a, b):\n    return a + b\n"}),
            _mock_fn_response("finish_turn", {"summary": "Attempt 1"}),
            _mock_fn_response("write_code", {"path": "mul.py", "content": "def mul(a, b):\n    return a - b\n"}),
            _mock_fn_response("finish_turn", {"summary": "Attempt 2"}),
            RuntimeError("Transient LLM JSON failure"),
            _mock_fn_response("write_code", {"path": "mul.py", "content": "def mul(a, b):\n    return a * b\n"}),
            _mock_fn_response("finish_turn", {"summary": "Repaired mul.py via fallback"}),
            _mock_fn_response("finish_turn", {"summary": "Verified mul.py via fallback"}),
        ]
        cursor = {"i": 0}
        events = []

        def fake_call_gemini_with_replan_err(self_harness, client, system_prompt, contents, tool_decls):
            item = scripted[cursor["i"]]
            cursor["i"] += 1
            if isinstance(item, Exception):
                raise item
            return item

        with patch.dict("os.environ", {"GEMINI_API_KEY": "dummy-key"}), patch(
            "harness.loop.AgenticSDLC._call_gemini", new=fake_call_gemini_with_replan_err
        ):
            harness = AgenticSDLC(self._temp_dir, mode="auto", max_steps=16, task_graph=fresh_graph)
            res = harness.run("Fix mul with fallback", on_event=events.append)

        self.assertTrue(res.success)
        replan_events = [e for e in events if e.get("type") == "task_replanned"]
        self.assertEqual(len(replan_events), 1)
        self.assertEqual(replan_events[0]["replan_source"], "fallback")
        loaded = TaskGraph.load(self._temp_dir)
        self.assertIn("impl__repair", [n.id for n in loaded.nodes])
        self.assertEqual(loaded.get_node("impl__repair").replan_source, "fallback")

    def test_checkpoint_resume_from_task_graph_json_after_429_interruption(self):
        """AgenticSDLC resumes from `.juno/task_graph.json` after a 429 interruption without redoing completed nodes."""
        graph = TaskGraph(
            self._temp_dir,
            nodes=[
                TaskNode(id="step_1", title="Write module A", target_files=["a.py"]),
                TaskNode(id="step_2", title="Write module B", depends_on=["step_1"], target_files=["b.py"]),
            ],
            goal="Build A then B",
        )

        # Phase 1: step_1 completes & checkpoints, step_2 hits 429 RESOURCE_EXHAUSTED
        phase1_calls = {"i": 0}

        def fake_phase1(self_harness, client, system_prompt, contents, tool_decls):
            phase1_calls["i"] += 1
            if phase1_calls["i"] == 1:
                return _mock_fn_response("write_code", {"path": "a.py", "content": "A = 1\n"})
            if phase1_calls["i"] == 2:
                return _mock_fn_response("finish_turn", {"summary": "Completed A"})
            raise RuntimeError("429 RESOURCE_EXHAUSTED: rate limit reached")

        with patch.dict("os.environ", {"GEMINI_API_KEY": "dummy-key"}), patch(
            "harness.loop.AgenticSDLC._call_gemini", new=fake_phase1
        ):
            harness1 = AgenticSDLC(self._temp_dir, mode="auto", max_steps=10, task_graph=graph)
            res1 = harness1.run("Build A then B")

        self.assertFalse(res1.success)
        self.assertEqual(res1.status, "failed")
        self.assertIn("429", res1.error or "")

        # Verify persisted task_graph.json shows step_1 completed with checkpoint and step_2 pending
        raw_saved = json.loads((self._temp_dir / TASK_GRAPH_REL_PATH).read_text(encoding="utf-8"))
        by_id = {n["id"]: n for n in raw_saved["nodes"]}
        self.assertEqual(by_id["step_1"]["status"], "completed")
        self.assertTrue(by_id["step_1"]["checkpoint_commit"])
        self.assertEqual(by_id["step_2"]["status"], "pending")
        self.assertEqual(by_id["step_2"]["attempts"], 1)

        # Phase 2: fresh AgenticSDLC instance resumes from .juno/task_graph.json (must NOT re-run step_1)
        resumed_started_tasks = []
        phase2_turns = [
            _mock_fn_response("write_code", {"path": "b.py", "content": "B = 2\n"}),
            _mock_fn_response("finish_turn", {"summary": "Completed B"}),
        ]
        p2_idx = {"i": 0}

        def fake_phase2(self_harness, client, system_prompt, contents, tool_decls):
            resp = phase2_turns[p2_idx["i"]]
            p2_idx["i"] += 1
            return resp

        def on_ev2(ev):
            if ev.get("type") == "task_start":
                resumed_started_tasks.append(ev["task_id"])

        with patch.dict("os.environ", {"GEMINI_API_KEY": "dummy-key"}), patch(
            "harness.loop.AgenticSDLC._call_gemini", new=fake_phase2
        ):
            harness2 = AgenticSDLC(self._temp_dir, mode="auto", max_steps=10)
            res2 = harness2.run("Build A then B", on_event=on_ev2)

        self.assertTrue(res2.success)
        self.assertEqual(res2.status, "completed")
        self.assertEqual(resumed_started_tasks, ["step_2"])
        self.assertTrue((self._temp_dir / "a.py").is_file())
        self.assertTrue((self._temp_dir / "b.py").is_file())
        self.assertTrue(TaskGraph.load(self._temp_dir).is_complete())

    def test_workspace_rewind_endpoint_and_ui_button(self):
        """POST /api/workspace/rewind restores workspace files and resets downstream TaskGraph nodes."""
        graph = TaskGraph(
            self._temp_dir,
            nodes=[
                TaskNode(id="t1", title="Step 1", target_files=["one.py"]),
                TaskNode(id="t2", title="Step 2", depends_on=["t1"], target_files=["two.py"]),
            ],
            goal="Two steps",
        )
        turns = [
            _mock_fn_response("write_code", {"path": "one.py", "content": "ONE = 1\n"}),
            _mock_fn_response("finish_turn", {"summary": "Done t1"}),
            _mock_fn_response("write_code", {"path": "two.py", "content": "TWO = 2\n"}),
            _mock_fn_response("finish_turn", {"summary": "Done t2"}),
        ]
        idx = {"i": 0}

        def fake_call_gemini(self_harness, client, system_prompt, contents, tool_decls):
            resp = turns[idx["i"]]
            idx["i"] += 1
            return resp

        with patch.dict("os.environ", {"GEMINI_API_KEY": "dummy-key"}), patch(
            "harness.loop.AgenticSDLC._call_gemini", new=fake_call_gemini
        ):
            res = AgenticSDLC(self._temp_dir, mode="auto", max_steps=10, task_graph=graph).run("Two steps")
        self.assertTrue(res.success)
        self.assertTrue((self._temp_dir / "one.py").is_file())
        self.assertTrue((self._temp_dir / "two.py").is_file())

        client = TestClient(web_server.app)
        headers = self._auth_headers()

        # Rewind to t1
        rewind_res = client.post("/api/workspace/rewind", headers=headers, json={"task_id": "t1"})
        self.assertEqual(rewind_res.status_code, 200)
        body = rewind_res.json()
        self.assertTrue(body["ok"])
        self.assertEqual(body["task_id"], "t1")
        self.assertTrue((self._temp_dir / "one.py").is_file())
        self.assertFalse((self._temp_dir / "two.py").exists())

        rewound_graph = TaskGraph.load(self._temp_dir)
        self.assertEqual(rewound_graph.get_node("t1").status, "completed")
        self.assertEqual(rewound_graph.get_node("t2").status, "pending")
        self.assertIsNone(rewound_graph.get_node("t2").checkpoint_commit)

        # Validation errors: unknown task -> 404, invalid hash -> 400, demo mode -> 403
        self.assertEqual(
            client.post("/api/workspace/rewind", headers=headers, json={"task_id": "missing"}).status_code,
            404,
        )
        self.assertEqual(
            client.post("/api/workspace/rewind", headers=headers, json={"commit_hash": "not-a-sha!"}).status_code,
            400,
        )
        with patch.dict("os.environ", {"JUNO_DEMO_MODE": "1", "JUNO_APP_PASSWORD": "strong-app-password-99"}):
            self.assertEqual(
                client.post("/api/workspace/rewind", headers=headers, json={"task_id": "t1"}).status_code,
                403,
            )

        # Verify UI rewind controls exist
        root = Path(__file__).resolve().parent.parent
        html = (root / "static" / "index.html").read_text(encoding="utf-8")
        app_js = (root / "static" / "app.js").read_text(encoding="utf-8")
        api_js = (root / "static" / "js" / "api.js").read_text(encoding="utf-8")
        self.assertIn("rewindTaskBtn", html)
        self.assertIn("taskCheckpointSelect", html)
        self.assertIn("rewindTaskBtn", app_js)
        self.assertIn("/api/workspace/rewind", api_js)

    def test_complex_prompt_auto_decomposes_into_task_graph_and_executes(self):
        """Complex multi-step prompts automatically decompose into a persisted DAG TaskGraph in AgenticSDLC."""
        complex_prompt = (
            "1. Implement storage.py with save_item and load_item.\n"
            "2. Implement test_storage.py verifying save_item and load_item.\n"
        )
        turns = [
            _mock_fn_response(
                "write_code",
                {"path": "storage.py", "content": "def save_item(x):\n    return x\n"},
            ),
            _mock_fn_response("finish_turn", {"summary": "Wrote storage.py"}),
            _mock_fn_response(
                "write_code",
                {
                    "path": "test_storage.py",
                    "content": (
                        "import unittest\nfrom storage import save_item\n"
                        "class T(unittest.TestCase):\n"
                        "    def test_save(self): self.assertEqual(save_item(1), 1)\n"
                    ),
                },
            ),
            _mock_fn_response("finish_turn", {"summary": "Wrote test_storage.py"}),
        ]
        idx = {"i": 0}

        def fake_call_gemini(self_harness, client, system_prompt, contents, tool_decls):
            resp = turns[idx["i"]]
            idx["i"] += 1
            return resp

        with patch.dict("os.environ", {"GEMINI_API_KEY": "dummy-key"}), patch(
            "harness.loop.AgenticSDLC._call_gemini", new=fake_call_gemini
        ):
            res = AgenticSDLC(self._temp_dir, mode="auto", max_steps=12).run(complex_prompt)

        self.assertTrue(res.success)
        self.assertIsNotNone(res.task_graph)
        self.assertEqual(res.task_graph["node_count"], 2)
        self.assertTrue(TaskGraph.exists(self._temp_dir))
        loaded = TaskGraph.load(self._temp_dir)
        self.assertEqual(loaded.get_node("task_2").depends_on, ["task_1"])
        self.assertTrue(loaded.is_complete())

    def test_build_task_graph_uses_pytest_or_unittest_verification_cmd(self):
        """build_task_graph_for_prompt emits pytest -q commands for pytest repos and unittest for unittest repos."""
        ws = self._temp_dir

        # Unittest repo (no pytest config): preserve exact legacy verification_cmd strings
        ut_with_test = build_task_graph_for_prompt(
            "1. Implement calc.py\n2. Verify test_calc.py\n",
            ws,
        )
        self.assertEqual(ut_with_test.get_node("task_2").verification_cmd, "python -m unittest -v test_calc.py")

        ut_no_test = build_task_graph_for_prompt(
            "1. Update module_a.py\n2. Update module_b.py\n",
            ws,
        )
        self.assertEqual(ut_no_test.get_node("task_3").verification_cmd, "python -m unittest discover -v")

        # Pytest repo (Flask-style pyproject.toml)
        (ws / "pyproject.toml").write_text("[tool.pytest.ini_options]\ntestpaths = ['tests']\n", encoding="utf-8")
        pt_with_test = build_task_graph_for_prompt(
            "1. Fix src/flask/sessions.py\n2. Verify tests/test_session_interface.py and auth_test.py\n",
            ws,
        )
        self.assertEqual(
            pt_with_test.get_node("task_2").verification_cmd,
            "pytest -q tests/test_session_interface.py auth_test.py",
        )

        pt_no_test = build_task_graph_for_prompt(
            "1. Update src/flask/app.py\n2. Update src/flask/cli.py\n",
            ws,
        )
        self.assertEqual(pt_no_test.get_node("task_3").verification_cmd, "pytest -q")

    def test_plan_md_folds_indented_sub_bullets_and_no_period_splitting(self):
        """Only top-level plan items spawn TaskNodes; indented sub-bullets fold and plain periods do not split."""
        ws = self._temp_dir
        (ws / "pyproject.toml").write_text("[tool.pytest.ini_options]\n", encoding="utf-8")

        plan_md = (
            "# Implementation Plan\n\n"
            "## Steps\n"
            "1. Fix `src/flask/sessions.py`\n"
            "   - Reverse `SECRET_KEY_FALLBACKS` before passing to serializer\n"
            "     - Keep active `app.secret_key` at the end\n"
            "   - [ ] Check `tests/test_session_interface.py`\n"
            "```markdown\n"
            "- Not a task inside code fence\n"
            "```\n"
            "2. Confirm `src/flask/app.py` stays intact\n"
            "   - Preserve existing config defaults\n"
            "2. Confirm `src/flask/app.py` stays intact\n"
            "   - Preserve existing config defaults\n"
        )
        graph = build_task_graph_for_prompt("Fix secret key rotation", ws, plan_text=plan_md)
        self.assertEqual(len(graph.nodes), 2)
        t1 = graph.get_node("task_1")
        self.assertEqual(t1.title, "Fix `src/flask/sessions.py`")
        self.assertIn("Reverse `SECRET_KEY_FALLBACKS`", t1.description)
        self.assertIn("Keep active `app.secret_key` at the end", t1.description)
        self.assertNotIn("Not a task inside code fence", t1.description)
        self.assertIn("src/flask/sessions.py", t1.target_files)
        self.assertIn("tests/test_session_interface.py", t1.target_files)
        self.assertEqual(t1.verification_cmd, "pytest -q tests/test_session_interface.py")

        t2 = graph.get_node("task_2")
        self.assertIn("Preserve existing config defaults", t2.description)
        self.assertEqual(t2.depends_on, ["task_1"])

        # Single top-level item with sub-bullets must NOT look complex
        single_item_plan = "1. Fix sessions.py\n   - Sub-step A\n   - Sub-step B\n"
        self.assertEqual(len(_extract_list_items(single_item_plan)), 1)
        self.assertFalse(is_complex_request("Fix sessions.py", single_item_plan))

        # Single-goal prompt with plain periods must stay 1 TaskNode (no duplicate nodes)
        prose_prompt = (
            "Fix a bug in Flask's SERVER_NAME parsing. "
            "Inspect src/flask/app.py and run pytest to verify no regressions."
        )
        prose_graph = build_task_graph_for_prompt(prose_prompt, ws)
        self.assertEqual(len(prose_graph.nodes), 1)
        self.assertEqual(prose_graph.get_node("task_1").description, prose_prompt)

    def test_pytest_task_verification_cmd_uses_workspace_venv_and_parser(self):
        """AgenticSDLC._run_verification_cmd supports pytest commands, workspace venvs, and pytest verdict parsing."""
        ws = self._temp_dir
        (ws / "pyproject.toml").write_text("[tool.pytest.ini_options]\n", encoding="utf-8")
        tests_dir = ws / "tests"
        tests_dir.mkdir()
        (ws / "math_mod.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
        (tests_dir / "test_math.py").write_text(
            "from math_mod import add\n\n"
            "def test_add():\n"
            "    assert add(2, 3) == 5\n",
            encoding="utf-8",
        )
        (tests_dir / "test_empty.py").write_text("X = 1\n", encoding="utf-8")

        harness = AgenticSDLC(ws, mode="execute")

        ok_pass, out_pass = harness._run_verification_cmd("pytest -q tests/test_math.py")
        self.assertTrue(ok_pass, out_pass)
        self.assertIn("1 passed", out_pass)

        ok_mod, out_mod = harness._run_verification_cmd("python -m pytest -q tests/test_math.py")
        self.assertTrue(ok_mod, out_mod)

        # Zero tests collected must fail verification
        ok_zero, _out_zero = harness._run_verification_cmd("pytest -q tests/test_empty.py")
        self.assertFalse(ok_zero)

        # Failing test must fail verification
        (ws / "math_mod.py").write_text("def add(a, b):\n    return a - b\n", encoding="utf-8")
        ok_fail, out_fail = harness._run_verification_cmd("pytest -q tests/test_math.py")
        self.assertFalse(ok_fail)
        self.assertIn("FAILED", out_fail)

        # Verify workspace .venv interpreter + VIRTUAL_ENV are preferred when pytest is available there
        venv_dir = ws / ".venv"
        venv_py = str(venv_dir / ("Scripts" if os.name == "nt" else "bin") / ("python.exe" if os.name == "nt" else "python"))
        captured = {}

        class FakeProc:
            returncode = 0
            stdout = "1 passed in 0.01s\n"
            stderr = ""

        def fake_subproc_run(cmd, **kwargs):
            captured["cmd"] = cmd
            captured["env"] = kwargs.get("env", {})
            return FakeProc()

        with patch("harness.loop.resolve_workspace_python", return_value=(venv_py, venv_dir)), patch(
            "harness.loop._resolve_pytest_python_and_env",
            side_effect=lambda py, env: (py, env),
        ), patch("harness.loop.subprocess.run", side_effect=fake_subproc_run):
            ok_venv, _ = harness._run_verification_cmd("pytest -q tests/test_math.py")

        self.assertTrue(ok_venv)
        self.assertEqual(captured["cmd"], [venv_py, "-m", "pytest", "-q", "tests/test_math.py"])
        self.assertEqual(captured["env"].get("VIRTUAL_ENV"), str(venv_dir))

    def test_auto_loop_plan_to_execute_blocks_premature_finish_turn(self):
        """In Auto Loop, plan -> execute (auto_no_approval) ignores premature finish_turn right after plan.md."""
        ws = self._temp_dir
        turns = [
            _mock_fn_response("write_artifact", {"name": "plan.md", "content": "# Plan\n1. Create calc.py.\n"}),
            # Premature finish right after plan.md must NOT end the run!
            _mock_fn_response("finish_turn", {"summary": "Plan drafted."}),
            # Harness nudges model into execution -> model creates calc.py then finishes cleanly
            _mock_fn_response("write_code", {"path": "calc.py", "content": "def inc(x):\n    return x + 1\n"}),
            _mock_fn_response("finish_turn", {"summary": "Implemented calc.py."}),
        ]
        tool_outputs = []
        events = []

        def capture(ev):
            events.append(ev)
            if ev.get("type") == "tool_result":
                tool_outputs.append((ev.get("tool"), ev.get("output", "")))

        with patch.dict("os.environ", {"GEMINI_API_KEY": "dummy-key"}), patch(
            "harness.loop.AgenticSDLC._call_gemini", new=lambda *a, **k: turns.pop(0)
        ):
            res = AgenticSDLC(ws, mode="auto", max_steps=10, use_planner=False).run(
                "Create calc.py", on_event=capture
            )

        self.assertTrue(res.success)
        self.assertEqual(res.status, "completed")
        self.assertEqual(res.mode_history, ["plan", "execute"])
        self.assertFalse(res.plan_approved)
        self.assertEqual(res.execution_authorization, "no_approval")
        self.assertTrue((ws / "calc.py").is_file())
        self.assertEqual(res.summary, "Implemented calc.py.")
        self.assertTrue(
            any("auto_no_approval" in out for tool, out in tool_outputs if tool == "finish_turn"),
            f"Expected deferred finish_turn message in {tool_outputs}",
        )

        # Plain-text pause right after write_artifact('plan.md') also continues into execution
        ws2 = ws / "text_pause_case"
        ws2.mkdir()
        turns2 = [
            _mock_fn_response("write_artifact", {"name": "plan.md", "content": "# Plan\n1. Create mod.py.\n"}),
            _mock_text_response("I wrote the plan."),
            _mock_fn_response("write_code", {"path": "mod.py", "content": "VAL = 1\n"}),
            _mock_fn_response("finish_turn", {"summary": "Done mod.py."}),
        ]
        with patch.dict("os.environ", {"GEMINI_API_KEY": "dummy-key"}), patch(
            "harness.loop.AgenticSDLC._call_gemini", new=lambda *a, **k: turns2.pop(0)
        ):
            res2 = AgenticSDLC(ws2, mode="auto", max_steps=10, use_planner=False).run("Create mod.py")

        self.assertTrue(res2.success)
        self.assertTrue((ws2 / "mod.py").is_file())
        self.assertEqual(res2.summary, "Done mod.py.")

    def test_per_node_step_budget_and_wrap_up_nudge(self):
        """TaskGraph nodes receive bounded per-node step budgets and a wrap-up nudge at 2 steps left."""
        ws = self._temp_dir

        def _make_graph(count: int) -> TaskGraph:
            nodes = []
            prev = None
            for i in range(1, count + 1):
                nid = f"task_{i}"
                nodes.append(
                    TaskNode(
                        id=nid,
                        title=f"Implement mod_{i}.py",
                        target_files=[f"mod_{i}.py"],
                        depends_on=[prev] if prev else [],
                    )
                )
                prev = nid
            return TaskGraph(workspace_dir=ws, nodes=nodes, goal="Budget test")

        # 3-node graph with max_steps=50 -> capped at 16 for nodes 1 and 2, remaining 46 for last node
        seen_budgets_3 = []
        harness_3 = AgenticSDLC(ws, mode="execute", max_steps=50)

        def fake_react_3(*args, max_steps_budget, **kwargs):
            seen_budgets_3.append(max_steps_budget)
            return 2, 10, "ok", False

        with patch.object(harness_3, "_run_react_turns", side_effect=fake_react_3), patch.object(
            harness_3, "_checkpoint_task", return_value="abc123"
        ):
            steps_used, _tok, _sum, status, _err = harness_3._execute_task_graph(
                _make_graph(3), None, "sys", {}, []
            )
        self.assertEqual(status, "completed")
        self.assertEqual(steps_used, 6)
        self.assertEqual(seen_budgets_3, [16, 16, 46])

        # 10-node graph with max_steps=50 -> node 1 gets min(50, 16, max(6, 50 // 10 + 4)) = 9
        seen_budgets_10 = []
        harness_10 = AgenticSDLC(ws, mode="execute", max_steps=50)

        def fake_react_10(*args, max_steps_budget, **kwargs):
            seen_budgets_10.append(max_steps_budget)
            return 1, 5, "ok", False

        with patch.object(harness_10, "_run_react_turns", side_effect=fake_react_10), patch.object(
            harness_10, "_checkpoint_task", return_value="def456"
        ):
            harness_10._execute_task_graph(_make_graph(10), None, "sys", {}, [])
        self.assertEqual(seen_budgets_10[0], 9)
        self.assertEqual(len(seen_budgets_10), 10)
        self.assertEqual(seen_budgets_10[-1], 41)

        # Wrap-up nudge injected exactly once when step == max_steps_budget - 1
        (ws / "item.py").write_text("X = 1\n", encoding="utf-8")
        harness_nudge = AgenticSDLC(ws, mode="execute", max_steps=10)
        tool_map = harness_nudge._make_tools()
        nudge_counts = []
        turns = [
            _mock_fn_response("read_file", {"path": "item.py"}),
            _mock_fn_response("list_files", {}),
            _mock_fn_response("grep_search", {"pattern": "X"}),
            _mock_fn_response("finish_turn", {"summary": "Wrapped up."}),
        ]

        def fake_call_gemini(client, system_prompt, contents, tool_decls):
            count = sum(
                1
                for msg in contents
                for part in (getattr(msg, "parts", None) or [])
                if "[STEP BUDGET]" in str(getattr(part, "text", "") or "")
            )
            nudge_counts.append(count)
            return turns.pop(0)

        from google.genai import types as genai_types

        with patch.object(harness_nudge, "_call_gemini", side_effect=fake_call_gemini):
            steps, _tok, summary, cancelled = harness_nudge._run_react_turns(
                None,
                "sys",
                [genai_types.Content(role="user", parts=[genai_types.Part.from_text(text="Work")])],
                tool_map,
                [],
                max_steps_budget=4,
            )
        self.assertFalse(cancelled)
        self.assertEqual(steps, 4)
        self.assertEqual(summary, "Wrapped up.")
        self.assertEqual(nudge_counts, [0, 0, 1, 1])

    def test_redundant_run_tests_and_read_file_guards(self):
        """Identical run_tests and read_file calls without edits are short-circuited; edits re-enable them."""
        ws = self._temp_dir
        (ws / "app.py").write_text("VALUE = 1\nLINE2 = 2\n", encoding="utf-8")
        (ws / "test_app.py").write_text("import unittest\n", encoding="utf-8")

        runner_calls = []

        def fake_run_tests(ws_root, targets=None, full=False, timeout_sec=60):
            runner_calls.append((list(targets or []), bool(full)))
            return {
                "ok": True,
                "runner": "unittest",
                "passed": 1,
                "failed": 0,
                "errors": 0,
                "skipped": 0,
                "exit_code": 0,
                "targets": list(targets or []),
                "summary": "OK",
                "failure_output": "",
                "output": "Ran 1 test in 0.001s\n\nOK",
            }

        tool_outputs = []
        turns = [
            _mock_fn_response("read_file", {"path": "app.py"}),
            _mock_fn_response("read_file", {"path": "app.py"}),
            _mock_fn_response("read_file", {"path": "app.py", "start_line": 1, "end_line": 1}),
            _mock_fn_response("run_tests", {"targets": ["test_app.py"], "full": False}),
            _mock_fn_response("run_tests", {"targets": ["test_app.py"], "full": False}),
            _mock_fn_response("edit_file", {"path": "app.py", "old_str": "VALUE = 1", "new_str": "VALUE = 2"}),
            _mock_fn_response("read_file", {"path": "app.py"}),
            _mock_fn_response("run_tests", {"targets": ["test_app.py"], "full": False}),
            _mock_fn_response("finish_turn", {"summary": "Verified edits."}),
        ]

        def capture(ev):
            if ev.get("type") == "tool_result":
                tool_outputs.append((ev.get("tool"), ev.get("output", "")))

        with patch.dict("os.environ", {"GEMINI_API_KEY": "dummy-key"}), patch(
            "harness.loop.run_workspace_tests", side_effect=fake_run_tests
        ), patch("harness.loop.AgenticSDLC._call_gemini", new=lambda *a, **k: turns.pop(0)):
            res = AgenticSDLC(ws, mode="execute", max_steps=15, use_planner=False).run(
                "Update VALUE", on_event=capture
            )

        self.assertTrue(res.success)
        self.assertEqual(len(runner_calls), 2)
        read_outs = [out for tool, out in tool_outputs if tool == "read_file"]
        self.assertIn("VALUE = 1", read_outs[0])
        self.assertIn("Already read 'app.py'", read_outs[1])
        self.assertIn("1: VALUE = 1", read_outs[2])
        self.assertIn("VALUE = 2", read_outs[3])
        test_outs = [out for tool, out in tool_outputs if tool == "run_tests"]
        self.assertIn("OK", test_outs[0])
        self.assertIn("no code changes since", test_outs[1])
        self.assertIn("OK", test_outs[2])

        # Repeated identical failing run_tests skips subprocess on 2nd call yet still transitions execute -> plan
        fail_calls = []

        def fake_fail_tests(ws_root, targets=None, full=False, timeout_sec=60):
            fail_calls.append((list(targets or []), bool(full)))
            return {
                "ok": False,
                "runner": "unittest",
                "passed": 0,
                "failed": 1,
                "errors": 0,
                "skipped": 0,
                "exit_code": 1,
                "targets": list(targets or []),
                "summary": "FAILED (failures=1)",
                "failure_output": "FAIL: test_app",
                "output": "FAILED (failures=1)",
            }

        fail_outputs = []
        fail_turns = [
            _mock_fn_response("run_tests", {"targets": ["test_app.py"], "full": False}),
            _mock_fn_response("run_tests", {"targets": ["test_app.py"], "full": False}),
            _mock_fn_response("finish_turn", {"summary": "Escalated."}),
        ]

        def capture_fail(ev):
            if ev.get("type") == "tool_result":
                fail_outputs.append((ev.get("tool"), ev.get("output", "")))

        with patch.dict("os.environ", {"GEMINI_API_KEY": "dummy-key"}), patch(
            "harness.loop.run_workspace_tests", side_effect=fake_fail_tests
        ), patch("harness.loop.AgenticSDLC._call_gemini", new=lambda *a, **k: fail_turns.pop(0)):
            fail_res = AgenticSDLC(ws, mode="execute", max_steps=10, use_planner=False).run(
                "Check failures", on_event=capture_fail
            )

        self.assertEqual(len(fail_calls), 1)
        self.assertEqual(fail_res.mode_history, ["execute", "plan"])
        self.assertIn("no code changes since", fail_outputs[1][1])

    def test_auto_loop_awaiting_auto_execution_persists_across_run_tests(self):
        """run_tests must not clear _awaiting_auto_execution after plan -> execute (auto_no_approval)."""
        ws = self._temp_dir
        (ws / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
        (ws / "test_app.py").write_text("import unittest\n", encoding="utf-8")

        def fake_run_tests(ws_root, targets=None, full=False, timeout_sec=60):
            return {
                "ok": True,
                "runner": "unittest",
                "passed": 1,
                "failed": 0,
                "errors": 0,
                "skipped": 0,
                "exit_code": 0,
                "targets": list(targets or []),
                "summary": "OK",
                "failure_output": "",
                "output": "OK",
            }

        tool_outputs = []
        turns = [
            _mock_fn_response("write_artifact", {"name": "plan.md", "content": "# Plan\n1. Update app.py.\n"}),
            _mock_fn_response("run_tests", {"targets": ["test_app.py"], "full": False}),
            _mock_fn_response("finish_turn", {"summary": "Stopping after tests only."}),
            _mock_fn_response("edit_file", {"path": "app.py", "old_str": "VALUE = 1", "new_str": "VALUE = 2"}),
            _mock_fn_response("finish_turn", {"summary": "Edited app.py and finished."}),
        ]

        def capture(ev):
            if ev.get("type") == "tool_result":
                tool_outputs.append((ev.get("tool"), ev.get("output", "")))

        with patch.dict("os.environ", {"GEMINI_API_KEY": "dummy-key"}), patch(
            "harness.loop.run_workspace_tests", side_effect=fake_run_tests
        ), patch("harness.loop.AgenticSDLC._call_gemini", new=lambda *a, **k: turns.pop(0)):
            res = AgenticSDLC(ws, mode="auto", max_steps=10, use_planner=False).run(
                "Update app.py", on_event=capture
            )

        self.assertTrue(res.success)
        self.assertEqual(res.mode_history, ["plan", "execute"])
        self.assertIn("VALUE = 2", (ws / "app.py").read_text(encoding="utf-8"))
        self.assertEqual(res.summary, "Edited app.py and finished.")
        finish_outs = [out for tool, out in tool_outputs if tool == "finish_turn"]
        self.assertIn("auto_no_approval", finish_outs[0])
        self.assertIn("Turn finished", finish_outs[1])

    def test_plan_md_folds_boilerplate_phases_and_caps_graph_size(self):
        """Boilerplate inspect/review/verify phases fold into concrete tasks; explicit test creation and cap apply."""
        ws = self._temp_dir
        (ws / "pyproject.toml").write_text("[tool.pytest.ini_options]\n", encoding="utf-8")

        plan_with_test_creation = (
            "# Plan\n"
            "1. **Phase 1: Inspect Code & Tests**\n"
            "2. Fix `src/app.py`\n"
            "   - Handle bracketed IPv6 host\n"
            "3. Write unit tests in `tests/test_app.py`\n"
            "4. Verify with Tests\n"
            "   - Run `tests/test_app.py`\n"
            "5. Final Review\n"
        )
        g1 = build_task_graph_for_prompt("Fix IPv6 parsing", ws, plan_text=plan_with_test_creation)
        self.assertEqual(len(g1.nodes), 2)
        self.assertEqual(g1.get_node("task_1").title, "Fix `src/app.py`")
        self.assertIn("Inspect Code & Tests", g1.get_node("task_1").description)
        self.assertEqual(g1.get_node("task_2").title, "Write unit tests in `tests/test_app.py`")
        self.assertIn("Verify with Tests", g1.get_node("task_2").description)
        self.assertIn("Final Review", g1.get_node("task_2").description)
        self.assertEqual(g1.get_node("task_2").verification_cmd, "pytest -q tests/test_app.py")

        single_concrete = (
            "1. Inspect Code & Tests\n"
            "2. Fix `app.py`\n"
            "3. Verify with Tests\n"
            "   - Run `tests/test_app.py`\n"
            "4. Final Review\n"
        )
        g2 = build_task_graph_for_prompt("Fix app", ws, plan_text=single_concrete)
        self.assertEqual(len(g2.nodes), 1)
        self.assertEqual(g2.get_node("task_1").title, "Fix `app.py`")
        self.assertEqual(g2.get_node("task_1").verification_cmd, "pytest -q tests/test_app.py")
        self.assertIn("Inspect Code & Tests", g2.get_node("task_1").description)
        self.assertIn("Verify with Tests", g2.get_node("task_1").description)
        self.assertIn("Final Review", g2.get_node("task_1").description)

        # Oversized plan with 9 concrete items is capped at MAX_PLAN_TASK_NODES (6)
        from harness.planner import MAX_PLAN_TASK_NODES

        huge_plan = "\n".join(f"{i}. Implement `mod_{i}.py`" for i in range(1, 10))
        g3 = build_task_graph_for_prompt("Build 9 modules", ws, plan_text=huge_plan)
        self.assertEqual(len(g3.nodes), MAX_PLAN_TASK_NODES)
        self.assertIn("mod_9.py", g3.get_node(f"task_{MAX_PLAN_TASK_NODES}").target_files)
        self.assertEqual(g3.get_node(f"task_{MAX_PLAN_TASK_NODES}").verification_cmd, "pytest -q")

        # All-boilerplate plan stays intact rather than dropping every node (auto-adds final verification node)
        meta_only = "1. Inspect Code & Tests\n2. Final Review\n"
        g4 = build_task_graph_for_prompt("Review repo", ws, plan_text=meta_only)
        self.assertEqual(
            [n.title for n in g4.nodes[:2]],
            ["Inspect Code & Tests", "Final Review"],
        )
        self.assertEqual(len(g4.nodes), 3)


if __name__ == "__main__":
    unittest.main()
