"""Real-repository Knowledge Graph benchmark and mutation test-selection accuracy check."""

from __future__ import annotations

import argparse
import ast
from datetime import datetime, timezone
import importlib.util
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
try:
    import tomllib
except ImportError:  # pragma: no cover
    tomllib = None  # type: ignore[assignment]
from typing import Any, Dict, List, Optional, Tuple

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from agents.base_agent import _unittest_passed  # noqa: E402
from harness.loop import AgenticSDLC  # noqa: E402
from tooling.knowledge_graph import CodeKnowledgeGraph  # noqa: E402
from tooling.sandbox import _make_safe_env  # noqa: E402
import tools  # noqa: E402

DEFAULT_OUTPUT_PATH = ROOT_DIR / "benchmarks" / "results" / "real_repo_eval.json"
_COPY_IGNORE_DIRS = frozenset({
    ".git",
    ".venv",
    "venv",
    "__pycache__",
    "node_modules",
    ".pytest_cache",
    ".ruff_cache",
    "workspace",
    ".juno",
})


def _copy_repo_to_temp(repo_dir: Path) -> Path:
    temp_dir = Path(tempfile.mkdtemp(prefix="juno_real_repo_eval_")).resolve()

    resolved_src = repo_dir.resolve()

    def _ignore(_src: str, names: List[str]) -> List[str]:
        is_root = Path(_src).resolve() == resolved_src
        return [
            n
            for n in names
            if n in _COPY_IGNORE_DIRS or (is_root and n.startswith(".env"))
        ]

    dest = temp_dir / "repo"
    shutil.copytree(repo_dir, dest, ignore=_ignore, symlinks=False)
    return dest


def _pick_mutation_target(
    kg: CodeKnowledgeGraph,
    preferred_file: Optional[str] = None,
) -> Tuple[str, str]:
    """Select `(target_file, symbol_qualname)` with non-empty `impacted_tests` and a callable function."""
    if preferred_file:
        rel = preferred_file.replace("\\", "/").lstrip("./")
        blast = kg.get_blast_radius(rel)
        funcs = [s for s in blast["defined_symbols"] if s["kind"] == "function" and not s["name"].startswith("__")]
        called_funcs = [
            s
            for s in funcs
            if any(e["type"] in {"CALLS", "TESTS"} for e in kg._incoming.get(s["id"], []))
        ]
        if called_funcs:
            called_funcs.sort(
                key=lambda s: (
                    -sum(
                        1
                        for e in kg._incoming.get(s["id"], [])
                        if e["type"] in {"CALLS", "TESTS"}
                    ),
                    s["qualname"],
                )
            )
            return rel, called_funcs[0]["qualname"]
        if funcs:
            return rel, funcs[0]["qualname"]
        return rel, ""

    candidates: List[Tuple[int, str, str]] = []
    for _nid, attrs in sorted(kg.nodes.items()):
        if attrs.get("kind") != "file" or attrs.get("is_test"):
            continue
        rel = attrs.get("path", "")
        if not rel.endswith(".py"):
            continue
        impacted = kg.impacted_tests([rel])
        if not impacted:
            continue
        funcs = [
            n
            for n in kg.nodes.values()
            if n.get("path") == rel and n.get("kind") == "function" and not str(n.get("name", "")).startswith("__")
        ]
        if not funcs:
            continue
        # Prefer modules with focused test impact and direct callers
        called_funcs = [
            f
            for f in funcs
            if any(e["type"] in {"CALLS", "TESTS"} for e in kg._incoming.get(f["id"], []))
        ]
        chosen_fn = (called_funcs[0] if called_funcs else funcs[0])["qualname"]
        candidates.append((len(impacted), rel, chosen_fn))

    if not candidates:
        raise ValueError("No suitable Python module with impacted tests found for mutation check.")
    candidates.sort(key=lambda item: (item[0], item[1]))
    _, target_rel, fn_qual = candidates[0]
    return target_rel, fn_qual


def _inject_mutation_bug(file_path: Path, symbol_qualname: str) -> str:
    """Inject a deterministic RuntimeError mutation into `symbol_qualname` and return original text."""
    original = file_path.read_text(encoding="utf-8")
    tree = ast.parse(original, filename=str(file_path))
    target_name = symbol_qualname.split(".")[-1] if symbol_qualname else ""

    target_node: Optional[ast.FunctionDef | ast.AsyncFunctionDef] = None
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if not target_name or node.name == target_name:
                if not node.name.startswith("__"):
                    target_node = node
                    break

    if target_node is None or not target_node.body:
        raise ValueError(f"Could not find mutable function '{symbol_qualname}' in '{file_path}'.")

    first_stmt = target_node.body[0]
    if (
        isinstance(first_stmt, ast.Expr)
        and isinstance(first_stmt.value, ast.Constant)
        and isinstance(first_stmt.value.value, str)
        and len(target_node.body) > 1
    ):
        insert_stmt = target_node.body[1]
    else:
        insert_stmt = first_stmt

    lines = original.splitlines(keepends=True)
    stmt_line = lines[insert_stmt.lineno - 1]
    indent = stmt_line[: len(stmt_line) - len(stmt_line.lstrip(" \t"))]
    mutated_line = f'{indent}raise RuntimeError("__juno_planted_mutation__")  # mutation check\n'
    lines.insert(insert_stmt.lineno - 1, mutated_line)
    file_path.write_text("".join(lines), encoding="utf-8")
    return original


def _to_unittest_target(repo_root: Path, rel_test: str) -> str:
    """Use dotted module path when test lives inside a Python package (`__init__.py`)."""
    p = Path(rel_test)
    if len(p.parts) > 1 and (repo_root / p.parent / "__init__.py").is_file():
        return ".".join(p.with_suffix("").parts)
    return rel_test


def _uses_pytest(repo_root: Path) -> bool:
    """Return True when `pytest` is importable and the repository configures/uses pytest."""
    if importlib.util.find_spec("pytest") is None:
        return False
    if (
        (repo_root / "conftest.py").is_file()
        or (repo_root / "tests" / "conftest.py").is_file()
        or (repo_root / "pytest.ini").is_file()
    ):
        return True
    pyproject = repo_root / "pyproject.toml"
    if pyproject.is_file():
        try:
            text = pyproject.read_text(encoding="utf-8", errors="ignore").lower()
            if "[tool.pytest" in text:
                return True
        except OSError:
            pass
    return False


def _pytest_testpaths(repo_root: Path) -> List[str]:
    """Return configured `[tool.pytest.ini_options].testpaths` prefixes if present."""
    pyproject = repo_root / "pyproject.toml"
    if tomllib is None or not pyproject.is_file():
        return []
    try:
        data = tomllib.loads(pyproject.read_text(encoding="utf-8", errors="ignore"))
        raw = data.get("tool", {}).get("pytest", {}).get("ini_options", {}).get("testpaths", [])
        if isinstance(raw, list):
            return [str(x).strip().strip("/") for x in raw if str(x).strip()]
    except Exception:
        return []
    return []


def _run_unittest_targets(repo_root: Path, test_files: Optional[List[str]] = None) -> Tuple[bool, float, str]:
    use_pytest = _uses_pytest(repo_root)
    if use_pytest:
        selected = list(test_files or [])
        testpaths = _pytest_testpaths(repo_root)
        if selected and testpaths:
            filtered = [
                tf
                for tf in selected
                if any(tf == tp or tf.startswith(f"{tp}/") for tp in testpaths)
            ]
            if filtered:
                selected = filtered
        cmd = [sys.executable, "-m", "pytest", "-q", *selected] if selected else [sys.executable, "-m", "pytest", "-q"]
    elif test_files:
        targets = [_to_unittest_target(repo_root, tf) for tf in test_files]
        cmd = [sys.executable, "-m", "unittest", "-v", *targets]
    elif (repo_root / "tests").is_dir():
        cmd = [sys.executable, "-m", "unittest", "discover", "-s", "tests", "-t", ".", "-v"]
    else:
        cmd = [sys.executable, "-m", "unittest", "discover", "-v"]
    env = _make_safe_env()
    src_dir = repo_root / "src"
    if src_dir.is_dir():
        env["PYTHONPATH"] = str(src_dir)
    t0 = time.perf_counter()
    proc = subprocess.run(
        cmd,
        cwd=str(repo_root),
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=360,
        env=env,
    )
    elapsed = round(time.perf_counter() - t0, 3)
    output = f"Exit Code: {proc.returncode}\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    lower_out = output.lower()
    if use_pytest:
        has_zero = "0 collected" in lower_out or "no tests ran" in lower_out or "collected 0 items" in lower_out
        passed = proc.returncode == 0 and not has_zero and " passed" in lower_out
        return passed, elapsed, output
    has_zero_tests = "ran 0 tests" in lower_out or "no tests ran" in lower_out
    # Accept exit code 0 when running external OSS suites that gate optional/future Python versions with @skipUnless.
    passed = _unittest_passed(output) or (proc.returncode == 0 and not has_zero_tests and "Ran " in output)
    return passed, elapsed, output


def run_mutation_test_selection_check(
    repo_dir: Path,
    *,
    target_file: Optional[str] = None,
    symbol_qualname: Optional[str] = None,
    compare_full: bool = False,
) -> Dict[str, Any]:
    """Plant a deterministic bug in an isolated repo copy and verify `kg.impacted_tests()` catches it."""
    temp_repo = _copy_repo_to_temp(repo_dir)
    try:
        kg = CodeKnowledgeGraph.from_workspace(temp_repo, persist=False)
        chosen_file, chosen_symbol = _pick_mutation_target(kg, preferred_file=target_file)
        if symbol_qualname:
            chosen_symbol = symbol_qualname
        impacted = kg.impacted_tests([chosen_file])
        all_test_files = sorted(
            attrs["path"]
            for attrs in kg.nodes.values()
            if attrs.get("kind") == "file" and attrs.get("is_test") and attrs.get("path")
        )
        if not impacted:
            raise ValueError(f"No impacted tests found for '{chosen_file}'.")

        baseline_passed, baseline_s, _ = _run_unittest_targets(temp_repo, impacted)
        target_abs = temp_repo / chosen_file
        original_text = _inject_mutation_bug(target_abs, chosen_symbol)
        try:
            mutated_passed, impacted_s, mutated_out = _run_unittest_targets(temp_repo, impacted)
        finally:
            target_abs.write_text(original_text, encoding="utf-8")

        full_s: Optional[float] = None
        if compare_full:
            _, full_s, _ = _run_unittest_targets(temp_repo, None)

        excerpt_raw = "\n".join(mutated_out.splitlines()[-12:])
        temp_prefix_win = str(temp_repo) + "\\"
        temp_prefix_posix = str(temp_repo) + "/"
        excerpt_clean = (
            excerpt_raw.replace(temp_prefix_win, "")
            .replace(temp_prefix_posix, "")
            .replace(str(temp_repo), ".")
        )

        return {
            "target_file": chosen_file,
            "mutated_symbol": chosen_symbol,
            "impacted_tests": impacted,
            "impacted_test_count": len(impacted),
            "total_test_files": len(all_test_files),
            "baseline_passed_before_mutation": baseline_passed,
            "baseline_runtime_s": baseline_s,
            "impacted_runtime_s": impacted_s,
            "full_suite_runtime_s": full_s,
            "caught": bool(baseline_passed and not mutated_passed),
            "mutated_passed": mutated_passed,
            "failure_excerpt": excerpt_clean,
        }
    finally:
        shutil.rmtree(temp_repo.parent, ignore_errors=True)


def evaluate_real_repo(
    repo_dir: Path,
    *,
    target_file: Optional[str] = None,
    compare_full: bool = False,
    live: bool = False,
    live_prompt: str = "",
    output_path: Optional[Path] = None,
) -> Dict[str, Any]:
    """Run real-repo KG benchmark, mutation test-selection check, and optional live AgenticSDLC run."""
    resolved_repo = repo_dir.expanduser().resolve()
    is_self_repo = resolved_repo == ROOT_DIR.resolve()
    repo_type = "self" if is_self_repo else "external_oss"
    portable_repo_path = "." if is_self_repo else resolved_repo.name

    t0 = time.perf_counter()
    kg = CodeKnowledgeGraph.from_workspace(resolved_repo, persist=False)
    kg_build_s = round(time.perf_counter() - t0, 3)

    chosen_file, chosen_symbol = _pick_mutation_target(kg, preferred_file=target_file)
    blast = kg.get_blast_radius(chosen_file)
    subgraph_ctx = kg.get_subgraph_context([chosen_file], depth=1, max_chars=2400)
    mutation_result = run_mutation_test_selection_check(
        resolved_repo,
        target_file=chosen_file,
        symbol_qualname=chosen_symbol,
        compare_full=compare_full,
    )

    live_result: Optional[Dict[str, Any]] = None
    if live:
        tools.load_app_env()
        temp_repo = _copy_repo_to_temp(resolved_repo)
        try:
            new_test_file = "tests/test_juno_helper.py" if (temp_repo / "tests").is_dir() else "test_juno_helper.py"
            is_src_layout = (temp_repo / "src").is_dir()
            mod_parts = list(Path(chosen_file).with_suffix("").parts)
            if is_src_layout and mod_parts and mod_parts[0] == "src" and len(mod_parts) > 1:
                import_mod = ".".join(mod_parts[1:])
            else:
                import_mod = ".".join(mod_parts)
            hint_tests = [
                _to_unittest_target(temp_repo, t)
                for t in ([blast["impacted_tests"][0]] if blast["impacted_tests"] else [])
            ]
            hint_tests.append(_to_unittest_target(temp_repo, new_test_file))
            src_hint = (
                f" Import `from {import_mod} import juno_module_summary` (never prefix with `src.`). "
                "Because this repository uses a `src/` layout, verify using "
                "`python -c \"import sys, unittest; sys.path.insert(0, 'src'); "
                f"res = unittest.main(module=None, argv=['unittest', {', '.join(repr(t) for t in hint_tests)}], exit=False); "
                "sys.exit(0 if res.result.wasSuccessful() else 1)\"`."
                if is_src_layout
                else f" Import `from {import_mod} import juno_module_summary` and verify `{', '.join(hint_tests)}`."
            )
            chosen_lines = (temp_repo / chosen_file).read_text(encoding="utf-8").splitlines()
            pkg_parent = Path(chosen_file).parent
            if len(chosen_lines) > 120:
                helper_rel = (pkg_parent / "juno_ext.py").as_posix()
                helper_parts = list(Path(helper_rel).with_suffix("").parts)
                helper_mod = (
                    ".".join(helper_parts[1:])
                    if is_src_layout and helper_parts and helper_parts[0] == "src" and len(helper_parts) > 1
                    else ".".join(helper_parts)
                )
                hint_tests = [
                    _to_unittest_target(temp_repo, t)
                    for t in ([blast["impacted_tests"][0]] if blast["impacted_tests"] else [])
                ]
                hint_tests.append(_to_unittest_target(temp_repo, new_test_file))
                exec_cmd = (
                    "python -c \"import sys, unittest; sys.path.insert(0, 'src'); "
                    f"res = unittest.main(module=None, argv=['unittest', {', '.join(repr(t) for t in hint_tests)}], exit=False); "
                    "sys.exit(0 if res.result.wasSuccessful() else 1)\""
                    if is_src_layout
                    else f"python -m unittest {' '.join(hint_tests)}"
                )
                default_prompt = (
                    f"You are in execute mode. Inspect `{chosen_file}` using `read_file` (do NOT overwrite `{chosen_file}`). "
                    f"Create a new module `{helper_rel}` implementing `def juno_module_summary() -> dict[str, str]:` "
                    f"returning `{{\"module\": \"{Path(chosen_file).stem}\", \"status\": \"ok\"}}`. "
                    f"Then create unit test `{new_test_file}` importing `from {helper_mod} import juno_module_summary` "
                    f"and asserting `juno_module_summary()`, run `{exec_cmd}` via `run_command` to confirm all tests pass, "
                    f"and call `finish_turn`.\n\n{subgraph_ctx}"
                )
            else:
                tail_snippet = "\n".join(chosen_lines[-12:])
                default_prompt = (
                    f"You are in execute mode (no plan needed). Read `{chosen_file}` completely with `read_file`, then use `write_code` on `{chosen_file}` "
                    f"to keep every existing line verbatim and append `def juno_module_summary() -> dict[str, str]:` returning "
                    f"`{{\"module\": \"{Path(chosen_file).stem}\", \"status\": \"ok\"}}`. "
                    f"Then create `{new_test_file}` asserting `juno_module_summary()`, run verification via `run_command`, "
                    f"and call `finish_turn` after tests pass.{src_hint}\n\n"
                    f"Final lines of `{chosen_file}`:\n```python\n{tail_snippet}\n```\n\n"
                    f"{subgraph_ctx}"
                )
            prompt = live_prompt.strip() or default_prompt
            harness = AgenticSDLC(temp_repo, mode="execute", max_steps=18, use_planner=False)
            res = harness.run(prompt)
            verify_targets = list(blast["impacted_tests"])
            if (temp_repo / new_test_file).is_file() and new_test_file not in verify_targets:
                verify_targets.append(new_test_file)
            verification_passed, _, verify_out = _run_unittest_targets(
                temp_repo, verify_targets or None
            )
            verify_excerpt = "\n".join(verify_out.splitlines()[-10:])
            verify_excerpt = (
                verify_excerpt.replace(str(temp_repo) + "\\", "")
                .replace(str(temp_repo) + "/", "")
                .replace(str(temp_repo), ".")
            )
            live_result = {
                "task_prompt": prompt,
                "success": res.success,
                "verification_tests_passed": bool(verification_passed),
                "new_test_file_created": bool((temp_repo / new_test_file).is_file()),
                "verification_excerpt": "" if verification_passed else verify_excerpt,
                "status": res.status,
                "steps_used": res.steps_used,
                "total_tokens": res.total_tokens,
                "estimated_cost_usd": res.estimated_cost_usd,
                "elapsed_sec": res.elapsed_sec,
                "model_used": res.model_used,
                "error": res.error,
            }
        finally:
            shutil.rmtree(temp_repo.parent, ignore_errors=True)

    kg_stats = kg.summary_stats()
    kg_stats["workspace"] = portable_repo_path

    payload: Dict[str, Any] = {
        "benchmark": "Juno AI Real-Repository Knowledge Graph & Mutation Evaluation",
        "generated_at_utc": datetime.now(timezone.utc).isoformat(),
        "repo_path": portable_repo_path,
        "repo_type": repo_type,
        "kg_build_sec": kg_build_s,
        "kg_stats": kg_stats,
        "target_file": chosen_file,
        "blast_radius": blast,
        "subgraph_context_chars": len(subgraph_ctx),
        "mutation_test_selection": mutation_result,
        "live_agentic_run": live_result,
    }

    out_file = output_path or DEFAULT_OUTPUT_PATH
    out_file.parent.mkdir(parents=True, exist_ok=True)
    out_file.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    return payload


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Evaluate Juno Knowledge Graph and mutation test-selection on a real repository."
    )
    parser.add_argument("--repo", default=str(ROOT_DIR), help="Path to target Python repository.")
    parser.add_argument("--target-file", default="", help="Optional target Python file relative path.")
    parser.add_argument("--compare-full", action="store_true", help="Also run full unittest discover for timing comparison.")
    parser.add_argument("--live", action="store_true", help="Run a live AgenticSDLC scoped edit in an isolated repo copy.")
    parser.add_argument("--prompt", default="", help="Optional prompt override for --live mode.")
    parser.add_argument("--output", default=str(DEFAULT_OUTPUT_PATH), help="Output JSON path.")
    args = parser.parse_args()

    res = evaluate_real_repo(
        Path(args.repo),
        target_file=args.target_file.strip() or None,
        compare_full=bool(args.compare_full),
        live=bool(args.live),
        live_prompt=args.prompt,
        output_path=Path(args.output),
    )
    mut = res["mutation_test_selection"]
    print(
        f"Repo: {res['repo_path']}\n"
        f"KG: {res['kg_stats']['node_count']} nodes, {res['kg_stats']['edge_count']} edges ({res['kg_build_sec']}s)\n"
        f"Mutation Check ({mut['target_file']}::{mut['mutated_symbol']}): "
        f"caught={mut['caught']} | selected={mut['impacted_test_count']}/{mut['total_test_files']} test files "
        f"({mut['impacted_runtime_s']}s)\n"
        f"Saved JSON -> {args.output}"
    )


if __name__ == "__main__":
    main()
