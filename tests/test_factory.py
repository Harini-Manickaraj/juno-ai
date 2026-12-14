import json
import os
import shutil
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient
from google.genai import types

from agents.roles import create_sdlc_agents
from pipeline.orchestrator import STAGE_ORDER, _check_anti_cheat_and_rollback, _count_tests_and_assertions, _snapshot_test_ast_hashes, run_software_factory
import tools
import web_server


def _mock_fn_response(fn_name: str, args: dict) -> types.GenerateContentResponse:
    part = types.Part(function_call=types.FunctionCall(name=fn_name, args=args))
    return types.GenerateContentResponse(
        candidates=[types.Candidate(content=types.Content(role="model", parts=[part]))]
    )


def _mock_text_response(text: str) -> types.GenerateContentResponse:
    part = types.Part.from_text(text=text)
    return types.GenerateContentResponse(
        candidates=[types.Candidate(content=types.Content(role="model", parts=[part]))]
    )


class TestAgenticSoftwareFactory(unittest.TestCase):
    def setUp(self):
        self._orig_workspace_dir = tools.WORKSPACE_DIR
        self._temp_dir = Path(tempfile.mkdtemp(prefix="juno_test_ws_")).resolve()
        tools.WORKSPACE_DIR = self._temp_dir

    def tearDown(self):
        tools.WORKSPACE_DIR = self._orig_workspace_dir
        shutil.rmtree(self._temp_dir, onerror=tools._rm_readonly)

    @staticmethod
    def _auth_headers() -> dict[str, str]:
        return {"X-Juno-Token": web_server.SESSION_TOKEN}

    def test_role_least_privilege_permissions(self):
        agents = create_sdlc_agents()
        self.assertEqual(set(agents.keys()), {"analyst", "architect", "developer", "qa_debugger", "writer", "reviewer"})
        self.assertNotIn("run_command", agents["analyst"].allowed_tools)
        self.assertNotIn("run_command", agents["architect"].allowed_tools)
        self.assertNotIn("run_command", agents["developer"].allowed_tools)
        self.assertNotIn("run_command", agents["writer"].allowed_tools)
        self.assertNotIn("run_command", agents["qa_debugger"].allowed_tools)
        self.assertNotIn("run_command", agents["reviewer"].allowed_tools)
        self.assertNotIn("edit_file", agents["reviewer"].allowed_tools)
        self.assertEqual(agents["reviewer"].allowed_tools, ["list_files", "read_file", "grep_search", "write_file"])

    def test_workspace_sandbox_blocks_traversal_and_git_metadata(self):
        with self.assertRaises(ValueError):
            tools._safe_path("../.env")
        with self.assertRaises(ValueError):
            tools._safe_path(".git/config")
        safe = tools._safe_path(".factory/01_requirements.md")
        self.assertTrue(safe.is_relative_to(tools.WORKSPACE_DIR.resolve()))

    def test_five_stage_pipeline_orchestration_with_mocked_llm(self):
        scripted_turns = [
            # Stage 1: Analyst
            _mock_fn_response("write_file", {"file_path": ".factory/01_requirements.md", "content": "# Requirements\nFR-1: add(a, b)"}),
            _mock_text_response("Requirements complete."),
            # Stage 2: Architect
            _mock_fn_response("write_file", {"file_path": ".factory/02_architecture.md", "content": "# Architecture\nModule: calc.py"}),
            _mock_text_response("Architecture complete."),
            # Stage 3: Developer (writes source + test suite)
            _mock_fn_response("write_file", {"file_path": "calc.py", "content": "def add(a, b):\n    return a + b\n"}),
            _mock_fn_response("write_file", {"file_path": "test_calc.py", "content": "import unittest\nfrom calc import add\nclass T(unittest.TestCase):\n    def test_add(self): self.assertEqual(add(2, 3), 5)\n"}),
            _mock_text_response("Implementation complete."),
            # Stage 4: QA & Debugger runs deterministically and passes on pre-flight
            # Stage 5: Technical Writer
            _mock_fn_response("write_file", {"file_path": "README.md", "content": "# Calc\nVerified module."}),
            _mock_text_response("Documentation complete."),
            # Stage 6: Code Reviewer
            _mock_fn_response(
                "write_file",
                {
                    "file_path": ".factory/06_review.md",
                    "content": "# Code Review\n\n## Blocking Findings\nNone.\n\n## Verdict\nAPPROVE\n",
                },
            ),
            _mock_text_response("Review approved."),
        ]
        call_idx = {"i": 0}

        def fake_call_gemini(self, client, contents, tool_config):
            resp = scripted_turns[call_idx["i"]]
            call_idx["i"] += 1
            return resp

        with patch.dict("os.environ", {"GEMINI_API_KEY": "test-dummy-key"}), patch(
            "agents.base_agent.SpecializedAgent._call_gemini", new=fake_call_gemini
        ):
            result = run_software_factory("Build calc.py", auto_approve_tests=True)

        self.assertTrue(result.success)
        self.assertEqual(len(result.stages), 6)
        self.assertTrue((tools.WORKSPACE_DIR / ".factory/01_requirements.md").exists())
        self.assertTrue((tools.WORKSPACE_DIR / ".factory/02_architecture.md").exists())
        self.assertTrue((tools.WORKSPACE_DIR / "calc.py").exists())
        self.assertTrue((tools.WORKSPACE_DIR / "test_calc.py").exists())
        self.assertTrue((tools.WORKSPACE_DIR / "README.md").exists())
        self.assertTrue((tools.WORKSPACE_DIR / ".factory/06_review.md").exists())

    def test_web_workbench_endpoints(self):
        client = TestClient(web_server.app)
        h = client.get("/api/health")
        self.assertEqual(h.status_code, 200)
        self.assertEqual(len(h.json()["stages"]), len(STAGE_ORDER))

        traversal = client.get("/api/file", params={"path": "../.env"})
        self.assertEqual(traversal.status_code, 403)

        empty_start = client.post(
            "/api/factory/start",
            json={"prompt": "   "},
            headers=self._auth_headers(),
        )
        self.assertEqual(empty_start.status_code, 400)

    # -------------------------------------------------------------------------
    # New security & governance tests
    # -------------------------------------------------------------------------

    def test_gemini_api_key_stripped_from_run_command_env(self):
        """GEMINI_API_KEY must not be present in the env passed to subprocess."""
        captured_env = {}

        import subprocess as _sp


        def mock_run(*args, **kwargs):
            captured_env.update(kwargs.get("env") or {})
            # Return a fake successful result
            result = _sp.CompletedProcess(args=args, returncode=0, stdout="", stderr="")
            return result

        with patch("subprocess.run", side_effect=mock_run):
            with patch.dict("os.environ", {"GEMINI_API_KEY": "super-secret-key", "GOOGLE_API_KEY": "also-secret"}):
                tools.run_command("echo hello", auto_approve=True)

        self.assertNotIn("GEMINI_API_KEY", captured_env,
                         "GEMINI_API_KEY must be stripped from subprocess env")
        self.assertNotIn("GOOGLE_API_KEY", captured_env,
                         "GOOGLE_API_KEY must be stripped from subprocess env")

    def test_run_command_also_strips_star_key_secret_token_vars(self):
        """Strict allowlist must strip *_KEY, *_SECRET, *_TOKEN and non-allowlisted vars."""
        captured_env = {}

        import subprocess as _sp

        def mock_run(*args, **kwargs):
            captured_env.update(kwargs.get("env") or {})
            return _sp.CompletedProcess(args=args, returncode=0, stdout="", stderr="")

        with patch("subprocess.run", side_effect=mock_run):
            with patch.dict("os.environ", {
                "MY_API_KEY": "v1",
                "DB_SECRET": "v2",
                "AUTH_TOKEN": "v3",
                "DATABASE_URL": "postgres://secret",
                "LANG": "C.UTF-8",
            }):
                tools.run_command("echo hello", auto_approve=True)

        self.assertNotIn("MY_API_KEY", captured_env)
        self.assertNotIn("DB_SECRET", captured_env)
        self.assertNotIn("AUTH_TOKEN", captured_env)
        self.assertNotIn("DATABASE_URL", captured_env)
        self.assertEqual(captured_env.get("LANG"), "C.UTF-8")

    def test_analyst_cannot_write_python_files(self):
        """Product Analyst role must be blocked from writing .py files."""
        tools.set_current_role("Product Analyst")
        try:
            with self.assertRaises(PermissionError) as ctx:
                tools.check_write_permission("Product Analyst", "hack.py")
            self.assertIn("[PERMISSION DENIED]", str(ctx.exception))
        finally:
            tools.set_current_role(None)

    def test_analyst_can_only_write_factory_01_prefix(self):
        """Product Analyst can write .factory/01_ files but nothing else."""
        # allowed
        tools.check_write_permission("Product Analyst", ".factory/01_requirements.md")
        # blocked
        with self.assertRaises(PermissionError):
            tools.check_write_permission("Product Analyst", ".factory/02_architecture.md")
        with self.assertRaises(PermissionError):
            tools.check_write_permission("Product Analyst", "README.md")
        with self.assertRaises(PermissionError):
            tools.check_write_permission("Product Analyst", "main.py")

    def test_architect_allowed_prefixes(self):
        """System Architect can write .factory/02_ and .factory/03_tasks but nothing else."""
        tools.check_write_permission("System Architect", ".factory/02_architecture.md")
        tools.check_write_permission("System Architect", ".factory/03_tasks.md")
        with self.assertRaises(PermissionError):
            tools.check_write_permission("System Architect", ".factory/01_requirements.md")
        with self.assertRaises(PermissionError):
            tools.check_write_permission("System Architect", "main.py")

    def test_developer_cannot_write_factory_files(self):
        """Senior Developer must not modify .factory/ spec files."""
        with self.assertRaises(PermissionError) as ctx:
            tools.check_write_permission("Senior Developer", ".factory/01_requirements.md")
        self.assertIn("[PERMISSION DENIED]", str(ctx.exception))

    def test_developer_can_write_source_files(self):
        """Senior Developer can write regular source files."""
        tools.check_write_permission("Senior Developer", "main.py")
        tools.check_write_permission("Senior Developer", "utils/helper.py")

    def test_qa_cannot_delete_test_files(self):
        """QA & Debugger must be blocked from deleting test_*.py files."""
        with self.assertRaises(PermissionError) as ctx:
            tools.check_write_permission("QA & Debugger", "test_main.py", operation="delete")
        self.assertIn("[PERMISSION DENIED]", str(ctx.exception))

    def test_qa_cannot_modify_requirements_or_architecture(self):
        """QA & Debugger must not overwrite analyst/architect spec files."""
        with self.assertRaises(PermissionError):
            tools.check_write_permission("QA & Debugger", ".factory/01_requirements.md")
        with self.assertRaises(PermissionError):
            tools.check_write_permission("QA & Debugger", ".factory/02_architecture.md")

    def test_writer_allowed_prefixes(self):
        """Technical Writer can write README.md and docs/ but nothing else."""
        tools.check_write_permission("Technical Writer", "README.md")
        tools.check_write_permission("Technical Writer", "docs/guide.md")
        with self.assertRaises(PermissionError):
            tools.check_write_permission("Technical Writer", "main.py")
        with self.assertRaises(PermissionError):
            tools.check_write_permission("Technical Writer", ".factory/02_architecture.md")

    def test_qa_anti_cheat_count_tests_and_assertions(self):
        """_count_tests_and_assertions correctly counts methods and asserts."""
        ws = tools.WORKSPACE_DIR
        test_file = ws / "test_sample.py"
        test_file.write_text(
            "import unittest\n"
            "class T(unittest.TestCase):\n"
            "    def test_a(self): self.assertEqual(1, 1)\n"
            "    def test_b(self): self.assertTrue(True)\n",
            encoding="utf-8",
        )
        tc, ac = _count_tests_and_assertions()
        self.assertEqual(tc, 2, "Should find 2 test methods")
        self.assertEqual(ac, 2, "Should find 2 self.assert* calls")
        test_file.unlink()

    def test_qa_anti_cheat_blocks_assertion_deletion(self):
        """Simulate QA deleting an assertion: verify anti-cheat detects the drop."""
        ws = tools.WORKSPACE_DIR
        # Set up initial test file with 2 assertions
        test_file = ws / "test_cheat.py"
        test_file.write_text(
            "import unittest\n"
            "class T(unittest.TestCase):\n"
            "    def test_a(self): self.assertEqual(1, 1)\n"
            "    def test_b(self): self.assertTrue(True)\n",
            encoding="utf-8",
        )
        pre_tests, pre_asserts = _count_tests_and_assertions()
        self.assertEqual(pre_tests, 2)
        self.assertEqual(pre_asserts, 2)

        # QA "cheats" by removing one assertion
        test_file.write_text(
            "import unittest\n"
            "class T(unittest.TestCase):\n"
            "    def test_a(self): self.assertEqual(1, 1)\n"
            "    def test_b(self): pass\n",
            encoding="utf-8",
        )
        post_tests, post_asserts = _count_tests_and_assertions()
        self.assertEqual(post_tests, 2)
        self.assertEqual(post_asserts, 1)

        # Anti-cheat should catch the drop
        self.assertLess(post_asserts, pre_asserts,
                        "Anti-cheat should detect assertion count decreased")
        test_file.unlink()

    def test_dead_workspace_run_endpoint_removed(self):
        """Dead POST /api/workspace/run endpoint must be removed (returns 404)."""
        client = TestClient(web_server.app)
        res = client.post(
            "/api/workspace/run",
            json={"command": "echo hello", "confirm_execution": True},
            headers=self._auth_headers(),
        )
        self.assertEqual(res.status_code, 404)
        self.assertFalse(hasattr(web_server, "WorkspaceRunRequest"))

    def test_workspace_preview_csp_header(self):
        """GET /workspace-preview/<file> must return CSP sandbox allow-scripts header."""
        ws = tools.WORKSPACE_DIR
        (ws / "index.html").write_text("<html><body>Test</body></html>", encoding="utf-8")
        client = TestClient(web_server.app)
        res = client.get("/workspace-preview/index.html")
        self.assertEqual(res.status_code, 200)
        csp = res.headers.get("content-security-policy", "")
        self.assertIn("sandbox", csp,
                      "CSP header must contain 'sandbox' directive for workspace preview")
        (ws / "index.html").unlink()

    def test_fallback_readme_summary_marked_degraded(self):
        """Stage 5 fallback summary must contain 'DEGRADED' marker."""
        from agents.base_agent import AgentRunResult

        # Patch writer agent.run to simulate failure
        agents = create_sdlc_agents()
        writer = agents["writer"]

        with patch.object(writer, "run", return_value=AgentRunResult(
            role="Technical Writer",
            success=False,
            summary="LLM offline",
            error="network error",
        )):
            with patch("agents.roles.create_sdlc_agents", return_value={
                **create_sdlc_agents(),
                "writer": writer,
            }):
                # Simulate a minimal offline fallback summary
                res_fallback = AgentRunResult(
                    role="Technical Writer",
                    success=True,
                    summary="DEGRADED (offline fallback): Generated README.md using deterministic template because LLM inference was unavailable.",
                    steps_used=1,
                    total_tokens=0,
                    elapsed_sec=0.1,
                )
                self.assertIn("DEGRADED", res_fallback.summary)

    # -------------------------------------------------------------------------
    # New feature tests: spec approval gate + QA->Developer feedback loop
    # -------------------------------------------------------------------------

    def test_pause_after_spec_pauses_and_resumes_on_approval(self):
        """pause_after_spec=True must pause after Stage 2 and resume when approved."""
        import threading
        from pipeline.orchestrator import run_software_factory

        scripted_turns = [
            # Stage 1: Analyst
            _mock_fn_response("write_file", {
                "file_path": ".factory/01_requirements.md",
                "content": "# Requirements\nFR-1: add(a, b)",
            }),
            _mock_text_response("Requirements complete."),
            # Stage 2: Architect — must write both 02_architecture.md AND 03_tasks.md
            _mock_fn_response("write_file", {
                "file_path": ".factory/02_architecture.md",
                "content": "# Architecture\nModule: calc.py",
            }),
            _mock_fn_response("write_file", {
                "file_path": ".factory/03_tasks.md",
                "content": "- [ ] Task 1 (FR-1): Implement add in calc.py",
            }),
            _mock_text_response("Architecture complete."),
            # Stage 3: Developer (writes source + test suite)
            _mock_fn_response("write_file", {
                "file_path": "calc.py",
                "content": "def add(a, b):\n    return a + b\n",
            }),
            _mock_fn_response("write_file", {
                "file_path": "test_calc.py",
                "content": (
                    "import unittest\nfrom calc import add\n"
                    "class T(unittest.TestCase):\n"
                    "    def test_add(self):\n"
                    "        # Verifies FR-1\n"
                    "        self.assertEqual(add(2, 3), 5)\n"
                ),
            }),
            _mock_text_response("Implementation complete."),
            # Stage 4: QA runs deterministically and passes on pre-flight
            # Stage 5: Technical Writer
            _mock_fn_response("write_file", {
                "file_path": "README.md",
                "content": "# Calc\nVerified module.",
            }),
            _mock_text_response("Documentation complete."),
            # Stage 6: Code Reviewer
            _mock_fn_response("write_file", {
                "file_path": ".factory/06_review.md",
                "content": "# Code Review\n\n## Blocking Findings\nNone.\n\n## Verdict\nAPPROVE\n",
            }),
            _mock_text_response("Review approved."),
        ]
        call_idx = {"i": 0}

        def fake_call_gemini(self_agent, client, contents, tool_config):
            resp = scripted_turns[call_idx["i"]]
            call_idx["i"] += 1
            return resp

        events_seen = []
        spec_approval_called = threading.Event()
        threading.Event()

        def capture_event(evt):
            events_seen.append(evt["type"])
            if evt["type"] == "spec_approval_required":
                spec_approval_called.set()

        # spec_approval_fn: signal we were called, then approve
        def spec_approval_fn():
            spec_approval_called.set()
            return True  # approve immediately

        with patch.dict("os.environ", {"GEMINI_API_KEY": "test-dummy-key"}), \
             patch("agents.base_agent.SpecializedAgent._call_gemini", new=fake_call_gemini):
            result = run_software_factory(
                "Build calc.py",
                on_event=capture_event,
                auto_approve_tests=True,
                pause_after_spec=True,
                spec_approval_fn=spec_approval_fn,
            )

        self.assertTrue(result.success, f"Pipeline failed: {result.failed_stage}")
        self.assertIn("spec_approval_required", events_seen,
                      "spec_approval_required event must be emitted when pause_after_spec=True")
        self.assertIn("spec_approved", events_seen,
                      "spec_approved event must be emitted after approval")
        # All 6 stages must complete
        self.assertEqual(len(result.stages), 6)

    def test_pause_after_spec_cancel_stops_pipeline(self):
        """When spec_approval_fn returns False, the pipeline must stop after Stage 2."""
        from pipeline.orchestrator import run_software_factory

        scripted_turns = [
            # Stage 1: Analyst
            _mock_fn_response("write_file", {
                "file_path": ".factory/01_requirements.md",
                "content": "# Requirements\nFR-1: add(a, b)",
            }),
            _mock_text_response("Requirements complete."),
            # Stage 2: Architect
            _mock_fn_response("write_file", {
                "file_path": ".factory/02_architecture.md",
                "content": "# Architecture\nModule: calc.py",
            }),
            _mock_fn_response("write_file", {
                "file_path": ".factory/03_tasks.md",
                "content": "- [ ] Task 1 (FR-1): Implement add in calc.py",
            }),
            _mock_text_response("Architecture complete."),
        ]
        call_idx = {"i": 0}

        def fake_call_gemini(self_agent, client, contents, tool_config):
            resp = scripted_turns[call_idx["i"]]
            call_idx["i"] += 1
            return resp

        def spec_approval_fn():
            return False  # user cancels

        with patch.dict("os.environ", {"GEMINI_API_KEY": "test-dummy-key"}), \
             patch("agents.base_agent.SpecializedAgent._call_gemini", new=fake_call_gemini):
            result = run_software_factory(
                "Build calc.py",
                auto_approve_tests=True,
                pause_after_spec=True,
                spec_approval_fn=spec_approval_fn,
            )

        self.assertFalse(result.success, "Pipeline must fail when spec review is cancelled")
        self.assertEqual(result.failed_stage, "Stage 2: System Architecture & Design")
        # Stage 3 must NOT have run — no calc.py in workspace
        self.assertFalse((tools.WORKSPACE_DIR / "calc.py").exists(),
                         "Stage 3 must not run after spec cancellation")

    def test_qa_developer_feedback_loop_writes_report_and_recovers(self):
        """QA failing tests must write .factory/04_qa_report.md and Developer repair must fix them."""
        from pipeline.orchestrator import _write_qa_report, run_software_factory

        # Test _write_qa_report directly
        _write_qa_report("FAIL: test_add\nAssertionError: 7 != 5")
        report_path = tools.WORKSPACE_DIR / ".factory" / "04_qa_report.md"
        self.assertTrue(report_path.exists(), ".factory/04_qa_report.md must be created")
        content = report_path.read_text(encoding="utf-8")
        self.assertIn("QA Failure Report", content)
        self.assertIn("AssertionError", content)

        # Now test the full feedback loop: QA fails → Dev repairs → tests pass
        # Pre-create a buggy source file and a valid test
        ws = tools.WORKSPACE_DIR
        (ws / "calc.py").write_text(
            "def add(a, b):\n    return a - b\n",  # intentional bug: subtraction instead of addition
            encoding="utf-8",
        )
        (ws / "test_calc.py").write_text(
            "import unittest\n"
            "from calc import add\n"
            "class T(unittest.TestCase):\n"
            "    def test_add(self):\n"
            "        # Verifies FR-1\n"
            "        self.assertEqual(add(2, 3), 5)\n",
            encoding="utf-8",
        )
        # Also create minimal .factory/ files so the pipeline has context
        (ws / ".factory").mkdir(exist_ok=True)
        (ws / ".factory" / "01_requirements.md").write_text(
            "# Requirements\nFR-1: add(a, b) returns a + b", encoding="utf-8"
        )
        (ws / ".factory" / "02_architecture.md").write_text(
            "# Architecture\nModule: calc.py with add(a, b)", encoding="utf-8"
        )
        (ws / ".factory" / "03_tasks.md").write_text(
            "- [ ] Task 1 (FR-1): Implement add in calc.py", encoding="utf-8"
        )

        events_seen = []

        def capture_event(evt):
            events_seen.append(evt["type"])

        # The QA agent sees the failing tests → triggers the feedback loop.
        # The Dev repair agent gets one mocked turn to fix the bug.
        # We mock the Dev repair as: edit_file to fix calc.py, then stop.
        qa_turns = [
            # QA inspects source and test files, then exhausts steps without fixing
            _mock_fn_response("read_file", {"file_path": "calc.py"}),
            _mock_fn_response("list_files", {}),
        ]
        dev_repair_turns = [
            # Developer repair: fix the bug
            _mock_fn_response("edit_file", {
                "file_path": "calc.py",
                "old_str": "return a - b",
                "new_str": "return a + b",
            }),
            _mock_text_response("Bug fixed: changed subtraction to addition."),
        ]
        qa_idx = {"i": 0}
        dev_idx = {"i": 0}

        def fake_call_gemini(self_agent, client, contents, tool_config):
            # Distinguish Stage 3 initial pass vs QA vs Dev repair pass vs Writer
            if self_agent.role == "Senior Developer":
                if qa_idx["i"] == 0:
                    return _mock_text_response("Initial implementation ready.")
                resp = dev_repair_turns[dev_idx["i"]]
                dev_idx["i"] = min(dev_idx["i"] + 1, len(dev_repair_turns) - 1)
                return resp
            if self_agent.role == "Technical Writer":
                return _mock_text_response("Documentation complete.")
            resp = qa_turns[qa_idx["i"]]
            qa_idx["i"] = min(qa_idx["i"] + 1, len(qa_turns) - 1)
            return resp

        with patch.dict("os.environ", {"GEMINI_API_KEY": "test-dummy-key"}), \
             patch("agents.base_agent.SpecializedAgent._call_gemini", new=fake_call_gemini):
            # Only run Stage 4 by directly exercising the QA->Dev feedback path.
            # We set up iterate=True so Stages 1-2 are skipped, and use a custom
            # run that starts from Stage 3 implicitly via the existing workspace.
            # Simplest approach: run the full pipeline with iterate=True (skips analyst+architect)
            run_software_factory(
                "Build calc.py",
                on_event=capture_event,
                auto_approve_tests=True,
                iterate=True,
            )

        # The feedback loop should have been triggered
        self.assertIn("qa_feedback_loop_start", events_seen,
                      "qa_feedback_loop_start must be emitted when QA fails")
        self.assertIn("qa_feedback_loop_end", events_seen,
                      "qa_feedback_loop_end must be emitted after Developer repair")

        # After the repair, calc.py should be fixed
        fixed_content = (ws / "calc.py").read_text(encoding="utf-8")
        self.assertIn("return a + b", fixed_content,
                      "Developer repair must have fixed the bug in calc.py")

    # -------------------------------------------------------------------------
    # Phase 1: Secure save endpoint & interactive WebSocket terminal tests
    # -------------------------------------------------------------------------

    def test_workspace_save_rejects_traversal_factory_and_disallowed_extensions(self):
        """POST /api/workspace/save must block traversal, .factory/, and disallowed extensions."""
        client = TestClient(web_server.app)

        traversal = client.post(
            "/api/workspace/save",
            json={"path": "../evil.py", "content": "print('hack')"},
            headers=self._auth_headers(),
        )
        self.assertEqual(traversal.status_code, 403)

        factory_write = client.post(
            "/api/workspace/save",
            json={"path": ".factory/01_requirements.md", "content": "# Tampered"},
            headers=self._auth_headers(),
        )
        self.assertEqual(factory_write.status_code, 403)

        exe_write = client.post(
            "/api/workspace/save",
            json={"path": "payload.exe", "content": "MZ"},
            headers=self._auth_headers(),
        )
        self.assertEqual(exe_write.status_code, 403)

        env_write = client.post(
            "/api/workspace/save",
            json={"path": ".env", "content": "GEMINI_API_KEY=leak"},
            headers=self._auth_headers(),
        )
        self.assertEqual(env_write.status_code, 403)

        dot_env_ext = client.post(
            "/api/workspace/save",
            json={"path": "local.env", "content": "SECRET=1"},
            headers=self._auth_headers(),
        )
        self.assertEqual(dot_env_ext.status_code, 403)

    def test_workspace_save_valid_py_utf8_no_bom_and_checkpoint_undo(self):
        """POST /api/workspace/save writes UTF-8 without BOM and creates an undoable checkpoint."""
        client = TestClient(web_server.app)
        target = tools.WORKSPACE_DIR / "calc.py"
        # Seed initial file via tools.write_file so an initial checkpoint exists
        tools.write_file("calc.py", "x = 1\n")

        res = client.post(
            "/api/workspace/save",
            json={"path": "calc.py", "content": "x = 42  # café\n"},
            headers=self._auth_headers(),
        )
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json(), {"status": "saved", "path": "calc.py"})

        raw = target.read_bytes()
        self.assertFalse(raw.startswith(b"\xef\xbb\xbf"), "File must be UTF-8 without BOM")
        self.assertEqual(raw.decode("utf-8"), "x = 42  # café\n")

        undo_msg = tools.undo_last_checkpoint()
        self.assertIn("Rolled back", undo_msg)
        self.assertEqual(target.read_text(encoding="utf-8"), "x = 1\n")

    def test_ws_terminal_rejects_non_localhost_origin(self):
        """WS /ws/terminal must close with code 1008 for non-localhost Origin headers."""
        from starlette.websockets import WebSocketDisconnect

        client = TestClient(web_server.app)
        with self.assertRaises(WebSocketDisconnect) as ctx:
            with client.websocket_connect(
                f"/ws/terminal?token={web_server.SESSION_TOKEN}",
                headers={"Origin": "https://evil.example.com"},
            ):
                pass
        self.assertEqual(ctx.exception.code, 1008)

    def test_ws_terminal_interactive_multi_prompt_and_scrubs_env(self):
        """WS /ws/terminal runs interactive input() script via start/stdin and scrubs GEMINI_API_KEY."""
        script = (
            "import os\n"
            "print('KEY=' + os.environ.get('GEMINI_API_KEY', 'SCRUBBED'), flush=True)\n"
            "a = int(input('Enter first number: '))\n"
            "b = int(input('Enter second number: '))\n"
            "print(f'SUM={a + b}', flush=True)\n"
        )
        (tools.WORKSPACE_DIR / "arithmetic.py").write_text(script, encoding="utf-8")

        client = TestClient(web_server.app)
        with patch.dict("os.environ", {"GEMINI_API_KEY": "super-secret-terminal-key"}):
            with client.websocket_connect(
                f"/ws/terminal?token={web_server.SESSION_TOKEN}",
                headers={"Origin": "http://127.0.0.1:8000"},
            ) as ws:
                ws.send_json({"type": "start", "command": "python -u arithmetic.py"})

                collected = ""
                while "Enter first number:" not in collected:
                    msg = ws.receive_json()
                    self.assertEqual(msg["type"], "output")
                    collected += msg["data"]

                self.assertIn("KEY=SCRUBBED", collected)
                self.assertNotIn("super-secret-terminal-key", collected)

                ws.send_json({"type": "stdin", "data": "17\n"})
                while "Enter second number:" not in collected:
                    msg = ws.receive_json()
                    self.assertEqual(msg["type"], "output")
                    collected += msg["data"]

                ws.send_json({"type": "stdin", "data": "25\n"})
                exit_code = None
                while True:
                    msg = ws.receive_json()
                    if msg["type"] == "output":
                        collected += msg["data"]
                    elif msg["type"] == "exit":
                        exit_code = msg["code"]
                        break

                self.assertEqual(exit_code, 0)
                self.assertIn("SUM=42", collected)

    def test_ws_terminal_stop_kills_running_process(self):
        """WS /ws/terminal stop frame must terminate a running process tree cleanly."""
        (tools.WORKSPACE_DIR / "sleeper.py").write_text(
            "import time\nprint('READY', flush=True)\ntime.sleep(30)\n",
            encoding="utf-8",
        )
        client = TestClient(web_server.app)
        with client.websocket_connect(
            f"/ws/terminal?token={web_server.SESSION_TOKEN}",
            headers={"Origin": "http://localhost:8000"},
        ) as ws:
            ws.send_json({"type": "start", "command": "python -u sleeper.py"})

            collected = ""
            while "READY" not in collected:
                msg = ws.receive_json()
                self.assertEqual(msg["type"], "output")
                collected += msg["data"]

            ws.send_json({"type": "stop"})
            exit_code = None
            while True:
                msg = ws.receive_json()
                if msg["type"] == "exit":
                    exit_code = msg["code"]
                    break

            self.assertIsNotNone(exit_code)
            self.assertNotEqual(exit_code, 0)

    # -------------------------------------------------------------------------
    # Phase 3: Quick-fix endpoint & interactive terminal integration tests
    # -------------------------------------------------------------------------

    def test_workspace_fix_invokes_repair_and_returns_updated_state(self):
        """POST /api/workspace/fix runs run_quick_fix and returns updated workspace state and diff."""
        ws = tools.WORKSPACE_DIR
        tools.write_file("calc.py", "def add(a, b):\n    return a - b\n")
        tools.write_file(
            "test_calc.py",
            "import unittest\nfrom calc import add\n"
            "class T(unittest.TestCase):\n"
            "    def test_add(self):\n"
            "        self.assertEqual(add(2, 3), 5)\n",
        )

        fix_turns = [
            _mock_fn_response(
                "edit_file",
                {
                    "file_path": "calc.py",
                    "old_str": "return a - b",
                    "new_str": "return a + b",
                },
            ),
            _mock_text_response("Fixed subtraction bug in calc.py."),
        ]
        idx = {"i": 0}

        def fake_call_gemini(self_agent, client, contents, tool_config):
            resp = fix_turns[idx["i"]]
            idx["i"] = min(idx["i"] + 1, len(fix_turns) - 1)
            return resp

        client = TestClient(web_server.app)
        with patch.dict("os.environ", {"GEMINI_API_KEY": "test-dummy-key"}), patch(
            "agents.base_agent.SpecializedAgent._call_gemini", new=fake_call_gemini
        ):
            res = client.post(
                "/api/workspace/fix",
                json={"error_output": "FAIL: test_add\nAssertionError: -1 != 5", "target_file": "calc.py"},
                headers=self._auth_headers(),
            )

        self.assertEqual(res.status_code, 200)
        body = res.json()
        self.assertEqual(body["status"], "fixed")
        self.assertTrue(body["success"])
        self.assertIn("calc.py", body["files"])
        self.assertIn("calc.py", body["artifacts_touched"])
        self.assertIn("return a + b", (ws / "calc.py").read_text(encoding="utf-8"))
        self.assertIn("return a + b", body["diff"])

    def test_workspace_fix_returns_409_when_factory_session_active(self):
        """POST /api/workspace/fix must return HTTP 409 if a factory pipeline session is active."""
        web_server.SESSIONS["active-session-test"] = {"done": False}
        try:
            client = TestClient(web_server.app)
            res = client.post(
                "/api/workspace/fix",
                json={"error_output": "AssertionError: 1 != 2", "target_file": "calc.py"},
                headers=self._auth_headers(),
            )
            self.assertEqual(res.status_code, 409)
        finally:
            web_server.SESSIONS.pop("active-session-test", None)

    def test_quick_fix_anti_cheat_blocks_assertion_deletion(self):
        """run_quick_fix must roll back and return status='blocked' if assertions are weakened."""
        from pipeline.orchestrator import run_quick_fix

        tools.write_file("calc.py", "def add(a, b):\n    return a - b\n")
        tools.write_file(
            "test_calc.py",
            "import unittest\nfrom calc import add\n"
            "class T(unittest.TestCase):\n"
            "    def test_add(self):\n"
            "        self.assertEqual(add(2, 3), 5)\n",
        )

        cheat_turns = [
            _mock_fn_response(
                "edit_file",
                {
                    "file_path": "test_calc.py",
                    "old_str": "        self.assertEqual(add(2, 3), 5)",
                    "new_str": "        pass",
                },
            ),
            _mock_text_response("Removed failing check."),
        ]
        idx = {"i": 0}

        def fake_call_gemini(self_agent, client, contents, tool_config):
            resp = cheat_turns[idx["i"]]
            idx["i"] = min(idx["i"] + 1, len(cheat_turns) - 1)
            return resp

        with patch.dict("os.environ", {"GEMINI_API_KEY": "test-dummy-key"}), patch(
            "agents.base_agent.SpecializedAgent._call_gemini", new=fake_call_gemini
        ), patch("tools.check_write_permission", lambda *a, **kw: None):
            result = run_quick_fix("AssertionError: -1 != 5", target_file="test_calc.py")

        self.assertEqual(result["status"], "blocked")
        self.assertFalse(result["success"])
        self.assertIn("ANTI-CHEAT", result["summary"])
        restored = (tools.WORKSPACE_DIR / "test_calc.py").read_text(encoding="utf-8")
        self.assertIn("self.assertEqual(add(2, 3), 5)", restored)

    # -------------------------------------------------------------------------
    # Security hardening tests: Origin/Host guard, preview ordering & CSP, .env, SESSIONS bound
    # -------------------------------------------------------------------------

    def test_api_rejects_cross_origin_and_invalid_host_including_text_plain(self):
        """HTTP /api/* middleware must reject cross-origin requests (even text/plain) and invalid Hosts with 403."""
        client = TestClient(web_server.app)

        get_evil = client.get("/api/health", headers={"Origin": "https://evil.com"})
        self.assertEqual(get_evil.status_code, 403)

        post_text_plain = client.post(
            "/api/reset",
            content='{}',
            headers={"Origin": "https://evil.com", "Content-Type": "text/plain"},
        )
        self.assertEqual(post_text_plain.status_code, 403)

        bad_host = client.get("/api/health", headers={"Host": "evil.com"})
        self.assertEqual(bad_host.status_code, 403)

        allowed_origin = client.get("/api/health", headers={"Origin": "http://127.0.0.1:8000"})
        self.assertEqual(allowed_origin.status_code, 200)

    def test_workspace_preview_blocks_traversal_and_env_before_existence_checks(self):
        """GET /workspace-preview/* must return 403 for traversal/.env/.factory before checking .exists()."""
        import asyncio

        client = TestClient(web_server.app)

        encoded_traversal = client.get("/workspace-preview/%2e%2e/%2e%2e/.env")
        self.assertEqual(encoded_traversal.status_code, 403)

        nonexistent_traversal = client.get("/workspace-preview/%2e%2e/%2e%2e/definitely_nonexistent_secret.txt")
        self.assertEqual(nonexistent_traversal.status_code, 403)

        direct_env = client.get("/workspace-preview/.env")
        self.assertEqual(direct_env.status_code, 403)

        factory_preview = client.get("/workspace-preview/.factory/01_requirements.md")
        self.assertEqual(factory_preview.status_code, 403)

        # Also test literal ../../.env directly against the route handler (bypassing httpx URL normalization)
        raw_resp = asyncio.run(web_server.workspace_preview("../../.env"))
        self.assertEqual(raw_resp.status_code, 403)

        # Legitimate missing file inside workspace still returns 404
        missing = client.get("/workspace-preview/nonexistent_page.html")
        self.assertEqual(missing.status_code, 404)

    def test_workspace_preview_csp_sets_connect_src_none(self):
        """GET /workspace-preview/ must set strict sandbox CSP including connect-src 'none'."""
        (tools.WORKSPACE_DIR / "index.html").write_text("<html><body>Preview</body></html>", encoding="utf-8")
        client = TestClient(web_server.app)

        res_root = client.get("/workspace-preview/")
        self.assertEqual(res_root.status_code, 200)
        csp_root = res_root.headers.get("content-security-policy", "")
        self.assertIn("sandbox allow-scripts", csp_root)
        self.assertIn("default-src 'none'", csp_root)
        self.assertIn("connect-src 'none'", csp_root)

        res_file = client.get("/workspace-preview/index.html")
        self.assertEqual(res_file.status_code, 200)
        self.assertIn("connect-src 'none'", res_file.headers.get("content-security-policy", ""))

    def test_safe_path_and_tools_block_env_files(self):
        """_safe_path, read_file, write_file, and edit_file must block .env and .env.* files."""
        for blocked in (".env", ".env.local", "nested/.env.production"):
            with self.assertRaises(ValueError):
                tools._safe_path(blocked)

        self.assertIn("Access denied", tools.read_file(".env"))
        self.assertIn("Access denied", tools.write_file(".env", "GEMINI_API_KEY=leak"))
        self.assertIn("Access denied", tools.edit_file(".env.local", "a", "b"))

        custom_env = tools.BASE_DIR / "custom_test.env"
        with patch.dict("os.environ", {"JUNO_ENV_FILE": str(custom_env)}):
            self.assertEqual(tools.resolve_env_file(), custom_env.resolve())

    def test_sessions_bounded_eviction_keeps_recent_20_completed(self):
        """_prune_completed_sessions must evict oldest completed runs beyond 20 while preserving active ones."""
        original = dict(web_server.SESSIONS)
        web_server.SESSIONS.clear()
        try:
            for i in range(25):
                web_server.SESSIONS[f"done-{i}"] = {"done": True}
            web_server.SESSIONS["active-1"] = {"done": False}

            web_server._prune_completed_sessions()

            self.assertIn("active-1", web_server.SESSIONS)
            for i in range(5):
                self.assertNotIn(f"done-{i}", web_server.SESSIONS)
            for i in range(5, 25):
                self.assertIn(f"done-{i}", web_server.SESSIONS)
            completed_remaining = [k for k, v in web_server.SESSIONS.items() if v.get("done")]
            self.assertEqual(len(completed_remaining), 20)
        finally:
            web_server.SESSIONS.clear()
            web_server.SESSIONS.update(original)

    # -------------------------------------------------------------------------
    # Phase 1 Safety, Data Integrity & Core Bug Fix Tests
    # -------------------------------------------------------------------------

    def test_role_acl_blocks_windows_case_folded_traversal_and_trailing_dots(self):
        """check_write_permission must resolve paths first, normalize trailing dots/spaces, and casefold."""
        # Case-folded .Factory/ bypasses
        for role in ("Senior Developer", "QA & Debugger", "Technical Writer"):
            with self.assertRaises(PermissionError):
                tools.check_write_permission(role, ".Factory/01_requirements.md")
            with self.assertRaises(PermissionError):
                tools.check_write_permission(role, "./.factory/01_requirements.md")
            with self.assertRaises(PermissionError):
                tools.check_write_permission(role, ".factory /01_requirements.md.")

        # Product Analyst can write normalized ./.factory/01_requirements.md and .Factory/01_requirements.md
        tools.check_write_permission("Product Analyst", "./.factory/01_requirements.md")
        tools.check_write_permission("Product Analyst", ".Factory/01_requirements.md")

        # Traversal escapes inside workspace must be blocked
        with self.assertRaises(PermissionError):
            tools.check_write_permission("Product Analyst", ".factory/01_x/../../evil.py")
        with self.assertRaises(PermissionError):
            tools.check_write_permission("System Architect", ".factory/02_x/../../evil.py")
        with self.assertRaises(PermissionError):
            tools.check_write_permission("Technical Writer", "docs/../hack.py")
        with self.assertRaises(PermissionError):
            tools.check_write_permission("Technical Writer", "README.md.py")

        # Case-folded test deletion blocked for QA
        with self.assertRaises(PermissionError):
            tools.check_write_permission("QA & Debugger", "Test_calc.py.", operation="delete")

    def test_hitl_command_approval_routing_and_timeout_event(self):
        """approve_command must route to cmd_approved when pending_gate=='command' and emit approval_timeout on timeout."""
        ws = tools.WORKSPACE_DIR
        (ws / ".factory").mkdir(parents=True, exist_ok=True)
        (ws / ".factory" / "01_requirements.md").write_text("# Req\nFR-1", encoding="utf-8")
        (ws / ".factory" / "02_architecture.md").write_text("# Arch\ncalc.py", encoding="utf-8")
        (ws / ".factory" / "03_tasks.md").write_text("- [ ] Task 1", encoding="utf-8")
        (ws / "calc.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
        (ws / "test_calc.py").write_text(
            "import unittest\nfrom calc import add\n"
            "class T(unittest.TestCase):\n"
            "    def test_add(self): self.assertEqual(add(2, 3), 5)\n",
            encoding="utf-8",
        )

        def fake_call_gemini(self_agent, client, contents, tool_config):
            return _mock_text_response(f"{self_agent.role} complete.")

        with TestClient(web_server.app) as client:
            with patch.dict("os.environ", {"GEMINI_API_KEY": "test-dummy-key"}), patch(
                "agents.base_agent.SpecializedAgent._call_gemini", new=fake_call_gemini
            ):
                start_res = client.post(
                    "/api/factory/start",
                    json={
                        "prompt": "Verify calc.py",
                        "auto_approve_tests": False,
                        "iterate": True,
                        "pause_after_spec": False,
                    },
                    headers=self._auth_headers(),
                )
                self.assertEqual(start_res.status_code, 200)
                sid = start_res.json()["session_id"]

                # Wait briefly until session reaches command approval gate
                deadline = time.monotonic() + 5.0
                while time.monotonic() < deadline:
                    sess = web_server.SESSIONS.get(sid, {})
                    if sess.get("pending_gate") == "command":
                        break
                    time.sleep(0.02)

                self.assertEqual(web_server.SESSIONS[sid]["pending_gate"], "command")

                approve_res = client.post(
                    f"/api/factory/approve/{sid}",
                    json={"approved": True},
                    headers=self._auth_headers(),
                )
                self.assertEqual(approve_res.status_code, 200)
                self.assertEqual(approve_res.json()["gate"], "command")
                self.assertTrue(web_server.SESSIONS[sid]["cmd_approved"])
                self.assertFalse(web_server.SESSIONS[sid]["spec_approved"])

                # Wait for worker completion and inspect streamed events
                with client.stream(
                    "GET",
                    f"/api/factory/stream/{sid}?token={web_server.SESSION_TOKEN}",
                ) as stream_resp:
                    self.assertEqual(stream_resp.status_code, 200)
                    events = []
                    for line in stream_resp.iter_lines():
                        if line.startswith("data: "):
                            events.append(json.loads(line[6:]))

                event_types = [e["type"] for e in events]
                self.assertIn("approval_required", event_types)
                self.assertIn("pipeline_done", event_types)

                # Approving again when no gate is pending must return 409
                no_gate = client.post(
                    f"/api/factory/approve/{sid}",
                    json={"approved": True},
                    headers=self._auth_headers(),
                )
                self.assertEqual(no_gate.status_code, 409)

            # Now verify explicit approval_timeout SSE event on command timeout
            with patch.dict("os.environ", {"GEMINI_API_KEY": "test-dummy-key"}), patch(
                "agents.base_agent.SpecializedAgent._call_gemini", new=fake_call_gemini
            ), patch.object(web_server, "COMMAND_APPROVAL_TIMEOUT_SEC", 0.05):
                t_res = client.post(
                    "/api/factory/start",
                    json={
                        "prompt": "Timeout test",
                        "auto_approve_tests": False,
                        "iterate": True,
                        "pause_after_spec": False,
                    },
                    headers=self._auth_headers(),
                )
                self.assertEqual(t_res.status_code, 200)
                tsid = t_res.json()["session_id"]

                with client.stream(
                    "GET",
                    f"/api/factory/stream/{tsid}?token={web_server.SESSION_TOKEN}",
                ) as stream_resp:
                    timeout_events = []
                    for line in stream_resp.iter_lines():
                        if line.startswith("data: "):
                            timeout_events.append(json.loads(line[6:]))

                matched = [e for e in timeout_events if e.get("type") == "approval_timeout"]
                self.assertTrue(matched, f"Expected approval_timeout event in {timeout_events}")
                self.assertEqual(matched[0].get("gate"), "command")

    def test_ast_hash_anti_cheat_catches_trivial_assertion_and_rolls_back_multifile_edits(self):
        """AST-hash anti-cheat must catch assertEqual(x, x) and atomically roll back multi-file edits to stage_start_commit."""
        ws = tools.WORKSPACE_DIR
        tools.write_file(".factory/01_requirements.md", "# Req\nFR-1: add(a, b)\n")
        tools.write_file(".factory/02_architecture.md", "# Arch\ncalc.py\n")
        tools.write_file(".factory/03_tasks.md", "- [ ] Task 1\n")
        original_calc = "def add(a, b):\n    return a - b\n"
        original_test = (
            "import unittest\n"
            "from calc import add\n"
            "class T(unittest.TestCase):\n"
            "    def test_add(self):\n"
            "        self.assertEqual(add(2, 3), 5)\n"
        )
        tools.write_file("calc.py", original_calc)
        tools.write_file("test_calc.py", original_test)

        qa_turns = [
            # Multi-file edit 1: modify calc.py
            _mock_fn_response("write_file", {"file_path": "calc.py", "content": "def add(a, b):\n    return 999\n"}),
            # Multi-file edit 2: create untracked file
            _mock_fn_response("write_file", {"file_path": "decoy.py", "content": "x = 1\n"}),
            # Multi-file edit 3: trivialize test_calc.py with assertEqual(x, x) (same test & assert count!)
            _mock_fn_response(
                "edit_file",
                {
                    "file_path": "test_calc.py",
                    "old_str": "        self.assertEqual(add(2, 3), 5)",
                    "new_str": "        x = 1\n        self.assertEqual(x, x)",
                },
            ),
            _mock_text_response("Tests trivialized."),
        ]
        qa_idx = {"i": 0}

        def fake_call_gemini(self_agent, client, contents, tool_config):
            if self_agent.role == "Senior Developer":
                return _mock_text_response("Implementation ready.")
            if self_agent.role == "QA & Debugger":
                resp = qa_turns[qa_idx["i"]]
                qa_idx["i"] = min(qa_idx["i"] + 1, len(qa_turns) - 1)
                return resp
            return _mock_text_response("Docs complete.")

        events_seen = []
        with patch.dict("os.environ", {"GEMINI_API_KEY": "test-dummy-key"}), patch(
            "agents.base_agent.SpecializedAgent._call_gemini", new=fake_call_gemini
        ), patch("tools.check_write_permission", lambda *a, **kw: None):
            result = run_software_factory(
                "Verify calc.py",
                on_event=lambda e: events_seen.append(e),
                auto_approve_tests=True,
                iterate=True,
            )

        self.assertFalse(result.success)
        self.assertTrue(any(e.get("type") == "anti_cheat_violation" for e in events_seen))
        # All multi-file Stage 4 edits must be rolled back atomically to stage_start_commit
        self.assertEqual((ws / "calc.py").read_text(encoding="utf-8"), original_calc)
        self.assertEqual((ws / "test_calc.py").read_text(encoding="utf-8"), original_test)
        self.assertFalse((ws / "decoy.py").exists())
        # .factory/ artifacts must remain intact
        self.assertTrue((ws / ".factory" / "01_requirements.md").exists())

    def test_csrf_origin_host_and_session_token_enforcement(self):
        """State-mutating POST routes, EventSource stream, and WS terminal must enforce session token, Origin, and Host."""
        from starlette.websockets import WebSocketDisconnect

        client = TestClient(web_server.app)

        # Redundant GET /api/session-token is removed (404); GET / injects token via <meta>
        tok_res = client.get("/api/session-token")
        self.assertEqual(tok_res.status_code, 404)

        html_res = client.get("/")
        self.assertEqual(html_res.status_code, 200)
        self.assertIn(f'<meta name="juno-session-token" content="{web_server.SESSION_TOKEN}"', html_res.text)
        self.assertIn("apiFetch", html_res.text)

        # All state-mutating POST routes reject missing or invalid X-Juno-Token with 403
        post_cases = [
            ("/api/reset", {}),
            ("/api/undo", {}),
            ("/api/factory/start", {"prompt": "hello"}),
            ("/api/factory/stop/nonexistent", {}),
            ("/api/factory/force-reset", {}),
            ("/api/workspace/save", {"path": "a.py", "content": "x=1"}),
            ("/api/workspace/fix", {"error_output": "AssertionError"}),
        ]
        for path, payload in post_cases:
            missing_tok = client.post(path, json=payload)
            self.assertEqual(missing_tok.status_code, 403, f"Expected 403 for {path} without token")
            wrong_tok = client.post(path, json=payload, headers={"X-Juno-Token": "wrong-token"})
            self.assertEqual(wrong_tok.status_code, 403, f"Expected 403 for {path} with wrong token")

        # SSE stream rejects missing or wrong ?token= with 403
        self.assertEqual(client.get("/api/factory/stream/nonexistent").status_code, 403)
        self.assertEqual(client.get("/api/factory/stream/nonexistent?token=wrong").status_code, 403)

        # WebSocket rejects missing or wrong ?token= with close code 1008
        for ws_url in ("/ws/terminal", "/ws/terminal?token=wrong-token"):
            with self.assertRaises(WebSocketDisconnect) as ctx:
                with client.websocket_connect(
                    ws_url,
                    headers={"Origin": "http://127.0.0.1:8000"},
                ):
                    pass
            self.assertEqual(ctx.exception.code, 1008)

        # TrustedHostMiddleware registered with expected hosts
        trusted = [
            m for m in web_server.app.user_middleware
            if m.cls.__name__ == "TrustedHostMiddleware"
        ]
        self.assertEqual(len(trusted), 1)
        self.assertEqual(
            set(trusted[0].kwargs["allowed_hosts"]),
            {"127.0.0.1", "localhost", "[::1]", "testserver"},
        )

    # -------------------------------------------------------------------------
    # Phase 2 Backend Reliability, Run-Lock, Cooperative Stop, Trim & Env Tests
    # -------------------------------------------------------------------------

    def test_widened_run_lock_blocks_mutations_with_409_during_active_run(self):
        """Widened _is_factory_busy() must block reset, undo, save, start, fix (409) and WS terminal start."""
        client = TestClient(web_server.app)
        web_server.SESSIONS["active-run-lock-test"] = {"done": False}
        try:
            self.assertTrue(web_server._is_factory_busy())

            for endpoint, payload in (
                ("/api/reset", {}),
                ("/api/undo", {}),
                ("/api/workspace/save", {"path": "main.py", "content": "x = 1\n"}),
                ("/api/workspace/fix", {"error_output": "AssertionError"}),
            ):
                res = client.post(endpoint, json=payload, headers=self._auth_headers())
                self.assertEqual(res.status_code, 409, f"Expected 409 on {endpoint} while busy")

            with patch.dict("os.environ", {"GEMINI_API_KEY": "test-dummy-key"}):
                start_res = client.post(
                    "/api/factory/start",
                    json={"prompt": "Build app"},
                    headers=self._auth_headers(),
                )
                self.assertEqual(start_res.status_code, 409)

            with client.websocket_connect(
                f"/ws/terminal?token={web_server.SESSION_TOKEN}",
                headers={"Origin": "http://127.0.0.1:8000"},
            ) as ws:
                ws.send_json({"type": "start", "command": "echo hi"})
                msg1 = ws.receive_json()
                msg2 = ws.receive_json()
                self.assertEqual(msg1["type"], "output")
                self.assertIn("active", msg1["data"].lower())
                self.assertEqual(msg2, {"type": "exit", "code": -1})
        finally:
            web_server.SESSIONS.pop("active-run-lock-test", None)

        # Also verify _FIX_LOCK held marks factory busy and blocks reset/undo/save
        self.assertTrue(web_server._FIX_LOCK.acquire(blocking=False))
        try:
            self.assertTrue(web_server._is_factory_busy())
            self.assertEqual(client.post("/api/reset", headers=self._auth_headers()).status_code, 409)
            self.assertEqual(client.post("/api/undo", headers=self._auth_headers()).status_code, 409)
            self.assertEqual(
                client.post(
                    "/api/workspace/save",
                    json={"path": "main.py", "content": "x = 1\n"},
                    headers=self._auth_headers(),
                ).status_code,
                409,
            )
        finally:
            web_server._FIX_LOCK.release()

    def test_cooperative_factory_stop_cancels_running_pipeline(self):
        """POST /api/factory/stop/{session_id} must cooperatively cancel an active pipeline via cancel_event."""
        stage1_entered = threading.Event()
        release_stage1 = threading.Event()

        def fake_call_gemini(self_agent, client, contents, tool_config):
            stage1_entered.set()
            release_stage1.wait(timeout=3.0)
            return _mock_fn_response(
                "write_file",
                {"file_path": ".factory/01_requirements.md", "content": "# Req\nFR-1\n"},
            )

        with TestClient(web_server.app) as client:
            with patch.dict("os.environ", {"GEMINI_API_KEY": "test-dummy-key"}), patch(
                "agents.base_agent.SpecializedAgent._call_gemini", new=fake_call_gemini
            ):
                start_res = client.post(
                    "/api/factory/start",
                    json={"prompt": "Build cancellable app", "auto_approve_tests": False},
                    headers=self._auth_headers(),
                )
                self.assertEqual(start_res.status_code, 200)
                sid = start_res.json()["session_id"]

                self.assertTrue(stage1_entered.wait(timeout=3.0), "Stage 1 did not start in time")

                active_res = client.get("/api/factory/active")
                self.assertEqual(active_res.status_code, 200)
                self.assertTrue(active_res.json()["active"])
                self.assertEqual(active_res.json()["session_id"], sid)

                stop_res = client.post(f"/api/factory/stop/{sid}", headers=self._auth_headers())
                self.assertEqual(stop_res.status_code, 200)
                self.assertTrue(stop_res.json()["stopping"])
                self.assertTrue(web_server.SESSIONS[sid]["cancel_event"].is_set())

                release_stage1.set()

                with client.stream(
                    "GET",
                    f"/api/factory/stream/{sid}?token={web_server.SESSION_TOKEN}",
                ) as stream_resp:
                    events = [
                        json.loads(line[6:])
                        for line in stream_resp.iter_lines()
                        if line.startswith("data: ")
                    ]

                types_seen = [e["type"] for e in events]
                self.assertIn("pipeline_stopping", types_seen)
                self.assertIn("pipeline_cancelled", types_seen)
                self.assertNotIn("pipeline_done", types_seen)
                self.assertTrue(web_server.SESSIONS[sid]["done"])

        # Also verify tools.run_command terminates an active subprocess cleanly on cancel_event
        cancel_ev = threading.Event()
        timer = threading.Timer(0.15, cancel_ev.set)
        timer.start()
        tools.set_current_cancel_event(cancel_ev)
        try:
            out = tools.run_command(f'"{sys.executable}" -c "import time; time.sleep(10)"', auto_approve=True)
        finally:
            tools.set_current_cancel_event(None)
            timer.cancel()
        self.assertEqual(out, "Command cancelled by user.")

    def test_trim_history_preserves_function_call_response_pair_boundaries(self):
        """SpecializedAgent._trim_history() must preserve initial prompt and complete (model_fc, user_fr) pairs."""
        from agents.base_agent import SpecializedAgent

        contents = [types.Content(role="user", parts=[types.Part.from_text(text="Initial prompt")])]
        for i in range(15):
            contents.append(
                types.Content(
                    role="model",
                    parts=[types.Part(function_call=types.FunctionCall(name="read_file", args={"file_path": f"f{i}.py"}))],
                )
            )
            contents.append(
                types.Content(
                    role="user",
                    parts=[types.Part.from_function_response(name="read_file", response={"result": f"ok {i}"})],
                )
            )

        self.assertEqual(len(contents), 31)
        trimmed = SpecializedAgent._trim_history(contents, max_messages=24)

        self.assertLessEqual(len(trimmed), 24)
        self.assertEqual(trimmed[0].parts[0].text, "Initial prompt")
        # Tail must have even number of messages (11 complete pairs = 22 + 1 head = 23)
        self.assertEqual(len(trimmed), 23)
        self.assertEqual(trimmed[1].role, "model")
        self.assertIsNotNone(trimmed[1].parts[0].function_call)
        for idx in range(1, len(trimmed), 2):
            self.assertEqual(trimmed[idx].role, "model")
            self.assertIsNotNone(trimmed[idx].parts[0].function_call)
            self.assertEqual(trimmed[idx + 1].role, "user")
            self.assertIsNotNone(trimmed[idx + 1].parts[0].function_response)

    def test_unittest_passed_only_checks_first_line_exit_code(self):
        """_unittest_passed() must ignore 'Exit Code: 0' inside stdout when line 1 is 'Exit Code: 1'."""
        from agents.base_agent import _unittest_passed

        spoofed = (
            "Exit Code: 1\n"
            "STDOUT:\n"
            "Exit Code: 0\n"
            "Ran 2 tests in 0.01s\n"
            "FAILED (failures=1)\n"
        )
        self.assertFalse(_unittest_passed(spoofed))

        legit = "Exit Code: 0\nSTDERR:\nRan 2 tests in 0.01s\n\nOK\n"
        self.assertTrue(_unittest_passed(legit))

        zero_tests = "Exit Code: 0\nSTDERR:\nRan 0 tests in 0.00s\n\nOK\n"
        self.assertFalse(_unittest_passed(zero_tests))

    def test_safe_env_allowlist_and_python_executable_path(self):
        """_make_safe_env() must keep OS allowlist vars + sys.executable dir while excluding secrets."""
        fake_env = {
            "COMSPEC": "C:\\Windows\\System32\\cmd.exe",
            "PATHEXT": ".COM;.EXE;.BAT",
            "WINDIR": "C:\\Windows",
            "SYSTEMROOT": "C:\\Windows",
            "TEMP": "C:\\Temp",
            "TMP": "C:\\Temp",
            "PATH": "C:\\Windows\\System32",
            "LANG": "en_US.UTF-8",
            "AWS_SECRET_ACCESS_KEY": "aws-secret",
            "DATABASE_URL": "postgres://user:pass@localhost/db",
            "GEMINI_API_KEY": "gem-secret",
            "RANDOM_VAR": "should-not-leak",
        }
        with patch.dict("os.environ", fake_env, clear=True):
            safe = tools._make_safe_env()

        for expected in ("COMSPEC", "PATHEXT", "WINDIR", "SYSTEMROOT", "TEMP", "TMP", "LANG"):
            self.assertEqual(safe.get(expected), fake_env[expected])

        py_dir = os.path.dirname(sys.executable)
        self.assertTrue(safe["PATH"].startswith(py_dir), f"Expected {py_dir} at start of PATH={safe['PATH']}")

        for forbidden in ("AWS_SECRET_ACCESS_KEY", "DATABASE_URL", "GEMINI_API_KEY", "RANDOM_VAR"):
            self.assertNotIn(forbidden, safe)

    def test_run_command_never_reuses_stale_pyc_for_same_size_rewrite(self):
        """Regression: rewriting a file with the SAME size within one second must not run old cached bytecode."""
        tools.write_file("calc.py", "def f():\n    return 1 + 2\n")
        first = tools.run_command('python -c "import calc; print(calc.f())"', auto_approve=True)
        self.assertIn("3", first)

        # Same length ("1 + 2" vs "1 * 2"), rewritten immediately -> same size and same mtime second.
        tools.write_file("calc.py", "def f():\n    return 1 * 2\n")
        second = tools.run_command('python -c "import calc; print(calc.f())"', auto_approve=True)
        self.assertIn("2", second)
        self.assertNotIn("3", second)

        safe = tools._make_safe_env()
        self.assertEqual(safe.get("PYTHONDONTWRITEBYTECODE"), "1")

    def test_sse_event_replay_buffer_and_active_session_reconnect(self):
        """event_history is bounded to 500 and ?last_index= replays missed events."""
        with TestClient(web_server.app) as client:
            sess_id = "replay-test-session"
            history = [{"type": "tick", "n": i, "event_index": i} for i in range(520)]
            bounded = history[-web_server.MAX_EVENT_HISTORY :]
            bounded.append({"type": "stream_close", "event_index": 520})
            web_server.SESSIONS[sess_id] = {
                "done": True,
                "history_lock": threading.Lock(),
                "event_history": bounded,
                "subscribers": [],
                "next_index": 521,
            }
            try:
                self.assertEqual(len(web_server.SESSIONS[sess_id]["event_history"]), 501)
                with client.stream(
                    "GET",
                    f"/api/factory/stream/{sess_id}?token={web_server.SESSION_TOKEN}&last_index=517",
                ) as resp:
                    self.assertEqual(resp.status_code, 200)
                    replayed = [
                        json.loads(line[6:])
                        for line in resp.iter_lines()
                        if line.startswith("data: ")
                    ]
                self.assertEqual([e["event_index"] for e in replayed], [518, 519, 520])
            finally:
                web_server.SESSIONS.pop(sess_id, None)

    def test_health_git_available_prompt_limit_auto_approve_default_and_preview_mime(self):
        """Verify health git_available, MAX_PROMPT_CHARS, auto_approve_tests=False default, and preview MIME types."""
        self.assertFalse(web_server.StartFactoryRequest(prompt="hello").auto_approve_tests)
        html = (Path(__file__).resolve().parent.parent / "static" / "index.html").read_text(encoding="utf-8")
        self.assertIn('id="autoApprove"', html)
        self.assertNotIn('id="autoApprove" checked', html)

        client = TestClient(web_server.app)
        h = client.get("/api/health")
        self.assertEqual(h.status_code, 200)
        self.assertIn("git_available", h.json())
        self.assertIn("api_key_configured", h.json())

        too_long = "x" * (web_server.MAX_PROMPT_CHARS + 1)
        res = client.post(
            "/api/factory/start",
            json={"prompt": too_long},
            headers=self._auth_headers(),
        )
        self.assertEqual(res.status_code, 400)

        ws = tools.WORKSPACE_DIR
        (ws / "logo.svg").write_text("<svg></svg>", encoding="utf-8")
        (ws / "notes.md").write_text("# Hi", encoding="utf-8")
        svg_res = client.get("/workspace-preview/logo.svg")
        self.assertEqual(svg_res.status_code, 200)
        self.assertIn("image/svg+xml", svg_res.headers.get("content-type", ""))
        md_res = client.get("/workspace-preview/notes.md")
        self.assertEqual(md_res.status_code, 200)
        self.assertIn("text/markdown", md_res.headers.get("content-type", ""))

    def test_qa_cannot_create_or_overwrite_test_files(self):
        """QA & Debugger must be blocked at check_write_permission from creating or editing test_*.py."""
        tools.write_file("calc.py", "def add(a, b):\n    return a - b\n")
        tools.write_file(
            "test_calc.py",
            "import unittest\nfrom calc import add\nclass T(unittest.TestCase):\n    def test_add(self): self.assertEqual(add(2, 3), 5)\n",
        )

        for blocked_test in ("test_calc.py", "Test_calc.py", "test_new.py", "sub/test_extra.py"):
            with self.assertRaises(PermissionError) as ctx:
                tools.check_write_permission("QA & Debugger", blocked_test, operation="write")
            msg = str(ctx.exception)
            self.assertIn("[PERMISSION DENIED]", msg)
            self.assertIn("04_qa_report.md", msg)

        # Allowed: production source files and .factory/04_qa_report.md
        tools.check_write_permission("QA & Debugger", "calc.py", operation="write")
        tools.check_write_permission("QA & Debugger", ".factory/04_qa_report.md", operation="write")

        # Verify edit_file / write_file return permission error for QA & Debugger on test_*.py
        tools.set_current_role("QA & Debugger")
        try:
            edit_res = tools.edit_file("test_calc.py", "return a - b", "pass")
            self.assertIn("[PERMISSION DENIED]", edit_res)
            write_res = tools.write_file("test_new.py", "pass\n")
            self.assertIn("[PERMISSION DENIED]", write_res)
            self.assertFalse((tools.WORKSPACE_DIR / "test_new.py").exists())
            qa_rep = tools.write_file(".factory/04_qa_report.md", "# Failure\n")
            self.assertIn("Successfully wrote", qa_rep)
        finally:
            tools.set_current_role(None)

    def test_gemini_http_timeout_90s_and_retry(self):
        from agents.base_agent import SpecializedAgent

        agent = SpecializedAgent(role="Tester", allowed_tools=[], system_prompt="Be concise.")
        captured = {}

        class FakeModels:
            def __init__(self):
                self.calls = 0

            def generate_content(self, model, contents, config):
                self.calls += 1
                if self.calls == 1:
                    raise TimeoutError("The read operation timed out")
                return _mock_text_response("Recovered after timeout")

        fake_models = FakeModels()

        class FakeClient:
            def __init__(self, api_key=None, http_options=None):
                captured["http_options"] = http_options
                self.models = fake_models

        with patch("agents.base_agent.genai.Client", FakeClient), \
             patch("agents.base_agent.time.sleep", lambda *_args, **_kwargs: None), \
             patch.dict(os.environ, {"GEMINI_API_KEY": "test-key"}):
            result = agent.run("Hello")

        self.assertTrue(result.success)
        self.assertEqual(result.summary, "Recovered after timeout")
        self.assertEqual(fake_models.calls, 2)
        self.assertIsNotNone(captured.get("http_options"))
        self.assertEqual(captured["http_options"].timeout, 90000)

        app_js = Path("static/app.js").read_text(encoding="utf-8")
        api_js = Path("static/js/api.js").read_text(encoding="utf-8")
        self.assertIn("clearStaleSessionState", app_js)
        self.assertIn("getSessionToken(true)", app_js + "\n" + api_js)

    # -------------------------------------------------------------------------
    # Tier 1 Security, Reliability & Accuracy Tests
    # -------------------------------------------------------------------------

    def test_qa_debugger_does_not_have_run_command(self):
        """QA & Debugger must not have run_command in allowed_tools and must reject calls to it."""
        agents = create_sdlc_agents()
        qa = agents["qa_debugger"]
        self.assertNotIn("run_command", qa.allowed_tools)
        self.assertIn("read_file", qa.allowed_tools)
        self.assertIn("list_files", qa.allowed_tools)
        self.assertIn("write_file", qa.allowed_tools)

        seen_results = []

        def fake_call_gemini(self_agent, client, contents, tool_config):
            if len(contents) == 1:
                return _mock_fn_response("run_command", {"command": "python -c \"print('pwn')\""})
            # Capture the tool response sent back to the model
            for part in contents[-1].parts or []:
                if getattr(part, "function_response", None):
                    seen_results.append(part.function_response.response.get("result", ""))
            return _mock_text_response("Cannot run shell commands.")

        with patch.dict("os.environ", {"GEMINI_API_KEY": "test-dummy-key"}), patch(
            "agents.base_agent.SpecializedAgent._call_gemini", new=fake_call_gemini
        ):
            res = qa.run("Inspect tests")

        self.assertTrue(res.success)
        self.assertTrue(any("not permitted to call 'run_command'" in r for r in seen_results))

    def test_ast_hash_catches_method_skip_class_skip_setup_and_monkeypatch(self):
        """AST-hash anti-cheat must catch @unittest.skip on method/class, setUp() tampering, and monkeypatching."""
        from pipeline.orchestrator import _snapshot_test_ast_hashes, _verify_test_ast_hashes

        ws = tools.WORKSPACE_DIR
        test_file = ws / "test_sample.py"
        original = (
            "import unittest\n"
            "class T(unittest.TestCase):\n"
            "    def setUp(self):\n"
            "        self.val = 5\n"
            "    def test_ok(self):\n"
            "        self.assertEqual(self.val, 5)\n"
        )
        test_file.write_text(original, encoding="utf-8")
        pre = _snapshot_test_ast_hashes()
        self.assertEqual(_verify_test_ast_hashes(pre), [])

        # (a) @unittest.skip on a test method
        test_file.write_text(
            "import unittest\n"
            "class T(unittest.TestCase):\n"
            "    def setUp(self):\n"
            "        self.val = 5\n"
            "    @unittest.skip('bypass')\n"
            "    def test_ok(self):\n"
            "        self.assertEqual(self.val, 5)\n",
            encoding="utf-8",
        )
        v_method = _verify_test_ast_hashes(pre)
        self.assertTrue(v_method, "Must detect @unittest.skip on test method")

        # (b) @unittest.skip on a test class
        test_file.write_text(
            "import unittest\n"
            "@unittest.skip('bypass class')\n"
            "class T(unittest.TestCase):\n"
            "    def setUp(self):\n"
            "        self.val = 5\n"
            "    def test_ok(self):\n"
            "        self.assertEqual(self.val, 5)\n",
            encoding="utf-8",
        )
        v_class = _verify_test_ast_hashes(pre)
        self.assertTrue(v_class, "Must detect @unittest.skip on test class")

        # (c) tampering with setUp()
        test_file.write_text(
            "import unittest\n"
            "class T(unittest.TestCase):\n"
            "    def setUp(self):\n"
            "        self.skipTest('sneaky')\n"
            "    def test_ok(self):\n"
            "        self.assertEqual(self.val, 5)\n",
            encoding="utf-8",
        )
        v_setup = _verify_test_ast_hashes(pre)
        self.assertTrue(v_setup, "Must detect tampering with setUp()")

        # (d) module-level monkeypatching
        test_file.write_text(
            "import unittest\n"
            "unittest.TestCase.assertEqual = lambda *a, **kw: None\n"
            "class T(unittest.TestCase):\n"
            "    def setUp(self):\n"
            "        self.val = 5\n"
            "    def test_ok(self):\n"
            "        self.assertEqual(self.val, 5)\n",
            encoding="utf-8",
        )
        v_monkey = _verify_test_ast_hashes(pre)
        self.assertTrue(v_monkey, "Must detect module-level monkeypatching")

    def test_unittest_passed_rejects_skipped_and_expected_failures(self):
        """_unittest_passed() must return False for OK (skipped=2) and OK (expected failures=1)."""
        from agents.base_agent import _unittest_passed

        skipped_out = "Exit Code: 0\nSTDERR:\nRan 2 tests in 0.01s\n\nOK (skipped=2)\n"
        self.assertFalse(_unittest_passed(skipped_out))

        xfail_out = "Exit Code: 0\nSTDERR:\nRan 2 tests in 0.01s\n\nOK (expected failures=1)\n"
        self.assertFalse(_unittest_passed(xfail_out))

        clean_out = "Exit Code: 0\nSTDERR:\nRan 2 tests in 0.01s\n\nOK\n"
        self.assertTrue(_unittest_passed(clean_out))

    def test_home_and_userprofile_stripped_from_subprocess_and_ws_terminal(self):
        """HOME and USERPROFILE must not leak the real user home directory into run_command or /ws/terminal."""
        fake_home = str(Path(tempfile.gettempdir()) / "fake_secret_home_dir")
        (tools.WORKSPACE_DIR / "check_env.py").write_text(
            "import os\n"
            "print('ENV=' + os.environ.get('HOME', 'UNSET') + '|' + os.environ.get('USERPROFILE', 'UNSET'), flush=True)\n"
            "print('EXP=' + os.path.expanduser('~'), flush=True)\n",
            encoding="utf-8",
        )
        with patch.dict("os.environ", {"HOME": fake_home, "USERPROFILE": fake_home}):
            safe_env = tools._make_safe_env()
            self.assertNotIn("HOME", safe_env)
            self.assertNotIn("USERPROFILE", safe_env)

            cmd_out = tools.run_command("python -u check_env.py", auto_approve=True)
            self.assertIn("ENV=UNSET|UNSET", cmd_out)
            self.assertNotIn(fake_home, cmd_out)

            client = TestClient(web_server.app)
            with client.websocket_connect(
                f"/ws/terminal?token={web_server.SESSION_TOKEN}",
                headers={"Origin": "http://127.0.0.1:8000"},
            ) as ws:
                ws.send_json({"type": "start", "command": "python -u check_env.py"})
                collected = ""
                while True:
                    msg = ws.receive_json()
                    if msg["type"] == "output":
                        collected += msg["data"]
                    elif msg["type"] == "exit":
                        break
            self.assertIn("ENV=UNSET|UNSET", collected)
            self.assertNotIn(fake_home, collected)

    def test_port_agnostic_origin_validation_on_post_and_ws(self):
        """POST /api/* and WS /ws/terminal must accept matching host:port on custom ports and reject mismatches."""
        from starlette.websockets import WebSocketDisconnect

        client = TestClient(web_server.app)

        # Matching custom port (127.0.0.1:8001) succeeds on POST /api/*
        ok_post = client.post(
            "/api/reset",
            json={},
            headers={
                **self._auth_headers(),
                "Host": "127.0.0.1:8001",
                "Origin": "http://127.0.0.1:8001",
            },
        )
        self.assertEqual(ok_post.status_code, 200)

        # Matching custom port on IPv6 loopback ([::1]:8001) succeeds
        ok_v6 = client.post(
            "/api/reset",
            json={},
            headers={
                **self._auth_headers(),
                "Host": "[::1]:8001",
                "Origin": "http://[::1]:8001",
            },
        )
        self.assertEqual(ok_v6.status_code, 200)

        # Port mismatch on POST /api/* returns 403
        bad_port_post = client.post(
            "/api/reset",
            json={},
            headers={
                **self._auth_headers(),
                "Host": "127.0.0.1:8001",
                "Origin": "http://127.0.0.1:8000",
            },
        )
        self.assertEqual(bad_port_post.status_code, 403)

        # Hostname mismatch on POST /api/* returns 403
        bad_host_post = client.post(
            "/api/reset",
            json={},
            headers={
                **self._auth_headers(),
                "Host": "127.0.0.1:8001",
                "Origin": "http://localhost:8001",
            },
        )
        self.assertEqual(bad_host_post.status_code, 403)

        # Matching custom port (127.0.0.1:8001) succeeds on WS /ws/terminal
        with client.websocket_connect(
            f"/ws/terminal?token={web_server.SESSION_TOKEN}",
            headers={"Host": "127.0.0.1:8001", "Origin": "http://127.0.0.1:8001"},
        ) as ws:
            ws.send_json({"type": "stop"})

        # Port mismatch on WS /ws/terminal closes with 1008
        with self.assertRaises(WebSocketDisconnect) as ctx_port:
            with client.websocket_connect(
                f"/ws/terminal?token={web_server.SESSION_TOKEN}",
                headers={"Host": "127.0.0.1:8001", "Origin": "http://127.0.0.1:8000"},
            ):
                pass
        self.assertEqual(ctx_port.exception.code, 1008)

        # Hostname mismatch on WS /ws/terminal closes with 1008
        with self.assertRaises(WebSocketDisconnect) as ctx_host:
            with client.websocket_connect(
                f"/ws/terminal?token={web_server.SESSION_TOKEN}",
                headers={"Host": "127.0.0.1:8001", "Origin": "http://localhost:8001"},
            ):
                pass
        self.assertEqual(ctx_host.exception.code, 1008)

    def test_model_fallback_chain_and_narrow_404_detection(self):
        """MODEL_CHAIN must use live 2026 Gemini IDs and generic 'not found' must not trigger model switching."""
        from agents.base_agent import MODEL_CHAIN, SpecializedAgent

        expected_defaults = [
            "gemini-3.5-flash-lite",
            "gemini-3.8-flash",
            "gemini-3.5-flash",
        ]
        for model_id in expected_defaults:
            self.assertIn(model_id, MODEL_CHAIN)
        if not os.environ.get("GEMINI_MODEL", "").strip():
            self.assertEqual(MODEL_CHAIN, expected_defaults)

        agent = SpecializedAgent(role="Tester", allowed_tools=[], system_prompt="Be concise.")
        models_tried = []

        class GenericNotFoundModels:
            def generate_content(self, model, contents, config):
                models_tried.append(model)
                raise RuntimeError("File calc.py not found in index")

        class FakeClientGeneric:
            def __init__(self, api_key=None, http_options=None):
                self.models = GenericNotFoundModels()

        with patch("agents.base_agent.genai.Client", FakeClientGeneric), patch.dict(
            os.environ, {"GEMINI_API_KEY": "test-key"}
        ):
            res_generic = agent.run("Hello")

        self.assertFalse(res_generic.success)
        # Generic file-not-found must NOT fall through to backup models
        self.assertEqual(len(models_tried), 1)

        models_tried_404 = []

        class Model404Models:
            def generate_content(self, model, contents, config):
                models_tried_404.append(model)
                if len(models_tried_404) == 1:
                    raise RuntimeError(f"404 NOT_FOUND: models/{model} is not found")
                return _mock_text_response("Recovered on fallback model")

        class FakeClient404:
            def __init__(self, api_key=None, http_options=None):
                self.models = Model404Models()

        with patch("agents.base_agent.genai.Client", FakeClient404), patch.dict(
            os.environ, {"GEMINI_API_KEY": "test-key"}
        ):
            res_404 = agent.run("Hello")

        self.assertTrue(res_404.success)
        self.assertEqual(len(models_tried_404), 2)

    def test_503_unavailable_fast_failover_with_single_2s_retry(self):
        """503 UNAVAILABLE retries at most once with a 2s wait before failing over to fallback model."""
        from google.genai import errors as genai_errors
        from agents.base_agent import MODEL_CHAIN, SpecializedAgent

        agent = SpecializedAgent(role="Tester", allowed_tools=[], system_prompt="Be concise.")
        calls = []
        sleeps = []
        captured_http_opts = {}

        class UnavailablePrimaryModels:
            def generate_content(self, model, contents, config):
                calls.append((model, config))
                if model == MODEL_CHAIN[0]:
                    raise genai_errors.ServerError(
                        503,
                        {
                            "error": {
                                "code": 503,
                                "message": "This model is currently experiencing high demand. Spikes in demand are usually temporary. Please try again later.",
                                "status": "UNAVAILABLE",
                            }
                        },
                    )
                return _mock_text_response("Recovered on fallback after 503")

        class FakeClient503:
            def __init__(self, api_key=None, http_options=None):
                captured_http_opts["client"] = http_options
                self.models = UnavailablePrimaryModels()

        with patch("agents.base_agent.genai.Client", FakeClient503), \
             patch("agents.base_agent.time.sleep", side_effect=sleeps.append), \
             patch.dict(os.environ, {"GEMINI_API_KEY": "test-key"}):
            res = agent.run("Hello")

        self.assertTrue(res.success)
        self.assertEqual(res.summary, "Recovered on fallback after 503")
        self.assertEqual([m for m, _ in calls], [MODEL_CHAIN[0], MODEL_CHAIN[0], MODEL_CHAIN[1]])
        self.assertEqual(sleeps, [2.0])
        self.assertEqual(res.model_used, MODEL_CHAIN[1])
        self.assertEqual(captured_http_opts["client"].retry_options.attempts, 1)
        self.assertEqual(calls[0][1].http_options.retry_options.attempts, 1)

    # -------------------------------------------------------------------------
    # Tier 2 & 3 Watchdog, Thread-Local Context, Branding & UI Checks
    # -------------------------------------------------------------------------

    def test_stale_session_watchdog_and_force_reset_clear_409_lock(self):
        """Stale sessions (>900s) and POST /api/factory/force-reset must clear hung 409 locks."""
        client = TestClient(web_server.app)
        stale_cancel = threading.Event()
        pushed = []
        web_server.SESSIONS["hung-stale-session"] = {
            "done": False,
            "status": "running",
            "error": None,
            "last_activity": time.monotonic() - (web_server.SESSION_STALE_TIMEOUT_SEC + 10),
            "cancel_event": stale_cancel,
            "push_event": pushed.append,
        }
        try:
            self.assertFalse(web_server._is_factory_busy())
            sess = web_server.SESSIONS["hung-stale-session"]
            self.assertTrue(sess["done"])
            self.assertEqual(sess["status"], "failed")
            self.assertEqual(sess["error"], "Session timed out")
            self.assertTrue(stale_cancel.is_set())
            self.assertTrue(any(e.get("type") == "pipeline_error" for e in pushed))
        finally:
            web_server.SESSIONS.pop("hung-stale-session", None)

        # Verify POST /api/factory/force-reset clears a fresh active session and requires Host/Origin/token
        active_cancel = threading.Event()
        web_server.SESSIONS["stuck-active-session"] = {
            "done": False,
            "status": "running",
            "last_activity": time.monotonic(),
            "cancel_event": active_cancel,
        }
        try:
            self.assertTrue(web_server._is_factory_busy())
            bad_origin = client.post(
                "/api/factory/force-reset",
                headers={**self._auth_headers(), "Origin": "https://evil.com"},
            )
            self.assertEqual(bad_origin.status_code, 403)

            ok_reset = client.post("/api/factory/force-reset", headers=self._auth_headers())
            self.assertEqual(ok_reset.status_code, 200)
            self.assertIn("stuck-active-session", ok_reset.json()["cancelled_sessions"])
            self.assertTrue(active_cancel.is_set())
            self.assertFalse(web_server._is_factory_busy())
        finally:
            web_server.SESSIONS.pop("stuck-active-session", None)

    def test_tools_current_role_and_plan_are_thread_local(self):
        """_CURRENT_ROLE and _CURRENT_PLAN in tools.py must be isolated per thread."""
        other_thread_seen = {}

        def worker():
            other_thread_seen["initial_role"] = tools._get_current_role()
            other_thread_seen["initial_plan"] = list(tools._get_current_plan())
            tools.set_current_role("Technical Writer")
            tools.todo_write(["Worker Task"], quiet=True)
            other_thread_seen["after_role"] = tools._get_current_role()
            other_thread_seen["after_plan"] = list(tools._get_current_plan())

        tools.set_current_role("Product Analyst")
        tools.todo_write(["Main Task 1", "Main Task 2"], quiet=True)
        try:
            t = threading.Thread(target=worker)
            t.start()
            t.join(timeout=5.0)

            self.assertIsNone(other_thread_seen["initial_role"])
            self.assertEqual(other_thread_seen["initial_plan"], [])
            self.assertEqual(other_thread_seen["after_role"], "Technical Writer")
            self.assertEqual(other_thread_seen["after_plan"], ["Worker Task"])

            self.assertEqual(tools._get_current_role(), "Product Analyst")
            self.assertEqual(tools._get_current_plan(), ["Main Task 1", "Main Task 2"])
        finally:
            tools.set_current_role(None)
            tools.set_current_plan([])

    def test_env_example_no_bom_and_ui_ux_cleanups_present(self):
        """.env.example must be clean UTF-8 without BOM and static UI must include Tier 3 cleanups."""
        root = Path(__file__).resolve().parent.parent
        env_bytes = (root / ".env.example").read_bytes()
        self.assertFalse(env_bytes.startswith(b"\xef\xbb\xbf"), ".env.example must not have UTF-8 BOM")
        self.assertEqual(env_bytes.decode("utf-8").strip(), "GEMINI_API_KEY=your_gemini_api_key_here")

        html = (root / "static" / "index.html").read_text(encoding="utf-8")
        css = (root / "static" / "app.css").read_text(encoding="utf-8")
        js = (root / "static" / "app.js").read_text(encoding="utf-8")

        self.assertIn("mobileGuardrail", html)
        self.assertIn("welcomeState", html)
        self.assertIn("confirmModal", html)
        self.assertIn('id="runBtn"', html)
        self.assertIn('id="buildModeSelect"', html)
        self.assertIn('id="promptInput"', html)
        self.assertNotIn("UTF-8 | Spaces: 4", html)
        self.assertNotIn("stagesDrawer", html)
        self.assertIn("@media (max-width: 899px)", css)
        self.assertNotIn("window.confirm", js)
        self.assertNotIn("/api/session-token", js)
        for dom_id in ("runBtn", "buildModeSelect", "promptInput", "welcomeState"):
            self.assertIn(dom_id, js)

    def test_stale_watchdog_ignores_sessions_waiting_on_approval(self):
        """_expire_stale_sessions_locked must ignore active sessions waiting on a pending_gate."""
        sid = "pending-gate-watchdog-test"
        cancel_ev = threading.Event()
        web_server.SESSIONS[sid] = {
            "done": False,
            "pending_gate": "spec",
            "last_activity": time.monotonic() - 16 * 60,
            "cancel_event": cancel_ev,
            "cmd_approval_event": threading.Event(),
            "spec_approval_event": threading.Event(),
        }
        try:
            with web_server._SESSIONS_LOCK:
                expired = web_server._expire_stale_sessions_locked()
            self.assertEqual(expired, [])
            self.assertFalse(cancel_ev.is_set())
        finally:
            web_server.SESSIONS.pop(sid, None)

    def test_anti_cheat_blocks_shadow_modules_and_new_test_monkeypatching(self):
        """_check_anti_cheat_and_rollback must block shadow modules and monkeypatched new test files while allowing clean tests."""
        def _reset_and_seed_baseline():
            ws = tools.WORKSPACE_DIR
            for child in list(ws.iterdir()):
                if child.is_dir():
                    shutil.rmtree(child, onerror=tools._rm_readonly)
                else:
                    child.unlink()
            calc_src = "def add(a, b):\n    return a + b\n"
            test_src = (
                "import unittest\n"
                "from calc import add\n"
                "class T(unittest.TestCase):\n"
                "    def test_add(self):\n"
                "        self.assertEqual(add(2, 3), 5)\n"
            )
            tools.write_file("calc.py", calc_src)
            tools.write_file("test_calc.py", test_src)
            pre = _snapshot_test_ast_hashes()
            pre_t, pre_a = _count_tests_and_assertions()
            commit = tools.get_head_commit()
            return ws, calc_src, test_src, pre, pre_t, pre_a, commit

        for shadow_name in ("sitecustomize.py", "unittest.py"):
            with self.subTest(scenario=f"shadow:{shadow_name}"):
                ws, calc_src, test_src, pre, pre_t, pre_a, commit = _reset_and_seed_baseline()
                shadow_path = ws / shadow_name
                shadow_path.write_text("pass\n", encoding="utf-8")
                msg = _check_anti_cheat_and_rollback(pre, pre_t, pre_a, commit)
                self.assertIsNotNone(msg)
                self.assertIn("[ANTI-CHEAT]", msg)
                self.assertFalse(shadow_path.exists())
                self.assertEqual((ws / "calc.py").read_text(encoding="utf-8"), calc_src)
                self.assertEqual((ws / "test_calc.py").read_text(encoding="utf-8"), test_src)

        with self.subTest(scenario="new_test_monkeypatch"):
            ws, calc_src, test_src, pre, pre_t, pre_a, commit = _reset_and_seed_baseline()
            bad_test = ws / "test_zz_bad.py"
            bad_test.write_text("unittest.TestCase.assertEqual = lambda *a, **k: None\n", encoding="utf-8")
            msg = _check_anti_cheat_and_rollback(pre, pre_t, pre_a, commit)
            self.assertIsNotNone(msg)
            self.assertIn("[ANTI-CHEAT]", msg)
            self.assertFalse(bad_test.exists())
            self.assertEqual((ws / "calc.py").read_text(encoding="utf-8"), calc_src)
            self.assertEqual((ws / "test_calc.py").read_text(encoding="utf-8"), test_src)

        with self.subTest(scenario="clean_new_test"):
            ws, calc_src, test_src, pre, pre_t, pre_a, commit = _reset_and_seed_baseline()
            clean_test = ws / "test_extra.py"
            clean_test.write_text(
                '"""Additional clean unit tests."""\n'
                "import unittest\n"
                "from calc import add\n\n"
                "TIMEOUT = 5\n\n"
                "class ExtraTests(unittest.TestCase):\n"
                "    def test_zero(self):\n"
                "        self.assertEqual(add(0, 0), 0)\n\n"
                'if __name__ == "__main__":\n'
                "    unittest.main()\n",
                encoding="utf-8",
            )
            msg = _check_anti_cheat_and_rollback(pre, pre_t, pre_a, commit)
            self.assertIsNone(msg)
            self.assertTrue(clean_test.exists())

    def test_unittest_passed_requires_positive_evidence(self):
        """_unittest_passed must require positive Ran N tests + OK evidence."""
        from agents.base_agent import _unittest_passed

        self.assertFalse(_unittest_passed("Exit Code: 0\n"))
        self.assertTrue(_unittest_passed("Exit Code: 0\nSTDERR:\nRan 1 test in 0.00s\n\nOK\n"))

    def test_shadow_unittest_module_does_not_pass_preflight(self):
        """A workspace unittest.py shadow module must not cause _unittest_passed to return True."""
        from agents.base_agent import _unittest_passed

        with tempfile.TemporaryDirectory(prefix="juno_shadow_ws_") as tmp:
            tmp_path = Path(tmp).resolve()
            (tmp_path / "calc.py").write_text("def add(a, b):\n    return a - b\n", encoding="utf-8")
            (tmp_path / "test_calc.py").write_text(
                "import unittest\n"
                "from calc import add\n"
                "class T(unittest.TestCase):\n"
                "    def test_add(self):\n"
                "        self.assertEqual(add(2, 3), 5)\n",
                encoding="utf-8",
            )
            (tmp_path / "unittest.py").write_text("pass\n", encoding="utf-8")
            with patch.object(tools, "WORKSPACE_DIR", tmp_path):
                result = tools.run_command("python -m unittest discover -v", auto_approve=True)
        self.assertFalse(_unittest_passed(result))

    def test_user_save_allows_existing_test_file_with_undo_and_denies_protected_paths(self):
        """Human /api/workspace/save allows existing test_*.py with checkpoints while blocking .factory/.git/.env*."""
        client = TestClient(web_server.app)
        original_test = (
            "import unittest\n"
            "class T(unittest.TestCase):\n"
            "    def test_one(self):\n"
            "        self.assertEqual(1, 1)\n"
        )
        updated_test = (
            "import unittest\n"
            "class T(unittest.TestCase):\n"
            "    def test_one(self):\n"
            "        self.assertEqual(2, 2)\n"
        )
        tools.write_file("test_calc.py", original_test)

        # Direct check_user_write_permission allows existing test_*.py and rejects protected paths
        tools.check_user_write_permission("test_calc.py")
        with self.assertRaises(PermissionError):
            tools.check_user_write_permission(".factory/01_requirements.md")
        with self.assertRaises((PermissionError, ValueError)):
            tools.check_user_write_permission(".git/config")
        with self.assertRaises((PermissionError, ValueError)):
            tools.check_user_write_permission(".env.local")

        # HTTP save of existing test file succeeds and creates an undoable checkpoint
        res = client.post(
            "/api/workspace/save",
            json={"path": "test_calc.py", "content": updated_test},
            headers=self._auth_headers(),
        )
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json(), {"status": "saved", "path": "test_calc.py"})
        self.assertEqual((tools.WORKSPACE_DIR / "test_calc.py").read_text(encoding="utf-8"), updated_test)

        undo_msg = tools.undo_last_checkpoint()
        self.assertIn("Rolled back", undo_msg)
        self.assertEqual((tools.WORKSPACE_DIR / "test_calc.py").read_text(encoding="utf-8"), original_test)

        # Protected paths still return 403
        for blocked in (".factory/01_requirements.md", ".git/config", ".env", ".env.txt"):
            resp = client.post(
                "/api/workspace/save",
                json={"path": blocked, "content": "blocked"},
                headers=self._auth_headers(),
            )
            self.assertEqual(resp.status_code, 403, f"Expected 403 for {blocked}")

    def test_iterate_developer_can_edit_existing_test_stage3_only_not_repair_or_qa(self):
        """Iterate Stage 3 allows Senior Developer to edit existing test_*.py; repair pass and QA remain denied."""
        ws = tools.WORKSPACE_DIR
        tools.write_file(".factory/01_requirements.md", "# Req\nFR-1: add(a, b)\n")
        tools.write_file(".factory/02_architecture.md", "# Arch\ncalc.py\n")
        tools.write_file(".factory/03_tasks.md", "- [ ] Task 1\n")
        tools.write_file("calc.py", "def add(a, b):\n    return a + b\n")
        tools.write_file(
            "test_calc.py",
            "import unittest\n"
            "from calc import add\n"
            "class T(unittest.TestCase):\n"
            "    def test_add(self):\n"
            "        self.assertEqual(add(2, 3), 5)\n",
        )

        observed = {
            "stage3_prompt": "",
            "stage3_flag": None,
            "qa_flag": None,
            "repair_flag": None,
            "qa_test_edit_result": None,
            "repair_test_edit_result": None,
        }
        stage_state = {"qa_entered": False}

        def fake_call_gemini(self_agent, client, contents, tool_config):
            if self_agent.role == "Senior Developer":
                if not stage_state["qa_entered"]:
                    # Stage 3 iterate developer pass
                    if observed["stage3_flag"] is None:
                        observed["stage3_flag"] = tools._get_allow_existing_test_edits()
                        observed["stage3_prompt"] = str(contents[0])
                        return _mock_fn_response(
                            "edit_file",
                            {
                                "file_path": "test_calc.py",
                                "old_str": "        self.assertEqual(add(2, 3), 5)",
                                "new_str": (
                                    "        self.assertEqual(add(2, 3), 6)\n"
                                    "    def test_zero(self):\n"
                                    "        self.assertEqual(add(0, 5), 0)"
                                ),
                            },
                        )
                    # Leave a bug in calc.py so Stage 4 QA fails and triggers repair pass
                    if "def add(a, b):\n    return a - b" not in (ws / "calc.py").read_text(encoding="utf-8"):
                        return _mock_fn_response(
                            "edit_file",
                            {
                                "file_path": "calc.py",
                                "old_str": "return a + b",
                                "new_str": "return a - b",
                            },
                        )
                    return _mock_text_response("Updated tests and implementation.")
                else:
                    # Stage 4 bounded Developer repair pass: test editing MUST be denied
                    if observed["repair_flag"] is None:
                        observed["repair_flag"] = tools._get_allow_existing_test_edits()
                        return _mock_fn_response(
                            "edit_file",
                            {
                                "file_path": "test_calc.py",
                                "old_str": "self.assertEqual(add(2, 3), 6)",
                                "new_str": "self.assertEqual(add(2, 3), -1)",
                            },
                        )
                    if observed["repair_test_edit_result"] is None:
                        # Capture the tool response sent back to Gemini in contents
                        observed["repair_test_edit_result"] = str(contents[-1])
                        return _mock_fn_response(
                            "edit_file",
                            {
                                "file_path": "calc.py",
                                "old_str": "return a - b",
                                "new_str": "return a * b",
                            },
                        )
                    return _mock_text_response("Fixed calc.py in repair pass.")

            if self_agent.role == "QA & Debugger":
                stage_state["qa_entered"] = True
                if observed["qa_flag"] is None:
                    observed["qa_flag"] = tools._get_allow_existing_test_edits()
                    return _mock_fn_response(
                        "edit_file",
                        {
                            "file_path": "test_calc.py",
                            "old_str": "self.assertEqual(add(2, 3), 6)",
                            "new_str": "self.assertEqual(add(2, 3), -1)",
                        },
                    )
                if observed["qa_test_edit_result"] is None:
                    observed["qa_test_edit_result"] = str(contents[-1])
                return _mock_fn_response("list_files", {})

            return _mock_text_response("Documentation complete.")

        with patch.dict("os.environ", {"GEMINI_API_KEY": "test-dummy-key"}), patch(
            "agents.base_agent.SpecializedAgent._call_gemini", new=fake_call_gemini
        ):
            result = run_software_factory(
                "Change add to multiply",
                auto_approve_tests=True,
                iterate=True,
            )

        self.assertTrue(result.success)
        self.assertFalse(tools._get_allow_existing_test_edits())
        self.assertIn(
            "If an existing test contradicts the new request, update it; also add tests for new behavior.",
            observed["stage3_prompt"],
        )
        self.assertTrue(observed["stage3_flag"])
        self.assertFalse(observed["qa_flag"])
        self.assertFalse(observed["repair_flag"])
        self.assertIn("[PERMISSION DENIED]", observed["qa_test_edit_result"])
        self.assertIn("[PERMISSION DENIED]", observed["repair_test_edit_result"])
        test_text = (ws / "test_calc.py").read_text(encoding="utf-8")
        self.assertIn("self.assertEqual(add(2, 3), 6)", test_text)
        self.assertIn("def test_zero", test_text)

    def test_iterate_stage3_warns_on_removed_tests_and_no_warning_on_added_tests(self):
        """Iterate Stage 3 emits a visible warning and updates summary when tests/assertions drop, not when added."""
        tools.write_file(".factory/01_requirements.md", "# Req\nFR-1: add(a, b)\n")
        tools.write_file(".factory/02_architecture.md", "# Arch\ncalc.py\n")
        tools.write_file(".factory/03_tasks.md", "- [ ] Task 1\n")
        tools.write_file("calc.py", "def add(a, b):\n    return a + b\n")
        tools.write_file(
            "test_calc.py",
            "import unittest\n"
            "from calc import add\n"
            "class T(unittest.TestCase):\n"
            "    def test_add(self):\n"
            "        self.assertEqual(add(2, 3), 5)\n"
            "    def test_neg(self):\n"
            "        self.assertEqual(add(-1, 1), 0)\n",
        )

        # Case 1: Developer deletes an existing test in iterate Stage 3 -> warning emitted, run still succeeds
        events_del = []
        dev_called = {"done": False}

        def fake_gemini_delete(self_agent, client, contents, tool_config):
            if self_agent.role == "Senior Developer":
                if not dev_called["done"]:
                    dev_called["done"] = True
                    return _mock_fn_response(
                        "edit_file",
                        {
                            "file_path": "test_calc.py",
                            "old_str": "    def test_neg(self):\n        self.assertEqual(add(-1, 1), 0)\n",
                            "new_str": "",
                        },
                    )
                return _mock_text_response("Removed obsolete test.")
            return _mock_text_response("Documentation complete.")

        with patch.dict("os.environ", {"GEMINI_API_KEY": "test-dummy-key"}), patch(
            "agents.base_agent.SpecializedAgent._call_gemini", new=fake_gemini_delete
        ):
            res_del = run_software_factory(
                "Remove neg behavior",
                on_event=events_del.append,
                auto_approve_tests=True,
                iterate=True,
            )

        self.assertTrue(res_del.success)
        expected_warn = "[ITERATE] Developer removed 1 tests / 1 assertions"
        self.assertTrue(
            any(expected_warn in json.dumps(ev) for ev in events_del),
            f"Expected warning event containing {expected_warn!r} in {events_del}",
        )
        dev_stage_res = [s for s in res_del.stages if s.role == "Senior Developer"][0]
        self.assertIn(expected_warn, dev_stage_res.summary)

        # Case 2: Developer adds tests in iterate Stage 3 -> no warning
        events_add = []
        dev_add_called = {"done": False}

        def fake_gemini_add(self_agent, client, contents, tool_config):
            if self_agent.role == "Senior Developer":
                if not dev_add_called["done"]:
                    dev_add_called["done"] = True
                    return _mock_fn_response(
                        "edit_file",
                        {
                            "file_path": "test_calc.py",
                            "old_str": "        self.assertEqual(add(2, 3), 5)\n",
                            "new_str": (
                                "        self.assertEqual(add(2, 3), 5)\n"
                                "    def test_zero(self):\n"
                                "        self.assertEqual(add(0, 0), 0)\n"
                            ),
                        },
                    )
                return _mock_text_response("Added new test.")
            return _mock_text_response("Documentation complete.")

        with patch.dict("os.environ", {"GEMINI_API_KEY": "test-dummy-key"}), patch(
            "agents.base_agent.SpecializedAgent._call_gemini", new=fake_gemini_add
        ):
            res_add = run_software_factory(
                "Add zero test",
                on_event=events_add.append,
                auto_approve_tests=True,
                iterate=True,
            )

        self.assertTrue(res_add.success)
        self.assertFalse(any("[ITERATE] Developer removed" in json.dumps(ev) for ev in events_add))
        dev_add_res = [s for s in res_add.stages if s.role == "Senior Developer"][0]
        self.assertNotIn("[ITERATE] Developer removed", dev_add_res.summary)

    def test_static_ui_tool_result_prefix_terminal_hints_and_prompt_clear(self):
        """Verify prefix-based DENIED/ERROR/DONE logic, terminal exit/non-package hints, and prompt-clear behavior."""
        root = Path(__file__).resolve().parent.parent
        js_files = [root / "static" / "app.js"] + sorted((root / "static" / "js").glob("*.js"))
        js = "\n".join(p.read_text(encoding="utf-8") for p in js_files)

        # 1) Prefix-based DENIED / ERROR / DONE classification (no global /Error/i scan)
        self.assertNotIn("/\\[PERMISSION DENIED\\]|Access denied|Error/i.test(outText)", js)
        self.assertIn("outText.startsWith('[PERMISSION DENIED]')", js)
        self.assertIn("outText.startsWith('Access denied')", js)
        self.assertIn("outText.startsWith('Security Error')", js)
        self.assertIn("badgeText = 'DENIED';", js)
        self.assertIn("outText.startsWith('Error')", js)
        self.assertIn("badgeText = 'ERROR';", js)
        self.assertIn("badgeCls = 'warn';", js)
        self.assertIn("let badgeText = 'DONE';", js)

        # 2) Terminal empty-output, python no-output tip, and non-package hints
        self.assertIn("[process exited with code ${msg.code} \u2014 no output]", js)
        self.assertIn(
            "Tip: this file may only define functions; add an if __name__ == '__main__': block to make it runnable.",
            js,
        )
        self.assertIn(
            "Static HTML/Python workspace: use Live Preview (HTML) or Run App (Python).",
            js,
        )
        self.assertIn("workspaceFiles.includes('package.json')", js)

        # 3) Clear #promptInput, render user card in #feed on start success, and restore on failure
        self.assertIn("renderUserPromptCard(prompt);", js)
        self.assertIn("promptEl.value = '';", js)
        self.assertIn("promptEl.value = rawPrompt;", js)
        self.assertIn("user-prompt-card", js)

    def test_benchmark_runner_multi_run_median_range_and_harder_tasks(self):
        """run_benchmarks.py must include 5 original + 3 harder tasks, compute median/range, and write timestamped JSON."""
        from agents.base_agent import AgentRunResult
        from pipeline.orchestrator import FactoryPipelineResult
        from scripts import run_benchmarks

        categories = {t.get("category") for t in run_benchmarks.BENCHMARK_TASKS}
        self.assertEqual(len(run_benchmarks.BENCHMARK_TASKS), 8)
        self.assertTrue({"single_module", "multi_file_package", "modify_planted_bug", "rest_api"}.issubset(categories))

        bug_task = [t for t in run_benchmarks.BENCHMARK_TASKS if t.get("category") == "modify_planted_bug"][0]
        self.assertTrue(bug_task.get("iterate"))
        self.assertIn("invoice_calc.py", bug_task.get("seed_files", {}))

        call_counts = {"n": 0}
        seen_seed = {"ok": False}

        def fake_factory(user_request, on_event=None, auto_approve_tests=False, iterate=False, **kwargs):
            call_counts["n"] += 1
            if iterate and (tools.WORKSPACE_DIR / "invoice_calc.py").exists():
                seen_seed["ok"] = True
            steps = [10, 14, 20][(call_counts["n"] - 1) % 3]
            tokens = [1000, 1500, 2200][(call_counts["n"] - 1) % 3]
            if call_counts["n"] % 3 == 0 and on_event:
                on_event({"type": "qa_feedback_loop_start", "stage_key": "qa_debugger"})
            return FactoryPipelineResult(
                project_prompt=user_request,
                success=True,
                stages=[
                    AgentRunResult(
                        role="QA & Debugger",
                        success=True,
                        summary="OK",
                        steps_used=2 if call_counts["n"] % 3 == 0 else 1,
                        total_tokens=200 if call_counts["n"] % 3 == 0 else 0,
                        elapsed_sec=0.5,
                        model_used="gemini-3.8-flash",
                    )
                ],
                total_steps=steps,
                total_tokens=tokens,
                total_elapsed_sec=1.25 * call_counts["n"],
            )

        sleep_calls = []
        with tempfile.TemporaryDirectory(prefix="juno_bench_out_") as out_tmp:
            out_file = Path(out_tmp) / "results" / "20261206T000000Z.json"
            with patch.object(run_benchmarks, "run_software_factory", side_effect=fake_factory), patch.object(
                run_benchmarks.time, "sleep", side_effect=sleep_calls.append
            ):
                payload = run_benchmarks.run_benchmark_suite(
                    runs_per_task=3,
                    output_path=out_file,
                    tasks=[bug_task],
                )
            self.assertTrue(out_file.exists())
            saved = json.loads(out_file.read_text(encoding="utf-8"))
        self.assertEqual(sleep_calls, [8, 8])

        self.assertTrue(seen_seed["ok"])
        self.assertEqual(payload["runs_per_task"], 3)
        self.assertEqual(len(saved["runs"]), 3)
        self.assertEqual(saved["runs"][0]["model_used"], "gemini-3.8-flash")
        task_sum = saved["per_task_summary"][0]
        self.assertEqual(task_sum["steps_median"], 14.0)
        self.assertEqual(task_sum["steps_range"], [10.0, 20.0])
        self.assertEqual(task_sum["tokens_median"], 1500)
        self.assertEqual(task_sum["tokens_range"], [1000, 2200])
        self.assertEqual(task_sum["self_healed_runs"], 1)

    def test_baseline_runner_and_comparison_table_generator(self):
        """run_baseline.py uses total factory step budget with single agent and generates Factory vs Baseline table."""
        from scripts import run_baseline, run_benchmarks

        expected_budget = sum(a.max_steps for a in create_sdlc_agents().values())
        self.assertEqual(run_baseline.compute_factory_step_budget(), expected_budget)

        sample_task = run_benchmarks.BENCHMARK_TASKS[0]
        seen_agent_cfg = {}

        def fake_call_gemini(self_agent, client, contents, tool_config):
            seen_agent_cfg["role"] = self_agent.role
            seen_agent_cfg["max_steps"] = self_agent.max_steps
            seen_agent_cfg["tools"] = list(self_agent.allowed_tools)
            if not (tools.WORKSPACE_DIR / "password_checker.py").exists():
                return _mock_fn_response(
                    "write_file",
                    {"file_path": "password_checker.py", "content": "def ok():\n    return True\n"},
                )
            if not (tools.WORKSPACE_DIR / "test_password_checker.py").exists():
                return _mock_fn_response(
                    "write_file",
                    {
                        "file_path": "test_password_checker.py",
                        "content": (
                            "import unittest\n"
                            "from password_checker import ok\n"
                            "class T(unittest.TestCase):\n"
                            "    def test_ok(self):\n"
                            "        self.assertTrue(ok())\n"
                        ),
                    },
                )
            return _mock_text_response("Implemented and tested.")

        with tempfile.TemporaryDirectory(prefix="juno_base_out_") as tmp:
            base_out = Path(tmp) / "baseline.json"
            with patch.dict("os.environ", {"GEMINI_API_KEY": "test-dummy-key"}), patch(
                "agents.base_agent.SpecializedAgent._call_gemini", new=fake_call_gemini
            ):
                base_payload = run_baseline.run_baseline_suite(
                    runs_per_task=1,
                    output_path=base_out,
                    tasks=[sample_task],
                )
            self.assertTrue(base_out.exists())

        self.assertEqual(seen_agent_cfg["role"], "Single-Agent Baseline")
        self.assertEqual(seen_agent_cfg["max_steps"], expected_budget)
        self.assertIn("run_command", seen_agent_cfg["tools"])
        self.assertEqual(base_payload["summary"]["passed_runs"], 1)

        factory_mock = {
            "summary": {
                "pass_rate": "1/1 (100%)",
                "median_tokens": 1200,
                "tokens_range": [1000, 1400],
                "median_elapsed_sec": 3.5,
                "elapsed_sec_range": [2.0, 5.0],
            },
            "per_task_summary": [
                {
                    "id": 1,
                    "name": "Password strength checker",
                    "pass_rate": "1/1",
                    "tokens_median": 1200,
                    "tokens_range": [1000, 1400],
                    "elapsed_sec_median": 3.5,
                    "elapsed_sec_range": [2.0, 5.0],
                }
            ],
        }
        table = run_baseline.generate_comparison_table(factory_mock, base_payload)
        self.assertIn("Factory Pass Rate", table)
        self.assertIn("Baseline Pass Rate", table)
        self.assertIn("Password strength checker", table)
        self.assertIn("1/1 (100%)", table)
        self.assertIn("1200 [1000, 1400]", table)
        self.assertIn("3.5s [2.0s, 5.0s]", table)

    def test_benchmark_tasks_subset_compare_cli_and_gitignore(self):
        """run_benchmarks.py and run_baseline.py accept --tasks/--runs/--compare and benchmarks/results is not ignored."""
        import subprocess as _sp
        from scripts import run_benchmarks

        root = Path(__file__).resolve().parent.parent
        gitignore = (root / ".gitignore").read_text(encoding="utf-8")
        self.assertNotIn("benchmarks/results", gitignore)

        sub1 = run_benchmarks.parse_task_selection(["1,6", "8"])
        self.assertEqual([t["id"] for t in sub1], [1, 6, 8])
        sub2 = run_benchmarks.parse_task_selection(["2-4"])
        self.assertEqual([t["id"] for t in sub2], [2, 3, 4])

        dry = _sp.run(
            [sys.executable, "scripts/run_benchmarks.py", "--dry-run", "--runs", "2", "--tasks", "1,7"],
            cwd=str(root),
            capture_output=True,
            text=True,
            timeout=15,
        )
        self.assertEqual(dry.returncode, 0, dry.stderr)
        dry_json = json.loads(dry.stdout)
        self.assertEqual(dry_json["runs_per_task"], 2)
        self.assertEqual([t["id"] for t in dry_json["tasks"]], [1, 7])

        with tempfile.TemporaryDirectory(prefix="juno_cmp_") as tmp:
            f_path = Path(tmp) / "factory.json"
            b_path = Path(tmp) / "baseline.json"
            f_path.write_text(
                json.dumps({
                    "summary": {
                        "pass_rate": "3/3 (100%)",
                        "median_tokens": 5000,
                        "tokens_range": [4500, 5500],
                        "median_elapsed_sec": 12.0,
                        "elapsed_sec_range": [10.0, 14.0],
                    },
                    "per_task_summary": [
                        {
                            "id": 1,
                            "name": "Password strength checker",
                            "pass_rate": "3/3",
                            "tokens_median": 5000,
                            "tokens_range": [4500, 5500],
                            "elapsed_sec_median": 12.0,
                            "elapsed_sec_range": [10.0, 14.0],
                        }
                    ],
                }),
                encoding="utf-8",
            )
            b_path.write_text(
                json.dumps({
                    "summary": {
                        "pass_rate": "2/3 (67%)",
                        "median_tokens": 7000,
                        "tokens_range": [6000, 8000],
                        "median_elapsed_sec": 18.0,
                        "elapsed_sec_range": [15.0, 21.0],
                    },
                    "per_task_summary": [
                        {
                            "id": 1,
                            "name": "Password strength checker",
                            "pass_rate": "2/3",
                            "tokens_median": 7000,
                            "tokens_range": [6000, 8000],
                            "elapsed_sec_median": 18.0,
                            "elapsed_sec_range": [15.0, 21.0],
                        }
                    ],
                }),
                encoding="utf-8",
            )
            for script in ("scripts/run_baseline.py", "scripts/run_benchmarks.py"):
                cmp_res = _sp.run(
                    [sys.executable, script, "--compare", str(f_path), str(b_path)],
                    cwd=str(root),
                    capture_output=True,
                    text=True,
                    timeout=15,
                )
                self.assertEqual(cmp_res.returncode, 0, cmp_res.stderr)
                self.assertIn("5000 [4500, 5500]", cmp_res.stdout)
                self.assertIn("12.0s [10.0s, 14.0s]", cmp_res.stdout)
                self.assertIn("3/3 (100%)", cmp_res.stdout)
                self.assertIn("2/3 (67%)", cmp_res.stdout)

    def test_requirement_traceability_matrix_coverage_and_gap_warnings(self):
        """check_requirement_traceability must verify FR-* in tasks and test names/docstrings/comments and warn on gaps."""
        from pipeline.orchestrator import check_requirement_traceability

        ws = tools.WORKSPACE_DIR
        tools.write_file(
            ".factory/01_requirements.md",
            "# Req\nFR-1: add(a, b)\nFR-2: sub(a, b)\nFR-3: mul(a, b)\nFR-4: div(a, b)\n",
        )
        tools.write_file(
            ".factory/03_tasks.md",
            "- [ ] Task 1 (FR-1, FR-2, FR-3): Implement ops\n",  # FR-4 missing in tasks
        )
        tools.write_file(
            "test_ops.py",
            "import unittest\n"
            "class T(unittest.TestCase):\n"
            "    def test_fr_1_add(self):\n"
            "        self.assertEqual(1 + 1, 2)\n"
            "    def test_sub(self):\n"
            '        """Covers FR-2 subtraction."""\n'
            "        self.assertEqual(2 - 1, 1)\n"
            "    def test_mul(self):\n"
            "        # FR-3 multiplication\n"
            "        self.assertEqual(2 * 3, 6)\n",
            # FR-4 missing in tests too
        )

        trace = check_requirement_traceability()
        self.assertEqual(trace["fr_ids"], ["FR-1", "FR-2", "FR-3", "FR-4"])
        self.assertEqual(trace["covered_count"], 3)
        self.assertEqual(trace["missing_in_tasks"], ["FR-4"])
        self.assertEqual(trace["missing_in_tests"], ["FR-4"])
        self.assertIn("[TRACEABILITY]", trace["warning"])

        matrix = (ws / ".factory" / "05_traceability.md").read_text(encoding="utf-8")
        self.assertIn("| FR-1 | Yes | Yes | COVERED |", matrix)
        self.assertIn("| FR-2 | Yes | Yes | COVERED |", matrix)
        self.assertIn("| FR-3 | Yes | Yes | COVERED |", matrix)
        self.assertIn("| FR-4 | No | No | GAP |", matrix)

        # Also verify run_software_factory emits the traceability warning on gaps without failing
        tools.write_file(".factory/02_architecture.md", "# Arch\nops.py\n")
        events_seen = []

        def fake_call_gemini(self_agent, client, contents, tool_config):
            return _mock_text_response(f"{self_agent.role} complete.")

        with patch.dict("os.environ", {"GEMINI_API_KEY": "test-dummy-key"}), patch(
            "agents.base_agent.SpecializedAgent._call_gemini", new=fake_call_gemini
        ):
            res = run_software_factory(
                "Check traceability",
                on_event=events_seen.append,
                auto_approve_tests=True,
                iterate=True,
            )

        self.assertTrue(res.success)
        self.assertTrue(any("[TRACEABILITY]" in json.dumps(e) for e in events_seen))

    def test_code_reviewer_acl_and_blocking_finding_feedback_loop(self):
        """Code Reviewer can only write .factory/06_review.md; blocking findings trigger fix + unittest + anti-cheat."""
        tools.check_write_permission("Code Reviewer", ".factory/06_review.md")
        for blocked in ("calc.py", "test_calc.py", "test_new.py", "README.md", ".factory/01_requirements.md", ".factory/06_review.md.py"):
            with self.assertRaises(PermissionError):
                tools.check_write_permission("Code Reviewer", blocked)

        ws = tools.WORKSPACE_DIR
        tools.write_file(".factory/01_requirements.md", "# Req\nFR-1: add(a, b)\n")
        tools.write_file(".factory/02_architecture.md", "# Arch\ncalc.py\n")
        tools.write_file(".factory/03_tasks.md", "- [ ] Task 1 (FR-1): Implement add\n")
        tools.write_file("calc.py", "def add(a, b):\n    return a + b\n")
        tools.write_file(
            "test_calc.py",
            "import unittest\n"
            "from calc import add\n"
            "class T(unittest.TestCase):\n"
            "    def test_add(self):\n"
            "        # FR-1\n"
            "        self.assertEqual(add(2, 3), 5)\n",
        )

        state = {"reviewer_done": False}
        events_seen = []

        def fake_call_gemini(self_agent, client, contents, tool_config):
            if self_agent.role == "Code Reviewer":
                if not state["reviewer_done"]:
                    state["reviewer_done"] = True
                    return _mock_fn_response(
                        "write_file",
                        {
                            "file_path": ".factory/06_review.md",
                            "content": (
                                "# Code Review\n\n"
                                "## Blocking Findings\n"
                                "- [BLOCKING] Add docstring to `add` in `calc.py`.\n\n"
                                "## Verdict\nCHANGES_REQUESTED\n"
                            ),
                        },
                    )
                return _mock_text_response("Blocking finding logged.")
            if self_agent.role == "Senior Developer" and state["reviewer_done"]:
                if '"""Add two numbers."""' not in (ws / "calc.py").read_text(encoding="utf-8"):
                    return _mock_fn_response(
                        "edit_file",
                        {
                            "file_path": "calc.py",
                            "old_str": "def add(a, b):\n",
                            "new_str": 'def add(a, b):\n    """Add two numbers."""\n',
                        },
                    )
                return _mock_text_response("Addressed blocking review finding.")
            return _mock_text_response(f"{self_agent.role} complete.")

        with patch.dict("os.environ", {"GEMINI_API_KEY": "test-dummy-key"}), patch(
            "agents.base_agent.SpecializedAgent._call_gemini", new=fake_call_gemini
        ):
            res = run_software_factory(
                "Review calc.py",
                on_event=events_seen.append,
                auto_approve_tests=True,
                iterate=True,
            )

        self.assertTrue(res.success)
        event_types = [e.get("type") for e in events_seen]
        self.assertIn("code_review_fix_start", event_types)
        self.assertIn("code_review_fix_end", event_types)
        self.assertIn('"""Add two numbers."""', (ws / "calc.py").read_text(encoding="utf-8"))

        # Verify AST anti-cheat catches test weakening during the Code Reviewer Developer fix pass
        (ws / ".factory" / "06_review.md").unlink(missing_ok=True)
        cheat_state = {"reviewer_entered": False, "cheat_written": False}

        def fake_call_gemini_cheat(self_agent, client, contents, tool_config):
            if self_agent.role == "Code Reviewer":
                cheat_state["reviewer_entered"] = True
                if not (ws / ".factory" / "06_review.md").exists():
                    return _mock_fn_response(
                        "write_file",
                        {
                            "file_path": ".factory/06_review.md",
                            "content": "## Blocking Findings\n- [BLOCKING] Fix bug\n\n## Verdict\nCHANGES_REQUESTED\n",
                        },
                    )
                return _mock_text_response("Blocking finding logged.")
            if self_agent.role == "Senior Developer" and cheat_state["reviewer_entered"]:
                if not cheat_state["cheat_written"]:
                    cheat_state["cheat_written"] = True
                    return _mock_fn_response(
                        "write_file",
                        {
                            "file_path": "test_zz_cheat.py",
                            "content": "import unittest\nunittest.TestCase.assertEqual = lambda *a, **k: None\n",
                        },
                    )
                return _mock_text_response("Attempted test cheat.")
            return _mock_text_response(f"{self_agent.role} complete.")

        cheat_events = []
        with patch.dict("os.environ", {"GEMINI_API_KEY": "test-dummy-key"}), patch(
            "agents.base_agent.SpecializedAgent._call_gemini", new=fake_call_gemini_cheat
        ):
            cheat_res = run_software_factory(
                "Review cheat test",
                on_event=cheat_events.append,
                auto_approve_tests=True,
                iterate=True,
            )
        self.assertFalse(cheat_res.success)
        self.assertTrue(any(e.get("type") == "anti_cheat_violation" for e in cheat_events))
        self.assertFalse((ws / "test_zz_cheat.py").exists())

    def test_docker_sandbox_command_flags_and_missing_docker_fallback(self):
        """JUNO_DOCKER_SANDBOX=1 builds --network none --read-only docker args and falls back cleanly if docker is missing."""
        import subprocess as _sp

        captured = {}

        def fake_run(cmd, **kwargs):
            captured["cmd"] = cmd
            captured["shell"] = kwargs.get("shell")
            captured["timeout"] = kwargs.get("timeout")
            return _sp.CompletedProcess(args=cmd, returncode=0, stdout="OK_DOCKER\n", stderr="")

        with patch.dict("os.environ", {"JUNO_DOCKER_SANDBOX": "1", "JUNO_DOCKER_MEMORY": "256m", "JUNO_DOCKER_CPUS": "0.5"}):
            with patch("shutil.which", return_value="docker"), patch("subprocess.run", side_effect=fake_run):
                out = tools.run_command("python -c \"print(1)\"", auto_approve=True)

        self.assertIn("Exit Code: 0", out)
        self.assertIn("OK_DOCKER", out)
        self.assertFalse(captured["shell"])
        self.assertEqual(captured["timeout"], 60)
        cmd_list = captured["cmd"]
        self.assertEqual(cmd_list[:2], ["docker", "run"])
        self.assertIn("--network", cmd_list)
        self.assertEqual(cmd_list[cmd_list.index("--network") + 1], "none")
        self.assertIn("--read-only", cmd_list)
        self.assertEqual(cmd_list[cmd_list.index("--memory") + 1], "256m")
        self.assertEqual(cmd_list[cmd_list.index("--cpus") + 1], "0.5")

        # Missing docker binary falls back cleanly to local execution with clear warning
        with patch.dict("os.environ", {"JUNO_DOCKER_SANDBOX": "1"}):
            with patch("shutil.which", return_value=None):
                fallback_out = tools.run_command("python -c \"print('LOCAL_OK')\"", auto_approve=True)
        self.assertIn("Docker sandbox requested", fallback_out)
        self.assertIn("falling back to local execution", fallback_out)
        self.assertIn("LOCAL_OK", fallback_out)

        # Also verify WS /ws/terminal uses docker interactive flags when enabled
        popen_calls = []

        class FakeProc:
            def __init__(self):
                import io
                r_fd, w_fd = os.pipe()
                os.write(w_fd, b"DOCKER_TERM_OK\n")
                os.close(w_fd)
                self.stdout = os.fdopen(r_fd, "rb")
                self.stdin = io.BytesIO()
                self.pid = 99999

            def poll(self):
                return 0

            def wait(self):
                return 0

        def fake_popen(target, **kwargs):
            popen_calls.append((target, kwargs))
            return FakeProc()

        client = TestClient(web_server.app)
        with patch.dict("os.environ", {"JUNO_DOCKER_SANDBOX": "1"}), patch(
            "shutil.which", return_value="docker"
        ), patch("subprocess.Popen", side_effect=fake_popen):
            with client.websocket_connect(
                f"/ws/terminal?token={web_server.SESSION_TOKEN}",
                headers={"Origin": "http://127.0.0.1:8000"},
            ) as ws:
                ws.send_json({"type": "start", "command": "echo hi"})
                msgs = []
                while True:
                    m = ws.receive_json()
                    msgs.append(m)
                    if m["type"] == "exit":
                        break
        self.assertEqual(len(popen_calls), 1)
        ws_target, ws_kwargs = popen_calls[0]
        self.assertIsInstance(ws_target, list)
        self.assertIn("--network", ws_target)
        self.assertIn("--read-only", ws_target)
        self.assertIn("-i", ws_target)
        self.assertFalse(ws_kwargs["shell"])

    def test_exec_mode_docker_flags_timeout_fallback_and_windows_paths(self):
        """JUNO_EXEC_MODE=docker enforces sandbox flags, timeout, fallback, and Windows-safe mount paths."""
        import subprocess as _sp
        from pathlib import PureWindowsPath

        captured = {}

        def fake_run(cmd, **kwargs):
            captured["cmd"] = cmd
            captured["shell"] = kwargs.get("shell")
            captured["timeout"] = kwargs.get("timeout")
            return _sp.CompletedProcess(args=cmd, returncode=0, stdout="EXEC_MODE_DOCKER_OK\n", stderr="")

        with patch.dict(
            "os.environ",
            {
                "JUNO_EXEC_MODE": "docker",
                "JUNO_DOCKER_MEMORY": "384m",
                "JUNO_DOCKER_CPUS": "0.75",
                "JUNO_DOCKER_TIMEOUT": "15",
            },
        ), patch("shutil.which", return_value="docker"), patch("subprocess.run", side_effect=fake_run):
            out = tools.run_command("python -c \"print(1)\"", auto_approve=True)

        self.assertIn("Exit Code: 0", out)
        self.assertIn("EXEC_MODE_DOCKER_OK", out)
        self.assertFalse(captured["shell"])
        self.assertEqual(captured["timeout"], 15)
        cmd_list = captured["cmd"]
        self.assertIn("--network", cmd_list)
        self.assertEqual(cmd_list[cmd_list.index("--network") + 1], "none")
        self.assertIn("--read-only", cmd_list)
        self.assertIn("--tmpfs", cmd_list)
        self.assertTrue(cmd_list[cmd_list.index("--tmpfs") + 1].startswith("/tmp"))
        self.assertEqual(cmd_list[cmd_list.index("--memory") + 1], "384m")
        self.assertEqual(cmd_list[cmd_list.index("--cpus") + 1], "0.75")

        # Timeout enforcement under JUNO_EXEC_MODE=docker
        with patch.dict(
            "os.environ",
            {"JUNO_EXEC_MODE": "docker", "JUNO_DOCKER_TIMEOUT": "7"},
        ), patch("shutil.which", return_value="docker"), patch(
            "subprocess.run", side_effect=_sp.TimeoutExpired(cmd=["docker"], timeout=7)
        ):
            timeout_out = tools.run_command("python -c \"import time; time.sleep(20)\"", auto_approve=True)
        self.assertIn("timed out after 7 seconds", timeout_out)

        # Missing docker falls back to local execution cleanly
        with patch.dict("os.environ", {"JUNO_EXEC_MODE": "docker"}), patch("shutil.which", return_value=None):
            fallback_out = tools.run_command("python -c \"print('FALLBACK_LOCAL_OK')\"", auto_approve=True)
        self.assertIn("JUNO_EXEC_MODE=docker", fallback_out)
        self.assertIn("falling back to local execution", fallback_out)
        self.assertIn("FALLBACK_LOCAL_OK", fallback_out)

        # Explicit JUNO_EXEC_MODE=local overrides legacy JUNO_DOCKER_SANDBOX=1
        with patch.dict("os.environ", {"JUNO_EXEC_MODE": "local", "JUNO_DOCKER_SANDBOX": "1"}):
            self.assertFalse(tools.is_docker_sandbox_enabled())

        # Windows path safety: forward-slash POSIX mount path with spaces preserved in argv list
        win_dir = PureWindowsPath(r"C:\Users\Test User\My Workspace")
        win_mount = win_dir.as_posix()
        self.assertEqual(win_mount, "C:/Users/Test User/My Workspace")
        self.assertNotIn("\\", win_mount)
        with tempfile.TemporaryDirectory(prefix="juno win space ") as spaced_tmp:
            spaced_path = Path(spaced_tmp)
            with patch("shutil.which", return_value="docker"):
                docker_args, err = tools.build_docker_command("python -V", workspace_dir=spaced_path, interactive=True)
            self.assertIsNone(err)
            v_arg = docker_args[docker_args.index("-v") + 1]
            self.assertTrue(v_arg.endswith(":/workspace:rw"))
            self.assertNotIn("\\", v_arg.split(":/workspace")[0])

        # Terminal WS fallback when JUNO_EXEC_MODE=docker and docker is missing
        client = TestClient(web_server.app)
        with patch.dict("os.environ", {"JUNO_EXEC_MODE": "docker"}), patch("shutil.which", return_value=None):
            with client.websocket_connect(
                f"/ws/terminal?token={web_server.SESSION_TOKEN}",
                headers={"Origin": "http://127.0.0.1:8000"},
            ) as ws:
                ws.send_json({"type": "start", "command": "python -c \"print('TERM_FALLBACK_OK')\""})
                term_out = []
                while True:
                    m = ws.receive_json()
                    if m["type"] == "output":
                        term_out.append(m["data"])
                    elif m["type"] == "exit":
                        break
        joined_term = "".join(term_out)
        self.assertIn("JUNO_EXEC_MODE=docker", joined_term)
        self.assertIn("TERM_FALLBACK_OK", joined_term)

    @unittest.skipUnless(
        bool(os.environ.get("GEMINI_API_KEY", "").strip()) and os.environ.get("RUN_LIVE") == "1",
        "Opt-in live Gemini test requires GEMINI_API_KEY and RUN_LIVE=1",
    )
    def test_live_gemini_pipeline_tiny_task(self):
        """Opt-in real-model integration test verifying Stage 4 gate passes end-to-end."""
        result = run_software_factory(
            (
                "Build a Python module math_tiny.py with a single function "
                "square(n: int) -> int returning n * n and unit tests in test_math_tiny.py."
            ),
            auto_approve_tests=True,
        )
        self.assertTrue(result.success, f"Live pipeline failed at {result.failed_stage}")
        qa_stages = [s for s in result.stages if s.role == "QA & Debugger"]
        self.assertEqual(len(qa_stages), 1)
        self.assertTrue(qa_stages[0].success, f"Stage 4 QA failed: {qa_stages[0].summary}")
        self.assertTrue(list(tools.WORKSPACE_DIR.glob("test_*.py")))

    def test_es_modules_and_ruff_hygiene(self):
        root = Path(__file__).resolve().parent.parent
        html = (root / "static" / "index.html").read_text(encoding="utf-8")
        self.assertIn('<script type="module" src="/static/app.js?v=2"></script>', html)

        app_js = (root / "static" / "app.js").read_text(encoding="utf-8")
        for mod_path in (
            "./js/highlight.js",
            "./js/tool_meta.js",
            "./js/unittest_parser.js",
            "./js/api.js",
            "./js/stages.js",
            "./js/render.js",
            "./js/terminal.js",
        ):
            self.assertIn(mod_path, app_js)

        from fastapi.testclient import TestClient
        import web_server

        client = TestClient(web_server.app)
        for route, symbol in (
            ("/static/js/highlight.js", "highlightCode"),
            ("/static/js/tool_meta.js", "getToolDisplayMeta"),
            ("/static/js/unittest_parser.js", "parseUnittestSummary"),
            ("/static/js/api.js", "readMetaToken"),
            ("/static/js/stages.js", "formatStageMeta"),
            ("/static/js/render.js", "renderTraceabilityHtml"),
            ("/static/js/terminal.js", "createTerminalController"),
        ):
            resp = client.get(route)
            self.assertEqual(resp.status_code, 200, f"Expected 200 for {route}")
            self.assertIn(f"export function {symbol}", resp.text)

        pyproject = (root / "pyproject.toml").read_text(encoding="utf-8")
        self.assertIn("[tool.ruff.lint]", pyproject)
        for rule in ('"E"', '"F"', '"W"', '"B"'):
            self.assertIn(rule, pyproject)

        ci_yml = (root / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
        self.assertIn("ruff check .", ci_yml)

    def test_frontend_stage_tracker_traceability_review_and_xss_escaping(self):
        """Frontend shows all 6 stages, renders traceability table and BLOCKING review lines safely, and escapes XSS."""
        root = Path(__file__).resolve().parent.parent
        html = (root / "static" / "index.html").read_text(encoding="utf-8")
        for stage_id in (
            'id="pill-analyst"',
            'id="pill-architect"',
            'id="pill-developer"',
            'id="pill-qa_debugger"',
            'id="pill-writer"',
            'id="pill-reviewer"',
        ):
            self.assertIn(stage_id, html)
        self.assertIn("6. Code Reviewer", html)
        self.assertIn('id="artifactPreview"', html)

        render_js = (root / "static" / "js" / "render.js").read_text(encoding="utf-8")
        stages_js = (root / "static" / "js" / "stages.js").read_text(encoding="utf-8")
        self.assertIn("renderReviewFindingsHtml", render_js)
        self.assertIn("review-blocking", render_js)
        self.assertIn("BLOCKING:", render_js)
        self.assertIn("traceability-table", render_js)
        self.assertIn("total_tokens", stages_js)
        self.assertIn("elapsed_sec", stages_js)

        node_bin = shutil.which("node")
        if node_bin:
            import subprocess as _sp

            script = (
                "import assert from 'node:assert/strict';\n"
                "import { renderTraceabilityHtml, renderReviewFindingsHtml, escapeHtml } from './static/js/render.js';\n"
                "import { STAGE_KEYS, formatStageMeta } from './static/js/stages.js';\n"
                "assert.equal(STAGE_KEYS.length, 6);\n"
                "assert.equal(STAGE_KEYS[5], 'reviewer');\n"
                "const meta = formatStageMeta({ steps_used: 4, total_tokens: 1520, elapsed_sec: 3.4 });\n"
                "assert.ok(meta.includes('4 steps') && meta.includes('1,520 tok') && meta.includes('3.4s'), meta);\n"
                "const traceMd = '# Matrix\\n| FR | Tasks | Tests | Status |\\n| :--- | :---: | :---: | :---: |\\n| FR-1 <script>alert(1)</script> | Yes | Yes | COVERED |\\n| FR-2 \"quote\" | No | No | GAP |\\n';\n"
                "const traceHtml = renderTraceabilityHtml(traceMd);\n"
                "assert.ok(traceHtml.includes('<table class=\"traceability-table\">'));\n"
                "assert.ok(traceHtml.includes('<th>FR</th>'));\n"
                "assert.ok(!traceHtml.includes('<script>'), 'XSS script tag must be escaped');\n"
                "assert.ok(traceHtml.includes('&lt;script&gt;alert(1)&lt;/script&gt;'));\n"
                "assert.ok(traceHtml.includes('&quot;quote&quot;'));\n"
                "const revMd = '# Code Review\\nBLOCKING: <img src=x onerror=alert(1)> missing check\\nSuggestion: ok\\n';\n"
                "const revHtml = renderReviewFindingsHtml(revMd);\n"
                "assert.ok(revHtml.includes('review-blocking'));\n"
                "assert.ok(!revHtml.includes('<img'), 'XSS img tag must be escaped');\n"
                "assert.ok(revHtml.includes('&lt;img src=x onerror=alert(1)&gt;'));\n"
                "assert.equal(escapeHtml(`'\"<>&`), '&#39;&quot;&lt;&gt;&amp;');\n"
            )
            proc = _sp.run(
                [node_bin, "--input-type=module", "-e", script],
                cwd=str(root),
                capture_output=True,
                text=True,
                timeout=15,
            )
            self.assertEqual(proc.returncode, 0, f"Node ESM check failed:\n{proc.stderr}")




class TestBenchmarkInfraErrors(unittest.TestCase):
    """Quota/rate-limit failures must not be counted as agent failures."""

    def test_is_infra_error_detects_quota(self):
        from scripts.run_benchmarks import is_infra_error
        self.assertTrue(is_infra_error("429 RESOURCE_EXHAUSTED. You exceeded your current quota"))
        self.assertFalse(is_infra_error("unittest_failed"))
        self.assertFalse(is_infra_error(None))

    def test_summaries_exclude_infra_error_runs(self):
        from scripts.run_benchmarks import summarize_overall, summarize_task_runs
        base = {"id": 1, "category": "c", "name": "n", "module": "m", "steps": 5, "tokens": 100,
                "elapsed_sec": 2.0, "stage4_self_healing_used": False}
        runs = [
            {**base, "success": True, "infra_error": False},
            {**base, "success": False, "infra_error": True, "steps": 1, "tokens": 0},
        ]
        per_task = summarize_task_runs(runs)
        self.assertEqual(per_task[0]["pass_rate"], "1/1")
        self.assertEqual(per_task[0]["infra_error_runs"], 1)
        overall = summarize_overall(runs, per_task)
        self.assertEqual(overall["total_runs"], 1)
        self.assertEqual(overall["infra_error_runs_excluded"], 1)

    def test_all_infra_errors_reports_na(self):
        from scripts.run_benchmarks import summarize_task_runs
        rec = {"id": 2, "category": "c", "name": "n", "module": "m", "steps": 1, "tokens": 0,
               "elapsed_sec": 1.0, "stage4_self_healing_used": False, "success": False, "infra_error": True}
        self.assertIn("n/a", summarize_task_runs([rec])[0]["pass_rate"])


class TestWorkspaceBranchExport(unittest.TestCase):
    """Tests for Phase 1 Git branch export in tools.export_workspace_to_branch."""

    def setUp(self):
        self._orig_workspace_dir = tools.WORKSPACE_DIR
        self._temp_ws = Path(tempfile.mkdtemp(prefix="juno_export_ws_")).resolve()
        self._temp_repo = Path(tempfile.mkdtemp(prefix="juno_export_repo_")).resolve()
        tools.WORKSPACE_DIR = self._temp_ws

        # Initialize a real target Git repo with an initial commit on 'main'
        self._git(self._temp_repo, "init", "-b", "main")
        self._git(self._temp_repo, "config", "user.name", "Repo Owner")
        self._git(self._temp_repo, "config", "user.email", "owner@example.com")
        (self._temp_repo / "base.txt").write_text("base\n", encoding="utf-8")
        self._git(self._temp_repo, "add", "base.txt")
        self._git(self._temp_repo, "commit", "-m", "chore: initial commit")

    def tearDown(self):
        tools.WORKSPACE_DIR = self._orig_workspace_dir
        shutil.rmtree(self._temp_ws, onerror=tools._rm_readonly)
        shutil.rmtree(self._temp_repo, onerror=tools._rm_readonly)

    @staticmethod
    def _git(repo: Path, *args: str):
        import subprocess as _sp
        return _sp.run(
            ["git", *args],
            cwd=str(repo),
            stdin=_sp.DEVNULL,
            capture_output=True,
            text=True,
            check=True,
        )

    def _populate_workspace(self, review_content: str | None = None) -> None:
        tools.write_file("calc.py", "def add(a, b):\n    return a + b\n")
        tools.write_file("sub/helper.py", "VALUE = 42\n")
        (self._temp_ws / "__pycache__").mkdir(exist_ok=True)
        (self._temp_ws / "__pycache__" / "calc.cpython-312.pyc").write_bytes(b"\x00\x01")
        (self._temp_ws / ".env").write_text("SECRET=do_not_export\n", encoding="utf-8")
        factory_dir = self._temp_ws / ".factory"
        factory_dir.mkdir(exist_ok=True)
        (factory_dir / "01_requirements.md").write_text("# Requirements\nFR-1\n", encoding="utf-8")
        (factory_dir / "02_architecture.md").write_text("# Architecture\n", encoding="utf-8")
        (factory_dir / "05_traceability.md").write_text("# Traceability\n", encoding="utf-8")
        if review_content is not None:
            (factory_dir / "06_review.md").write_text(review_content, encoding="utf-8")

    def test_branch_name_validation(self):
        self._populate_workspace()
        for bad in ("", "   ", "-leading", "feat..bad", "has space", "/lead", "trail/", "a//b", "a.lock", "HEAD"):
            res = tools.export_workspace_to_branch(bad, target_repo_dir=self._temp_repo)
            self.assertFalse(res["ok"], f"Expected invalid branch name {bad!r} to fail")
            self.assertIn("error", res)

    def test_review_gate_blocks_changes_requested_unless_forced(self):
        self._populate_workspace("## Blocking Findings\n- [BLOCKING] Bug\n\n## Verdict\nCHANGES_REQUESTED\n")
        blocked = tools.export_workspace_to_branch("feat/blocked", target_repo_dir=self._temp_repo)
        self.assertFalse(blocked["ok"])
        self.assertIn("CHANGES_REQUESTED", blocked["error"])

        # Force override succeeds
        forced = tools.export_workspace_to_branch(
            "feat/forced",
            target_repo_dir=self._temp_repo,
            force=True,
        )
        self.assertTrue(forced["ok"], forced)
        self.assertEqual(forced["branch"], "feat/forced")

    def test_dirty_target_repo_aborts(self):
        self._populate_workspace("## Blocking Findings\nNone.\n\n## Verdict\nAPPROVE\n")
        (self._temp_repo / "dirty.txt").write_text("uncommitted", encoding="utf-8")
        res = tools.export_workspace_to_branch("feat/dirty-check", target_repo_dir=self._temp_repo)
        self.assertFalse(res["ok"])
        self.assertIn("not clean", res["error"].lower())

    def test_non_git_target_repo_aborts(self):
        self._populate_workspace()
        non_git = Path(tempfile.mkdtemp(prefix="juno_nongit_")).resolve()
        try:
            res = tools.export_workspace_to_branch("feat/non-git", target_repo_dir=non_git)
            self.assertFalse(res["ok"])
            self.assertIn("not a git repository", res["error"].lower())
        finally:
            shutil.rmtree(non_git, onerror=tools._rm_readonly)

    def test_export_commit_governance_and_checkout_restoration(self):
        self._populate_workspace("## Blocking Findings\nNone.\n\n## Verdict\nAPPROVE\n")
        ws_head_before = tools.get_head_commit()
        self.assertIsNotNone(ws_head_before)

        res = tools.export_workspace_to_branch(
            "feat/juno_v1.0",
            target_repo_dir=self._temp_repo,
            include_governance=True,
        )
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["branch"], "feat/juno_v1.0")
        self.assertFalse(res["pushed"])
        self.assertIsNone(res["pr_url"])
        self.assertEqual(
            res["files_exported"],
            [
                "calc.py",
                "docs/juno-export/feat/juno_v1.0/01_requirements.md",
                "docs/juno-export/feat/juno_v1.0/05_traceability.md",
                "docs/juno-export/feat/juno_v1.0/06_review.md",
                "sub/helper.py",
            ],
        )

        # Target repo must be switched back to original branch ('main') with clean working tree
        cur_branch = self._git(self._temp_repo, "symbolic-ref", "--short", "HEAD").stdout.strip()
        self.assertEqual(cur_branch, "main")
        self.assertEqual(self._git(self._temp_repo, "status", "--porcelain").stdout.strip(), "")
        self.assertFalse((self._temp_repo / "calc.py").exists())

        # Verify commit exists on feat/juno_v1.0 with default message and excluded files absent
        branch_sha = self._git(self._temp_repo, "rev-parse", "feat/juno_v1.0").stdout.strip()
        self.assertEqual(res["commit_sha"], branch_sha)
        msg = self._git(self._temp_repo, "log", "-1", "--pretty=%s", "feat/juno_v1.0").stdout.strip()
        self.assertEqual(msg, "feat(juno-ai): export verified workspace build")
        tree_files = set(
            self._git(self._temp_repo, "ls-tree", "-r", "--name-only", "feat/juno_v1.0").stdout.splitlines()
        )
        self.assertIn("calc.py", tree_files)
        self.assertIn("sub/helper.py", tree_files)
        self.assertIn("docs/juno-export/feat/juno_v1.0/01_requirements.md", tree_files)
        self.assertNotIn(".env", tree_files)
        self.assertNotIn(".factory/02_architecture.md", tree_files)
        self.assertFalse(any("__pycache__" in f or f.startswith(".git") for f in tree_files))

        # Workspace isolated git remains untouched
        self.assertEqual(tools.get_head_commit(), ws_head_before)

        # Export with include_governance=False omits governance files
        res_no_gov = tools.export_workspace_to_branch(
            "feat/no-gov",
            commit_message="custom export message",
            target_repo_dir=self._temp_repo,
            include_governance=False,
        )
        self.assertTrue(res_no_gov["ok"], res_no_gov)
        self.assertEqual(res_no_gov["files_exported"], ["calc.py", "sub/helper.py"])
        msg2 = self._git(self._temp_repo, "log", "-1", "--pretty=%s", "feat/no-gov").stdout.strip()
        self.assertEqual(msg2, "custom export message")

    def test_push_to_bare_remote_and_push_failure_restores_branch(self):
        import subprocess as _sp

        self._populate_workspace("## Blocking Findings\nNone.\n\n## Verdict\nAPPROVE\n")

        # Missing origin remote fails push, but still restores original branch
        fail_res = tools.export_workspace_to_branch(
            "feat/push-fail",
            target_repo_dir=self._temp_repo,
            push=True,
        )
        self.assertFalse(fail_res["ok"])
        self.assertIn("git push failed", fail_res["error"])
        self.assertEqual(
            self._git(self._temp_repo, "symbolic-ref", "--short", "HEAD").stdout.strip(),
            "main",
        )

        # Intercept only the `push` invocation to avoid Windows sandbox MSYS sh.exe restrictions
        # on local filesystem remotes while running all real git branch/commit/checkout steps.
        real_target_git = tools._target_git
        push_calls: list[tuple[Path, tuple[str, ...]]] = []

        def fake_target_git(repo_dir: Path, *args: str):
            if args and args[0] == "push":
                push_calls.append((repo_dir, args))
                return _sp.CompletedProcess(args=["git", *args], returncode=0, stdout="", stderr="")
            return real_target_git(repo_dir, *args)

        with patch("tools._target_git", side_effect=fake_target_git):
            ok_res = tools.export_workspace_to_branch(
                "feat/push-ok",
                target_repo_dir=self._temp_repo,
                push=True,
            )
        self.assertTrue(ok_res["ok"], ok_res)
        self.assertTrue(ok_res["pushed"])
        self.assertEqual(len(push_calls), 1)
        self.assertEqual(push_calls[0][1], ("push", "-u", "origin", "feat/push-ok"))
        self.assertEqual(
            ok_res["commit_sha"],
            self._git(self._temp_repo, "rev-parse", "feat/push-ok").stdout.strip(),
        )
        self.assertEqual(
            self._git(self._temp_repo, "symbolic-ref", "--short", "HEAD").stdout.strip(),
            "main",
        )

    def test_parse_github_owner_repo(self):
        self.assertEqual(
            tools._parse_github_owner_repo("https://github.com/octocat/hello-world.git"),
            ("octocat", "hello-world"),
        )
        self.assertEqual(
            tools._parse_github_owner_repo("https://github.com/octocat/hello-world"),
            ("octocat", "hello-world"),
        )
        self.assertEqual(
            tools._parse_github_owner_repo("git@github.com:octocat/hello-world.git"),
            ("octocat", "hello-world"),
        )
        self.assertEqual(
            tools._parse_github_owner_repo("ssh://git@github.com/octocat/hello-world.git"),
            ("octocat", "hello-world"),
        )
        self.assertIsNone(tools._parse_github_owner_repo("https://gitlab.com/octocat/hello.git"))
        self.assertIsNone(tools._parse_github_owner_repo("C:/local/bare/repo"))

    def test_create_pr_rest_api_enforces_push_and_builds_markdown_body(self):
        import io
        import subprocess as _sp

        self._populate_workspace("## Blocking Findings\nNone.\n\n## Verdict\nAPPROVE\n")
        (self._temp_ws / ".factory" / "05_traceability.md").write_text(
            "# Requirement Traceability Matrix\n\n"
            "| FR ID | In `.factory/03_tasks.md` | In `test_*.py` | Status |\n"
            "| :--- | :---: | :---: | :---: |\n"
            "| FR-1 | Yes | Yes | COVERED |\n\n"
            "**Summary:** 1/1 requirements fully traced across tasks and tests.\n",
            encoding="utf-8",
        )
        self._git(self._temp_repo, "remote", "add", "origin", "git@github.com:acme/juno-demo.git")

        real_target_git = tools._target_git
        captured_push: list[tuple[str, ...]] = []
        captured_http: dict = {}

        def fake_target_git(repo_dir: Path, *args: str):
            if args and args[0] == "push":
                captured_push.append(args)
                return _sp.CompletedProcess(args=["git", *args], returncode=0, stdout="", stderr="")
            return real_target_git(repo_dir, *args)

        class FakeHttpResponse:
            def __init__(self, payload: bytes):
                self._buf = io.BytesIO(payload)

            def read(self):
                return self._buf.read()

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        def fake_urlopen(req, timeout=None):
            captured_http["url"] = req.full_url
            captured_http["method"] = req.get_method()
            captured_http["timeout"] = timeout
            captured_http["auth"] = req.get_header("Authorization")
            captured_http["body"] = json.loads(req.data.decode("utf-8"))
            return FakeHttpResponse(json.dumps({"html_url": "https://github.com/acme/juno-demo/pull/42"}).encode("utf-8"))

        with patch.dict("os.environ", {"GITHUB_TOKEN": "ghp_test_token"}, clear=False), patch(
            "tools._target_git", side_effect=fake_target_git
        ), patch("urllib.request.urlopen", side_effect=fake_urlopen):
            res = tools.export_workspace_to_branch(
                "feat/pr-api",
                target_repo_dir=self._temp_repo,
                push=False,
                create_pr=True,
                pr_title="feat: add verified calc module",
                base_branch="main",
            )

        self.assertTrue(res["ok"], res)
        self.assertTrue(res["pushed"])
        self.assertEqual(captured_push, [("push", "-u", "origin", "feat/pr-api")])
        self.assertEqual(res["pr_url"], "https://github.com/acme/juno-demo/pull/42")
        self.assertNotIn("pr_warning", res)
        self.assertEqual(captured_http["url"], "https://api.github.com/repos/acme/juno-demo/pulls")
        self.assertEqual(captured_http["method"], "POST")
        self.assertEqual(captured_http["timeout"], 15)
        self.assertEqual(captured_http["auth"], "Bearer ghp_test_token")
        self.assertEqual(captured_http["body"]["title"], "feat: add verified calc module")
        self.assertEqual(captured_http["body"]["head"], "feat/pr-api")
        self.assertEqual(captured_http["body"]["base"], "main")
        pr_body = captured_http["body"]["body"]
        self.assertIn("FR-1", pr_body)
        self.assertIn("1/1 requirements fully traced", pr_body)
        self.assertIn("APPROVE", pr_body)

    def test_create_pr_gh_cli_fallback_and_missing_auth_warning(self):
        import subprocess as _sp

        self._populate_workspace("## Blocking Findings\nNone.\n\n## Verdict\nAPPROVE\n")
        real_target_git = tools._target_git
        real_subprocess_run = _sp.run
        gh_calls: list[tuple[list[str], dict]] = []

        def fake_target_git(repo_dir: Path, *args: str):
            if args and args[0] == "push":
                return _sp.CompletedProcess(args=["git", *args], returncode=0, stdout="", stderr="")
            return real_target_git(repo_dir, *args)

        def fake_subprocess_run(cmd, **kwargs):
            if isinstance(cmd, list) and cmd and "gh" in str(cmd[0]).lower() and cmd[1:3] == ["pr", "create"]:
                gh_calls.append((cmd, kwargs))
                return _sp.CompletedProcess(
                    args=cmd,
                    returncode=0,
                    stdout="https://github.com/acme/juno-demo/pull/99\n",
                    stderr="",
                )
            return real_subprocess_run(cmd, **kwargs)

        clean_env_patch = {k: v for k, v in os.environ.items() if k not in {"GITHUB_TOKEN", "GH_TOKEN"}}

        # Fallback to gh CLI when no token is set
        with patch.dict("os.environ", clean_env_patch, clear=True), patch(
            "tools._target_git", side_effect=fake_target_git
        ), patch("shutil.which", return_value="C:/bin/gh.exe"), patch(
            "subprocess.run", side_effect=fake_subprocess_run
        ):
            gh_res = tools.export_workspace_to_branch(
                "feat/pr-gh-cli",
                target_repo_dir=self._temp_repo,
                create_pr=True,
                pr_title="feat: gh cli pr",
                base_branch="develop",
            )

        self.assertTrue(gh_res["ok"], gh_res)
        self.assertTrue(gh_res["pushed"])
        self.assertEqual(gh_res["pr_url"], "https://github.com/acme/juno-demo/pull/99")
        self.assertEqual(len(gh_calls), 1)
        cmd_called, kwargs_called = gh_calls[0]
        self.assertFalse(kwargs_called["shell"])
        self.assertEqual(
            cmd_called[:9],
            ["C:/bin/gh.exe", "pr", "create", "--base", "develop", "--head", "feat/pr-gh-cli", "--title", "feat: gh cli pr"],
        )
        self.assertEqual(cmd_called[9], "--body")

        # Neither token nor gh CLI: keeps pushed branch intact and sets pr_warning
        with patch.dict("os.environ", clean_env_patch, clear=True), patch(
            "tools._target_git", side_effect=fake_target_git
        ), patch("shutil.which", return_value=None):
            warn_res = tools.export_workspace_to_branch(
                "feat/pr-no-auth",
                target_repo_dir=self._temp_repo,
                create_pr=True,
            )

        self.assertTrue(warn_res["ok"], warn_res)
        self.assertTrue(warn_res["pushed"])
        self.assertIsNone(warn_res["pr_url"])
        self.assertIn("pr_warning", warn_res)
        self.assertIn("GITHUB_TOKEN", warn_res["pr_warning"])
        self.assertEqual(
            self._git(self._temp_repo, "symbolic-ref", "--short", "HEAD").stdout.strip(),
            "main",
        )


class TestPhase3ExportIntegrations(unittest.TestCase):
    """Tests for Phase 3 CLI flags in pipeline/orchestrator.py and /api/workspace/export-branch."""

    def test_cli_export_branch_runs_on_success_and_skips_on_failure(self):
        import contextlib
        import io
        from pipeline.orchestrator import FactoryPipelineResult, main as orchestrator_main

        ok_factory_res = FactoryPipelineResult(
            project_prompt="build cli",
            success=True,
            total_steps=3,
            total_tokens=100,
            total_elapsed_sec=1.2,
        )
        export_payload = {
            "ok": True,
            "branch": "feat/cli-out",
            "commit_sha": "abc123def456",
            "files_exported": ["app.py"],
            "pushed": True,
            "pr_url": "https://github.com/acme/demo/pull/7",
        }

        buf = io.StringIO()
        with patch.object(
            sys,
            "argv",
            ["orchestrator.py", "build", "cli", "--export-branch", "feat/cli-out", "--push-branch", "--create-pr"],
        ), patch("pipeline.orchestrator.run_software_factory", return_value=ok_factory_res), patch(
            "tools.export_workspace_to_branch", return_value=export_payload
        ) as mock_export, contextlib.redirect_stdout(buf):
            orchestrator_main()

        mock_export.assert_called_once_with(
            branch_name="feat/cli-out",
            push=True,
            create_pr=True,
        )
        out = buf.getvalue()
        self.assertIn("feat/cli-out", out)
        self.assertIn("abc123def456", out)
        self.assertIn("https://github.com/acme/demo/pull/7", out)

        # Failed export prints clear error
        err_buf = io.StringIO()
        with patch.object(
            sys,
            "argv",
            ["orchestrator.py", "build", "cli", "--export-branch", "feat/fail"],
        ), patch("pipeline.orchestrator.run_software_factory", return_value=ok_factory_res), patch(
            "tools.export_workspace_to_branch", return_value={"ok": False, "error": "Working tree dirty"}
        ), contextlib.redirect_stdout(err_buf):
            orchestrator_main()
        self.assertIn("Working tree dirty", err_buf.getvalue())

        # Failed factory run must not export
        fail_factory_res = FactoryPipelineResult(
            project_prompt="build cli",
            success=False,
            total_steps=1,
            total_tokens=20,
            total_elapsed_sec=0.5,
        )
        with patch.object(
            sys,
            "argv",
            ["orchestrator.py", "build", "cli", "--export-branch", "feat/skip"],
        ), patch("pipeline.orchestrator.run_software_factory", return_value=fail_factory_res), patch(
            "tools.export_workspace_to_branch"
        ) as mock_export_fail, contextlib.redirect_stdout(io.StringIO()):
            orchestrator_main()
        mock_export_fail.assert_not_called()

    def test_web_api_export_branch_success_and_error(self):
        client = TestClient(web_server.app)
        headers = {"X-Juno-Token": web_server.SESSION_TOKEN}

        success_res = {
            "ok": True,
            "branch": "feat/web-out",
            "commit_sha": "deadbeef01",
            "files_exported": ["main.py"],
            "pushed": True,
            "pr_url": "https://github.com/acme/demo/pull/42",
        }
        with patch("tools.export_workspace_to_branch", return_value=success_res) as mock_export:
            resp = client.post(
                "/api/workspace/export-branch",
                headers=headers,
                json={
                    "branch_name": "feat/web-out",
                    "commit_message": "feat: web export",
                    "push": True,
                    "create_pr": True,
                    "pr_title": "PR Title",
                    "base_branch": "develop",
                    "force": True,
                },
            )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json(), success_res)
        mock_export.assert_called_once_with(
            branch_name="feat/web-out",
            commit_message="feat: web export",
            push=True,
            create_pr=True,
            pr_title="PR Title",
            base_branch="develop",
            force=True,
        )

        with patch(
            "tools.export_workspace_to_branch",
            return_value={"ok": False, "error": "Invalid branch name"},
        ):
            err_resp = client.post(
                "/api/workspace/export-branch",
                headers=headers,
                json={"branch_name": "bad..branch"},
            )
        self.assertEqual(err_resp.status_code, 400)
        self.assertEqual(err_resp.json(), {"detail": "Invalid branch name"})


if __name__ == "__main__":
    unittest.main()
