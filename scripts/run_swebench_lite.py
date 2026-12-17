"""Lightweight 10-task SWE-bench Lite runner producing JSONL predictions and benchmark metrics."""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
from typing import Any, Callable, Dict, List, Optional

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from agents.base_agent import MODEL_CHAIN  # noqa: E402
from harness.loop import AgenticSDLC  # noqa: E402
from scripts.run_benchmarks import is_infra_error  # noqa: E402
from tooling.knowledge_graph import CodeKnowledgeGraph  # noqa: E402
import tools  # noqa: E402

DEFAULT_TASKS_PATH = ROOT_DIR / "benchmarks" / "swebench_lite_10.json"
DEFAULT_PREDICTIONS_PATH = ROOT_DIR / "benchmarks" / "results" / "swebench_lite_10_predictions.jsonl"
DEFAULT_OUTPUT_PATH = ROOT_DIR / "benchmarks" / "results" / "swebench_lite_10.json"


def load_swebench_instances(
    *,
    limit: int = 10,
    tasks_file: Optional[Path] = None,
    use_datasets: bool = True,
) -> List[Dict[str, Any]]:
    """Load SWE-bench Lite Python instances from a local JSON file or `datasets` HF loader."""
    count = max(1, int(limit))
    if tasks_file is not None and Path(tasks_file).is_file():
        data = json.loads(Path(tasks_file).read_text(encoding="utf-8"))
        return list(data[:count])

    if use_datasets:
        try:
            from datasets import load_dataset  # type: ignore

            ds = load_dataset("princeton-nlp/SWE-bench_Lite", split="test")
            rows: List[Dict[str, Any]] = []
            for idx, row in enumerate(ds):
                if idx >= count:
                    break
                rows.append(
                    {
                        "instance_id": row["instance_id"],
                        "repo": row["repo"],
                        "base_commit": row["base_commit"],
                        "version": row.get("version", ""),
                        "problem_statement": row["problem_statement"],
                        "FAIL_TO_PASS": row.get("FAIL_TO_PASS", "[]"),
                        "PASS_TO_PASS": row.get("PASS_TO_PASS", "[]"),
                    }
                )
            if rows:
                return rows
        except Exception:
            pass

    if not DEFAULT_TASKS_PATH.is_file():
        raise FileNotFoundError(
            f"Neither `datasets` package nor fallback subset '{DEFAULT_TASKS_PATH}' is available."
        )
    fallback_rows = json.loads(DEFAULT_TASKS_PATH.read_text(encoding="utf-8"))
    if not isinstance(fallback_rows, list) or not fallback_rows:
        raise ValueError(f"SWE-bench tasks file '{DEFAULT_TASKS_PATH}' must be a non-empty JSON list.")
    return list(fallback_rows[:count])


def _prepare_repo_checkout(
    instance: Dict[str, Any],
    work_dir: Path,
    repo_cache_dir: Optional[Path] = None,
) -> Path:
    """Prepare a clean Git working tree at `base_commit` inside `work_dir`."""
    local_src = instance.get("repo_path")
    if local_src:
        src_path = Path(str(local_src)).expanduser().resolve()
        shutil.copytree(src_path, work_dir, dirs_exist_ok=True)
        if not (work_dir / ".git").exists():
            subprocess.run(["git", "init"], cwd=str(work_dir), check=True, capture_output=True, text=True)
            subprocess.run(["git", "config", "user.email", "juno@example.com"], cwd=str(work_dir), check=True, capture_output=True, text=True)
            subprocess.run(["git", "config", "user.name", "Juno"], cwd=str(work_dir), check=True, capture_output=True, text=True)
            subprocess.run(["git", "add", "-A"], cwd=str(work_dir), check=True, capture_output=True, text=True)
            subprocess.run(["git", "commit", "-m", "base"], cwd=str(work_dir), check=True, capture_output=True, text=True)
        return work_dir

    repo_slug = str(instance["repo"]).strip()
    base_commit = str(instance["base_commit"]).strip()
    cache_root = repo_cache_dir or (Path(tempfile.gettempdir()) / "juno_swebench_cache")
    cache_root.mkdir(parents=True, exist_ok=True)
    cached_repo = cache_root / repo_slug.replace("/", "__")

    if not (cached_repo / ".git").exists():
        subprocess.run(
            ["git", "clone", f"https://github.com/{repo_slug}.git", str(cached_repo)],
            check=True,
            capture_output=True,
            text=True,
            timeout=300,
        )

    subprocess.run(
        ["git", "clone", "--no-hardlinks", str(cached_repo), str(work_dir)],
        check=True,
        capture_output=True,
        text=True,
        timeout=180,
    )
    checkout = subprocess.run(
        ["git", "checkout", "--force", base_commit],
        cwd=str(work_dir),
        capture_output=True,
        text=True,
        timeout=120,
    )
    if checkout.returncode != 0:
        subprocess.run(
            ["git", "fetch", "origin", base_commit],
            cwd=str(work_dir),
            check=True,
            capture_output=True,
            text=True,
            timeout=180,
        )
        subprocess.run(
            ["git", "checkout", "--force", base_commit],
            cwd=str(work_dir),
            check=True,
            capture_output=True,
            text=True,
            timeout=120,
        )
    return work_dir


def _extract_git_patch(repo_dir: Path) -> str:
    """Return unified diff for tracked modifications excluding internal harness metadata."""
    proc = subprocess.run(
        ["git", "diff", "HEAD", "--", ".", ":!.juno", ":!.factory"],
        cwd=str(repo_dir),
        capture_output=True,
        text=True,
    )
    return proc.stdout if proc.returncode == 0 else ""


def run_single_instance(
    instance: Dict[str, Any],
    *,
    max_steps: int = 10,
    repo_cache_dir: Optional[Path] = None,
    use_planner: bool = False,
) -> Dict[str, Any]:
    """Run AgenticSDLC on one SWE-bench Lite instance and return prediction + telemetry."""
    tools.load_app_env()
    instance_id = str(instance["instance_id"])
    t0 = time.perf_counter()
    tmp_root = Path(tempfile.mkdtemp(prefix=f"juno_swebench_{instance_id[:24]}_")).resolve()
    ws = tmp_root / "repo"

    try:
        _prepare_repo_checkout(instance, ws, repo_cache_dir=repo_cache_dir)
        kg = CodeKnowledgeGraph.from_workspace(ws, persist=False)
        kg_stats = kg.summary_stats()
        prompt = (
            f"Resolve SWE-bench issue `{instance_id}` in repository `{instance['repo']}`.\n"
            f"Knowledge Graph indexed {kg_stats['node_count']} nodes across {kg_stats['nodes_by_kind']['file']} Python files.\n\n"
            f"Problem Statement:\n{instance['problem_statement']}\n\n"
            "Inspect the relevant modules, implement the minimal fix, and verify behavior cleanly."
        )
        harness = AgenticSDLC(ws, mode="execute", max_steps=max_steps, use_planner=use_planner)
        res = harness.run(prompt)
        patch = _extract_git_patch(ws)
        duration_s = round(time.perf_counter() - t0, 3)
        model_used = res.model_used or MODEL_CHAIN[0]
        err_msg = str(res.error or "")
        return {
            "instance_id": instance_id,
            "repo": instance["repo"],
            "model_name_or_path": f"juno-ai/{model_used}",
            "model_patch": patch,
            "patch_nonempty": bool(patch.strip()),
            "passed": bool(res.success and patch.strip()),
            "tokens": int(res.total_tokens),
            "estimated_cost_usd": round(float(res.estimated_cost_usd), 6),
            "duration_s": duration_s,
            "steps_used": int(res.steps_used),
            "status": "quota_interrupted" if is_infra_error(err_msg) else str(res.status),
            "infra_error": is_infra_error(err_msg),
            "error": res.error,
        }
    except Exception as exc:
        duration_s = round(time.perf_counter() - t0, 3)
        err_msg = str(exc)
        return {
            "instance_id": instance_id,
            "repo": instance.get("repo", ""),
            "model_name_or_path": f"juno-ai/{MODEL_CHAIN[0]}",
            "model_patch": "",
            "patch_nonempty": False,
            "passed": False,
            "tokens": 0,
            "estimated_cost_usd": 0.0,
            "duration_s": duration_s,
            "steps_used": 0,
            "status": "quota_interrupted" if is_infra_error(err_msg) else "error",
            "infra_error": is_infra_error(err_msg),
            "error": err_msg,
        }
    finally:
        shutil.rmtree(tmp_root, ignore_errors=True)


def run_swebench_lite(
    *,
    limit: int = 10,
    tasks_file: Optional[Path] = None,
    predictions_path: Optional[Path] = None,
    output_path: Optional[Path] = None,
    max_steps: int = 10,
    dry_run: bool = False,
    use_datasets: bool = True,
    runner_fn: Optional[Callable[[Dict[str, Any]], Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """Run Juno on up to 10 SWE-bench Lite tasks, emitting JSONL predictions + JSON metrics."""
    instances = load_swebench_instances(limit=limit, tasks_file=tasks_file, use_datasets=use_datasets)
    pred_file = predictions_path or DEFAULT_PREDICTIONS_PATH
    out_file = output_path or DEFAULT_OUTPUT_PATH

    if dry_run:
        results = [
            {
                "instance_id": inst["instance_id"],
                "repo": inst["repo"],
                "model_name_or_path": f"juno-ai/{MODEL_CHAIN[0]}",
                "model_patch": "",
                "patch_nonempty": False,
                "passed": False,
                "tokens": 0,
                "estimated_cost_usd": 0.0,
                "duration_s": 0.0,
                "steps_used": 0,
                "status": "dry_run",
                "infra_error": False,
                "error": None,
            }
            for inst in instances
        ]
    else:
        exec_fn = runner_fn or (lambda inst: run_single_instance(inst, max_steps=max_steps))
        results = [exec_fn(inst) for inst in instances]

    pred_file.parent.mkdir(parents=True, exist_ok=True)
    jsonl_lines = [
        json.dumps(
            {
                "instance_id": r["instance_id"],
                "model_name_or_path": r["model_name_or_path"],
                "model_patch": r.get("model_patch", ""),
            }
        )
        for r in results
    ]
    pred_file.write_text("\n".join(jsonl_lines) + ("\n" if jsonl_lines else ""), encoding="utf-8")

    total_instances = len(results)
    predictions_generated = len(jsonl_lines)
    non_empty_patches = sum(1 for r in results if r.get("patch_nonempty"))
    passed_count = sum(1 for r in results if r.get("passed"))
    total_tokens = sum(int(r.get("tokens") or 0) for r in results)
    total_cost = round(sum(float(r.get("estimated_cost_usd") or 0.0) for r in results), 6)
    total_duration = round(sum(float(r.get("duration_s") or 0.0) for r in results), 3)
    pass_rate = round((passed_count / total_instances) * 100.0, 1) if total_instances and not dry_run else None

    payload: Dict[str, Any] = {
        "benchmark": "Juno AI SWE-bench Lite 10-Task Subset",
        "generated_at_utc": datetime.now(timezone.utc).isoformat(),
        "dry_run": dry_run,
        "total_instances": total_instances,
        "predictions_generated": predictions_generated,
        "non_empty_patches": non_empty_patches,
        "pass_rate": pass_rate,
        "tokens": total_tokens,
        "estimated_cost_usd": total_cost,
        "duration_s": total_duration,
        "predictions_jsonl": pred_file.name,
        "instances": [
            {
                "instance_id": r["instance_id"],
                "repo": r.get("repo", ""),
                "model_name_or_path": r["model_name_or_path"],
                "patch_nonempty": bool(r.get("patch_nonempty")),
                "passed": bool(r.get("passed")),
                "tokens": int(r.get("tokens") or 0),
                "estimated_cost_usd": round(float(r.get("estimated_cost_usd") or 0.0), 6),
                "duration_s": round(float(r.get("duration_s") or 0.0), 3),
                "status": r.get("status", "unknown"),
                "infra_error": bool(r.get("infra_error")),
            }
            for r in results
        ],
    }

    out_file.parent.mkdir(parents=True, exist_ok=True)
    out_file.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    return payload


def main() -> None:
    parser = argparse.ArgumentParser(description="Run Juno AI on a 10-task SWE-bench Lite subset.")
    parser.add_argument("--limit", type=int, default=10, help="Number of SWE-bench Lite instances (default: 10).")
    parser.add_argument("--tasks-file", default="", help="Optional path to local SWE-bench JSON instances.")
    parser.add_argument("--predictions-out", default=str(DEFAULT_PREDICTIONS_PATH), help="Output JSONL predictions path.")
    parser.add_argument("--output", default=str(DEFAULT_OUTPUT_PATH), help="Output JSON summary path.")
    parser.add_argument("--max-steps", type=int, default=10, help="Max AgenticSDLC steps per instance.")
    parser.add_argument("--dry-run", action="store_true", help="Validate dataset loading and emit template JSONL without calling Gemini.")
    args = parser.parse_args()

    res = run_swebench_lite(
        limit=args.limit,
        tasks_file=Path(args.tasks_file) if args.tasks_file.strip() else None,
        predictions_path=Path(args.predictions_out),
        output_path=Path(args.output),
        max_steps=args.max_steps,
        dry_run=bool(args.dry_run),
    )
    print(
        f"SWE-bench Lite ({res['total_instances']} tasks) | predictions_generated={res['predictions_generated']} "
        f"| non_empty_patches={res['non_empty_patches']} | tokens={res['tokens']} "
        f"| cost=${res['estimated_cost_usd']} | duration={res['duration_s']}s"
    )


if __name__ == "__main__":
    main()
