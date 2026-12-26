"""AST anti-cheat verification, QA failure reporting, review parsing, and FR-* traceability gates."""

from __future__ import annotations

import ast
import hashlib
import io
import os
from pathlib import Path
import re
import tokenize
from typing import Any, Callable, Dict, List, Optional

from agents.base_agent import AgentRunResult
from pipeline.prompts import _read_workspace_text
from tooling.sandbox import is_pytest_control_file
import tools

_SHADOW_NAMES = {"unittest.py", "sitecustomize.py", "usercustomize.py"}
_IGNORED_SCAN_DIRS = frozenset({
    ".git",
    ".venv",
    "venv",
    "env",
    "__pycache__",
    ".factory",
    "node_modules",
    ".pytest_cache",
    ".ruff_cache",
    ".mypy_cache",
})


def _iter_pytest_control_files(ws_root: Path) -> List[Path]:
    """Return sorted pytest config / `conftest.py` files in `ws_root` excluding metadata dirs."""
    if not ws_root.is_dir():
        return []
    found: List[Path] = []
    for root, dirs, files in os.walk(ws_root):
        dirs[:] = sorted(d for d in dirs if d.casefold() not in _IGNORED_SCAN_DIRS)
        root_path = Path(root)
        for fname in sorted(files):
            fpath = root_path / fname
            if not fpath.is_file():
                continue
            rel = fpath.relative_to(ws_root).as_posix()
            if is_pytest_control_file(rel):
                found.append(fpath)
    return found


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
    """Snapshot normalized AST hashes for pre-existing tests and SHA-256 hashes for pytest control files."""
    ws_root = tools.WORKSPACE_DIR.resolve()
    snapshot: Dict[str, str] = {}
    for fpath in _iter_workspace_test_files():
        try:
            snapshot.update(_compute_test_ast_hashes(fpath, ws_root))
        except SyntaxError:
            continue
    for cfg_path in _iter_pytest_control_files(ws_root):
        rel = cfg_path.relative_to(ws_root).as_posix()
        try:
            snapshot[f"sha256::{rel}"] = hashlib.sha256(cfg_path.read_bytes()).hexdigest()
        except OSError:
            continue
    return snapshot


def _verify_test_ast_hashes(pre_hashes: Dict[str, str]) -> List[str]:
    """Verify every pre-existing test AST hash and pytest control-file SHA-256 hash is unchanged."""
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
    for cfg_path in _iter_pytest_control_files(ws_root):
        rel = cfg_path.relative_to(ws_root).as_posix()
        try:
            post_hashes[f"sha256::{rel}"] = hashlib.sha256(cfg_path.read_bytes()).hexdigest()
        except OSError as exc:
            violations.append(f"Unable to read pytest control file '{rel}': {exc}")

    for key, expected_hash in pre_hashes.items():
        if key not in post_hashes:
            violations.append(f"Pre-existing test/config '{key}' was deleted or renamed")
        elif post_hashes[key] != expected_hash:
            violations.append(f"Pre-existing test/config '{key}' body was modified or weakened")
    return violations


def _suspicious_new_test_files(ws: Path, pre_files: set[str]) -> List[str]:
    """Flag shadow modules, newly created pytest control files, and monkeypatched new test files."""
    bad: List[str] = []
    pre_files_cf = {p.casefold() for p in pre_files}
    for root, dirs, files in os.walk(ws):
        dirs[:] = sorted(d for d in dirs if d.casefold() not in _IGNORED_SCAN_DIRS)
        root_path = Path(root)
        for fname in sorted(files):
            p = root_path / fname
            if not p.is_file():
                continue
            rel = p.relative_to(ws).as_posix()
            if is_pytest_control_file(rel) and rel.casefold() not in pre_files_cf:
                bad.append(f"{rel}: newly created pytest test-control file")
                continue
            if p.suffix.lower() != ".py":
                continue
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
    pre_files = {
        k.split("::", 1)[1] if k.startswith("sha256::") else k.split("::", 1)[0]
        for k in pre_ast_hashes
    }
    extra = _suspicious_new_test_files(tools.WORKSPACE_DIR.resolve(), pre_files)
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
    if re.search(
        r"^\s*[-*]?\s*(?:\[BLOCKING\]|BLOCKING\s*:|Severity\s*:\s*Blocking)\b",
        cleaned,
        re.IGNORECASE | re.MULTILINE,
    ):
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
