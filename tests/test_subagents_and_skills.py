"""Offline unit tests for reusable Skills, isolated Subagents, and Agentic SDLC UI controls."""

from __future__ import annotations

from pathlib import Path
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

from harness.artifacts import inspect_workspace_snapshot
from harness.loop import AgenticSDLC
from harness.skills import BUILTIN_SKILLS, list_available_skills, load_skill
from harness.subagents import spawn_subagent
from tests._helpers import IsolatedWorkspaceTestCase, _mock_fn_response
import web_server


class TestSubagentsAndSkills(IsolatedWorkspaceTestCase):
    """Tests for `.juno/skills/`, `blind_test_writer`, `independent_reviewer`, and UI controls."""

    def test_skills_loader_builtins_workspace_override_and_snapshot(self):
        skills = list_available_skills(self._temp_dir)
        for name in BUILTIN_SKILLS:
            self.assertIn(name, skills)

        builtin_skill = load_skill("blind-test-author", workspace_dir=self._temp_dir)
        self.assertEqual(builtin_skill["source"], "builtin")
        self.assertIn("REQ-", builtin_skill["content"])

        # Workspace-local `.juno/skills/<name>.md` overrides built-in skill
        custom_dir = self._temp_dir / ".juno" / "skills"
        custom_dir.mkdir(parents=True, exist_ok=True)
        (custom_dir / "security-review.md").write_text("# Custom Security Skill\nCheck SSRF.\n", encoding="utf-8")
        (custom_dir / "custom-deploy.md").write_text("# Deploy Skill\nVerify health.\n", encoding="utf-8")

        loaded_override = load_skill("security-review", workspace_dir=self._temp_dir)
        self.assertEqual(loaded_override["source"], "workspace")
        self.assertIn("Check SSRF.", loaded_override["content"])
        self.assertIn("custom-deploy", list_available_skills(self._temp_dir))

        for bad_name in ("../secret", "a/b", ""):
            with self.assertRaises(ValueError):
                load_skill(bad_name, workspace_dir=self._temp_dir)

        snap = inspect_workspace_snapshot(self._temp_dir)
        self.assertIn("custom-deploy", snap.available_skills)
        self.assertIn("blind-test-author", snap.available_skills)

        client = TestClient(web_server.app)
        state_res = client.get("/api/agentic/state")
        self.assertEqual(state_res.status_code, 200)
        self.assertIn("custom-deploy", state_res.json()["available_skills"])

    def test_blind_test_writer_blocks_impl_reads_and_allows_spec_and_test_writes(self):
        (self._temp_dir / "spec.md").write_text(
            "# Spec\n- REQ-1: `add(a, b)` returns `a + b`.\n",
            encoding="utf-8",
        )
        (self._temp_dir / "calc.py").write_text(
            "SECRET_IMPL = 'do_not_leak'\ndef add(a, b):\n    return a + b\n",
            encoding="utf-8",
        )

        observed_outputs = []
        turns = [
            (_mock_fn_response("list_files", {"directory": "."}), "mock-model"),
            (_mock_fn_response("read_file", {"path": "calc.py"}), "mock-model"),
            (_mock_fn_response("read_file", {"path": "spec.md"}), "mock-model"),
            (_mock_fn_response("write_test", {"path": "calc.py", "content": "# overwrite attempt"}), "mock-model"),
            (
                _mock_fn_response(
                    "write_test",
                    {
                        "path": "test_calc.py",
                        "content": (
                            "import unittest\nfrom calc import add\n"
                            "class TestCalc(unittest.TestCase):\n"
                            '    def test_add(self):\n        """REQ-1"""\n        self.assertEqual(add(2, 3), 5)\n'
                        ),
                    },
                ),
                "mock-model",
            ),
            (_mock_fn_response("finish_turn", {"summary": "Wrote unbiased test_calc.py from spec.md."}), "mock-model"),
        ]
        idx = {"i": 0}

        def fake_sub_gemini(client, system_prompt, contents, tool_decls):
            resp = turns[idx["i"]]
            idx["i"] += 1
            return resp

        def capture(ev):
            if ev.get("type") == "subagent_tool":
                observed_outputs.append((ev["tool"], ev["output"]))

        with patch.dict("os.environ", {"GEMINI_API_KEY": "dummy-key"}), patch(
            "harness.subagents._call_gemini", new=fake_sub_gemini
        ):
            res = spawn_subagent(
                role="blind_test_writer",
                workspace_dir=self._temp_dir,
                prompt="Write specification tests for REQ-1",
                on_event=capture,
            )

        self.assertTrue(res.success)
        self.assertEqual(res.files_written, ["test_calc.py"])
        self.assertTrue((self._temp_dir / "test_calc.py").is_file())
        # calc.py remained untouched and hidden from list_files and read_file
        self.assertIn("SECRET_IMPL", (self._temp_dir / "calc.py").read_text(encoding="utf-8"))
        list_out = next(out for tool, out in observed_outputs if tool == "list_files")
        self.assertNotIn("calc.py", list_out)
        self.assertIn("spec.md", list_out)

        read_calc_out = next(out for tool, out in observed_outputs if tool == "read_file")
        self.assertIn("SUBAGENT ACCESS DENIED: blind_test_writer", read_calc_out)
        self.assertGreaterEqual(len(res.blocked_actions), 2)

    def test_independent_reviewer_writes_review_without_mutating_code(self):
        (self._temp_dir / "spec.md").write_text("# Spec\nREQ-1: greet\n", encoding="utf-8")
        (self._temp_dir / "greet.py").write_text("def greet():\n    return 'hi'\n", encoding="utf-8")

        turns = [
            (_mock_fn_response("load_skill", {"name": "security-review"}), "mock-model"),
            (_mock_fn_response("read_file", {"path": "greet.py"}), "mock-model"),
            (_mock_fn_response("write_review", {"content": "# Attempt", "path": "greet.py"}), "mock-model"),
            (
                _mock_fn_response(
                    "write_review",
                    {"content": "# Code Review\n\n## Blocking Findings\nNone.\n\n## Verdict\nAPPROVE\n"},
                ),
                "mock-model",
            ),
            (_mock_fn_response("finish_turn", {"summary": "Approved in REVIEW.md."}), "mock-model"),
        ]
        idx = {"i": 0}

        def fake_sub_gemini(client, system_prompt, contents, tool_decls):
            resp = turns[idx["i"]]
            idx["i"] += 1
            return resp

        with patch.dict("os.environ", {"GEMINI_API_KEY": "dummy-key"}), patch(
            "harness.subagents._call_gemini", new=fake_sub_gemini
        ):
            res = spawn_subagent(
                role="independent_reviewer",
                workspace_dir=self._temp_dir,
                prompt="Audit greet.py against spec.md",
            )

        self.assertTrue(res.success)
        self.assertEqual(res.files_written, ["REVIEW.md"])
        self.assertIn("APPROVE", (self._temp_dir / "REVIEW.md").read_text(encoding="utf-8"))
        self.assertEqual(
            (self._temp_dir / "greet.py").read_text(encoding="utf-8"),
            "def greet():\n    return 'hi'\n",
        )
        self.assertEqual(len(res.blocked_actions), 1)

    def test_agentic_sdlc_load_skill_and_delegate_subagent_integration(self):
        (self._temp_dir / "spec.md").write_text("# Spec\n- REQ-1: `double(n)` returns `n * 2`.\n", encoding="utf-8")
        (self._temp_dir / "plan.md").write_text("# Plan\nStatus: APPROVED\n1. Implement double.py & tests.\n", encoding="utf-8")

        parent_turns = [
            _mock_fn_response("load_skill", {"name": "blind-test-author"}),
            _mock_fn_response("write_code", {"path": "double.py", "content": "def double(n):\n    return n * 2\n"}),
            _mock_fn_response(
                "delegate_subagent",
                {"role": "blind_test_writer", "prompt": "Write unbiased unit tests from spec.md"},
            ),
            _mock_fn_response("run_tests", {"targets": ["test_double.py"], "full": False}),
            _mock_fn_response("finish_turn", {"summary": "Built double.py with blind-authored tests."}),
        ]
        parent_idx = {"i": 0}

        subagent_turns = [
            (_mock_fn_response("read_file", {"path": "double.py"}), "mock-model"),
            (_mock_fn_response("read_file", {"path": "spec.md"}), "mock-model"),
            (
                _mock_fn_response(
                    "write_test",
                    {
                        "path": "test_double.py",
                        "content": (
                            "import unittest\nfrom double import double\n"
                            "class TestDouble(unittest.TestCase):\n"
                            '    def test_req_1_double(self):\n        """REQ-1"""\n        self.assertEqual(double(4), 8)\n'
                        ),
                    },
                ),
                "mock-model",
            ),
            (_mock_fn_response("finish_turn", {"summary": "Created test_double.py"}), "mock-model"),
        ]
        sub_idx = {"i": 0}

        def fake_parent_gemini(self, client, system_prompt, contents, tool_decls):
            resp = parent_turns[parent_idx["i"]]
            parent_idx["i"] += 1
            return resp

        def fake_sub_gemini(client, system_prompt, contents, tool_decls):
            resp = subagent_turns[sub_idx["i"]]
            sub_idx["i"] += 1
            return resp

        observed = []

        def on_event(ev):
            if ev.get("type") == "tool_result":
                observed.append((ev.get("tool"), ev.get("output", "")))

        with patch.dict("os.environ", {"GEMINI_API_KEY": "dummy-key"}), patch(
            "harness.loop.AgenticSDLC._call_gemini", new=fake_parent_gemini
        ), patch("harness.subagents._call_gemini", new=fake_sub_gemini):
            harness = AgenticSDLC(self._temp_dir, mode="auto")
            res = harness.run("Build double.py", on_event=on_event)

        self.assertTrue(res.success)
        self.assertEqual(res.status, "completed")
        self.assertTrue((self._temp_dir / "double.py").is_file())
        self.assertTrue((self._temp_dir / "test_double.py").is_file())
        skill_out = next(out for tool, out in observed if tool == "load_skill")
        self.assertIn("Skill `blind-test-author`", skill_out)
        sub_out = next(out for tool, out in observed if tool == "delegate_subagent")
        self.assertIn("test_double.py", sub_out)
        self.assertIn("Blocked: 1", sub_out)

    def test_frontend_agentic_sdlc_controls_and_kg_badge_present(self):
        root = Path(__file__).resolve().parent.parent
        html = (root / "static" / "index.html").read_text(encoding="utf-8")
        css = (root / "static" / "app.css").read_text(encoding="utf-8")
        app_js = (root / "static" / "app.js").read_text(encoding="utf-8")
        api_js = (root / "static" / "js" / "api.js").read_text(encoding="utf-8")

        for container_id in ("agenticLoopCard", "artifactPillsRow"):
            self.assertIn(container_id, html)
        self.assertIn(".agentic-loop-card", css)

        for dom_id in (
            "kgBadge",
            "art-intent",
            "art-spec",
            "art-plan",
            "art-review",
            "agenticPlanBtn",
            "agenticApprovePlanBtn",
            "agenticAutoBtn",
        ):
            self.assertIn(dom_id, html)
            self.assertIn(dom_id, app_js)

        for endpoint in ("/api/agentic/state", "/api/knowledge-graph", "/api/agentic/run", "/api/agentic/approve-plan"):
            self.assertIn(endpoint, api_js)


if __name__ == "__main__":
    unittest.main()
