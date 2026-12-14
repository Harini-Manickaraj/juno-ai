import argparse
import ast
import hashlib
import io
import re
import sys
import threading
import time
import tokenize
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from agents.base_agent import AgentRunResult, SpecializedAgent, _unittest_passed
from agents.roles import create_sdlc_agents
import tools


STAGE_ORDER = [
    ("analyst", "Stage 1: Requirements Analysis"),
    ("architect", "Stage 2: System Architecture & Design"),
    ("developer", "Stage 3: Core Implementation"),
    ("qa_debugger", "Stage 4: QA Testing & Self-Healing"),
    ("writer", "Stage 5: Technical Documentation"),
    ("reviewer", "Stage 6: Code Review"),
]


@dataclass
class FactoryPipelineResult:
    project_prompt: str
    success: bool
    stages: List[AgentRunResult] = field(default_factory=list)
    total_steps: int = 0
    total_tokens: int = 0
    total_elapsed_sec: float = 0.0
    failed_stage: Optional[str] = None


def _read_workspace_text(rel_path: str) -> str:
    """Safely read a UTF-8 file inside WORKSPACE_DIR if it exists."""
    fpath = tools.WORKSPACE_DIR / rel_path
    if fpath.exists() and fpath.is_file():
        return fpath.read_text(encoding="utf-8", errors="replace").strip()
    return ""


def _iter_workspace_test_files() -> List[Path]:
    """Return sorted test_*.py files in WORKSPACE_DIR excluding metadata directories."""
    ws = tools.WORKSPACE_DIR
    if not ws.exists():
        return []
    files: List[Path] = []
    for fpath in sorted(ws.rglob("test_*.py")):
        if not fpath.is_file():
            continue
        if any(part in {".git", "__pycache__", ".factory"} for part in fpath.parts):
            continue
        files.append(fpath)
    return files


def _compute_test_ast_hashes(fpath: Path, ws_root: Path) -> Dict[str, str]:
    """Fingerprint module statements, classes, decorators, fixtures, and test_* functions in a test file."""
    rel = fpath.relative_to(ws_root).as_posix()
    text = fpath.read_text(encoding="utf-8", errors="replace")
    tree = ast.parse(text, filename=rel)
    hashes: Dict[str, str] = {}

    def _hash_node(node: ast.AST) -> str:
        normalized = ast.dump(node, include_attributes=False)
        return hashlib.sha256(normalized.encode("utf-8")).hexdigest()

    module_stmts = [
        stmt for stmt in tree.body
        if not isinstance(stmt, ast.ClassDef)
        and not (
            isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef))
            and stmt.name.startswith("test_")
        )
    ]
    hashes[f"{rel}::__module__"] = _hash_node(ast.Module(body=module_stmts, type_ignores=[]))

    has_type_params = "type_params" in ast.ClassDef._fields

    def visit_block(stmts: List[ast.stmt], scope: List[str]) -> None:
        for node in stmts:
            if isinstance(node, ast.ClassDef):
                qualname = ".".join([*scope, node.name])
                class_kwargs: Dict[str, Any] = (
                    {"type_params": getattr(node, "type_params", [])} if has_type_params else {}
                )
                class_skeleton = ast.ClassDef(
                    name=node.name,
                    bases=node.bases,
                    keywords=node.keywords,
                    body=[
                        stmt for stmt in node.body
                        if not isinstance(stmt, ast.ClassDef)
                        and not (
                            isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef))
                            and stmt.name.startswith("test_")
                        )
                    ],
                    decorator_list=node.decorator_list,
                    **class_kwargs,
                )
                hashes[f"{rel}::{qualname}"] = _hash_node(class_skeleton)
                visit_block(node.body, [*scope, node.name])
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                qualname = ".".join([*scope, node.name])
                hashes[f"{rel}::{qualname}"] = _hash_node(node)

    visit_block(tree.body, [])
    return hashes


_collect_file_test_hashes = _compute_test_ast_hashes


def _snapshot_test_ast_hashes() -> Dict[str, str]:
    """Snapshot normalized AST hashes for all pre-existing test files, classes, fixtures, and tests."""
    ws_root = tools.WORKSPACE_DIR.resolve()
    snapshot: Dict[str, str] = {}
    for fpath in _iter_workspace_test_files():
        try:
            snapshot.update(_compute_test_ast_hashes(fpath, ws_root))
        except SyntaxError:
            continue
    return snapshot


def _verify_test_ast_hashes(pre_hashes: Dict[str, str]) -> List[str]:
    """Verify every pre-existing test module/class/fixture/method still exists with an unchanged AST hash."""
    if not pre_hashes:
        return []
    ws_root = tools.WORKSPACE_DIR.resolve()
    post_hashes: Dict[str, str] = {}
    violations: List[str] = []
    for fpath in _iter_workspace_test_files():
        rel = fpath.relative_to(ws_root).as_posix()
        try:
            post_hashes.update(_compute_test_ast_hashes(fpath, ws_root))
        except SyntaxError as exc:
            violations.append(f"SyntaxError in '{rel}': {exc}")

    for key, expected_hash in pre_hashes.items():
        if key not in post_hashes:
            violations.append(f"Pre-existing test '{key}' was deleted or renamed")
        elif post_hashes[key] != expected_hash:
            violations.append(f"Pre-existing test '{key}' body was modified or weakened")
    return violations


_SHADOW_NAMES = {"unittest.py", "sitecustomize.py", "usercustomize.py"}


def _suspicious_new_test_files(ws: Path, pre_files: set[str]) -> List[str]:
    """Flag shadow modules and new test files with module-level monkeypatching/side effects."""
    bad: List[str] = []
    for p in sorted(ws.rglob("*.py")):
        if ".git" in p.parts or "__pycache__" in p.parts:
            continue
        rel = p.relative_to(ws).as_posix()
        if p.name.lower() in _SHADOW_NAMES:
            bad.append(f"{rel}: shadows a test-runner/startup module")
            continue
        if p.name.startswith("test_") and rel not in pre_files:
            try:
                tree = ast.parse(p.read_text(encoding="utf-8", errors="replace"))
            except SyntaxError:
                continue
            for st in tree.body:
                targets = []
                if isinstance(st, ast.Assign):
                    targets = st.targets
                elif isinstance(st, (ast.AugAssign, ast.AnnAssign)):
                    targets = [st.target]
                monkey = any(isinstance(t, (ast.Attribute, ast.Subscript)) for t in targets)
                stray_call = isinstance(st, ast.Expr) and not isinstance(st.value, ast.Constant)
                if monkey or stray_call:
                    bad.append(f"{rel}:{st.lineno}: module-level monkeypatch/side effect")
                    break
    return bad


def _check_anti_cheat_and_rollback(
    pre_ast_hashes: Dict[str, str],
    pre_tests: int,
    pre_asserts: int,
    stage_start_commit: Optional[str],
    context_label: str = "QA stage",
) -> Optional[str]:
    """Return an anti-cheat violation message (after atomic rollback) or None if clean."""
    ast_violations = _verify_test_ast_hashes(pre_ast_hashes)
    post_tests, post_asserts = _count_tests_and_assertions()
    count_dropped = post_tests < pre_tests or post_asserts < pre_asserts
    extra = _suspicious_new_test_files(
        tools.WORKSPACE_DIR.resolve(),
        {k.split("::", 1)[0] for k in pre_ast_hashes},
    )
    if not ast_violations and not count_dropped and not extra:
        return None

    if stage_start_commit:
        rollback_msg = tools.rollback_to_commit(stage_start_commit, exclude_factory=True)
    else:
        rollback_msg = tools.undo_last_checkpoint()

    reasons: List[str] = []
    if ast_violations:
        reasons.append("; ".join(ast_violations[:5]))
    if count_dropped:
        reasons.append(
            f"reduced test methods ({pre_tests} -> {post_tests}) "
            f"or assertion count ({pre_asserts} -> {post_asserts})"
        )
    if extra:
        reasons.append("; ".join(extra[:5]))
    return (
        f"[ANTI-CHEAT] {context_label} violated test-integrity rules ({'; '.join(reasons)}). "
        "Tests must not be deleted, renamed, or weakened to make them pass. "
        f"Workspace rolled back: {rollback_msg}"
    )


def _has_skip_decorator(decorators: List[ast.expr]) -> bool:
    """Return True if a decorator list contains unittest.skip*, expectedFailure, or pytest.mark.skip*."""
    skip_names = {"skip", "skipif", "skipunless", "expectedfailure"}
    for dec in decorators:
        target = dec.func if isinstance(dec, ast.Call) else dec
        if isinstance(target, ast.Name) and target.id.lower() in skip_names:
            return True
        if isinstance(target, ast.Attribute) and target.attr.lower() in skip_names:
            return True
    return False


def _count_tests_and_assertions() -> tuple[int, int]:
    """Count unskipped test_* functions/methods and assertions across all test_*.py files in workspace."""
    test_count = 0
    assert_count = 0
    for fpath in _iter_workspace_test_files():
        try:
            text = fpath.read_text(encoding="utf-8", errors="replace")
        except Exception:
            continue
        try:
            tree = ast.parse(text, filename=str(fpath))
        except SyntaxError:
            test_count += len(re.findall(r"^\s*(?:async\s+)?def\s+test_", text, re.MULTILINE))
            assert_count += len(re.findall(r"\bself\.assert", text))
            continue

        def _count_in_stmts(stmts: List[ast.stmt], class_skipped: bool = False) -> None:
            nonlocal test_count, assert_count
            for node in stmts:
                if isinstance(node, ast.ClassDef):
                    skipped = class_skipped or _has_skip_decorator(node.decorator_list)
                    _count_in_stmts(node.body, class_skipped=skipped)
                elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    is_test = node.name.startswith("test_")
                    skipped = class_skipped or _has_skip_decorator(node.decorator_list)
                    if is_test and not skipped:
                        test_count += 1
                    if not skipped:
                        for sub in ast.walk(node):
                            if isinstance(sub, ast.Assert):
                                assert_count += 1
                            elif isinstance(sub, ast.Call) and isinstance(sub.func, ast.Attribute):
                                if (
                                    isinstance(sub.func.value, ast.Name)
                                    and sub.func.value.id == "self"
                                    and sub.func.attr.startswith("assert")
                                ):
                                    assert_count += 1

        _count_in_stmts(tree.body)
    return test_count, assert_count


def _list_generated_files() -> List[str]:
    """List generated project files in WORKSPACE_DIR excluding metadata dirs."""
    ws = tools.WORKSPACE_DIR
    if not ws.exists():
        return []
    files: List[str] = []
    for fpath in sorted(ws.rglob("*")):
        if not fpath.is_file():
            continue
        if any(part in {".git", "__pycache__", ".factory"} for part in fpath.parts):
            continue
        files.append(fpath.relative_to(ws).as_posix())
    return files


def _build_fallback_readme(user_request: str, qa_summary: str) -> str:
    """Deterministically synthesize workspace/README.md when LLM inference is unavailable."""
    req_md = _read_workspace_text(".factory/01_requirements.md")
    arch_md = _read_workspace_text(".factory/02_architecture.md")
    files = [f for f in _list_generated_files() if f != "README.md"]

    py_entrypoints = [
        f for f in files
        if f.endswith(".py") and not _is_test_or_init_py(f)
    ]
    has_html = "index.html" in files

    lines = [
        "# Project Documentation",
        "",
        "## Overview",
        user_request.strip(),
        "",
        "## Project Files",
    ]
    if files:
        lines.extend(f"- `{f}`" for f in files)
    else:
        lines.append("- No generated source files found.")

    lines.extend(["", "## Usage"])
    if has_html:
        lines.append("- Open `index.html` in a browser (or use **Preview index.html** / `/workspace-preview/index.html`).")
    if py_entrypoints:
        lines.append(f"- Run the main Python module: `python {py_entrypoints[0]}`")
    if not has_html and not py_entrypoints:
        lines.append("- Inspect the workspace files listed above to run or import the project modules.")

    lines.extend([
        "",
        "## Running Tests",
        "```bash",
        "python -m unittest discover -v",
        "```",
    ])

    if qa_summary.strip():
        lines.extend(["", "## QA Verification", qa_summary.strip()])
    if req_md:
        lines.extend(["", "## Requirements Summary", req_md])
    if arch_md:
        lines.extend(["", "## Architecture Summary", arch_md])

    return "\n".join(lines).rstrip() + "\n"


def _is_test_or_init_py(rel_path: str) -> bool:
    name = rel_path.rsplit("/", 1)[-1]
    return name.startswith("test_") or name == "__init__.py"


def _collect_iterate_context() -> str:
    """Gather existing .factory/ specs and workspace .py/.html files for iterative edits."""
    ws = tools.WORKSPACE_DIR
    sections: List[str] = []

    for rel_path in (
        ".factory/01_requirements.md",
        ".factory/02_architecture.md",
        ".factory/03_tasks.md",
    ):
        fpath = ws / rel_path
        if fpath.exists() and fpath.is_file():
            sections.append(f"--- {rel_path} ---\n{fpath.read_text(encoding='utf-8', errors='replace')}")

    for pattern in ("*.py", "*.html"):
        for fpath in sorted(ws.rglob(pattern)):
            if not fpath.is_file() or ".git" in fpath.parts or "__pycache__" in fpath.parts:
                continue
            rel = fpath.relative_to(ws).as_posix()
            sections.append(f"--- {rel} ---\n{fpath.read_text(encoding='utf-8', errors='replace')}")

    return "\n\n".join(sections)


def _build_stage_prompt(
    stage_key: str,
    user_request: str,
    previous_summaries: Dict[str, str],
    iterate: bool = False,
) -> str:
    if stage_key == "analyst":
        return (
            f"User Project Request:\n{user_request}\n\n"
            "Produce `.factory/01_requirements.md` with explicit FR-* requirement IDs "
            "and update the SDLC checklist via `todo_write`."
        )
    if stage_key == "architect":
        return (
            f"Original Project Request:\n{user_request}\n\n"
            f"Product Analyst Summary:\n{previous_summaries.get('analyst', '')}\n\n"
            "Read `.factory/01_requirements.md` then:\n"
            "1. Write `.factory/02_architecture.md` with exact module filenames, "
            "function/class signatures, and error-handling rules.\n"
            "2. Write `.factory/03_tasks.md` with a numbered implementation task checklist "
            "where each task references the FR-* IDs it implements."
        )
    if stage_key == "developer":
        if iterate:
            context = _collect_iterate_context()
            return (
                f"Follow-up Modification Request:\n{user_request}\n\n"
                "You are modifying/extending an existing project inside `workspace/`.\n"
                "Review the existing specs and current project files below, then use `edit_file` / `write_file` "
                "to apply the requested changes cleanly and update `test_*.py` (`unittest`). "
                "If an existing test contradicts the new request, update it; also add tests for new behavior.\n\n"
                f"Existing Specs & Workspace Files:\n{context}"
            )
        tasks_md = _read_workspace_text(".factory/03_tasks.md")
        return (
            f"Original Project Request:\n{user_request}\n\n"
            "Read `.factory/01_requirements.md`, `.factory/02_architecture.md`, and `.factory/03_tasks.md`, "
            "then implement ALL tasks from `.factory/03_tasks.md` in order.\n\n"
            f"Task Checklist:\n{tasks_md or '(read from .factory/03_tasks.md)'}"
        )
    if stage_key == "qa_debugger":
        label = "Follow-up Modification Request" if iterate else "Original Project Request"
        tasks_md = _read_workspace_text(".factory/03_tasks.md")
        return (
            f"{label}:\n{user_request}\n\n"
            "Read `.factory/01_requirements.md`, `.factory/02_architecture.md`, `.factory/03_tasks.md`, "
            "and all generated source & test files. "
            "The orchestrator runs `python -m unittest discover -v` deterministically (and re-runs it "
            "automatically after `.py` edits). You cannot modify or create `test_*.py` files; fix bugs "
            "in non-test production source files or write `.factory/04_qa_report.md` for the Developer repair pass.\n\n"
            f"Task Checklist (for traceability):\n{tasks_md or '(read from .factory/03_tasks.md)'}"
        )
    if stage_key == "writer":
        label = "Follow-up Modification Request" if iterate else "Original Project Request"
        req_md = _read_workspace_text(".factory/01_requirements.md")
        arch_md = _read_workspace_text(".factory/02_architecture.md")
        tasks_md = _read_workspace_text(".factory/03_tasks.md")
        gen_files = _list_generated_files()
        files_listing = "\n".join(f"- {f}" for f in gen_files) if gen_files else "(none)"
        return (
            f"{label}:\n{user_request}\n\n"
            f"QA Verification Summary:\n{previous_summaries.get('qa_debugger', '')}\n\n"
            f"Generated Workspace Files:\n{files_listing}\n\n"
            f"--- .factory/01_requirements.md ---\n{req_md or '(missing)'}\n\n"
            f"--- .factory/02_architecture.md ---\n{arch_md or '(missing)'}\n\n"
            f"--- .factory/03_tasks.md ---\n{tasks_md or '(missing)'}\n\n"
            "Write/update a clear, accurate `README.md` at workspace root (`file_path='README.md'`) "
            "immediately using `write_file`."
        )
    if stage_key == "reviewer":
        label = "Follow-up Modification Request" if iterate else "Original Project Request"
        gen_files = _list_generated_files()
        files_listing = "\n".join(f"- {f}" for f in gen_files) if gen_files else "(none)"
        trace_md = _read_workspace_text(".factory/05_traceability.md")
        return (
            f"{label}:\n{user_request}\n\n"
            f"Workspace Files:\n{files_listing}\n\n"
            f"--- .factory/05_traceability.md ---\n{trace_md or '(not generated)'}\n\n"
            "Inspect the requirements, source files, and tests using `list_files`, `read_file`, and `grep_search`. "
            "Write your prioritized findings ONLY to `.factory/06_review.md` (`file_path='.factory/06_review.md'`) "
            "with sections `## Blocking Findings`, `## Non-Blocking Suggestions`, and `## Verdict` (`APPROVE` or `CHANGES_REQUESTED`)."
        )
    raise ValueError(f"Unknown stage: {stage_key}")


def _write_qa_report(failure_output: str) -> None:
    """Persist a QA failure report to .factory/04_qa_report.md."""
    ws = tools.WORKSPACE_DIR
    factory_dir = ws / ".factory"
    factory_dir.mkdir(parents=True, exist_ok=True)
    report_path = factory_dir / "04_qa_report.md"
    content = (
        "# QA Failure Report\n\n"
        "The following `unittest` failures were recorded after Stage 4 QA ran.\n"
        "The Senior Developer should read this file and apply targeted bug-fixes.\n\n"
        "## Failure Output\n\n"
        f"```\n{failure_output}\n```\n"
    )
    report_path.write_text(content, encoding="utf-8")


def _has_blocking_review_findings(review_text: str) -> bool:
    """Return True if .factory/06_review.md reports blocking findings or requests changes."""
    cleaned = (review_text or "").strip()
    if not cleaned:
        return False
    if re.search(r"^\s*[-*]?\s*(?:\[BLOCKING\]|BLOCKING\s*:|Severity\s*:\s*Blocking)\b", cleaned, re.IGNORECASE | re.MULTILINE):
        return True
    if re.search(r"\bCHANGES_REQUESTED\b", cleaned):
        return True
    section_match = re.search(
        r"^##\s+Blocking Findings\b(.*?)(?:^##\s+|\Z)",
        cleaned,
        re.IGNORECASE | re.MULTILINE | re.DOTALL,
    )
    if section_match:
        body = section_match.group(1).strip()
        stripped = re.sub(r"^[-*]\s*", "", body).strip().rstrip(".").lower()
        if stripped and stripped not in {"none", "n/a", "(none)", "no blocking findings"}:
            return True
    return False


def _extract_test_trace_corpus(test_files: List[Path]) -> tuple[List[str], List[str]]:
    """Return (test_names, docstrings_and_comments) extracted from workspace test_*.py files."""
    test_names: List[str] = []
    docs_and_comments: List[str] = []
    for fpath in test_files:
        try:
            text = fpath.read_text(encoding="utf-8", errors="replace")
        except Exception:
            continue
        try:
            tree = ast.parse(text, filename=str(fpath))
            mod_doc = ast.get_docstring(tree)
            if mod_doc:
                docs_and_comments.append(mod_doc)
            for node in ast.walk(tree):
                if isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
                    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                        test_names.append(node.name)
                    doc = ast.get_docstring(node)
                    if doc:
                        docs_and_comments.append(doc)
        except SyntaxError:
            pass
        try:
            for tok in tokenize.generate_tokens(io.StringIO(text).readline):
                if tok.type == tokenize.COMMENT:
                    docs_and_comments.append(tok.string)
        except (tokenize.TokenError, IndentationError):
            pass
    return test_names, docs_and_comments


def check_requirement_traceability() -> Dict[str, Any]:
    """Verify FR-* IDs across .factory/01_requirements.md, .factory/03_tasks.md, and test_*.py.

    Writes `.factory/05_traceability.md` with a coverage matrix and returns gap metadata.
    """
    ws = tools.WORKSPACE_DIR
    req_text = _read_workspace_text(".factory/01_requirements.md")
    tasks_text = _read_workspace_text(".factory/03_tasks.md")
    test_files = _iter_workspace_test_files()

    raw_ids = re.findall(r"\bFR-\d+[A-Za-z0-9_-]*\b", req_text)
    fr_ids = list(dict.fromkeys(raw_ids))

    test_names, docs_and_comments = _extract_test_trace_corpus(test_files)
    joined_docs = "\n".join(docs_and_comments)

    rows: List[str] = []
    missing_in_tasks: List[str] = []
    missing_in_tests: List[str] = []

    for fr_id in fr_ids:
        id_pat = re.compile(rf"\b{re.escape(fr_id)}\b")
        in_tasks = bool(id_pat.search(tasks_text))
        alt_name_pat = re.compile(rf"(?:^|_){re.escape(fr_id.replace('-', '_'))}(?:_|$)", re.IGNORECASE)
        in_tests = bool(id_pat.search(joined_docs)) or any(
            alt_name_pat.search(name) for name in test_names
        )
        if not in_tasks:
            missing_in_tasks.append(fr_id)
        if not in_tests:
            missing_in_tests.append(fr_id)
        status = "COVERED" if (in_tasks and in_tests) else "GAP"
        rows.append(
            f"| {fr_id} | {'Yes' if in_tasks else 'No'} | {'Yes' if in_tests else 'No'} | {status} |"
        )

    covered_count = sum(
        1 for fr_id in fr_ids if fr_id not in missing_in_tasks and fr_id not in missing_in_tests
    )

    lines = [
        "# Requirement Traceability Matrix",
        "",
        "| FR ID | In `.factory/03_tasks.md` | In `test_*.py` | Status |",
        "| :--- | :---: | :---: | :---: |",
    ]
    if rows:
        lines.extend(rows)
        lines.extend([
            "",
            f"**Summary:** {covered_count}/{len(fr_ids)} requirements fully traced across tasks and tests.",
        ])
    else:
        lines.extend([
            "| (none) | — | — | NO_FR_IDS |",
            "",
            "**Summary:** No `FR-*` identifiers found in `.factory/01_requirements.md`.",
        ])

    warning_parts: List[str] = []
    if missing_in_tasks:
        warning_parts.append(f"missing in tasks: {', '.join(missing_in_tasks)}")
    if missing_in_tests:
        warning_parts.append(f"missing in tests: {', '.join(missing_in_tests)}")

    warning = ""
    if warning_parts:
        warning = f"[TRACEABILITY] Coverage gaps detected ({'; '.join(warning_parts)})."
        lines.extend(["", "## Warnings", f"- {warning}"])

    factory_dir = ws / ".factory"
    factory_dir.mkdir(parents=True, exist_ok=True)
    (factory_dir / "05_traceability.md").write_text("\n".join(lines) + "\n", encoding="utf-8")

    return {
        "fr_ids": fr_ids,
        "covered_count": covered_count,
        "missing_in_tasks": missing_in_tasks,
        "missing_in_tests": missing_in_tests,
        "warning": warning,
    }


def _emit_traceability_report(
    stage_key: str,
    role: str,
    res: AgentRunResult,
    emit: Callable[[Dict[str, Any]], None],
) -> None:
    """Run deterministic traceability check and emit a warning event on gaps."""
    trace = check_requirement_traceability()
    if ".factory/05_traceability.md" not in res.artifacts_touched:
        res.artifacts_touched.append(".factory/05_traceability.md")
    if trace["warning"]:
        emit({
            "type": "tool_result",
            "stage_key": stage_key,
            "role": role,
            "tool": trace["warning"],
            "output": trace["warning"],
            "detail": trace["warning"],
        })
        res.summary = f"{res.summary}\n{trace['warning']}" if res.summary else trace["warning"]


def run_software_factory(
    user_request: str,
    on_event: Optional[Callable[[Dict[str, Any]], None]] = None,
    confirm_fn: Optional[Callable[[str], bool]] = None,
    auto_approve_tests: bool = False,
    iterate: bool = False,
    pause_after_spec: bool = False,
    spec_approval_fn: Optional[Callable[[], bool]] = None,
    cancel_event: Optional[threading.Event] = None,
) -> FactoryPipelineResult:
    """Execute the 5-stage multi-agent SDLC pipeline inside workspace/.

    Args:
        user_request:       Natural-language description of the project to build.
        on_event:           SSE event callback (dict payload).
        confirm_fn:         HITL gate for shell commands; None = auto-approve.
        auto_approve_tests: Convenience shorthand that sets confirm_fn to auto-approve.
        iterate:            If True and existing specs exist, skip Stages 1-2 and reuse them.
        pause_after_spec:   If True (and not iterating), pause after Stage 2 and wait for
                            spec_approval_fn() to return True before Stage 3 begins.
        spec_approval_fn:   Callable that blocks until the user approves or cancels the spec.
                            Return True = approved, False = cancelled.
        cancel_event:       Optional threading.Event checked cooperatively across stages/steps/tools.
    """
    agents = create_sdlc_agents()
    pipeline_start = time.time()
    stage_results: List[AgentRunResult] = []
    summaries: Dict[str, str] = {}
    is_iterate = iterate and (tools.WORKSPACE_DIR / ".factory" / "01_requirements.md").exists()

    def emit(payload: Dict[str, Any]) -> None:
        if on_event:
            on_event(payload)

    def _is_cancelled() -> bool:
        return cancel_event is not None and cancel_event.is_set()

    def _finish_cancelled(stage_title: Optional[str] = None) -> FactoryPipelineResult:
        total_steps = sum(r.steps_used for r in stage_results)
        total_tokens = sum(r.total_tokens for r in stage_results)
        elapsed = round(time.time() - pipeline_start, 2)
        emit({"type": "pipeline_cancelled", "stage": stage_title})
        return FactoryPipelineResult(
            project_prompt=user_request,
            success=False,
            stages=stage_results,
            total_steps=total_steps,
            total_tokens=total_tokens,
            total_elapsed_sec=elapsed,
            failed_stage=stage_title or "Cancelled",
        )

    if auto_approve_tests and confirm_fn is None:
        def confirm_fn(_cmd: str) -> bool:
            return True

    emit({
        "type": "pipeline_start",
        "request": user_request,
        "total_stages": len(STAGE_ORDER),
        "iterate": is_iterate,
    })

    for idx, (stage_key, stage_title) in enumerate(STAGE_ORDER, start=1):
        if _is_cancelled():
            return _finish_cancelled(stage_title)

        emit({
            "type": "stage_start",
            "stage_index": idx,
            "stage_key": stage_key,
            "stage_title": stage_title,
        })

        agent = agents[stage_key]

        # ── Iterate mode: skip analyst + architect if specs exist ──────────
        if is_iterate and stage_key in ("analyst", "architect"):
            spec_path = ".factory/01_requirements.md" if stage_key == "analyst" else ".factory/02_architecture.md"
            spec_file = tools.WORKSPACE_DIR / spec_path
            if spec_file.exists():
                summaries[stage_key] = spec_file.read_text(encoding="utf-8", errors="replace")
            res = AgentRunResult(
                role=agent.role,
                success=True,
                summary="Reused Existing Spec",
                steps_used=0,
                total_tokens=0,
                elapsed_sec=0.0,
            )
            stage_results.append(res)
            emit({
                "type": "stage_end",
                "stage_index": idx,
                "stage_key": stage_key,
                "stage_title": stage_title,
                "success": True,
                "skipped": True,
                "steps_used": 0,
                "total_tokens": 0,
                "elapsed_sec": 0.0,
                "artifacts_touched": [],
                "summary": res.summary,
            })
            continue

        stage_prompt = _build_stage_prompt(stage_key, user_request, summaries, iterate=is_iterate)

        # ── QA stage: deterministic pre-flight + anti-cheat snapshot ──────
        stage_start_commit: Optional[str] = None
        qa_pre_ast_hashes: Dict[str, str] = {}
        qa_pre_tests = 0
        qa_pre_asserts = 0
        qa_command_denied = False
        if stage_key == "qa_debugger":
            stage_t0 = time.perf_counter()
            tools.checkpoint_workspace("stage_start: qa_debugger")
            stage_start_commit = tools.get_head_commit()
            qa_pre_ast_hashes = _snapshot_test_ast_hashes()
            qa_pre_tests, qa_pre_asserts = _count_tests_and_assertions()
        elif stage_key == "reviewer":
            stage_t0 = time.perf_counter()
            tools.checkpoint_workspace("stage_start: reviewer")
            stage_start_commit = tools.get_head_commit()
            qa_pre_ast_hashes = _snapshot_test_ast_hashes()
            qa_pre_tests, qa_pre_asserts = _count_tests_and_assertions()

        if stage_key == "qa_debugger":

            test_files = list(tools.WORKSPACE_DIR.glob("test_*.py"))
            workspace_files = _list_generated_files()
            files_listing = "\n".join(f"- {f}" for f in workspace_files) or "(none)"
            code_snapshot = "\n\n".join(
                f"--- {f.name} ---\n{f.read_text(encoding='utf-8', errors='replace')}"
                for f in sorted(tools.WORKSPACE_DIR.glob("*.py"))
            )

            if test_files:
                if _is_cancelled():
                    return _finish_cancelled(stage_title)
                if confirm_fn is None or confirm_fn("python -m unittest discover -v"):
                    if _is_cancelled():
                        return _finish_cancelled(stage_title)
                    emit({"type": "tool_call", "stage_key": stage_key, "role": agent.role,
                          "tool": "run_command", "args": {"command": "python -m unittest discover -v"}})
                    tools.set_current_cancel_event(cancel_event)
                    try:
                        test_out = tools.run_command("python -m unittest discover -v", auto_approve=True)
                    finally:
                        tools.set_current_cancel_event(None)
                    if _is_cancelled():
                        return _finish_cancelled(stage_title)
                    emit({"type": "tool_result", "stage_key": stage_key, "role": agent.role,
                          "tool": "run_command", "result": test_out})

                    if _unittest_passed(test_out):
                        stage_elapsed = round(time.perf_counter() - stage_t0, 2)
                        res = AgentRunResult(
                            role=agent.role,
                            success=True,
                            summary=f"All unit tests passed on first execution.\n{test_out}",
                            steps_used=1,
                            total_tokens=0,
                            elapsed_sec=stage_elapsed,
                        )
                        _emit_traceability_report(stage_key, agent.role, res, emit)
                        stage_results.append(res)
                        summaries[stage_key] = res.summary
                        emit({
                            "type": "stage_end",
                            "stage_index": idx,
                            "stage_key": stage_key,
                            "stage_title": stage_title,
                            "role": agent.role,
                            "success": True,
                            "steps_used": 1,
                            "total_tokens": 0,
                            "elapsed_sec": stage_elapsed,
                            "summary": res.summary,
                            "error": None,
                        })
                        continue

                    stage_prompt += (
                        f"\n\nInitial test run output:\n{test_out}"
                        f"\n\nCurrent workspace files:\n{files_listing}"
                        f"\n\nCurrent workspace Python files:\n{code_snapshot}"
                        "\n\nFix bugs directly in the non-test production source files with edit_file/write_file "
                        "(tests re-run automatically), or write `.factory/04_qa_report.md` "
                        "with the failure diagnosis for the Developer repair pass."
                    )
                else:
                    qa_command_denied = True
            elif not test_files:
                stage_prompt += (
                    "\n\nNo `test_*.py` file was found at workspace root."
                    f"\n\nCurrent workspace files:\n{files_listing}"
                    f"\n\nCurrent workspace Python files:\n{code_snapshot}"
                    "\n\nWrite `.factory/04_qa_report.md` reporting the missing `test_*.py` suite "
                    "so the Developer repair pass can create it."
                )

        # ── Writer stage: LLM with deterministic fallback ─────────────────
        if stage_key == "writer":
            writer_t0 = time.perf_counter()
            try:
                res = agent.run(
                    task_prompt=stage_prompt,
                    on_event=on_event,
                    confirm_fn=confirm_fn,
                    cancel_event=cancel_event,
                )
            except Exception as exc:
                res = AgentRunResult(
                    role=agent.role,
                    success=False,
                    summary=f"{agent.role} failed: {exc}",
                    error=str(exc),
                )
            if _is_cancelled() or res.error == "cancelled":
                return _finish_cancelled(stage_title)
            if not res.success:
                readme_text = _build_fallback_readme(user_request, summaries.get("qa_debugger", ""))
                write_res = tools.write_file("README.md", readme_text)
                emit({
                    "type": "tool_result",
                    "stage_key": stage_key,
                    "role": agent.role,
                    "tool": "write_file",
                    "output": write_res,
                })
                res = AgentRunResult(
                    role=agent.role,
                    success=True,
                    summary="DEGRADED (offline fallback): Generated README.md using deterministic template because LLM inference was unavailable.",
                    steps_used=res.steps_used or 1,
                    total_tokens=res.total_tokens,
                    elapsed_sec=round(time.perf_counter() - writer_t0, 2),
                    artifacts_touched=["README.md"],
                )
        elif qa_command_denied:
            if _is_cancelled():
                return _finish_cancelled(stage_title)
            res = AgentRunResult(
                role=agent.role,
                success=False,
                summary="QA test execution cancelled or timed out.",
                elapsed_sec=round(time.perf_counter() - stage_t0, 2),
                error="command_approval_cancelled",
            )
        else:
            allow_test_edits = stage_key == "developer" and is_iterate
            pre_iter_tests, pre_iter_asserts = (
                _count_tests_and_assertions() if allow_test_edits else (0, 0)
            )
            if allow_test_edits:
                tools.set_allow_existing_test_edits(True)
            try:
                res = agent.run(
                    task_prompt=stage_prompt,
                    on_event=on_event,
                    confirm_fn=confirm_fn,
                    cancel_event=cancel_event,
                )
            finally:
                if allow_test_edits:
                    tools.set_allow_existing_test_edits(False)

        if _is_cancelled() or res.error == "cancelled":
            return _finish_cancelled(stage_title)

        if stage_key == "developer" and is_iterate:
            post_iter_tests, post_iter_asserts = _count_tests_and_assertions()
            removed_tests = max(0, pre_iter_tests - post_iter_tests)
            removed_asserts = max(0, pre_iter_asserts - post_iter_asserts)
            if removed_tests > 0 or removed_asserts > 0:
                warn_msg = (
                    f"[ITERATE] Developer removed {removed_tests} tests / "
                    f"{removed_asserts} assertions"
                )
                note = (
                    f"{warn_msg} "
                    f"(tests: {pre_iter_tests} -> {post_iter_tests}, "
                    f"assertions: {pre_iter_asserts} -> {post_iter_asserts})"
                )
                emit({
                    "type": "tool_result",
                    "stage_key": stage_key,
                    "role": agent.role,
                    "tool": warn_msg,
                    "output": note,
                    "detail": warn_msg,
                    "tests_removed": removed_tests,
                    "assertions_removed": removed_asserts,
                })
                res.summary = f"{res.summary}\n{note}" if res.summary else note

        # ── QA post-processing: anti-cheat + bounded Dev feedback loop ────
        if stage_key == "qa_debugger" and not qa_command_denied:
            # Anti-cheating guardrail: verify QA did not delete, rename, or weaken pre-existing tests
            cheat_msg = _check_anti_cheat_and_rollback(
                qa_pre_ast_hashes,
                qa_pre_tests,
                qa_pre_asserts,
                stage_start_commit,
                context_label="QA stage",
            )
            if cheat_msg:
                emit({"type": "anti_cheat_violation", "stage_key": stage_key, "detail": cheat_msg})
                res = AgentRunResult(
                    role=agent.role,
                    success=False,
                    summary=cheat_msg,
                    steps_used=res.steps_used,
                    total_tokens=res.total_tokens,
                    elapsed_sec=round(time.perf_counter() - stage_t0, 2),
                    error="anti_cheat_violation",
                )

            elif not res.success:
                if _is_cancelled():
                    return _finish_cancelled(stage_title)
                # QA failed legitimately (not anti-cheat) → try one bounded Developer repair pass
                emit({"type": "tool_call", "stage_key": stage_key, "role": agent.role,
                      "tool": "run_command", "args": {"command": "python -m unittest discover -v"}})
                tools.set_current_cancel_event(cancel_event)
                try:
                    verify_out = tools.run_command("python -m unittest discover -v", auto_approve=True)
                finally:
                    tools.set_current_cancel_event(None)
                if _is_cancelled():
                    return _finish_cancelled(stage_title)
                emit({"type": "tool_result", "stage_key": stage_key, "role": agent.role,
                      "tool": "run_command", "result": verify_out})

                if _unittest_passed(verify_out):
                    res.success = True
                    res.error = None
                    res.summary = f"Unit tests verified passing after QA edits.\n{verify_out}"
                else:
                    # Write failure report and invoke a bounded Developer repair pass
                    _write_qa_report(verify_out)
                    emit({"type": "qa_feedback_loop_start",
                          "stage_key": stage_key,
                          "detail": "QA tests still failing — invoking bounded Developer repair pass."})

                    tasks_md = _read_workspace_text(".factory/03_tasks.md")
                    qa_report = _read_workspace_text(".factory/04_qa_report.md")
                    dev_repair_prompt = (
                        f"Original Project Request:\n{user_request}\n\n"
                        "URGENT — QA has detected test failures. Read `.factory/04_qa_report.md` for the "
                        "exact failure tracebacks and apply the minimum targeted fixes to the production source "
                        "code (do NOT modify `test_*.py` files) to make all tests pass.\n\n"
                        f"--- .factory/04_qa_report.md ---\n{qa_report}\n\n"
                        f"--- .factory/03_tasks.md ---\n{tasks_md or '(read from workspace)'}"
                    )
                    dev_repair_agent = SpecializedAgent(
                        role="Senior Developer",
                        allowed_tools=["read_file", "write_file", "edit_file", "list_files"],
                        max_steps=6,
                        system_prompt=agents["developer"].system_prompt,
                    )
                    repair_res = dev_repair_agent.run(
                        task_prompt=dev_repair_prompt,
                        on_event=on_event,
                        confirm_fn=confirm_fn,
                        cancel_event=cancel_event,
                    )
                    if _is_cancelled() or repair_res.error == "cancelled":
                        return _finish_cancelled(stage_title)
                    emit({"type": "qa_feedback_loop_end",
                          "stage_key": stage_key,
                          "developer_success": repair_res.success,
                          "developer_summary": repair_res.summary})

                    repair_cheat_msg = _check_anti_cheat_and_rollback(
                        qa_pre_ast_hashes,
                        qa_pre_tests,
                        qa_pre_asserts,
                        stage_start_commit,
                        context_label="QA/Developer repair pass",
                    )
                    if repair_cheat_msg:
                        emit({"type": "anti_cheat_violation", "stage_key": stage_key, "detail": repair_cheat_msg})
                        res = AgentRunResult(
                            role=agent.role,
                            success=False,
                            summary=repair_cheat_msg,
                            steps_used=res.steps_used + repair_res.steps_used,
                            total_tokens=res.total_tokens + repair_res.total_tokens,
                            elapsed_sec=round(time.perf_counter() - stage_t0, 2),
                            error="anti_cheat_violation",
                        )
                    else:
                        # Final verification after repair
                        emit({"type": "tool_call", "stage_key": stage_key, "role": agent.role,
                              "tool": "run_command", "args": {"command": "python -m unittest discover -v"}})
                        tools.set_current_cancel_event(cancel_event)
                        try:
                            final_out = tools.run_command("python -m unittest discover -v", auto_approve=True)
                        finally:
                            tools.set_current_cancel_event(None)
                        if _is_cancelled():
                            return _finish_cancelled(stage_title)
                        emit({"type": "tool_result", "stage_key": stage_key, "role": agent.role,
                              "tool": "run_command", "result": final_out})

                        if _unittest_passed(final_out):
                            res.success = True
                            res.error = None
                            res.summary = (
                                f"Unit tests passed after Developer repair pass.\n{final_out}"
                            )
                            res.steps_used += repair_res.steps_used
                            res.total_tokens += repair_res.total_tokens
                            res.artifacts_touched = sorted(set(
                                res.artifacts_touched + repair_res.artifacts_touched
                            ))
                        else:
                            res.error = "qa_tests_still_failing_after_repair"
                            res.summary = (
                                f"Tests still failing after bounded Developer repair pass.\n{final_out}"
                            )

            res.elapsed_sec = round(time.perf_counter() - stage_t0, 2)
            if res.success:
                _emit_traceability_report(stage_key, agent.role, res, emit)

        # ── Code Reviewer post-processing: blocking findings -> fix + retest ─
        if stage_key == "reviewer":
            review_file = tools.WORKSPACE_DIR / ".factory" / "06_review.md"
            if not review_file.exists():
                review_file.parent.mkdir(parents=True, exist_ok=True)
                review_file.write_text(
                    f"# Code Review Report\n\n## Blocking Findings\nNone.\n\n## Summary\n{res.summary}\n\n## Verdict\nAPPROVE\n",
                    encoding="utf-8",
                )
                if ".factory/06_review.md" not in res.artifacts_touched:
                    res.artifacts_touched.append(".factory/06_review.md")
            review_text = _read_workspace_text(".factory/06_review.md")
            if _has_blocking_review_findings(review_text):
                if _is_cancelled():
                    return _finish_cancelled(stage_title)
                emit({
                    "type": "code_review_fix_start",
                    "stage_key": stage_key,
                    "detail": "Blocking review finding detected — invoking bounded Developer fix pass.",
                })
                dev_fix_prompt = (
                    f"Original Project Request:\n{user_request}\n\n"
                    "URGENT — Code Review reported blocking findings in `.factory/06_review.md`. "
                    "Address every blocking finding in the non-test production source files "
                    "(do NOT modify `test_*.py` files).\n\n"
                    f"--- .factory/06_review.md ---\n{review_text}"
                )
                dev_fix_agent = SpecializedAgent(
                    role="Senior Developer",
                    allowed_tools=["read_file", "write_file", "edit_file", "list_files"],
                    max_steps=6,
                    system_prompt=agents["developer"].system_prompt,
                )
                fix_res = dev_fix_agent.run(
                    task_prompt=dev_fix_prompt,
                    on_event=on_event,
                    confirm_fn=confirm_fn,
                    cancel_event=cancel_event,
                )
                if _is_cancelled() or fix_res.error == "cancelled":
                    return _finish_cancelled(stage_title)
                emit({
                    "type": "code_review_fix_end",
                    "stage_key": stage_key,
                    "developer_success": fix_res.success,
                    "developer_summary": fix_res.summary,
                })

                review_cheat_msg = _check_anti_cheat_and_rollback(
                    qa_pre_ast_hashes,
                    qa_pre_tests,
                    qa_pre_asserts,
                    stage_start_commit,
                    context_label="Code review fix pass",
                )
                if review_cheat_msg:
                    emit({"type": "anti_cheat_violation", "stage_key": stage_key, "detail": review_cheat_msg})
                    res = AgentRunResult(
                        role=agent.role,
                        success=False,
                        summary=review_cheat_msg,
                        steps_used=res.steps_used + fix_res.steps_used,
                        total_tokens=res.total_tokens + fix_res.total_tokens,
                        elapsed_sec=round(time.perf_counter() - stage_t0, 2),
                        error="anti_cheat_violation",
                    )
                else:
                    emit({
                        "type": "tool_call",
                        "stage_key": stage_key,
                        "role": agent.role,
                        "tool": "run_command",
                        "args": {"command": "python -m unittest discover -v"},
                    })
                    tools.set_current_cancel_event(cancel_event)
                    try:
                        review_test_out = tools.run_command("python -m unittest discover -v", auto_approve=True)
                    finally:
                        tools.set_current_cancel_event(None)
                    if _is_cancelled():
                        return _finish_cancelled(stage_title)
                    emit({
                        "type": "tool_result",
                        "stage_key": stage_key,
                        "role": agent.role,
                        "tool": "run_command",
                        "result": review_test_out,
                    })
                    res.steps_used += fix_res.steps_used
                    res.total_tokens += fix_res.total_tokens
                    res.artifacts_touched = sorted(set(res.artifacts_touched + fix_res.artifacts_touched))
                    if _unittest_passed(review_test_out):
                        res.success = True
                        res.error = None
                        res.summary = (
                            f"Blocking review findings fixed and unit tests re-verified.\n{review_test_out}"
                        )
                    else:
                        res.success = False
                        res.error = "review_fix_tests_failed"
                        res.summary = (
                            f"Unit tests failed after Code Reviewer fix pass.\n{review_test_out}"
                        )
            res.elapsed_sec = round(time.perf_counter() - stage_t0, 2)

        # ── Spec approval gate: pause after Stage 2 if requested ──────────
        if stage_key == "architect" and pause_after_spec and not is_iterate and res.success:
            req_md = _read_workspace_text(".factory/01_requirements.md")
            arch_md = _read_workspace_text(".factory/02_architecture.md")
            tasks_md = _read_workspace_text(".factory/03_tasks.md")
            emit({
                "type": "spec_approval_required",
                "stage_key": stage_key,
                "artifacts": {
                    ".factory/01_requirements.md": req_md,
                    ".factory/02_architecture.md": arch_md,
                    ".factory/03_tasks.md": tasks_md,
                },
            })
            # Block until approval or cancellation
            if spec_approval_fn is not None:
                approved = spec_approval_fn()
            else:
                approved = True  # no gate provided → auto-approve

            if not approved:
                if _is_cancelled():
                    return _finish_cancelled(stage_title)
                # User cancelled the spec — stop the pipeline cleanly
                cancel_res = AgentRunResult(
                    role=agent.role,
                    success=False,
                    summary="Pipeline cancelled by user during spec review.",
                    steps_used=res.steps_used,
                    total_tokens=res.total_tokens,
                    elapsed_sec=res.elapsed_sec,
                    error="spec_review_cancelled",
                )
                # Replace the architect result with the cancellation result
                stage_results.append(cancel_res)
                summaries[stage_key] = cancel_res.summary
                emit({
                    "type": "stage_end",
                    "stage_index": idx,
                    "stage_key": stage_key,
                    "stage_title": stage_title,
                    "success": False,
                    "skipped": False,
                    "steps_used": cancel_res.steps_used,
                    "total_tokens": cancel_res.total_tokens,
                    "elapsed_sec": cancel_res.elapsed_sec,
                    "artifacts_touched": res.artifacts_touched,
                    "summary": cancel_res.summary,
                })
                total_steps = sum(r.steps_used for r in stage_results)
                total_tokens = sum(r.total_tokens for r in stage_results)
                elapsed = round(time.time() - pipeline_start, 2)
                emit({"type": "pipeline_error", "failed_stage": stage_title,
                      "error": cancel_res.error})
                return FactoryPipelineResult(
                    project_prompt=user_request,
                    success=False,
                    stages=stage_results,
                    total_steps=total_steps,
                    total_tokens=total_tokens,
                    total_elapsed_sec=elapsed,
                    failed_stage=stage_title,
                )
            # Approved — emit a confirmation event and continue
            emit({"type": "spec_approved", "stage_key": stage_key})

        stage_results.append(res)
        summaries[stage_key] = res.summary

        emit({
            "type": "stage_end",
            "stage_index": idx,
            "stage_key": stage_key,
            "stage_title": stage_title,
            "success": res.success,
            "steps_used": res.steps_used,
            "total_tokens": res.total_tokens,
            "elapsed_sec": res.elapsed_sec,
            "artifacts_touched": res.artifacts_touched,
            "summary": res.summary,
        })

        if not res.success:
            total_steps = sum(r.steps_used for r in stage_results)
            total_tokens = sum(r.total_tokens for r in stage_results)
            elapsed = round(time.time() - pipeline_start, 2)
            emit({"type": "pipeline_error", "failed_stage": stage_title,
                  "error": res.error or res.summary})
            return FactoryPipelineResult(
                project_prompt=user_request,
                success=False,
                stages=stage_results,
                total_steps=total_steps,
                total_tokens=total_tokens,
                total_elapsed_sec=elapsed,
                failed_stage=stage_title,
            )

    total_steps = sum(r.steps_used for r in stage_results)
    total_tokens = sum(r.total_tokens for r in stage_results)
    elapsed = round(time.time() - pipeline_start, 2)

    emit({
        "type": "pipeline_done",
        "success": True,
        "total_steps": total_steps,
        "total_tokens": total_tokens,
        "total_elapsed_sec": elapsed,
    })

    return FactoryPipelineResult(
        project_prompt=user_request,
        success=True,
        stages=stage_results,
        total_steps=total_steps,
        total_tokens=total_tokens,
        total_elapsed_sec=elapsed,
    )


def run_quick_fix(
    error_output: str,
    target_file: str = "",
    on_event: Optional[Callable[[Dict[str, Any]], None]] = None,
) -> Dict[str, Any]:
    """Run a bounded QA/Developer repair pass on failing workspace code with anti-cheat guardrails."""
    def emit(payload: Dict[str, Any]) -> None:
        if on_event:
            on_event(payload)

    cleaned_error = (error_output or "").strip()
    if not cleaned_error:
        return {
            "status": "error",
            "success": False,
            "summary": "Error output cannot be empty.",
            "verification": "",
            "artifacts_touched": [],
        }

    agents = create_sdlc_agents()
    tools.checkpoint_workspace("stage_start: quick_fix")
    stage_start_commit = tools.get_head_commit()
    pre_ast_hashes = _snapshot_test_ast_hashes()
    pre_tests, pre_asserts = _count_tests_and_assertions()
    _write_qa_report(cleaned_error)

    context = _collect_iterate_context()
    target_hint = f"\nActive / Target File: `{target_file.strip()}`\n" if target_file and target_file.strip() else ""
    fix_prompt = (
        "URGENT — Unit tests or execution failed in `workspace/`.\n"
        f"{target_hint}\n"
        "Diagnose the failure traceback below and inspect the workspace files. "
        "Apply the minimum targeted bug fix using `edit_file` or `write_file` "
        "(do NOT delete or weaken existing `test_*.py` tests or assertions), "
        "then verify with `python -m unittest discover -v`.\n\n"
        f"--- Failure Output ---\n{cleaned_error}\n\n"
        f"--- Current Workspace Context ---\n{context or '(empty)'}"
    )

    repair_agent = SpecializedAgent(
        role="QA & Debugger",
        allowed_tools=agents["qa_debugger"].allowed_tools,
        max_steps=8,
        system_prompt=agents["qa_debugger"].system_prompt,
    )

    emit({"type": "quick_fix_start", "target_file": target_file})
    res = repair_agent.run(
        task_prompt=fix_prompt,
        on_event=on_event,
        confirm_fn=lambda _cmd: True,
    )

    cheat_msg = _check_anti_cheat_and_rollback(
        pre_ast_hashes,
        pre_tests,
        pre_asserts,
        stage_start_commit,
        context_label="Quick fix",
    )
    if cheat_msg:
        emit({"type": "anti_cheat_violation", "detail": cheat_msg})
        return {
            "status": "blocked",
            "success": False,
            "summary": cheat_msg,
            "verification": "",
            "artifacts_touched": [],
        }

    verify_out = tools.run_command("python -m unittest discover -v", auto_approve=True)
    tests_passed = _unittest_passed(verify_out)
    emit({"type": "quick_fix_end", "success": res.success, "tests_passed": tests_passed})

    status = "fixed" if (res.success and tests_passed) else ("applied" if res.success else "failed")
    return {
        "status": status,
        "success": bool(res.success and tests_passed),
        "summary": res.summary,
        "verification": verify_out,
        "artifacts_touched": res.artifacts_touched,
    }


def _cli_event_printer(event: Dict[str, Any]) -> None:
    etype = event.get("type")
    if etype == "stage_start":
        print(f"\n{'='*65}\n[{event['stage_index']}/{len(STAGE_ORDER)}] {event['stage_title']}\n{'='*65}")
    elif etype == "tool_call":
        print(f"  -> ({event.get('role', '?')}) {event['tool']}({list(event.get('args', {}).keys())})")
    elif etype == "tool_result" and str(event.get("tool", "")).startswith(("[ITERATE]", "[TRACEABILITY]")):
        print(f"  [WARN] {event.get('output') or event['tool']}")
    elif etype == "stage_end":
        status = "PASS" if event["success"] else "FAIL"
        print(
            f"  [{status}] {event['stage_title']} | "
            f"Steps: {event['steps_used']} | Tokens: {event['total_tokens']} | "
            f"Time: {event['elapsed_sec']}s"
        )
    elif etype == "spec_approval_required":
        print("\n[SPEC REVIEW] Specs are ready. Review .factory/ and press Enter to approve (or type 'cancel').")
    elif etype == "qa_feedback_loop_start":
        print(f"  [QA->Dev] {event.get('detail', 'Bounded repair pass starting...')}")
    elif etype == "qa_feedback_loop_end":
        ok = event.get("developer_success")
        print(f"  [QA->Dev] Developer repair {'succeeded' if ok else 'failed'}.")
    elif etype == "code_review_fix_start":
        print(f"  [Review->Dev] {event.get('detail', 'Bounded review fix pass starting...')}")
    elif etype == "code_review_fix_end":
        ok = event.get("developer_success")
        print(f"  [Review->Dev] Developer fix {'succeeded' if ok else 'failed'}.")


def main() -> None:
    parser = argparse.ArgumentParser(description="Juno AI — Agentic SDLC Workbench CLI")
    parser.add_argument("prompt", nargs="*", help="Software project specification to build")
    parser.add_argument("--auto-approve", action="store_true", help="Auto-approve QA test commands")
    parser.add_argument("--pause-after-spec", action="store_true",
                        help="Pause after Stage 2 for manual spec review before Stage 3")
    parser.add_argument("--undo", action="store_true", help="Roll back the last workspace checkpoint")
    parser.add_argument(
        "--export-branch",
        default=None,
        help="Export verified workspace to a Git branch after a successful factory run",
    )
    parser.add_argument(
        "--push-branch",
        action="store_true",
        help="Push the exported branch to origin (used with --export-branch)",
    )
    parser.add_argument(
        "--create-pr",
        action="store_true",
        help="Create a GitHub Pull Request for the exported branch (used with --export-branch)",
    )
    args = parser.parse_args()

    if args.undo:
        print(tools.undo_last_checkpoint())
        return

    user_prompt = " ".join(args.prompt).strip()
    if not user_prompt:
        user_prompt = input("Describe the software project to build: ").strip()
    if not user_prompt:
        print("Error: Empty project description.")
        sys.exit(1)

    def cli_spec_approval() -> bool:
        answer = input("Approve specs and begin implementation? [y/n]: ").strip().lower()
        return answer == "y"

    result = run_software_factory(
        user_request=user_prompt,
        on_event=_cli_event_printer,
        auto_approve_tests=args.auto_approve,
        pause_after_spec=args.pause_after_spec,
        spec_approval_fn=cli_spec_approval if args.pause_after_spec else None,
    )

    print("\n" + "=" * 65)
    print(f"FACTORY RUN {'SUCCEEDED' if result.success else 'FAILED'}")
    print(f"Total Steps: {result.total_steps} | Total Tokens: {result.total_tokens} | Time: {result.total_elapsed_sec}s")
    print("=" * 65)

    if args.export_branch:
        if result.success:
            export_res = tools.export_workspace_to_branch(
                branch_name=args.export_branch,
                push=args.push_branch,
                create_pr=args.create_pr,
            )
            if export_res.get("ok"):
                print(f"Exported Branch: {export_res.get('branch')}")
                print(f"Commit SHA:      {export_res.get('commit_sha')}")
                if export_res.get("pr_url"):
                    print(f"PR URL:          {export_res.get('pr_url')}")
                elif args.create_pr:
                    print("PR URL:          None")
                if export_res.get("pr_warning"):
                    print(f"PR Warning:      {export_res.get('pr_warning')}")
            else:
                print(f"Export Error:    {export_res.get('error', 'Unknown export error.')}")
        else:
            print("Skipping branch export because the factory run failed.")


if __name__ == "__main__":
    main()
