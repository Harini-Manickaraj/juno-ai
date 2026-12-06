"""Reproducible 5-task end-to-end benchmark runner for Juno AI.

Runs all five SDLC benchmark prompts inside isolated temporary workspaces,
records per-stage and aggregate metrics (steps, tokens, wall-clock seconds,
and Stage 4 self-healing usage), and writes structured output to
``benchmarks/results.json``.
"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
from pathlib import Path
import shutil
import sys
import tempfile
import time
from typing import Any, Dict, List

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

import tools  # noqa: E402
from pipeline.orchestrator import run_software_factory  # noqa: E402


BENCHMARK_TASKS: List[Dict[str, Any]] = [
    {
        "id": 1,
        "name": "Password strength checker",
        "module": "password_checker.py",
        "prompt": (
            "Build a Python password strength checker module password_checker.py "
            "with comprehensive unit tests."
        ),
    },
    {
        "id": 2,
        "name": "JSON-backed todo list manager",
        "module": "todo_manager.py",
        "prompt": (
            "Build a JSON-backed todo list manager module todo_manager.py "
            "with CRUD operations, persistence, and unit tests."
        ),
    },
    {
        "id": 3,
        "name": "Unit converter",
        "module": "unit_converter.py",
        "prompt": (
            "Build a Python unit converter module unit_converter.py supporting "
            "length, weight, and temperature conversions with unit tests."
        ),
    },
    {
        "id": 4,
        "name": "Text-to-slug & string utility",
        "module": "slug_utils.py",
        "prompt": (
            "Build a text-to-slug and string utility module slug_utils.py "
            "with edge-case handling and unit tests."
        ),
    },
    {
        "id": 5,
        "name": "Bank account class with validation",
        "module": "bank_account.py",
        "prompt": (
            "Build a BankAccount class module bank_account.py with deposit, "
            "withdrawal, transfer validation, and unit tests."
        ),
    },
]


def _run_single_task(task: Dict[str, Any]) -> Dict[str, Any]:
    """Execute a single benchmark prompt inside an isolated temporary workspace."""
    orig_ws = tools.WORKSPACE_DIR
    temp_ws = Path(tempfile.mkdtemp(prefix=f"juno_bench_{task['id']}_")).resolve()
    events: List[Dict[str, Any]] = []
    tools.WORKSPACE_DIR = temp_ws
    t0 = time.perf_counter()
    try:
        pipeline_res = run_software_factory(
            user_request=task["prompt"],
            on_event=events.append,
            auto_approve_tests=True,
        )
    finally:
        tools.WORKSPACE_DIR = orig_ws
        shutil.rmtree(temp_ws, onerror=tools._rm_readonly)

    wall_sec = round(time.perf_counter() - t0, 2)
    stages_out: List[Dict[str, Any]] = []
    qa_stage_data: Dict[str, Any] = {}
    for stage in pipeline_res.stages:
        entry = {
            "role": stage.role,
            "success": stage.success,
            "steps_used": stage.steps_used,
            "total_tokens": stage.total_tokens,
            "elapsed_sec": stage.elapsed_sec,
            "artifacts_touched": stage.artifacts_touched,
            "error": stage.error,
        }
        stages_out.append(entry)
        if stage.role == "QA & Debugger":
            qa_stage_data = entry

    qa_feedback_triggered = any(
        ev.get("type") == "qa_feedback_loop_start" for ev in events
    )
    qa_tokens = int(qa_stage_data.get("total_tokens", 0) or 0)
    qa_elapsed = float(qa_stage_data.get("elapsed_sec", 0.0) or 0.0)
    self_healing_used = bool(
        qa_feedback_triggered
        or qa_tokens > 0
        or int(qa_stage_data.get("steps_used", 0) or 0) > 1
    )

    if self_healing_used:
        stage4_note = "Yes (Stage 4 QA repaired source)"
    else:
        stage4_note = f"No (0-token pre-flight pass in {qa_elapsed:.2f}s)"

    return {
        "id": task["id"],
        "name": task["name"],
        "module": task["module"],
        "prompt": task["prompt"],
        "result": "PASS" if pipeline_res.success else "FAIL",
        "success": pipeline_res.success,
        "steps": pipeline_res.total_steps,
        "tokens": pipeline_res.total_tokens,
        "elapsed_sec": pipeline_res.total_elapsed_sec or wall_sec,
        "stage4_self_healing_used": self_healing_used,
        "stage4_qa_tokens": qa_tokens,
        "stage4_qa_elapsed_sec": qa_elapsed,
        "qa_feedback_loop_triggered": qa_feedback_triggered,
        "stage4_note": stage4_note,
        "failed_stage": pipeline_res.failed_stage,
        "stages": stages_out,
    }


def _summarize_runs(runs: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Compute aggregate benchmark statistics across completed runs."""
    n = len(runs)
    passed = sum(1 for r in runs if r["success"])
    healed = sum(1 for r in runs if r["stage4_self_healing_used"])
    first_try = sum(1 for r in runs if r["success"] and not r["stage4_self_healing_used"])
    return {
        "total_tasks": n,
        "passed": passed,
        "pass_rate": f"{passed}/{n} ({round((passed / n) * 100) if n else 0}%)",
        "mean_steps": round(sum(r["steps"] for r in runs) / n, 1) if n else 0.0,
        "mean_tokens": round(sum(r["tokens"] for r in runs) / n) if n else 0,
        "mean_elapsed_sec": round(sum(r["elapsed_sec"] for r in runs) / n, 2) if n else 0.0,
        "self_healed_runs": healed,
        "first_try_passes": first_try,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="Run Juno AI 5-task SDLC benchmark suite.")
    parser.add_argument(
        "--output",
        default=str(ROOT_DIR / "benchmarks" / "results.json"),
        help="Path to write JSON benchmark output (default: benchmarks/results.json).",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="List benchmark tasks without calling the Gemini API or overwriting results.",
    )
    args = parser.parse_args()

    if args.dry_run:
        print(json.dumps({"tasks": BENCHMARK_TASKS}, indent=2))
        return

    tools.load_app_env()
    runs: List[Dict[str, Any]] = []
    for task in BENCHMARK_TASKS:
        print(f"[{task['id']}/{len(BENCHMARK_TASKS)}] Running: {task['name']} ({task['module']})...")
        rec = _run_single_task(task)
        runs.append(rec)
        print(
            f"  -> {rec['result']} | steps={rec['steps']} | tokens={rec['tokens']} "
            f"| time={rec['elapsed_sec']}s | {rec['stage4_note']}"
        )

    payload = {
        "benchmark": "Juno AI 5-Task End-to-End SDLC Suite",
        "generated_at_utc": datetime.now(timezone.utc).isoformat(),
        "summary": _summarize_runs(runs),
        "runs": runs,
    }

    out_path = Path(args.output)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    print(f"Wrote benchmark results to {out_path}")


if __name__ == "__main__":
    main()
