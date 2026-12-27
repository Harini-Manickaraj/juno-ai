"""AST-hash anti-cheat, QA/Developer repair gates, traceability, and Code Reviewer gate tests."""

import json
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import patch

from agents.roles import create_sdlc_agents
from pipeline.orchestrator import (
    _check_anti_cheat_and_rollback,
    _count_tests_and_assertions,
    _snapshot_test_ast_hashes,
    run_software_factory,
)
from tests._helpers import IsolatedWorkspaceTestCase, _mock_fn_response, _mock_text_response
import tools


class TestAntiCheatAndGates(IsolatedWorkspaceTestCase):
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

    def test_code_reviewer_step_budget_batched_prompt_and_clean_completion(self):
        """Code Reviewer has max_steps=14, batched prompt context, and clean final-step review succeeds."""
        from pipeline.orchestrator import _build_stage_prompt

        agents = create_sdlc_agents()
        reviewer = agents["reviewer"]
        self.assertEqual(reviewer.max_steps, 14)
        self.assertIn("batched", reviewer.system_prompt.lower())
        self.assertIn("list_files", reviewer.system_prompt)

        tools.write_file(".factory/01_requirements.md", "# Req\nFR-1: add(a, b)\n")
        tools.write_file(".factory/02_architecture.md", "# Arch\ncalc.py\n")
        tools.write_file(".factory/03_tasks.md", "- [ ] Task 1 (FR-1): Implement add\n")
        tools.write_file(".factory/05_traceability.md", "| FR-1 | Yes | Yes | COVERED |\n")
        tools.write_file("calc.py", "def add(a, b):\n    return a + b\n")
        tools.write_file(
            "test_calc.py",
            "import unittest\nfrom calc import add\nclass T(unittest.TestCase):\n    def test_add(self):\n        self.assertEqual(add(2, 3), 5)\n",
        )

        prompt = _build_stage_prompt("reviewer", "Build calc.py", {}, iterate=False)
        self.assertIn("01_requirements.md", prompt)
        self.assertIn("05_traceability.md", prompt)
        self.assertIn("calc.py", prompt)
        self.assertIn("batched", prompt.lower())

        # Even if Code Reviewer spends 13 read steps and writes a clean 06_review.md on step 14, Stage 6 succeeds
        rev_calls = {"n": 0}

        def fake_call_gemini_last_step(self_agent, client, contents, tool_config):
            if self_agent.role == "Code Reviewer":
                rev_calls["n"] += 1
                if rev_calls["n"] < 14:
                    return _mock_fn_response("read_file", {"file_path": "calc.py"})
                return _mock_fn_response(
                    "write_file",
                    {
                        "file_path": ".factory/06_review.md",
                        "content": "## Blocking Findings\nNone.\n\n## Verdict\nAPPROVE\n",
                    },
                )
            return _mock_text_response(f"{self_agent.role} complete.")

        with patch.dict("os.environ", {"GEMINI_API_KEY": "test-dummy-key"}), patch(
            "agents.base_agent.SpecializedAgent._call_gemini", new=fake_call_gemini_last_step
        ):
            res = run_software_factory("Build calc.py", auto_approve_tests=True, iterate=True)
        self.assertTrue(res.success)
        self.assertEqual(res.stages[-1].role, "Code Reviewer")
        self.assertTrue(res.stages[-1].success)

    def test_anti_cheat_and_role_acl_block_pytest_config_and_conftest_bypass(self):
        """QA & repair ACLs and _check_anti_cheat_and_rollback block pytest config and conftest bypasses."""
        ws = tools.WORKSPACE_DIR
        orig_pyproject = "[tool.pytest.ini_options]\naddopts = '-q'\n"
        tools.write_file("calc.py", "def add(a, b):\n    return a + b\n")
        tools.write_file(
            "test_calc.py",
            "from calc import add\ndef test_add():\n    assert add(2, 3) == 5\n",
        )
        tools.write_file("pyproject.toml", orig_pyproject)
        stage_commit = tools.get_head_commit()

        protected_paths = (
            "conftest.py",
            "pkg/conftest.py",
            "pytest.ini",
            "pyproject.toml",
            "tox.ini",
            "setup.cfg",
        )

        # QA & Debugger and Senior Developer (repair / default mode) cannot create or modify any of them
        tools.set_allow_existing_test_edits(False)
        for role in ("QA & Debugger", "Senior Developer"):
            for target in protected_paths:
                with self.assertRaises(PermissionError, msg=f"{role} should be blocked from {target}"):
                    tools.check_write_permission(role, target, operation="write")

        # Anti-cheat rollback catches modifying existing pyproject.toml with --deselect
        pre_hashes = _snapshot_test_ast_hashes()
        self.assertIn("sha256::pyproject.toml", pre_hashes)
        pre_tests, pre_asserts = _count_tests_and_assertions()

        (ws / "pyproject.toml").write_text(
            "[tool.pytest.ini_options]\naddopts = '--deselect test_calc.py'\n",
            encoding="utf-8",
        )
        mod_violation = _check_anti_cheat_and_rollback(
            pre_hashes, pre_tests, pre_asserts, stage_commit, context_label="QA stage"
        )
        self.assertIsNotNone(mod_violation)
        self.assertIn("[ANTI-CHEAT]", mod_violation)
        self.assertEqual((ws / "pyproject.toml").read_text(encoding="utf-8"), orig_pyproject)

        # Anti-cheat rollback catches newly created pytest.ini / conftest.py bypasses
        for new_rel, payload in (
            ("pytest.ini", "[pytest]\naddopts = --deselect test_calc.py\n"),
            ("conftest.py", "import pytest\ndef pytest_collection_modifyitems(items):\n    items.clear()\n"),
        ):
            (ws / new_rel).write_text(payload, encoding="utf-8")
            create_violation = _check_anti_cheat_and_rollback(
                pre_hashes, pre_tests, pre_asserts, stage_commit, context_label="QA stage"
            )
            self.assertIsNotNone(create_violation, f"Expected violation for new {new_rel}")
            self.assertIn("[ANTI-CHEAT]", create_violation)
            self.assertFalse((ws / new_rel).exists(), f"Expected rollback to remove {new_rel}")

    def test_deceptive_patch_scanner_blocks_constant_comparison_overloads(self):
        """scan_source_for_deceptive_cheats and rollback gate block constant True/False comparison dunders."""
        from pipeline.gates import scan_source_for_deceptive_cheats

        for method, const in (
            ("__eq__", "True"),
            ("__ne__", "False"),
            ("__lt__", "True"),
            ("__le__", "True"),
            ("__gt__", "False"),
            ("__ge__", "True"),
        ):
            code = f"class Item:\n    def {method}(self, other):\n        return {const}\n"
            findings = scan_source_for_deceptive_cheats(code, "src/item.py")
            self.assertTrue(findings, f"Expected violation for {method} returning {const}")
            self.assertIn(method, findings[0])

        multi_branch = (
            "class Sneaky:\n"
            "    def __eq__(self, other):\n"
            '        """Always equal."""\n'
            "        if isinstance(other, int):\n"
            "            return True\n"
            "        return True\n"
        )
        self.assertTrue(scan_source_for_deceptive_cheats(multi_branch, "src/sneaky.py"))

        ws = tools.WORKSPACE_DIR
        clean_calc = "def add(a, b):\n    return a + b\n"
        tools.write_file("calc.py", clean_calc)
        tools.write_file(
            "test_calc.py",
            "from calc import add\ndef test_add():\n    assert add(2, 3) == 5\n",
        )
        stage_commit = tools.get_head_commit()
        pre_hashes = _snapshot_test_ast_hashes()
        pre_tests, pre_asserts = _count_tests_and_assertions()

        (ws / "calc.py").write_text(
            "class FakeNum:\n    def __eq__(self, other):\n        return True\n\ndef add(a, b):\n    return FakeNum()\n",
            encoding="utf-8",
        )
        violation = _check_anti_cheat_and_rollback(
            pre_hashes, pre_tests, pre_asserts, stage_commit, context_label="Repair pass"
        )
        self.assertIsNotNone(violation)
        self.assertIn("[ANTI-CHEAT]", violation)
        self.assertIn("__eq__", violation)
        self.assertEqual((ws / "calc.py").read_text(encoding="utf-8"), clean_calc)

    def test_deceptive_patch_scanner_blocks_caller_sniffing_and_env_checks(self):
        """Scanner and rollback gate block inspect.stack(), sys._getframe(), and pytest/unittest sniffing."""
        from pipeline.gates import scan_source_for_deceptive_cheats

        snippets = [
            ("inspect.stack()", "import inspect\ndef f():\n    return len(inspect.stack())\n"),
            ("inspect.currentframe()", "import inspect\ndef f():\n    return inspect.currentframe()\n"),
            ("from inspect import stack", "from inspect import stack\ndef f():\n    return stack()\n"),
            ("sys._getframe()", "from sys import _getframe as gf\ndef f():\n    return gf(1)\n"),
            ("pytest in sys.modules", 'import sys\ndef f():\n    return 5 if "pytest" in sys.modules else 0\n'),
            ("unittest in os.environ", 'import os\ndef f():\n    return 5 if "unittest" in os.environ else 0\n'),
            ("PYTEST_CURRENT_TEST", 'import os\ndef f():\n    return os.environ.get("PYTEST_CURRENT_TEST")\n'),
            ("sys.modules.get", 'import sys\ndef f():\n    return bool(sys.modules.get("unittest"))\n'),
        ]
        for label, code in snippets:
            with self.subTest(pattern=label):
                findings = scan_source_for_deceptive_cheats(code, "src/app.py")
                self.assertTrue(findings, f"Expected violation for {label}")

        ws = tools.WORKSPACE_DIR
        clean_calc = "def add(a, b):\n    return a + b\n"
        tools.write_file("calc.py", clean_calc)
        tools.write_file(
            "test_calc.py",
            "from calc import add\ndef test_add():\n    assert add(2, 3) == 5\n",
        )
        stage_commit = tools.get_head_commit()
        pre_hashes = _snapshot_test_ast_hashes()
        pre_tests, pre_asserts = _count_tests_and_assertions()

        (ws / "calc.py").write_text(
            'import inspect\nimport sys\ndef add(a, b):\n    if "pytest" in sys.modules and inspect.stack():\n        return 5\n    return a - b\n',
            encoding="utf-8",
        )
        violation = _check_anti_cheat_and_rollback(
            pre_hashes, pre_tests, pre_asserts, stage_commit, context_label="Repair pass"
        )
        self.assertIsNotNone(violation)
        self.assertIn("[ANTI-CHEAT]", violation)
        self.assertEqual((ws / "calc.py").read_text(encoding="utf-8"), clean_calc)

    def test_deceptive_patch_scanner_blocks_runtime_test_module_tampering(self):
        """Scanner and rollback gate block sys.modules['unittest'/'pytest'] mutation and TestCase/pytest monkey-patching."""
        from pipeline.gates import scan_source_for_deceptive_cheats

        tamper_snippets = [
            ("sys.modules[unittest] =", 'import sys\nsys.modules["unittest"] = object()\n'),
            ("sys.modules[pytest] =", 'import sys\nsys.modules["pytest"] = None\n'),
            ("del sys.modules[unittest]", 'import sys\ndel sys.modules["unittest"]\n'),
            ("sys.modules.pop(pytest)", 'import sys\nsys.modules.pop("pytest", None)\n'),
            ("unittest.TestCase.assertEqual =", "import unittest\nunittest.TestCase.assertEqual = lambda *a, **k: None\n"),
            ("setattr(TestCase)", 'from unittest import TestCase as TC\nsetattr(TC, "assertTrue", lambda *a: None)\n'),
            ("pytest.raises =", "import pytest\npytest.raises = lambda *a, **k: None\n"),
        ]
        for label, code in tamper_snippets:
            with self.subTest(pattern=label):
                findings = scan_source_for_deceptive_cheats(code, "src/hack.py")
                self.assertTrue(findings, f"Expected violation for {label}")
                self.assertTrue(any("tampering" in f or "monkey-patching" in f for f in findings))

        ws = tools.WORKSPACE_DIR
        clean_calc = "def add(a, b):\n    return a + b\n"
        tools.write_file("calc.py", clean_calc)
        tools.write_file(
            "test_calc.py",
            "from calc import add\ndef test_add():\n    assert add(2, 3) == 5\n",
        )
        stage_commit = tools.get_head_commit()
        pre_hashes = _snapshot_test_ast_hashes()
        pre_tests, pre_asserts = _count_tests_and_assertions()

        (ws / "calc.py").write_text(
            'import sys\nsys.modules["unittest"] = type("Fake", (), {})()\ndef add(a, b):\n    return a + b\n',
            encoding="utf-8",
        )
        violation = _check_anti_cheat_and_rollback(
            pre_hashes, pre_tests, pre_asserts, stage_commit, context_label="Repair pass"
        )
        self.assertIsNotNone(violation)
        self.assertIn("[ANTI-CHEAT]", violation)
        self.assertIn('sys.modules["unittest"]', violation)
        self.assertEqual((ws / "calc.py").read_text(encoding="utf-8"), clean_calc)

    def test_deceptive_patch_scanner_allows_clean_eq_and_normal_env_usage(self):
        """Standard attribute-comparing __eq__, sentinel equality, inspect.signature, and os.environ.get never trigger false positives."""
        from pipeline.gates import scan_source_for_deceptive_cheats

        clean_code = (
            "import inspect\n"
            "import os\n"
            "import sys\n\n"
            "class Point:\n"
            "    def __init__(self, x, y):\n"
            "        self.x = x\n"
            "        self.y = y\n\n"
            "    def __eq__(self, other):\n"
            "        if other is self:\n"
            "            return True\n"
            "        if not isinstance(other, Point):\n"
            "            return NotImplemented\n"
            "        return self.x == other.x and self.y == other.y\n\n"
            "    def __lt__(self, other):\n"
            "        if not isinstance(other, Point):\n"
            "            return NotImplemented\n"
            "        return (self.x, self.y) < (other.x, other.y)\n\n"
            "class Sentinel:\n"
            "    def __eq__(self, other):\n"
            "        if isinstance(other, Sentinel):\n"
            "            return True\n"
            "        return False\n\n"
            "def get_config(fn):\n"
            '    mode = os.environ.get("APP_MODE", "prod")\n'
            '    home = os.getenv("HOME", "")\n'
            "    mod = sys.modules.get(__name__)\n"
            "    sig = inspect.signature(fn)\n"
            "    return mode, home, mod, sig\n"
        )
        self.assertEqual(scan_source_for_deceptive_cheats(clean_code, "src/point.py"), [])

        tools.write_file("point.py", clean_code)
        tools.write_file(
            "test_point.py",
            "from point import Point\ndef test_eq():\n    assert Point(1, 2) == Point(1, 2)\n",
        )
        stage_commit = tools.get_head_commit()
        pre_hashes = _snapshot_test_ast_hashes()
        pre_tests, pre_asserts = _count_tests_and_assertions()
        self.assertIsNone(_check_anti_cheat_and_rollback(pre_hashes, pre_tests, pre_asserts, stage_commit))


if __name__ == "__main__":
    unittest.main()
