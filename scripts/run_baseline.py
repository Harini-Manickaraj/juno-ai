"""Single-agent baseline benchmark runner and Factory vs. Baseline comparator.

Runs the exact same benchmark tasks from ``scripts/run_benchmarks.py`` using a
single ``SpecializedAgent`` (one prompt, full toolset, and the same total step
budget as the combined multi-stage factory) in isolated temporary workspaces,
writes ``benchmarks/results/baseline_<timestamp>.json``, and generates a
Markdown comparison table (pass rate, median tokens, median time).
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

from agents.base_agent import MODEL_CHAIN, SpecializedAgent, TOOL_REGISTRY, _unittest_passed  # noqa: E402
from agents.roles import create_sdlc_agents  # noqa: E402
from scripts.run_benchmarks import (  # noqa: E402
    BENCHMARK_TASKS,
    _seed_workspace,
    summarize_overall,
    summarize_task_runs,
)
import tools  # noqa: E402


def compute_factory_step_budget() -> int:
    """Return the sum of max_steps across all stages in the SDLC factory."""
    return sum(agent.max_steps for agent in create_sdlc_agents().values())


def _run_single_baseline_task(task: Dict[str, Any], run_index: int = 1) -> Dict[str, Any]:
    """Execute one task with a single agent using the total factory step budget."""
    orig_ws = tools.WORKSPACE_DIR
    temp_ws = Path(tempfile.mkdtemp(prefix=f"juno_base_{task['id']}_r{run_index}_")).resolve()
    tools.WORKSPACE_DIR = temp_ws
    run_ts = datetime.now(timezone.utc).isoformat()
    step_budget = compute_factory_step_budget()
    t0 = time.perf_counter()

    agent = SpecializedAgent(
        role="Single-Agent Baseline",
        allowed_tools=list(TOOL_REGISTRY.keys()),
        max_steps=step_budget,
        system_prompt=(
            "You are a standalone coding agent inside `workspace/`. "
            "Given the user's request, implement the solution cleanly in Python, "
            "write thorough `unittest` tests in `test_*.py`, run `python -m unittest discover -v` "
            "via `run_command` to verify everything passes, and write a brief `README.md`."
        ),
    )

    try:
        if task.get("seed_files"):
            _seed_workspace(temp_ws, task["seed_files"])
        agent_res = agent.run(
            task_prompt=task["prompt"],
            confirm_fn=lambda _cmd: True,
        )
        verify_out = tools.run_command("python -m unittest discover -v", auto_approve=True)
        passed = bool(agent_res.success and _unittest_passed(verify_out))
    finally:
        tools.WORKSPACE_DIR = orig_ws
        shutil.rmtree(temp_ws, onerror=tools._rm_readonly)

    elapsed = round(time.perf_counter() - t0, 2)
    return {
        "id": task["id"],
        "run_index": run_index,
        "timestamp_utc": run_ts,
        "category": task.get("category", "single_module"),
        "name": task["name"],
        "module": task["module"],
        "result": "PASS" if passed else "FAIL",
        "success": passed,
        "steps": agent_res.steps_used,
        "step_budget": step_budget,
        "tokens": agent_res.total_tokens,
        "elapsed_sec": elapsed,
        "model_used": agent_res.model_used or MODEL_CHAIN[0],
        "stage4_self_healing_used": False,
        "error": None if passed else (agent_res.error or "unittest_failed"),
    }


def run_baseline_suite(
    runs_per_task: int = 3,
    output_path: Path | None = None,
    tasks: List[Dict[str, Any]] | None = None,
) -> Dict[str, Any]:
    """Run all tasks ``runs_per_task`` times with a single agent and save JSON."""
    if runs_per_task < 1:
        raise ValueError("runs_per_task must be >= 1")
    selected_tasks = tasks if tasks is not None else BENCHMARK_TASKS
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    out_file = output_path or (ROOT_DIR / "benchmarks" / "results" / f"baseline_{stamp}.json")

    all_runs: List[Dict[str, Any]] = []
    for task in selected_tasks:
        for run_idx in range(1, runs_per_task + 1):
            print(
                f"[Baseline Task {task['id']}/{len(selected_tasks)} | Run {run_idx}/{runs_per_task}] "
                f"{task['name']}..."
            )
            rec = _run_single_baseline_task(task, run_index=run_idx)
            all_runs.append(rec)
            print(
                f"  -> {rec['result']} | steps={rec['steps']}/{rec['step_budget']} "
                f"| tokens={rec['tokens']} | time={rec['elapsed_sec']}s"
            )

    task_summaries = summarize_task_runs(all_runs)
    payload = {
        "benchmark": "Juno AI Single-Agent Baseline Suite",
        "mode": "single_agent_baseline",
        "generated_at_utc": datetime.now(timezone.utc).isoformat(),
        "runs_per_task": runs_per_task,
        "step_budget": compute_factory_step_budget(),
        "summary": summarize_overall(all_runs, task_summaries),
        "per_task_summary": task_summaries,
        "runs": all_runs,
    }
    out_file.parent.mkdir(parents=True, exist_ok=True)
    out_file.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    print(f"Wrote baseline results to {out_file}")
    return payload


def generate_comparison_table(
    factory_data: Dict[str, Any],
    baseline_data: Dict[str, Any],
) -> str:
    """Render a Markdown comparison table for Factory vs. Single-Agent Baseline."""
    f_by_id = {int(t["id"]): t for t in factory_data.get("per_task_summary", [])}
    b_by_id = {int(t["id"]): t for t in baseline_data.get("per_task_summary", [])}
    task_ids = sorted(set(f_by_id) | set(b_by_id))

    lines = [
        "| # | Task | Factory Pass Rate | Baseline Pass Rate | Factory Median Tokens | Baseline Median Tokens | Factory Median Time | Baseline Median Time |",
        "| :---: | :--- | :---: | :---: | :---: | :---: | :---: | :---: |",
    ]
    for tid in task_ids:
        f_row = f_by_id.get(tid, {})
        b_row = b_by_id.get(tid, {})
        name = f_row.get("name") or b_row.get("name") or f"Task {tid}"
        lines.append(
            f"| {tid} | {name} "
            f"| {f_row.get('pass_rate', '—')} "
            f"| {b_row.get('pass_rate', '—')} "
            f"| {f_row.get('tokens_median', '—')} "
            f"| {b_row.get('tokens_median', '—')} "
            f"| {f_row.get('elapsed_sec_median', '—')}s "
            f"| {b_row.get('elapsed_sec_median', '—')}s |"
        )

    f_sum = factory_data.get("summary", {})
    b_sum = baseline_data.get("summary", {})
    lines.append(
        f"| **All** | **Overall Median / Pass Rate** "
        f"| **{f_sum.get('pass_rate', '—')}** "
        f"| **{b_sum.get('pass_rate', '—')}** "
        f"| **{f_sum.get('median_tokens', '—')}** "
        f"| **{b_sum.get('median_tokens', '—')}** "
        f"| **{f_sum.get('median_elapsed_sec', '—')}s** "
        f"| **{b_sum.get('median_elapsed_sec', '—')}s** |"
    )
    return "\n".join(lines)


def main() -> None:
    parser = argparse.ArgumentParser(description="Run single-agent baseline or compare results.")
    parser.add_argument("--runs", type=int, default=3, help="Runs per task (default: 3).")
    parser.add_argument("--output", default="", help="Optional output JSON path.")
    parser.add_argument(
        "--compare",
        nargs=2,
        metavar=("FACTORY_JSON", "BASELINE_JSON"),
        help="Generate Markdown comparison table from two existing result JSON files.",
    )
    args = parser.parse_args()

    if args.compare:
        f_data = json.loads(Path(args.compare[0]).read_text(encoding="utf-8"))
        b_data = json.loads(Path(args.compare[1]).read_text(encoding="utf-8"))
        print(generate_comparison_table(f_data, b_data))
        return

    tools.load_app_env()
    out_path = Path(args.output) if args.output.strip() else None
    run_baseline_suite(runs_per_task=args.runs, output_path=out_path)


if __name__ == "__main__":
    main()
