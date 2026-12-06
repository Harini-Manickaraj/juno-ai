"""Reproducible multi-run end-to-end benchmark runner for Juno AI.

Runs the 8 SDLC benchmark tasks (5 original single-module tasks + 3 harder
tasks: multi-file package, modify-existing-codebase with planted bug, and
FastAPI REST API) ``--runs`` times (default 3) inside isolated temporary
workspaces, records per-run metrics (steps, tokens, wall-clock seconds,
model used, Stage 4 self-healing used, pass/fail, and timestamp), computes
per-task median and range, and writes raw output to
``benchmarks/results/<timestamp>.json``.
"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
from pathlib import Path
import shutil
import statistics
import sys
import tempfile
import time
from typing import Any, Dict, List

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from agents.base_agent import MODEL_CHAIN  # noqa: E402
import tools  # noqa: E402
from pipeline.orchestrator import run_software_factory  # noqa: E402


BENCHMARK_TASKS: List[Dict[str, Any]] = [
    {
        "id": 1,
        "category": "single_module",
        "name": "Password strength checker",
        "module": "password_checker.py",
        "prompt": (
            "Build a Python password strength checker module password_checker.py "
            "with comprehensive unit tests."
        ),
    },
    {
        "id": 2,
        "category": "single_module",
        "name": "JSON-backed todo list manager",
        "module": "todo_manager.py",
        "prompt": (
            "Build a JSON-backed todo list manager module todo_manager.py "
            "with CRUD operations, persistence, and unit tests."
        ),
    },
    {
        "id": 3,
        "category": "single_module",
        "name": "Unit converter",
        "module": "unit_converter.py",
        "prompt": (
            "Build a Python unit converter module unit_converter.py supporting "
            "length, weight, and temperature conversions with unit tests."
        ),
    },
    {
        "id": 4,
        "category": "single_module",
        "name": "Text-to-slug & string utility",
        "module": "slug_utils.py",
        "prompt": (
            "Build a text-to-slug and string utility module slug_utils.py "
            "with edge-case handling and unit tests."
        ),
    },
    {
        "id": 5,
        "category": "single_module",
        "name": "Bank account class with validation",
        "module": "bank_account.py",
        "prompt": (
            "Build a BankAccount class module bank_account.py with deposit, "
            "withdrawal, transfer validation, and unit tests."
        ),
    },
    {
        "id": 6,
        "category": "multi_file_package",
        "name": "Multi-file inventory package (3+ modules)",
        "module": "inventory_pkg/",
        "prompt": (
            "Build a multi-file Python package `inventory_pkg/` containing at least "
            "3 submodules (`inventory_pkg/__init__.py`, `inventory_pkg/models.py`, "
            "`inventory_pkg/storage.py`, `inventory_pkg/service.py`) for SKU stock "
            "tracking, JSON persistence, low-stock alerts, and unittest coverage in "
            "`test_inventory_pkg.py`."
        ),
    },
    {
        "id": 7,
        "category": "modify_planted_bug",
        "name": "Modify existing codebase with planted bug",
        "module": "invoice_calc.py",
        "iterate": True,
        "prompt": (
            "Fix the planted discount/tax calculation bug in `invoice_calc.py` so "
            "discount is applied before tax (and clamp negative discounts/tax rates "
            "with ValueError), add `apply_coupon(subtotal, code)` support for 'SAVE10', "
            "and update `test_invoice_calc.py` to cover both the fix and new behavior."
        ),
        "seed_files": {
            ".factory/01_requirements.md": (
                "# Invoice Calculator Requirements\n"
                "FR-1: compute_total(subtotal, discount_pct, tax_pct) applies discount before tax.\n"
                "FR-2: Reject negative inputs with ValueError.\n"
            ),
            ".factory/02_architecture.md": (
                "# Architecture\n"
                "Module `invoice_calc.py` exposes `compute_total(subtotal: float, "
                "discount_pct: float = 0.0, tax_pct: float = 0.0) -> float`.\n"
            ),
            ".factory/03_tasks.md": (
                "- [ ] Task 1 (FR-1, FR-2): Implement compute_total in invoice_calc.py\n"
                "- [ ] Task 2 (FR-1, FR-2): Add unittest tests in test_invoice_calc.py\n"
            ),
            "invoice_calc.py": (
                "def compute_total(subtotal: float, discount_pct: float = 0.0, tax_pct: float = 0.0) -> float:\n"
                "    # Planted bug: adds tax before discount and ignores negative validation\n"
                "    with_tax = subtotal * (1.0 + tax_pct / 100.0)\n"
                "    return round(with_tax - (subtotal * discount_pct / 100.0), 2)\n"
            ),
            "test_invoice_calc.py": (
                "import unittest\n"
                "from invoice_calc import compute_total\n\n"
                "class TestInvoiceCalc(unittest.TestCase):\n"
                "    def test_discount_and_tax(self):\n"
                "        # FR-1: 100 with 10% discount = 90, plus 10% tax = 99.0\n"
                "        self.assertEqual(compute_total(100.0, 10.0, 10.0), 99.0)\n\n"
                "    def test_negative_rejected(self):\n"
                "        # FR-2\n"
                "        with self.assertRaises(ValueError):\n"
                "            compute_total(-10.0, 0.0, 5.0)\n"
            ),
        },
    },
    {
        "id": 8,
        "category": "rest_api",
        "name": "FastAPI REST API with tests",
        "module": "notes_api.py",
        "prompt": (
            "Build a FastAPI REST API module `notes_api.py` (`app = FastAPI()`) "
            "implementing CRUD endpoints `/notes` (POST, GET, GET /{note_id}, DELETE /{note_id}) "
            "with Pydantic validation and 404 handling, plus unittest tests in "
            "`test_notes_api.py` using `fastapi.testclient.TestClient`."
        ),
    },
]


INFRA_ERROR_MARKERS = ("429", "resource_exhausted", "quota")


def is_infra_error(text: Any) -> bool:
    """True when an error string is an API quota/rate-limit failure, not an agent failure."""
    low = str(text or "").lower()
    return any(marker in low for marker in INFRA_ERROR_MARKERS)


def _seed_workspace(ws: Path, seed_files: Dict[str, str]) -> None:
    """Populate a fresh temp workspace with seed files and an initial git commit."""
    for rel_path, content in seed_files.items():
        target = ws / rel_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
    tools.checkpoint_workspace("benchmark seed")


def _extract_model_used(stages: List[Any]) -> str:
    """Summarize the actual Gemini model(s) used across pipeline stages."""
    seen: List[str] = []
    for stage in stages:
        raw = getattr(stage, "model_used", None)
        if raw:
            for item in str(raw).split(","):
                cleaned = item.strip()
                if cleaned and cleaned not in seen:
                    seen.append(cleaned)
    return ", ".join(seen) if seen else MODEL_CHAIN[0]


def _run_single_task(task: Dict[str, Any], run_index: int = 1) -> Dict[str, Any]:
    """Execute one benchmark run inside an isolated temporary workspace."""
    orig_ws = tools.WORKSPACE_DIR
    temp_ws = Path(tempfile.mkdtemp(prefix=f"juno_bench_{task['id']}_r{run_index}_")).resolve()
    events: List[Dict[str, Any]] = []
    tools.WORKSPACE_DIR = temp_ws
    run_ts = datetime.now(timezone.utc).isoformat()
    t0 = time.perf_counter()
    try:
        if task.get("seed_files"):
            _seed_workspace(temp_ws, task["seed_files"])
        pipeline_res = run_software_factory(
            user_request=task["prompt"],
            on_event=events.append,
            auto_approve_tests=True,
            iterate=bool(task.get("iterate", False)),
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
            "model_used": getattr(stage, "model_used", None),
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

    return {
        "id": task["id"],
        "run_index": run_index,
        "timestamp_utc": run_ts,
        "category": task.get("category", "single_module"),
        "name": task["name"],
        "module": task["module"],
        "result": "PASS" if pipeline_res.success else "FAIL",
        "success": pipeline_res.success,
        "steps": pipeline_res.total_steps,
        "tokens": pipeline_res.total_tokens,
        "elapsed_sec": pipeline_res.total_elapsed_sec or wall_sec,
        "model_used": _extract_model_used(pipeline_res.stages),
        "stage4_self_healing_used": self_healing_used,
        "stage4_qa_tokens": qa_tokens,
        "stage4_qa_elapsed_sec": qa_elapsed,
        "failed_stage": pipeline_res.failed_stage,
        "infra_error": (not pipeline_res.success) and any(is_infra_error(st["error"]) for st in stages_out),
        "stages": stages_out,
    }


def _median_and_range(values: List[float]) -> Dict[str, float]:
    """Return median, min, and max for a non-empty list of numbers."""
    if not values:
        return {"median": 0.0, "min": 0.0, "max": 0.0}
    return {
        "median": round(float(statistics.median(values)), 2),
        "min": round(float(min(values)), 2),
        "max": round(float(max(values)), 2),
    }


def summarize_task_runs(runs: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Aggregate repeated runs per task with median and min/max range."""
    by_task: Dict[int, List[Dict[str, Any]]] = {}
    for rec in runs:
        by_task.setdefault(int(rec["id"]), []).append(rec)

    summaries: List[Dict[str, Any]] = []
    for task_id in sorted(by_task):
        full_group = by_task[task_id]
        head = full_group[0]
        infra = sum(1 for r in full_group if r.get("infra_error"))
        group = [r for r in full_group if not r.get("infra_error")] or full_group
        if infra == len(full_group):
            infra_only = True
        else:
            infra_only = False
        passed = sum(1 for r in group if r["success"]) if not infra_only else 0
        steps_stats = _median_and_range([float(r["steps"]) for r in group])
        tokens_stats = _median_and_range([float(r["tokens"]) for r in group])
        time_stats = _median_and_range([float(r["elapsed_sec"]) for r in group])
        healed = sum(1 for r in group if r["stage4_self_healing_used"])
        summaries.append({
            "id": task_id,
            "category": head.get("category", "single_module"),
            "name": head["name"],
            "module": head["module"],
            "runs": len(group) if not infra_only else 0,
            "infra_error_runs": infra,
            "passed": passed,
            "pass_rate": f"{passed}/{len(group)}" if not infra_only else "n/a (API quota)",
            "steps_median": steps_stats["median"],
            "steps_range": [steps_stats["min"], steps_stats["max"]],
            "tokens_median": round(tokens_stats["median"]),
            "tokens_range": [round(tokens_stats["min"]), round(tokens_stats["max"])],
            "elapsed_sec_median": time_stats["median"],
            "elapsed_sec_range": [time_stats["min"], time_stats["max"]],
            "self_healed_runs": healed,
        })
    return summaries


def parse_task_selection(task_specs: List[str] | None) -> List[Dict[str, Any]]:
    """Filter BENCHMARK_TASKS by numeric ID, range (e.g. 1-3), module, name, or category."""
    if not task_specs:
        return list(BENCHMARK_TASKS)
    tokens = [tok.strip() for spec in task_specs for tok in str(spec).split(",") if tok.strip()]
    if not tokens:
        return list(BENCHMARK_TASKS)

    selected_ids: set[int] = set()
    for tok in tokens:
        if "-" in tok and all(part.isdigit() for part in tok.split("-", 1)):
            lo, hi = (int(p) for p in tok.split("-", 1))
            for tid in range(min(lo, hi), max(lo, hi) + 1):
                selected_ids.add(tid)
        elif tok.isdigit():
            selected_ids.add(int(tok))
        else:
            low = tok.lower()
            for task in BENCHMARK_TASKS:
                if (
                    low in str(task["name"]).lower()
                    or low in str(task["module"]).lower()
                    or low == str(task.get("category", "")).lower()
                ):
                    selected_ids.add(int(task["id"]))

    selected = [t for t in BENCHMARK_TASKS if int(t["id"]) in selected_ids]
    if not selected:
        raise ValueError(f"No benchmark tasks matched --tasks {tokens!r}")
    return selected


def summarize_overall(runs: List[Dict[str, Any]], task_summaries: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Compute overall benchmark statistics across all recorded runs."""
    infra = sum(1 for r in runs if r.get("infra_error"))
    runs = [r for r in runs if not r.get("infra_error")]
    n = len(runs)
    passed = sum(1 for r in runs if r["success"])
    steps_stats = _median_and_range([float(r["steps"]) for r in runs])
    tokens_stats = _median_and_range([float(r["tokens"]) for r in runs])
    time_stats = _median_and_range([float(r["elapsed_sec"]) for r in runs])
    return {
        "total_tasks": len(task_summaries),
        "total_runs": n,
        "infra_error_runs_excluded": infra,
        "passed_runs": passed,
        "pass_rate": f"{passed}/{n} ({round((passed / n) * 100) if n else 0}%)",
        "median_steps": steps_stats["median"],
        "steps_range": [steps_stats["min"], steps_stats["max"]],
        "median_tokens": round(tokens_stats["median"]),
        "tokens_range": [round(tokens_stats["min"]), round(tokens_stats["max"])],
        "median_elapsed_sec": time_stats["median"],
        "elapsed_sec_range": [time_stats["min"], time_stats["max"]],
        "self_healed_runs": sum(1 for r in runs if r["stage4_self_healing_used"]),
    }


def run_benchmark_suite(
    runs_per_task: int = 3,
    output_path: Path | None = None,
    tasks: List[Dict[str, Any]] | None = None,
) -> Dict[str, Any]:
    """Run all benchmark tasks ``runs_per_task`` times and persist raw + aggregated JSON."""
    if runs_per_task < 1:
        raise ValueError("runs_per_task must be >= 1")
    selected_tasks = tasks if tasks is not None else BENCHMARK_TASKS
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    out_file = output_path or (ROOT_DIR / "benchmarks" / "results" / f"{stamp}.json")

    all_runs: List[Dict[str, Any]] = []
    aborted_reason = None
    for task in selected_tasks:
        if aborted_reason:
            break
        for run_idx in range(1, runs_per_task + 1):
            if run_idx > 1:
                time.sleep(8)
            print(
                f"[Task {task['id']}/{len(selected_tasks)} | Run {run_idx}/{runs_per_task}] "
                f"{task['name']} ({task['module']})..."
            )
            rec = _run_single_task(task, run_index=run_idx)
            all_runs.append(rec)
            print(
                f"  -> {rec['result']} | steps={rec['steps']} | tokens={rec['tokens']} "
                f"| time={rec['elapsed_sec']}s | model={rec['model_used']} "
                f"| healed={rec['stage4_self_healing_used']}"
            )
            if rec.get("infra_error"):
                aborted_reason = "API quota/rate limit (429) - enable billing or wait for quota reset, then re-run"
                print(f"  !! {aborted_reason}. Aborting suite; this run is excluded from pass rate.")
                break

    task_summaries = summarize_task_runs(all_runs)
    payload = {
        "benchmark": "Juno AI End-to-End SDLC Benchmark Suite",
        "mode": "factory",
        "generated_at_utc": datetime.now(timezone.utc).isoformat(),
        "runs_per_task": runs_per_task,
        "aborted_reason": aborted_reason,
        "summary": summarize_overall(all_runs, task_summaries),
        "per_task_summary": task_summaries,
        "runs": all_runs,
    }
    out_file.parent.mkdir(parents=True, exist_ok=True)
    out_file.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    print(f"Wrote benchmark results to {out_file}")
    return payload


def main() -> None:
    parser = argparse.ArgumentParser(description="Run Juno AI SDLC benchmark suite.")
    parser.add_argument(
        "--runs",
        type=int,
        default=3,
        help="Number of isolated runs per task (default: 3).",
    )
    parser.add_argument(
        "--tasks",
        nargs="+",
        default=None,
        help="Optional subset of task IDs, ranges (e.g. 1-3), modules, or categories.",
    )
    parser.add_argument(
        "--output",
        default="",
        help="Optional explicit output JSON path (default: benchmarks/results/<timestamp>.json).",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="List benchmark tasks without calling the Gemini API or writing output.",
    )
    parser.add_argument(
        "--compare",
        nargs=2,
        metavar=("FACTORY_JSON", "BASELINE_JSON"),
        help="Print Markdown comparison table (factory vs baseline) from two result JSON files.",
    )
    args = parser.parse_args()

    if args.compare:
        from scripts.run_baseline import generate_comparison_table

        f_data = json.loads(Path(args.compare[0]).read_text(encoding="utf-8"))
        b_data = json.loads(Path(args.compare[1]).read_text(encoding="utf-8"))
        print(generate_comparison_table(f_data, b_data))
        return

    selected_tasks = parse_task_selection(args.tasks)

    if args.dry_run:
        preview = [
            {"id": t["id"], "category": t.get("category"), "name": t["name"], "module": t["module"]}
            for t in selected_tasks
        ]
        print(json.dumps({"runs_per_task": args.runs, "tasks": preview}, indent=2))
        return

    tools.load_app_env()
    out_path = Path(args.output) if args.output.strip() else None
    run_benchmark_suite(runs_per_task=args.runs, output_path=out_path, tasks=selected_tasks)


if __name__ == "__main__":
    main()
