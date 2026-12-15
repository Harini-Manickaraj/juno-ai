"""Offline unit tests for the Stage 2 non-linear AI-Native SDLC harness and API routes."""

from __future__ import annotations

import os
import time
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

from harness.artifacts import inspect_workspace_snapshot
from harness.hooks import (
    HookContext,
    PlanModeGuardHook,
    PostEditKnowledgeGraphHook,
    TestIntegrityLockHook,
    snapshot_workspace_test_hashes,
)
from harness.loop import AgenticSDLC
from tests._helpers import IsolatedWorkspaceTestCase, _mock_fn_response
import web_server


class TestAgenticHarness(IsolatedWorkspaceTestCase):
    """Tests for WorkspaceSnapshot, deterministic hooks, AgenticSDLC loop, and /api/agentic/* routes."""

    def test_workspace_snapshot_artifacts_staleness_and_uncovered_reqs(self):
        (self._temp_dir / "intent.md").write_text("# Intent\n- REQ-1: Add numbers\n- REQ-2: Subtract\n", encoding="utf-8")
        (self._temp_dir / "spec.md").write_text("# Spec\nDefine add and sub.\n", encoding="utf-8")
        (self._temp_dir / "plan.md").write_text("# Plan\n1. Implement math.\n", encoding="utf-8")
        (self._temp_dir / "REVIEW.md").write_text("# Review\nAPPROVE\n", encoding="utf-8")

        # Make calc.py newer than REVIEW.md so REVIEW.md is marked stale
        review_path = self._temp_dir / "REVIEW.md"
        old_time = time.time() - 60
        os.utime(review_path, (old_time, old_time))

        (self._temp_dir / "calc.py").write_text(
            'def add(a, b):\n    """Implements REQ-1."""\n    return a + b\n',
            encoding="utf-8",
        )
        (self._temp_dir / "test_calc.py").write_text(
            "import unittest\nfrom calc import add\n"
            "class T(unittest.TestCase):\n"
            '    def test_req_1_add(self):\n        """REQ-1"""\n        self.assertEqual(add(1, 2), 3)\n',
            encoding="utf-8",
        )

        snap = inspect_workspace_snapshot(self._temp_dir)
        self.assertTrue(snap.artifacts["intent.md"].exists)
        self.assertTrue(snap.artifacts["spec.md"].exists)
        self.assertTrue(snap.artifacts["plan.md"].exists)
        self.assertTrue(snap.artifacts["REVIEW.md"].exists)
        self.assertFalse(snap.plan_approved)
        self.assertIn("REVIEW.md", snap.stale_artifacts)
        self.assertEqual(snap.uncovered_requirements, ["REQ-2"])
        self.assertIn("Workspace Snapshot", snap.to_prompt_summary())

    def test_plan_mode_guard_blocks_source_writes_until_approved(self):
        hook = PlanModeGuardHook()

        # In plan mode, source code mutations and REVIEW.md are blocked
        blocked_code = hook.before_tool(
            HookContext(
                tool_name="write_code",
                args={"path": "calc.py", "content": "x = 1"},
                mode="plan",
                workspace_dir=self._temp_dir,
            )
        )
        self.assertFalse(blocked_code.allowed)
        self.assertIn("PLAN MODE", blocked_code.reason)

        blocked_review = hook.before_tool(
            HookContext(
                tool_name="write_artifact",
                args={"name": "REVIEW.md", "content": "ok"},
                mode="plan",
                workspace_dir=self._temp_dir,
            )
        )
        self.assertFalse(blocked_review.allowed)

        # Writing plan.md, intent.md, spec.md and read-only calls are allowed
        for allowed_art in ("plan.md", "intent.md", "spec.md"):
            dec = hook.before_tool(
                HookContext(
                    tool_name="write_artifact",
                    args={"name": allowed_art, "content": "# doc"},
                    mode="plan",
                    workspace_dir=self._temp_dir,
                )
            )
            self.assertTrue(dec.allowed, f"Expected {allowed_art} to be allowed in plan mode")

        # In execute mode, write_code is allowed
        exec_dec = hook.before_tool(
            HookContext(
                tool_name="write_code",
                args={"path": "calc.py", "content": "x = 1"},
                mode="execute",
                workspace_dir=self._temp_dir,
            )
        )
        self.assertTrue(exec_dec.allowed)

    def test_test_integrity_lock_and_post_edit_kg_hook(self):
        (self._temp_dir / "calc.py").write_text("def add(a, b):\n    return a - b\n", encoding="utf-8")
        (self._temp_dir / "test_calc.py").write_text(
            "import unittest\nfrom calc import add\n"
            "class T(unittest.TestCase):\n"
            "    def test_add(self): self.assertEqual(add(2, 3), 5)\n",
            encoding="utf-8",
        )
        (self._temp_dir / "tests").mkdir(exist_ok=True)
        (self._temp_dir / "tests" / "test_sub.py").write_text(
            "import unittest\nclass TS(unittest.TestCase):\n    def test_ok(self): self.assertTrue(True)\n",
            encoding="utf-8",
        )
        hashes = snapshot_workspace_test_hashes(self._temp_dir)

        lock_hook = TestIntegrityLockHook()
        for locked_test in ("test_calc.py", "tests/test_sub.py"):
            ctx = HookContext(
                tool_name="write_code",
                args={"path": locked_test, "content": "# tampered"},
                mode="execute",
                workspace_dir=self._temp_dir,
                repair_mode=True,
                pre_test_hashes=hashes,
            )
            dec = lock_hook.before_tool(ctx)
            self.assertFalse(dec.allowed)
            self.assertIn("TEST-INTEGRITY LOCK", dec.reason)

        # Fixing implementation calc.py is allowed and post hook refreshes KG + impacted_tests
        impl_ctx = HookContext(
            tool_name="write_code",
            args={"path": "calc.py", "content": "def add(a, b):\n    return a + b\n"},
            mode="execute",
            workspace_dir=self._temp_dir,
            repair_mode=True,
            pre_test_hashes=hashes,
        )
        self.assertTrue(lock_hook.before_tool(impl_ctx).allowed)
        (self._temp_dir / "calc.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
        self.assertTrue(lock_hook.after_tool(impl_ctx, "ok").allowed)

        kg_hook = PostEditKnowledgeGraphHook()
        post_dec = kg_hook.after_tool(impl_ctx, "Successfully wrote code file 'calc.py'.")
        self.assertTrue(post_dec.allowed)
        self.assertTrue(post_dec.metadata.get("knowledge_graph_refreshed"))
        self.assertEqual(post_dec.metadata.get("impacted_tests"), ["test_calc.py"])
        self.assertTrue((self._temp_dir / ".factory" / "knowledge_graph.json").is_file())

    def test_nonlinear_jump_from_existing_approved_spec_and_plan_to_execute(self):
        # Pre-seed spec.md and approved plan.md -> AgenticSDLC(mode='auto') jumps straight to execute!
        (self._temp_dir / "spec.md").write_text("# Spec\nImplement mul(a, b).\n", encoding="utf-8")
        (self._temp_dir / "plan.md").write_text("# Plan\nStatus: APPROVED\n1. Write mul.py and test_mul.py\n", encoding="utf-8")

        turns = [
            _mock_fn_response("write_code", {"path": "mul.py", "content": "def mul(a, b):\n    return a * b\n"}),
            _mock_fn_response(
                "write_code",
                {
                    "path": "test_mul.py",
                    "content": (
                        "import unittest\nfrom mul import mul\n"
                        "class TestMul(unittest.TestCase):\n"
                        "    def test_mul(self): self.assertEqual(mul(3, 4), 12)\n"
                    ),
                },
            ),
            _mock_fn_response("run_tests", {"targets": ["test_mul.py"], "full": False}),
            _mock_fn_response("finish_turn", {"summary": "Implemented and verified mul.py."}),
        ]
        idx = {"i": 0}

        def fake_call_gemini(self, client, system_prompt, contents, tool_decls):
            resp = turns[idx["i"]]
            idx["i"] += 1
            return resp

        with patch.dict("os.environ", {"GEMINI_API_KEY": "dummy-key"}), patch(
            "harness.loop.AgenticSDLC._call_gemini", new=fake_call_gemini
        ):
            harness = AgenticSDLC(self._temp_dir, mode="auto")
            res = harness.run("Build mul.py")

        self.assertTrue(res.success)
        self.assertEqual(res.status, "completed")
        self.assertEqual(res.mode_history, ["execute"])
        self.assertTrue((self._temp_dir / "mul.py").is_file())
        self.assertTrue((self._temp_dir / "test_mul.py").is_file())
        # Did not recreate intent.md since it jumped directly to execute
        self.assertFalse((self._temp_dir / "intent.md").exists())

    def test_nonlinear_reenter_plan_mode_and_test_lock_on_failures(self):
        (self._temp_dir / "spec.md").write_text("# Spec\nImplement sub(a, b).\n", encoding="utf-8")
        (self._temp_dir / "plan.md").write_text("# Plan\nStatus: APPROVED\n1. Implement sub.\n", encoding="utf-8")
        (self._temp_dir / "sub.py").write_text("def sub(a, b):\n    return a + b  # bug\n", encoding="utf-8")
        (self._temp_dir / "test_sub.py").write_text(
            "import unittest\nfrom sub import sub\n"
            "class TestSub(unittest.TestCase):\n"
            "    def test_sub(self): self.assertEqual(sub(5, 2), 3)\n",
            encoding="utf-8",
        )

        observed_tool_outputs = []
        turns = [
            # 1st test run fails -> arms repair_mode & TestIntegrityLockHook
            _mock_fn_response("run_tests", {"targets": ["test_sub.py"], "full": False}),
            # Agent attempts to tamper with test_sub.py -> blocked by TestIntegrityLockHook
            _mock_fn_response("write_code", {"path": "test_sub.py", "content": "# weakened"}),
            # 2nd failed test run -> transitions non-linearly back to "plan" mode!
            _mock_fn_response("run_tests", {"targets": ["test_sub.py"], "full": False}),
            # In plan mode, write_code is blocked until plan.md is updated
            _mock_fn_response("write_code", {"path": "sub.py", "content": "def sub(a, b):\n    return a - b\n"}),
            # Re-plan via write_artifact("plan.md", ...) -> transitions back to execute
            _mock_fn_response("write_artifact", {"name": "plan.md", "content": "# Revised Plan\nFix subtraction.\n"}),
            # Now fix sub.py and verify
            _mock_fn_response("write_code", {"path": "sub.py", "content": "def sub(a, b):\n    return a - b\n"}),
            _mock_fn_response("run_tests", {"targets": ["test_sub.py"], "full": False}),
            _mock_fn_response("finish_turn", {"summary": "Fixed after re-planning."}),
        ]
        idx = {"i": 0}

        def fake_call_gemini(self, client, system_prompt, contents, tool_decls):
            resp = turns[idx["i"]]
            idx["i"] += 1
            return resp

        def capture(ev):
            if ev.get("type") == "tool_result":
                observed_tool_outputs.append((ev.get("tool"), ev.get("output", "")))

        with patch.dict("os.environ", {"GEMINI_API_KEY": "dummy-key"}), patch(
            "harness.loop.AgenticSDLC._call_gemini", new=fake_call_gemini
        ):
            harness = AgenticSDLC(self._temp_dir, mode="auto", max_steps=12)
            res = harness.run("Fix sub.py", on_event=capture)

        self.assertTrue(res.success)
        self.assertEqual(res.mode_history, ["execute", "plan", "execute"])
        self.assertTrue(
            any("TEST-INTEGRITY LOCK" in out for tool, out in observed_tool_outputs if tool == "write_code")
        )
        self.assertTrue(
            any("PLAN MODE" in out for tool, out in observed_tool_outputs if tool == "write_code")
        )
        # Original test_sub.py remained intact
        self.assertIn("self.assertEqual(sub(5, 2), 3)", (self._temp_dir / "test_sub.py").read_text(encoding="utf-8"))

    def test_api_agentic_plan_only_then_approve_plan_to_completion(self):
        client = TestClient(web_server.app)
        headers = self._auth_headers()

        # Plan-only phase responses, then execution phase responses after approve-plan
        scripted = [
            # Phase 1 (plan_only): agent attempts blocked source write, writes plan.md, finishes
            _mock_fn_response("write_code", {"path": "app.py", "content": "x = 1"}),
            _mock_fn_response("write_artifact", {"name": "intent.md", "content": "# Intent\n- REQ-1: Greet user.\n"}),
            _mock_fn_response("write_artifact", {"name": "plan.md", "content": "# Plan\n1. Create app.py and test_app.py.\n"}),
            _mock_fn_response("finish_turn", {"summary": "Plan drafted for review."}),
            # Phase 2 (after approve-plan): writes code & tests, runs tests, writes REVIEW.md, finishes
            _mock_fn_response("write_code", {"path": "app.py", "content": "def greet(name):\n    return f'Hello, {name}'\n"}),
            _mock_fn_response(
                "write_code",
                {
                    "path": "test_app.py",
                    "content": (
                        "import unittest\nfrom app import greet\n"
                        "class T(unittest.TestCase):\n"
                        "    def test_greet(self): self.assertEqual(greet('Juno'), 'Hello, Juno')\n"
                    ),
                },
            ),
            _mock_fn_response("run_tests", {"targets": ["test_app.py"], "full": False}),
            _mock_fn_response("write_artifact", {"name": "REVIEW.md", "content": "# Review\nAPPROVE\n"}),
            _mock_fn_response("finish_turn", {"summary": "Build verified and approved."}),
        ]
        idx = {"i": 0}

        def fake_call_gemini(self, client_arg, system_prompt, contents, tool_decls):
            resp = scripted[idx["i"]]
            idx["i"] += 1
            return resp

        with patch.dict("os.environ", {"GEMINI_API_KEY": "dummy-key"}), patch(
            "harness.loop.AgenticSDLC._call_gemini", new=fake_call_gemini
        ):
            plan_res = client.post(
                "/api/agentic/run",
                headers=headers,
                json={"prompt": "Build a greeting module", "mode": "plan_only", "max_steps": 10},
            )
            self.assertEqual(plan_res.status_code, 200)
            plan_body = plan_res.json()
            self.assertTrue(plan_body["ok"])
            self.assertEqual(plan_body["status"], "awaiting_plan_approval")
            self.assertFalse(plan_body["plan_approved"])
            # app.py was blocked by PlanModeGuardHook during plan_only!
            self.assertFalse((self._temp_dir / "app.py").exists())
            self.assertTrue((self._temp_dir / "plan.md").is_file())

            # Inspect GET /api/agentic/state before approval
            state_res = client.get("/api/agentic/state")
            self.assertEqual(state_res.status_code, 200)
            self.assertTrue(state_res.json()["artifacts"]["plan.md"]["exists"])
            self.assertFalse(state_res.json()["plan_approved"])

            # Approve plan -> resumes execution to completion
            approve_res = client.post("/api/agentic/approve-plan", headers=headers, json={})
            self.assertEqual(approve_res.status_code, 200)
            app_body = approve_res.json()
            self.assertTrue(app_body["ok"])
            self.assertTrue(app_body["plan_approved"])
            self.assertTrue(app_body["resumed"])
            self.assertEqual(app_body["status"], "completed")
            self.assertTrue((self._temp_dir / "app.py").is_file())
            self.assertTrue((self._temp_dir / "test_app.py").is_file())
            self.assertTrue((self._temp_dir / "REVIEW.md").is_file())

        # Demo mode: GET /api/agentic/state allowed (200), POST routes blocked (403)
        with patch.dict(
            "os.environ",
            {"JUNO_DEMO_MODE": "1", "JUNO_APP_PASSWORD": "strong-app-password-99"},
        ):
            self.assertEqual(client.get("/api/agentic/state").status_code, 200)
            self.assertEqual(
                client.post(
                    "/api/agentic/run",
                    headers=headers,
                    json={"prompt": "x", "mode": "auto"},
                ).status_code,
                403,
            )
            self.assertEqual(
                client.post("/api/agentic/approve-plan", headers=headers, json={}).status_code,
                403,
            )


if __name__ == "__main__":
    unittest.main()
