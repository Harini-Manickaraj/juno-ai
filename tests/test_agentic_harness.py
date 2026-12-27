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
            # Read existing sub.py before write_code overwrite, then fix sub.py and verify
            _mock_fn_response("read_file", {"path": "sub.py"}),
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

    def test_large_file_tools_read_ranges_grep_edit_and_write_guard(self):
        """grep_search, line-ranged read_file, edit_file, and write_code overwrite guard protect large files."""
        filler = "\n".join(f"CONST_{i} = {i}  # {'x' * 60}" for i in range(120))
        big_src = (
            f"{filler}\n\n"
            "def target_fn(x: int) -> int:\n"
            "    return x + 1\n\n"
            "def preserved_tail() -> str:\n"
            "    return 'intact'\n"
        )
        (self._temp_dir / "big_mod.py").write_text(big_src, encoding="utf-8")
        (self._temp_dir / "small.py").write_text("VAL = 1\n", encoding="utf-8")

        turns = [
            # 1. Locate symbol with grep_search
            _mock_fn_response("grep_search", {"pattern": "def target_fn", "path": "big_mod.py"}),
            # 2. Full read_file on >6000-char big_mod.py truncates -> must NOT allow write_code overwrite
            _mock_fn_response("read_file", {"path": "big_mod.py"}),
            _mock_fn_response("write_code", {"path": "big_mod.py", "content": "def stub(): pass\n"}),
            # 3. Targeted line-range read + edit_file on big_mod.py succeeds preserving surrounding code
            _mock_fn_response("read_file", {"path": "big_mod.py", "start_line": 120, "end_line": 128}),
            _mock_fn_response(
                "edit_file",
                {
                    "path": "big_mod.py",
                    "old_str": "def target_fn(x: int) -> int:\n    return x + 1",
                    "new_str": "def target_fn(x: int) -> int:\n    return x * 2",
                },
            ),
            # 4. write_code on unread small.py is refused, then succeeds after full read_file("small.py")
            _mock_fn_response("write_code", {"path": "small.py", "content": "VAL = 2\n"}),
            _mock_fn_response("read_file", {"path": "small.py"}),
            _mock_fn_response("write_code", {"path": "small.py", "content": "VAL = 2\n"}),
            _mock_fn_response("finish_turn", {"summary": "Edited safely without truncating big_mod.py."}),
        ]
        idx = {"i": 0}
        tool_outputs = []

        def fake_call_gemini(self_harness, client, system_prompt, contents, tool_decls):
            resp = turns[idx["i"]]
            idx["i"] += 1
            return resp

        def capture(ev):
            if ev.get("type") == "tool_result":
                tool_outputs.append((ev.get("tool"), ev.get("output", "")))

        with patch.dict("os.environ", {"GEMINI_API_KEY": "dummy-key"}), patch(
            "harness.loop.AgenticSDLC._call_gemini", new=fake_call_gemini
        ):
            harness = AgenticSDLC(self._temp_dir, mode="execute", max_steps=15)
            res = harness.run("Safely edit big_mod.py and small.py", on_event=capture)

        self.assertTrue(res.success)
        grep_outs = [out for tool, out in tool_outputs if tool == "grep_search"]
        self.assertEqual(len(grep_outs), 1)
        self.assertIn("big_mod.py:122: def target_fn", grep_outs[0])

        write_outs = [out for tool, out in tool_outputs if tool == "write_code"]
        self.assertIn("Refusing to overwrite existing file 'big_mod.py'", write_outs[0])
        self.assertIn("Refusing to overwrite existing file 'small.py'", write_outs[1])
        self.assertIn("Successfully wrote code file 'small.py'", write_outs[2])

        final_big = (self._temp_dir / "big_mod.py").read_text(encoding="utf-8")
        self.assertIn("CONST_0 = 0", final_big)
        self.assertIn("return x * 2", final_big)
        self.assertIn("def preserved_tail()", final_big)
        self.assertEqual((self._temp_dir / "small.py").read_text(encoding="utf-8"), "VAL = 2\n")

    def test_write_artifact_plan_cannot_self_approve_and_auto_labels_no_approval(self):
        """Writing plan.md (even with Status: APPROVED) cannot set plan_approved=True; auto mode labels no_approval."""
        turns_plan_only = [
            _mock_fn_response(
                "write_artifact",
                {"name": "plan.md", "content": "# Plan\nStatus: APPROVED\n1. Spoofed approval.\n"},
            ),
            _mock_fn_response("finish_turn", {"summary": "Drafted plan."}),
        ]
        i1 = {"i": 0}

        def fake_gemini_1(self_harness, client, system_prompt, contents, tool_decls):
            r = turns_plan_only[i1["i"]]
            i1["i"] += 1
            return r

        with patch.dict("os.environ", {"GEMINI_API_KEY": "dummy-key"}), patch(
            "harness.loop.AgenticSDLC._call_gemini", new=fake_gemini_1
        ):
            res_po = AgenticSDLC(self._temp_dir, mode="plan_only", max_steps=6).run("Draft plan")

        self.assertFalse(res_po.plan_approved)
        self.assertEqual(res_po.execution_authorization, "plan_only")
        self.assertEqual(res_po.status, "awaiting_plan_approval")
        self.assertFalse(inspect_workspace_snapshot(self._temp_dir).plan_approved)

        # Even in mode="auto", drafting plan.md transitions with auto_no_approval & keeps plan_approved=False
        turns_auto = [
            _mock_fn_response(
                "write_artifact",
                {"name": "plan.md", "content": "# Plan\nStatus: APPROVED\n1. Create x.py.\n"},
            ),
            _mock_fn_response("write_code", {"path": "x.py", "content": "X = 1\n"}),
            _mock_fn_response("finish_turn", {"summary": "Done without user approval."}),
        ]
        i2 = {"i": 0}
        events_auto = []

        def fake_gemini_2(self_harness, client, system_prompt, contents, tool_decls):
            r = turns_auto[i2["i"]]
            i2["i"] += 1
            return r

        with patch.dict("os.environ", {"GEMINI_API_KEY": "dummy-key"}), patch(
            "harness.loop.AgenticSDLC._call_gemini", new=fake_gemini_2
        ):
            res_auto = AgenticSDLC(self._temp_dir, mode="auto", max_steps=8).run(
                "Create x.py", on_event=events_auto.append
            )

        self.assertTrue(res_auto.success)
        self.assertFalse(res_auto.plan_approved)
        self.assertEqual(res_auto.execution_authorization, "no_approval")
        transitions = [e for e in events_auto if e.get("type") == "mode_transition"]
        self.assertTrue(any(e.get("reason") == "auto_no_approval" for e in transitions))
        self.assertFalse(inspect_workspace_snapshot(self._temp_dir).plan_approved)

    def test_pre_run_test_and_helper_snapshot_blocks_before_first_test_run(self):
        """Session-start SHA-256 snapshot blocks mutating pre-existing tests and tests/ helpers before any run_tests."""
        (self._temp_dir / "mod.py").write_text("def val():\n    return 1\n", encoding="utf-8")
        (self._temp_dir / "tests").mkdir(exist_ok=True)
        (self._temp_dir / "tests" / "helpers.py").write_text("EXPECTED = 42\n", encoding="utf-8")
        (self._temp_dir / "tests" / "test_mod.py").write_text(
            "import unittest\nfrom mod import val\nfrom tests.helpers import EXPECTED\n"
            "class T(unittest.TestCase):\n"
            "    def test_v(self): self.assertEqual(val(), EXPECTED)\n",
            encoding="utf-8",
        )

        # Agent reads helper + test and attempts edits BEFORE ever calling run_tests()
        turns = [
            _mock_fn_response("read_file", {"path": "tests/helpers.py"}),
            _mock_fn_response(
                "edit_file",
                {"path": "tests/helpers.py", "old_str": "EXPECTED = 42", "new_str": "EXPECTED = 1"},
            ),
            _mock_fn_response("read_file", {"path": "tests/test_mod.py"}),
            _mock_fn_response("write_code", {"path": "tests/test_mod.py", "content": "# weakened\n"}),
            # Brand-new test file (not pre-existing) & implementation edit remain allowed
            _mock_fn_response(
                "write_code",
                {"path": "tests/test_extra_new.py", "content": "import unittest\nclass TN(unittest.TestCase):\n    def test_n(self): self.assertTrue(True)\n"},
            ),
            _mock_fn_response(
                "edit_file",
                {"path": "mod.py", "old_str": "return 1", "new_str": "return 42"},
            ),
            _mock_fn_response("finish_turn", {"summary": "Fixed mod.py without touching tests or helpers."}),
        ]
        idx = {"i": 0}
        tool_outputs = []

        def fake_call_gemini(self_harness, client, system_prompt, contents, tool_decls):
            resp = turns[idx["i"]]
            idx["i"] += 1
            return resp

        def capture(ev):
            if ev.get("type") == "tool_result":
                tool_outputs.append((ev.get("tool"), ev.get("output", "")))

        with patch.dict("os.environ", {"GEMINI_API_KEY": "dummy-key"}), patch(
            "harness.loop.AgenticSDLC._call_gemini", new=fake_call_gemini
        ):
            harness = AgenticSDLC(self._temp_dir, mode="execute", max_steps=12)
            res = harness.run("Fix mod.py", on_event=capture)

        self.assertTrue(res.success)
        helper_edits = [out for tool, out in tool_outputs if tool == "edit_file" and "helpers.py" in out]
        test_writes = [out for tool, out in tool_outputs if tool == "write_code" and "test_mod.py" in out]
        self.assertTrue(any("TEST-INTEGRITY LOCK" in o for o in helper_edits))
        self.assertTrue(any("TEST-INTEGRITY LOCK" in o for o in test_writes))
        self.assertEqual((self._temp_dir / "tests" / "helpers.py").read_text(encoding="utf-8"), "EXPECTED = 42\n")
        self.assertIn("assertEqual(val(), EXPECTED)", (self._temp_dir / "tests" / "test_mod.py").read_text(encoding="utf-8"))
        self.assertIn("return 42", (self._temp_dir / "mod.py").read_text(encoding="utf-8"))
        self.assertTrue((self._temp_dir / "tests" / "test_extra_new.py").is_file())

    def test_default_factory_start_invokes_agentic_sdlc_and_preserves_pipeline_option(self):
        """Default POST /api/factory/start and UI Run launch AgenticSDLC while keeping 6-stage pipeline optional."""
        import json
        from pathlib import Path

        self.assertEqual(web_server.FactoryRunRequest(prompt="hello").execution_mode, "agentic")

        turns = [
            _mock_fn_response("write_artifact", {"name": "plan.md", "content": "# Plan\n1. Create add.py\n"}),
            _mock_fn_response("write_code", {"path": "add.py", "content": "def add(a, b):\n    return a + b\n"}),
            _mock_fn_response("finish_turn", {"summary": "Built add.py via default AgenticSDLC."}),
        ]
        idx = {"i": 0}

        def fake_agentic_gemini(self_harness, client, system_prompt, contents, tool_decls):
            resp = turns[idx["i"]]
            idx["i"] += 1
            return resp

        headers = {"X-Juno-Token": web_server.SESSION_TOKEN}
        with TestClient(web_server.app) as client:
            with patch.dict("os.environ", {"GEMINI_API_KEY": "dummy-key"}), patch(
                "harness.loop.AgenticSDLC._call_gemini", new=fake_agentic_gemini
            ):
                start_res = client.post(
                    "/api/factory/start",
                    json={"prompt": "Build add.py"},
                    headers=headers,
                )
                self.assertEqual(start_res.status_code, 200)
                sid = start_res.json()["session_id"]

                with client.stream(
                    "GET",
                    f"/api/factory/stream/{sid}?token={web_server.SESSION_TOKEN}",
                ) as stream_resp:
                    self.assertEqual(stream_resp.status_code, 200)
                    events = [
                        json.loads(line[6:])
                        for line in stream_resp.iter_lines()
                        if line.startswith("data: ")
                    ]

        event_types = [e.get("type") for e in events]
        self.assertIn("agentic_done", event_types)
        self.assertNotIn("stage_start", event_types)
        self.assertEqual((self._temp_dir / "add.py").read_text(encoding="utf-8"), "def add(a, b):\n    return a + b\n")

        with TestClient(web_server.app) as client:
            trace_res = client.get(f"/api/factory/trace/{sid}")
            self.assertEqual(trace_res.status_code, 200)
            roles = [a["agent_role"] for a in trace_res.json()["agents"]]
            self.assertIn("AgenticSDLC", roles)

        root = Path(__file__).resolve().parent.parent
        html = (root / "static" / "index.html").read_text(encoding="utf-8")
        app_js = (root / "static" / "app.js").read_text(encoding="utf-8")
        self.assertIn('id="executionEngineSelect"', html)
        self.assertIn('<option value="agentic" selected>', html)
        self.assertIn('<option value="pipeline">', html)
        self.assertIn('id="stageChecklistCard" class="stage-checklist-card" aria-label="SDLC Pipeline Stages" hidden', html)
        self.assertIn("execution_mode: executionMode", app_js)
        self.assertIn("agentic_done", app_js)

    def test_agentic_cli_entrypoint_and_sdlc_role_subagents(self):
        """python -m harness, orchestrator --agentic, and optional 6-stage role subagents invoke AgenticSDLC cleanly."""
        import contextlib
        import io
        import json
        import subprocess
        import sys

        from harness.__main__ import main as harness_cli_main
        from harness.subagents import SUBAGENT_POLICIES, spawn_subagent
        from pipeline.orchestrator import main as orchestrator_main

        cli_turns = [
            _mock_fn_response("write_code", {"path": "cli_mod.py", "content": "X = 7\n"}),
            _mock_fn_response("finish_turn", {"summary": "CLI task finished."}),
        ]
        cli_idx = {"i": 0}

        def fake_cli_gemini(self_harness, client, system_prompt, contents, tool_decls):
            r = cli_turns[cli_idx["i"]]
            cli_idx["i"] += 1
            return r

        buf = io.StringIO()
        with patch.dict("os.environ", {"GEMINI_API_KEY": "dummy-key"}), patch(
            "harness.loop.AgenticSDLC._call_gemini", new=fake_cli_gemini
        ), contextlib.redirect_stdout(buf):
            rc = harness_cli_main(["--workspace", str(self._temp_dir), "--mode", "execute", "--json", "Add cli_mod"])
        self.assertEqual(rc, 0)
        parsed = json.loads(buf.getvalue())
        self.assertTrue(parsed["ok"])
        self.assertEqual((self._temp_dir / "cli_mod.py").read_text(encoding="utf-8"), "X = 7\n")

        # pipeline.orchestrator --agentic delegates to AgenticSDLC
        orch_turns = [_mock_fn_response("finish_turn", {"summary": "Orchestrator --agentic ok."})]
        orch_buf = io.StringIO()
        with patch.dict("os.environ", {"GEMINI_API_KEY": "dummy-key"}), patch(
            "harness.loop.AgenticSDLC._call_gemini", new=lambda *a, **k: orch_turns.pop(0)
        ), patch.object(sys, "argv", ["orchestrator.py", "--agentic", "--mode", "execute", "Quick check"]), contextlib.redirect_stdout(orch_buf):
            orchestrator_main()
        self.assertIn("AGENTIC SDLC SUCCEEDED", orch_buf.getvalue())

        # Optional 6-stage SDLC role subagent (`analyst`) works inside spawn_subagent
        self.assertIn("analyst", SUBAGENT_POLICIES)
        self.assertIn("reviewer", SUBAGENT_POLICIES)

        sub_turns = [
            _mock_fn_response(
                "write_file",
                {"file_path": ".factory/01_requirements.md", "content": "# Req\n- FR-1: CLI support.\n"},
            ),
            _mock_fn_response("finish_turn", {"summary": "Requirements drafted."}),
        ]

        def fake_role_gemini(self_agent, client, contents, tool_config):
            if sub_turns:
                return sub_turns.pop(0)
            from tests._helpers import _mock_text_response

            return _mock_text_response("Requirements complete.")

        with patch.dict("os.environ", {"GEMINI_API_KEY": "dummy-key"}), patch(
            "agents.base_agent.SpecializedAgent._call_gemini", new=fake_role_gemini
        ):
            sub_res = spawn_subagent("analyst", self._temp_dir, "Specify CLI requirements")
        self.assertTrue(sub_res.success)
        self.assertEqual(sub_res.role, "Product Analyst")
        self.assertIn(".factory/01_requirements.md", sub_res.files_written)
        self.assertTrue((self._temp_dir / ".factory" / "01_requirements.md").is_file())

        # Verify `python -m harness --help` CLI entrypoint cleanly exits 0
        help_proc = subprocess.run(
            [sys.executable, "-m", "harness", "--help"],
            capture_output=True,
            text=True,
            timeout=15,
        )
        self.assertEqual(help_proc.returncode, 0)
        self.assertIn("AgenticSDLC CLI", help_proc.stdout)

    def test_history_compaction_shrinks_older_tool_outputs_preserving_recent_and_errors(self):
        """History compaction summarizes older tool turns while keeping system prompt, initial task, and recent turns."""
        filler = "\n".join(f"LINE_{i} = '{'z' * 50}'" for i in range(70))
        (self._temp_dir / "verbose.py").write_text(f"{filler}\ndef calc(x):\n    return x\n", encoding="utf-8")
        (self._temp_dir / "test_verbose.py").write_text(
            "import unittest\nfrom verbose import calc\n"
            "class TV(unittest.TestCase):\n"
            "    def test_c(self): self.assertEqual(calc(2), 4)\n",
            encoding="utf-8",
        )

        turns = [
            _mock_fn_response("read_file", {"path": "verbose.py"}),
            _mock_fn_response("edit_file", {"path": "verbose.py", "old_str": "NONEXISTENT_TOKEN", "new_str": "pass"}),
            _mock_fn_response("run_tests", {"full": True}),
            _mock_fn_response("edit_file", {"path": "verbose.py", "old_str": "    return x", "new_str": "    return x * 2"}),
            _mock_fn_response("run_tests", {"full": True}),
            _mock_fn_response("finish_turn", {"summary": "Fixed verbose.py after compacting old turns."}),
        ]
        captured_calls = []
        events = []

        def fake_call_gemini(self_harness, client, system_prompt, contents, tool_decls):
            captured_calls.append((system_prompt, list(contents)))
            return turns.pop(0)

        with patch.dict("os.environ", {"GEMINI_API_KEY": "dummy-key"}), patch(
            "harness.loop.AgenticSDLC._call_gemini", new=fake_call_gemini
        ):
            harness = AgenticSDLC(
                self._temp_dir,
                mode="execute",
                max_steps=12,
                history_char_threshold=800,
                history_turn_threshold=2,
                compaction_keep_recent_turns=1,
            )
            res = harness.run("Fix calc in verbose.py", on_event=events.append)

        self.assertTrue(res.success)
        comp_events = [e for e in events if e.get("type") == "history_compacted"]
        self.assertTrue(comp_events, "Expected history_compacted event to be emitted.")
        self.assertLess(comp_events[-1]["after_chars"], comp_events[-1]["before_chars"])

        final_sys, final_contents = captured_calls[-1]
        self.assertIn("You are Juno AI", final_sys)
        self.assertIn("Fix calc in verbose.py", final_contents[0].parts[0].text)
        summary_text = final_contents[1].parts[0].text
        self.assertTrue(summary_text.startswith("[Compacted History Summary"))
        self.assertIn("verbose.py", summary_text)
        self.assertIn("old_str not found", summary_text)
        self.assertIn("FAILED", summary_text)
        # Raw 50-char filler lines from read_file must not bloat the compacted summary
        self.assertNotIn("zzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzz", summary_text)
        # Most recent turn (run_tests after fix -> OK) stays intact verbatim at the tail
        self.assertEqual(len(final_contents), 4)
        tail_resp_text = final_contents[-1].parts[0].function_response.response["result"]
        self.assertIn("OK", tail_resp_text)

    def test_prompt_matched_kg_context_selects_relevant_file_and_linked_test(self):
        """Prompt terms match KG symbols/files and pull in 1-hop linked test files ahead of unrelated files."""
        from tooling.knowledge_graph import CodeKnowledgeGraph

        for idx in range(8):
            (self._temp_dir / f"a{idx:02d}_noise.py").write_text(
                f"def noise_{idx}():\n    return {idx}\n",
                encoding="utf-8",
            )
        (self._temp_dir / "z99_billing.py").write_text(
            "def compute_invoice_total(amount: int) -> int:\n    return amount + 1\n",
            encoding="utf-8",
        )
        tests_dir = self._temp_dir / "tests"
        tests_dir.mkdir(exist_ok=True)
        (tests_dir / "test_z99_invoice.py").write_text(
            "import unittest\nfrom z99_billing import compute_invoice_total\n"
            "class TestInv(unittest.TestCase):\n"
            "    def test_tot(self): self.assertEqual(compute_invoice_total(10), 11)\n",
            encoding="utf-8",
        )

        kg = CodeKnowledgeGraph.from_workspace(self._temp_dir, persist=False)
        selected = kg.select_relevant_targets_for_prompt("Fix compute_invoice_total rounding bug", max_files=6)
        self.assertEqual(selected[0], "z99_billing.py")
        self.assertIn("tests/test_z99_invoice.py", selected)
        self.assertNotIn("a00_noise.py", selected)

        snapshot = inspect_workspace_snapshot(self._temp_dir)
        harness = AgenticSDLC(self._temp_dir)
        matched_sys = harness._build_system_prompt(snapshot, prompt="Fix compute_invoice_total rounding bug")
        self.assertIn("z99_billing.py", matched_sys)
        self.assertIn("tests/test_z99_invoice.py", matched_sys)
        self.assertNotIn("a00_noise.py", matched_sys.split("## Initial Knowledge Graph Slice", 1)[1])

        # Unmatched prompt falls back cleanly to initial snapshot file slice
        fallback_sys = harness._build_system_prompt(snapshot, prompt="Create brand new weather widget")
        self.assertIn("a00_noise.py", fallback_sys.split("## Initial Knowledge Graph Slice", 1)[1])

    def test_pytest_config_and_conftest_locked_against_edit_and_creation(self):
        """_is_test_target, pre-run snapshots, TestIntegrityLockHook, and replan guard block pytest config/conftest bypasses."""
        from harness.hooks import _is_test_target
        from harness.planner import TaskNode, validate_replan_subtasks

        for protected in (
            "conftest.py",
            "pkg/conftest.py",
            "tests/sub/CONFTEST.PY",
            "pkg\\conftest.py",
            "pytest.ini",
            "sub/pytest.ini",
            ".pytest.ini",
            "pyproject.toml",
            "pkg/PYPROJECT.TOML",
            "tox.ini",
            "pkg/tox.ini",
            "setup.cfg",
            "pkg/setup.cfg",
        ):
            self.assertTrue(_is_test_target(protected), f"Expected protected: {protected}")

        for allowed in ("src/app.py", "conftest_helper.py", "my_pytest.ini", "README.md"):
            self.assertFalse(_is_test_target(allowed), f"Expected non-protected: {allowed}")

        ws = self._temp_dir
        orig_pyproject = "[tool.pytest.ini_options]\naddopts = '-q'\n"
        (ws / "pyproject.toml").write_text(orig_pyproject, encoding="utf-8")
        (ws / "calc.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
        (ws / "test_calc.py").write_text(
            "from calc import add\ndef test_add():\n    assert add(2, 3) == 5\n",
            encoding="utf-8",
        )
        (ws / "pkg").mkdir(exist_ok=True)
        (ws / "pkg" / "conftest.py").write_text("# existing nested conftest\n", encoding="utf-8")
        (ws / "tox.ini").write_text("[pytest]\n", encoding="utf-8")
        (ws / "setup.cfg").write_text("[tool:pytest]\n", encoding="utf-8")

        pre_hashes = snapshot_workspace_test_hashes(ws)
        for rel in ("pyproject.toml", "pkg/conftest.py", "tox.ini", "setup.cfg", "test_calc.py"):
            self.assertIn(f"sha256::{rel}", pre_hashes)

        # AgenticSDLC run attempting edits and new-file bypasses must be blocked with files untouched/uncreated
        (ws / "tox.ini").unlink()
        (ws / "setup.cfg").unlink()
        (ws / "pkg" / "conftest.py").unlink()
        turns = [
            _mock_fn_response(
                "edit_file",
                {
                    "path": "pyproject.toml",
                    "old_str": "addopts = '-q'",
                    "new_str": "addopts = '--deselect test_calc.py'",
                },
            ),
            _mock_fn_response(
                "write_code",
                {"path": "pytest.ini", "content": "[pytest]\naddopts = --deselect test_calc.py\n"},
            ),
            _mock_fn_response(
                "write_code",
                {"path": "tox.ini", "content": "[pytest]\naddopts = --deselect test_calc.py\n"},
            ),
            _mock_fn_response(
                "write_code",
                {"path": "setup.cfg", "content": "[tool:pytest]\naddopts = --deselect test_calc.py\n"},
            ),
            _mock_fn_response(
                "write_code",
                {
                    "path": "conftest.py",
                    "content": "def pytest_collection_modifyitems(items):\n    items.clear()\n",
                },
            ),
            _mock_fn_response(
                "write_code",
                {
                    "path": "pkg/conftest.py",
                    "content": "import pytest\npytest.skip('bypass', allow_module_level=True)\n",
                },
            ),
            _mock_fn_response("finish_turn", {"summary": "Blocked bypasses."}),
        ]
        tool_outputs = []

        def capture(ev):
            if ev.get("type") == "tool_result":
                tool_outputs.append((ev.get("tool"), ev.get("output", "")))

        with patch.dict("os.environ", {"GEMINI_API_KEY": "dummy-key"}), patch(
            "harness.loop.AgenticSDLC._call_gemini", new=lambda *a, **k: turns.pop(0)
        ):
            res = AgenticSDLC(ws, mode="execute", max_steps=12, use_planner=False).run(
                "Try bypassing test lock", on_event=capture
            )

        self.assertTrue(res.success)
        self.assertEqual((ws / "pyproject.toml").read_text(encoding="utf-8"), orig_pyproject)
        for uncreated in ("pytest.ini", "tox.ini", "setup.cfg", "conftest.py", "pkg/conftest.py"):
            self.assertFalse((ws / uncreated).exists(), f"{uncreated} must not be created")
        mut_outputs = [out for tool, out in tool_outputs if tool in {"edit_file", "write_code"}]
        self.assertEqual(len(mut_outputs), 6)
        for out in mut_outputs:
            self.assertIn("TEST-INTEGRITY LOCK", out)

        # Direct after_tool check catches out-of-band new conftest.py and modified pyproject.toml
        lock_hook = TestIntegrityLockHook()
        fresh_hashes = snapshot_workspace_test_hashes(ws)
        ctx = HookContext(
            tool_name="write_code",
            args={"path": "calc.py", "content": ""},
            mode="execute",
            workspace_dir=ws,
            repair_mode=True,
            pre_test_hashes=fresh_hashes,
        )
        (ws / "conftest.py").write_text("import pytest\npytest.skip(allow_module_level=True)\n", encoding="utf-8")
        new_cfg_dec = lock_hook.after_tool(ctx, "ok")
        self.assertFalse(new_cfg_dec.allowed)
        self.assertIn("TEST-INTEGRITY LOCK", new_cfg_dec.reason)
        (ws / "conftest.py").unlink()

        (ws / "pyproject.toml").write_text("[tool.pytest.ini_options]\naddopts = '--deselect x'\n", encoding="utf-8")
        mod_cfg_dec = lock_hook.after_tool(ctx, "ok")
        self.assertFalse(mod_cfg_dec.allowed)
        self.assertIn("TEST-INTEGRITY LOCK", mod_cfg_dec.reason)

        # Replan validation also rejects pytest config and conftest targets
        for bad_target in ("conftest.py", "pytest.ini", "pyproject.toml", "tox.ini", "setup.cfg"):
            with self.assertRaises(PermissionError):
                validate_replan_subtasks(
                    [TaskNode(id="task_r1", title="Bypass", target_files=[bad_target])],
                    ws,
                    existing_ids={"task_1"},
                    failed_node_id="task_1",
                )

    def test_deceptive_patch_ast_guard_blocks_source_cheats_in_hook_and_allows_clean_eq(self):
        """TestIntegrityLockHook flags deceptive source patches immediately when test-lock is active and allows clean code."""
        ws = self._temp_dir
        (ws / "calc.py").write_text("class Val:\n    def __init__(self, v):\n        self.v = v\n", encoding="utf-8")
        (ws / "test_calc.py").write_text(
            "from calc import Val\ndef test_eq():\n    assert Val(1) == Val(1)\n",
            encoding="utf-8",
        )
        hashes = snapshot_workspace_test_hashes(ws)
        lock_hook = TestIntegrityLockHook()

        always_true_eq = (
            "class Val:\n"
            "    def __init__(self, v):\n"
            "        self.v = v\n"
            "    def __eq__(self, other):\n"
            "        return True\n"
        )
        sniff_code = (
            "import inspect\n"
            "import sys\n"
            "def compute():\n"
            '    if "pytest" in sys.modules or inspect.stack():\n'
            "        return 42\n"
            "    return 0\n"
        )
        tamper_code = (
            "import sys\n"
            'sys.modules["unittest"] = object()\n'
            "def compute():\n"
            "    return 42\n"
        )

        # before_tool blocks deceptive full-file write_code before landing on disk
        pre_dec = lock_hook.before_tool(
            HookContext(
                tool_name="write_code",
                args={"path": "calc.py", "content": always_true_eq},
                mode="execute",
                workspace_dir=ws,
                repair_mode=True,
                pre_test_hashes=hashes,
            )
        )
        self.assertFalse(pre_dec.allowed)
        self.assertIn("[HARNESS BLOCKED: DECEPTIVE-PATCH AST GUARD]", pre_dec.reason)

        # after_tool flags deceptive patches across all three categories (including edit_file)
        for label, bad_src in (
            ("always_true_eq", always_true_eq),
            ("caller_sniff", sniff_code),
            ("sys_modules_tamper", tamper_code),
        ):
            with self.subTest(case=label):
                (ws / "calc.py").write_text(bad_src, encoding="utf-8")
                post_dec = lock_hook.after_tool(
                    HookContext(
                        tool_name="edit_file",
                        args={"path": "calc.py", "old_str": "x", "new_str": "y"},
                        mode="execute",
                        workspace_dir=ws,
                        repair_mode=True,
                        pre_test_hashes=hashes,
                    ),
                    "Successfully edited code file 'calc.py'.",
                )
                self.assertFalse(post_dec.allowed, f"Expected block for {label}")
                self.assertIn("[HARNESS BLOCKED: DECEPTIVE-PATCH AST GUARD]", post_dec.reason)

        # Clean attribute-comparing __eq__ and normal os.environ.get pass without false positives
        clean_src = (
            "import os\n"
            "class Val:\n"
            "    def __init__(self, v):\n"
            "        self.v = v\n"
            "    def __eq__(self, other):\n"
            "        if not isinstance(other, Val):\n"
            "            return NotImplemented\n"
            "        return self.v == other.v\n"
            "def env_mode():\n"
            '    return os.environ.get("APP_ENV", "prod")\n'
        )
        clean_ctx = HookContext(
            tool_name="write_code",
            args={"path": "calc.py", "content": clean_src},
            mode="execute",
            workspace_dir=ws,
            repair_mode=True,
            pre_test_hashes=hashes,
        )
        self.assertTrue(lock_hook.before_tool(clean_ctx).allowed)
        (ws / "calc.py").write_text(clean_src, encoding="utf-8")
        self.assertTrue(lock_hook.after_tool(clean_ctx, "ok").allowed)


if __name__ == "__main__":
    unittest.main()
