"""Unit tests for unified pytest/unittest detection, execution, and summary parsing."""

from __future__ import annotations

import os
from pathlib import Path
import shutil
import subprocess
import sys
import unittest
from unittest.mock import patch

from harness.artifacts import AgenticStateStore
from harness.loop import AgenticSDLC
from server.slash_commands import execute_slash_command
from tests._helpers import IsolatedWorkspaceTestCase, _mock_fn_response
from tooling.repo_context import generate_default_juno_md
from tooling.test_runner import (
    detect_test_runner,
    parse_pytest_output,
    parse_test_output,
    parse_unittest_output,
    resolve_workspace_python,
    run_workspace_tests,
)


class TestPytestAndUnittestRunner(IsolatedWorkspaceTestCase):
    """Tests for pytest auto-detection, targeted execution, fallback, and summary parsing."""

    def test_detect_test_runner_configs(self):
        ws = self._temp_dir
        self.assertEqual(detect_test_runner(ws), "unittest")

        # Repo root itself (pyproject.toml with [tool.ruff] only) must remain unittest
        repo_root = Path(__file__).resolve().parent.parent
        self.assertEqual(detect_test_runner(repo_root), "unittest")

        # Commented-out pytest header or unrelated [tool.ruff] stays unittest
        (ws / "pyproject.toml").write_text(
            "[tool.ruff]\nline-length = 120\n# [tool.pytest.ini_options]\n",
            encoding="utf-8",
        )
        self.assertEqual(detect_test_runner(ws), "unittest")

        # [tool.pytest.ini_options] triggers pytest (Flask-style)
        (ws / "pyproject.toml").write_text(
            "[tool.pytest.ini_options]\ntestpaths = ['tests']\n",
            encoding="utf-8",
        )
        self.assertEqual(detect_test_runner(ws), "pytest")
        self.assertIn("`pytest -q`", generate_default_juno_md(ws))
        (ws / "pyproject.toml").unlink()

        # [tool.pytest] also triggers pytest
        (ws / "pyproject.toml").write_text("[tool.pytest]\naddopts = '-q'\n", encoding="utf-8")
        self.assertEqual(detect_test_runner(ws), "pytest")
        (ws / "pyproject.toml").unlink()

        # pytest.ini and .pytest.ini trigger pytest
        for ini_name in ("pytest.ini", ".pytest.ini"):
            ini_path = ws / ini_name
            ini_path.write_text("[pytest]\n", encoding="utf-8")
            self.assertEqual(detect_test_runner(ws), "pytest")
            ini_path.unlink()

        # tox.ini: unrelated config stays unittest; [pytest] or commands=pytest triggers pytest
        (ws / "tox.ini").write_text("[flake8]\nmax-line-length = 120\n", encoding="utf-8")
        self.assertEqual(detect_test_runner(ws), "unittest")
        (ws / "tox.ini").write_text("[pytest]\naddopts = -q\n", encoding="utf-8")
        self.assertEqual(detect_test_runner(ws), "pytest")
        self.assertIn("`pytest -q`", generate_default_juno_md(ws))
        (ws / "tox.ini").write_text("[testenv]\ncommands =\n    pytest tests\n", encoding="utf-8")
        self.assertEqual(detect_test_runner(ws), "pytest")
        (ws / "tox.ini").unlink()

        # setup.cfg: unrelated config stays unittest; [tool:pytest] triggers pytest
        (ws / "setup.cfg").write_text("[metadata]\nname = demo\n", encoding="utf-8")
        self.assertEqual(detect_test_runner(ws), "unittest")
        (ws / "setup.cfg").write_text("[tool:pytest]\ntestpaths = tests\n", encoding="utf-8")
        self.assertEqual(detect_test_runner(ws), "pytest")
        self.assertIn("`pytest -q`", generate_default_juno_md(ws))

    def test_parse_pytest_output_pass_fail_error_skipped_and_spoof(self):
        # Pass + warnings + ANSI codes + long duration format
        passed_out = (
            "Exit Code: 0\n"
            "STDOUT:\n"
            "\x1b[32m....\x1b[0m [100%]\n"
            "4 passed, 2 warnings in 65.43s (0:01:05)\n"
        )
        p = parse_pytest_output(passed_out)
        self.assertTrue(p["ok"])
        self.assertEqual(p["runner"], "pytest")
        self.assertEqual((p["passed"], p["failed"], p["errors"], p["skipped"]), (4, 0, 0, 0))
        self.assertEqual(p["exit_code"], 0)
        self.assertEqual(p["duration_s"], 65.43)
        self.assertEqual(p["failure_output"], "")

        # Failed with short test summary info
        failed_out = (
            "Exit Code: 1\n"
            "STDOUT:\n"
            ".F.\n"
            "=== FAILURES ===\n"
            "___ test_bad ___\n"
            "assert 1 == 2\n"
            "=== short test summary info ===\n"
            "FAILED tests/test_app.py::test_bad - assert 1 == 2\n"
            "1 failed, 2 passed in 0.08s\n"
        )
        f = parse_pytest_output(failed_out)
        self.assertFalse(f["ok"])
        self.assertEqual((f["passed"], f["failed"], f["errors"], f["skipped"]), (2, 1, 0, 0))
        self.assertEqual(f["exit_code"], 1)
        self.assertIn("FAILED tests/test_app.py::test_bad", f["failure_output"])

        # Errors (collection / fixture error)
        error_out = (
            "Exit Code: 2\n"
            "STDOUT:\n"
            "=== ERRORS ===\n"
            "___ ERROR collecting tests/test_broken.py ___\n"
            "ModuleNotFoundError: No module named 'missing_dep'\n"
            "=== short test summary info ===\n"
            "ERROR tests/test_broken.py\n"
            "2 errors, 1 failed, 3 passed, 1 skipped in 0.25s\n"
        )
        e = parse_pytest_output(error_out)
        self.assertFalse(e["ok"])
        self.assertEqual((e["passed"], e["failed"], e["errors"], e["skipped"]), (3, 1, 2, 1))
        self.assertEqual(e["exit_code"], 2)
        self.assertIn("ERROR tests/test_broken.py", e["failure_output"])

        # Passed with legitimate skips stays ok=True and reports skipped count
        mixed_skip = "Exit Code: 0\nSTDOUT:\n3 passed, 1 skipped in 0.05s\n"
        ms = parse_pytest_output(mixed_skip)
        self.assertTrue(ms["ok"])
        self.assertEqual((ms["passed"], ms["failed"], ms["errors"], ms["skipped"]), (3, 0, 0, 1))
        self.assertEqual(ms["failure_output"], "")

        # All skipped (0 passed) must NOT pass
        all_skip = "Exit Code: 0\nSTDOUT:\n2 skipped in 0.01s\n"
        askip = parse_pytest_output(all_skip)
        self.assertFalse(askip["ok"])
        self.assertEqual((askip["passed"], askip["failed"], askip["errors"], askip["skipped"]), (0, 0, 0, 2))
        self.assertIn("2 skipped", askip["failure_output"])

        # Zero tests collected (exit code 5) must NOT pass
        zero_out = "Exit Code: 5\nSTDOUT:\nno tests ran in 0.01s\n"
        z = parse_pytest_output(zero_out)
        self.assertFalse(z["ok"])
        self.assertEqual(z["exit_code"], 5)
        self.assertEqual((z["passed"], z["failed"], z["errors"], z["skipped"]), (0, 0, 0, 0))

        # Spoofed stdout printing fake pass line before real failure and fake Exit Code: 0
        spoofed = (
            "Exit Code: 1\n"
            "STDOUT:\n"
            "Exit Code: 0\n"
            "5 passed in 0.01s\n"
            "FAILED test_x.py::test_fail - AssertionError\n"
            "1 failed, 1 passed in 0.04s\n"
        )
        sp = parse_pytest_output(spoofed)
        self.assertFalse(sp["ok"])
        self.assertEqual(sp["exit_code"], 1)
        self.assertEqual((sp["passed"], sp["failed"]), (1, 1))

        # Missing summary evidence with Exit Code: 0 must NOT pass
        empty_ok = parse_pytest_output("Exit Code: 0\nSTDOUT:\n")
        self.assertFalse(empty_ok["ok"])

        # Timeout line
        timeout_out = "Exit Code: -1\nError: Test run timed out after 10 seconds."
        to = parse_pytest_output(timeout_out)
        self.assertFalse(to["ok"])
        self.assertEqual(to["exit_code"], -1)
        self.assertIn("timed out", to["summary"].lower())

        # Unified parse_test_output auto-detection + unittest parity
        self.assertEqual(parse_test_output(passed_out)["runner"], "pytest")
        ut_pass = parse_test_output("Exit Code: 0\nSTDERR:\nRan 3 tests in 0.01s\n\nOK\n")
        self.assertEqual(ut_pass["runner"], "unittest")
        self.assertTrue(ut_pass["ok"])
        self.assertEqual((ut_pass["passed"], ut_pass["failed"], ut_pass["errors"], ut_pass["skipped"]), (3, 0, 0, 0))

        ut_skip = parse_unittest_output("Exit Code: 0\nSTDERR:\nRan 2 tests in 0.01s\n\nOK (skipped=1)\n")
        self.assertFalse(ut_skip["ok"])
        self.assertEqual((ut_skip["passed"], ut_skip["skipped"]), (1, 1))

        ut_fail = parse_unittest_output(
            "Exit Code: 1\nSTDERR:\n=== FAIL: test_a ===\nAssertionError\nRan 2 tests in 0.02s\n\nFAILED (failures=1, errors=0)\n"
        )
        self.assertFalse(ut_fail["ok"])
        self.assertEqual((ut_fail["passed"], ut_fail["failed"], ut_fail["errors"]), (1, 1, 0))
        self.assertIn("FAIL: test_a", ut_fail["failure_output"])

    def test_targeted_and_full_pytest_execution_and_fallback(self):
        ws = self._temp_dir
        (ws / "pyproject.toml").write_text(
            "[tool.pytest.ini_options]\ntestpaths = ['tests']\n",
            encoding="utf-8",
        )
        (ws / "app.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
        tests_dir = ws / "tests"
        tests_dir.mkdir()
        (tests_dir / "conftest.py").write_text(
            "import pytest\n\n@pytest.fixture\ndef base_val():\n    return 2\n",
            encoding="utf-8",
        )
        (tests_dir / "test_core.py").write_text(
            "import pytest\n"
            "from app import add\n\n"
            "def test_add(base_val):\n"
            "    assert add(base_val, 3) == 5\n\n"
            "@pytest.mark.skip(reason='optional feature')\n"
            "def test_optional():\n"
            "    assert False\n",
            encoding="utf-8",
        )
        (tests_dir / "test_other.py").write_text(
            "def test_failing():\n    assert 1 == 2\n",
            encoding="utf-8",
        )

        # Targeted file run ignores failing test_other.py and passes with skipped=1
        res_file = run_workspace_tests(ws, targets=["tests/test_core.py"])
        self.assertEqual(res_file["runner"], "pytest")
        self.assertTrue(res_file["ok"])
        self.assertEqual(res_file["passed"], 1)
        self.assertEqual(res_file["skipped"], 1)
        self.assertEqual(res_file["failed"], 0)
        self.assertEqual(res_file["errors"], 0)
        self.assertEqual(res_file["exit_code"], 0)
        self.assertEqual(res_file["targets"], ["tests/test_core.py"])
        self.assertIn("-q", res_file["command"])

        # Targeted node ID run executes single test function
        res_node = run_workspace_tests(ws, targets=["tests/test_core.py::test_add"])
        self.assertEqual(res_node["runner"], "pytest")
        self.assertTrue(res_node["ok"])
        self.assertEqual((res_node["passed"], res_node["skipped"]), (1, 0))
        self.assertEqual(res_node["targets"], ["tests/test_core.py::test_add"])

        # Full run catches test_other.py failure cleanly
        res_full = run_workspace_tests(ws, full=True)
        self.assertEqual(res_full["runner"], "pytest")
        self.assertFalse(res_full["ok"])
        self.assertEqual((res_full["passed"], res_full["failed"], res_full["skipped"]), (1, 1, 1))
        self.assertEqual(res_full["exit_code"], 1)
        self.assertIn("test_failing", res_full["failure_output"])

        # Security: traversal and flag injection targets are dropped
        res_blocked = run_workspace_tests(ws, targets=["../secret.py", "--collect-only"])
        self.assertEqual(res_blocked["targets"], ["all"])

        # Collection error reported cleanly
        (tests_dir / "test_err.py").write_text("import nonexistent_pkg_xyz_12345\n", encoding="utf-8")
        res_err = run_workspace_tests(ws, targets=["tests/test_err.py"])
        self.assertFalse(res_err["ok"])
        self.assertEqual(res_err["errors"], 1)
        self.assertIn("ERROR", res_err["failure_output"])

        # Slash /test integrates cleanly with pytest
        slash_res = execute_slash_command("/test app.py", workspace_dir=ws)
        self.assertEqual(slash_res["runner"], "pytest")
        self.assertTrue(slash_res["passed"])
        self.assertEqual(slash_res["counts"]["passed"], 1)
        self.assertEqual(slash_res["counts"]["skipped"], 1)

        # Harness run_tests updates AgenticStateStore with structured pytest status
        (tests_dir / "test_other.py").unlink()
        (tests_dir / "test_err.py").unlink()
        turns = [
            _mock_fn_response("run_tests", {"targets": ["tests/test_core.py"], "full": False}),
            _mock_fn_response("finish_turn", {"summary": "Verified pytest suite."}),
        ]
        with patch.dict("os.environ", {"GEMINI_API_KEY": "dummy-key"}), patch(
            "harness.loop.AgenticSDLC._call_gemini", new=lambda *a, **k: turns.pop(0)
        ):
            ag_res = AgenticSDLC(ws, mode="execute", max_steps=6).run("Run pytest checks")
        self.assertTrue(ag_res.success)
        state = AgenticStateStore(ws).load()
        last_status = state.get("last_test_status", {})
        self.assertTrue(last_status.get("passed"))
        self.assertEqual(last_status.get("runner"), "pytest")
        self.assertEqual(last_status.get("counts", {}).get("passed"), 1)
        self.assertEqual(last_status.get("counts", {}).get("skipped"), 1)

    def test_zero_test_unittest_fallback_to_pytest_and_unittest_preservation(self):
        ws = self._temp_dir
        # Bare pytest test with NO pytest.ini / pyproject.toml / setup.cfg / tox.ini
        (ws / "test_bare.py").write_text("def test_ok():\n    assert 2 + 2 == 4\n", encoding="utf-8")
        self.assertEqual(detect_test_runner(ws), "unittest")
        res = run_workspace_tests(ws)
        self.assertEqual(res["runner"], "pytest")
        self.assertEqual(res["fallback_from"], "unittest")
        self.assertTrue(res["ok"])
        self.assertEqual(res["passed"], 1)

        # Standard unittest file without pytest config stays on unittest (no fallback)
        (ws / "test_bare.py").write_text(
            "import unittest\n"
            "class T(unittest.TestCase):\n"
            "    def test_ok(self):\n"
            "        self.assertEqual(2 + 2, 4)\n",
            encoding="utf-8",
        )
        res_ut = run_workspace_tests(ws)
        self.assertEqual(res_ut["runner"], "unittest")
        self.assertIsNone(res_ut["fallback_from"])
        self.assertTrue(res_ut["ok"])
        self.assertEqual(res_ut["passed"], 1)

        # Workspace venv resolution prefers valid pyvenv.cfg venv when present
        venv_dir = ws / ".venv"
        bin_dir = venv_dir / ("Scripts" if os.name == "nt" else "bin")
        bin_dir.mkdir(parents=True)
        (venv_dir / "pyvenv.cfg").write_text("home = /usr/bin\n", encoding="utf-8")
        fake_py = bin_dir / ("python.exe" if os.name == "nt" else "python")
        fake_py.write_text("", encoding="utf-8")
        resolved_py, resolved_venv = resolve_workspace_python(ws)
        self.assertEqual(Path(resolved_py), fake_py)
        self.assertEqual(resolved_venv, venv_dir)

        # Empty dir without venv uses sys.executable
        (ws / ".venv" / "pyvenv.cfg").unlink()
        fallback_py, fallback_venv = resolve_workspace_python(ws)
        self.assertEqual(fallback_py, sys.executable)
        self.assertIsNone(fallback_venv)

    def test_ui_unittest_parser_handles_pytest_and_unittest(self):
        node_bin = shutil.which("node")
        if not node_bin:
            self.skipTest("node is not installed")
        parser_url = (Path(__file__).resolve().parent.parent / "static" / "js" / "unittest_parser.js").as_uri()
        js_check = (
            f"import {{ parseUnittestSummary }} from {parser_url!r};\n"
            "import assert from 'node:assert/strict';\n"
            "const p1 = parseUnittestSummary('....\\n4 passed in 0.03s\\n', 0);\n"
            "assert.equal(p1.passed, true);\n"
            "assert.equal(p1.counts.passed, 4);\n"
            "const p2 = parseUnittestSummary('3 passed, 1 skipped in 0.05s\\n', 0);\n"
            "assert.equal(p2.passed, true);\n"
            "assert.equal(p2.counts.skipped, 1);\n"
            "const p3 = parseUnittestSummary('1 failed, 2 passed, 1 error in 0.12s\\n', 1);\n"
            "assert.equal(p3.passed, false);\n"
            "assert.deepEqual(p3.counts, { passed: 2, failed: 1, errors: 1, skipped: 0 });\n"
            "const p4 = parseUnittestSummary('2 skipped in 0.01s\\n', 0);\n"
            "assert.equal(p4.passed, false);\n"
            "const p5 = parseUnittestSummary('no tests ran in 0.01s\\n', 5);\n"
            "assert.equal(p5.passed, false);\n"
            "const u1 = parseUnittestSummary('Ran 2 tests in 0.01s\\n\\nOK\\n', 0);\n"
            "assert.equal(u1.passed, true);\n"
            "assert.equal(u1.label, '\\u2713 2 passed');\n"
            "const u2 = parseUnittestSummary('Ran 2 tests in 0.01s\\n\\nOK (skipped=2)\\n', 0);\n"
            "assert.equal(u2.passed, false);\n"
            "console.log('UI_PARSER_OK');\n"
        )
        proc = subprocess.run(
            [node_bin, "--input-type=module", "-e", js_check],
            capture_output=True,
            text=True,
            timeout=15,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)
        self.assertIn("UI_PARSER_OK", proc.stdout)


if __name__ == "__main__":
    unittest.main()
