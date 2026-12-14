"""Benchmark runner, single-agent baseline comparator, and infra-error filtering tests."""

import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from agents.roles import create_sdlc_agents
from tests._helpers import IsolatedWorkspaceTestCase, _mock_fn_response, _mock_text_response
import tools


class TestBenchmarks(IsolatedWorkspaceTestCase):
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

if __name__ == "__main__":
    unittest.main()
