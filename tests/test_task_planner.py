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
from harness.planner import TASK_GRAPH_REL_PATH, TaskGraph, TaskNode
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


if __name__ == "__main__":
    unittest.main()
