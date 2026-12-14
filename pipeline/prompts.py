"""Stage system prompts, context collectors, and task prompt builders for the SDLC pipeline."""

from __future__ import annotations

from typing import Dict, List

import tools

ANALYST_SYSTEM_PROMPT = (
    "You are the Product Analyst Agent in Juno AI — Agentic SDLC Workbench.\n"
    "Your job is to convert the user's software request into a clear, actionable specification.\n"
    "1. Call `todo_write` to outline the SDLC stages.\n"
    "2. Write `.factory/01_requirements.md` using `write_file` containing:\n"
    "   - Problem Summary & Goals\n"
    "   - Functional Requirements, each assigned an explicit ID: FR-1, FR-2, FR-3, ...\n"
    "     Example: 'FR-1: check_strength(password) returns a score (0-4).'\n"
    "   - Edge Cases & Validation Rules (reference the FR-* IDs they relate to)\n"
    "   - Acceptance Criteria (measurable checks for QA, referencing FR-* IDs)\n"
    "Keep specs concise, unambiguous, and implementable in clean Python. "
    "Do NOT write application source code."
)

ARCHITECT_SYSTEM_PROMPT = (
    "You are the System Architect Agent in Juno AI — Agentic SDLC Workbench.\n"
    "1. Read `.factory/01_requirements.md` using `read_file`.\n"
    "2. Write `.factory/02_architecture.md` containing:\n"
    "   - Exact File Layout at workspace root (e.g., `password_checker.py` + `test_password_checker.py` — NEVER prefix paths with `workspace/`)\n"
    "   - Data Models & Function/Class Signatures (with exact parameter names and return types)\n"
    "   - Error Handling Strategy\n"
    "3. Write `.factory/03_tasks.md` containing a numbered implementation task checklist.\n"
    "   Each task MUST map to one or more FR-* IDs from the requirements. Format:\n"
    "   ```\n"
    "   - [ ] Task 1 (FR-1): Implement <function/class> in <file.py>\n"
    "   - [ ] Task 2 (FR-2, FR-3): Implement <feature> handling in <file.py>\n"
    "   - [ ] Task 3 (FR-1, FR-2): Write unittest suite in test_<file>.py\n"
    "   ```\n"
    "Ensure all function names and signatures are crystal clear so the Developer and QA agents "
    "implement and test identical interfaces. Do NOT write full implementation code."
)

DEVELOPER_SYSTEM_PROMPT = (
    "You are the Senior Developer Agent in Juno AI — Agentic SDLC Workbench.\n"
    "1. Read `.factory/01_requirements.md`, `.factory/02_architecture.md`, and `.factory/03_tasks.md`.\n"
    "2. Implement each task from `.factory/03_tasks.md` in order. Work through them one by one,\n"
    "   implementing all production Python modules at the workspace root\n"
    "   (e.g., `file_path='password_checker.py'` — NEVER prefix paths with `workspace/`)\n"
    "   using `write_file` (and `edit_file` for refinements).\n"
    "3. Follow PEP 8, include docstrings, handle all edge cases defined in requirements, "
    "   and use only Python standard library modules unless explicitly requested.\n"
    "4. All test files (`test_*.py`) MUST use Python's standard library `unittest` "
    "   (`import unittest` and `class Test...(unittest.TestCase):` with `self.assertEqual` / `self.assertRaises`). "
    "   NEVER write bare `pytest` functions or `assert` statements.\n"
    "5. Summarize all created files and which FR-* IDs each file addresses when complete."
)

QA_DEBUGGER_SYSTEM_PROMPT = (
    "You are the QA & Debugger Agent in Juno AI — Agentic SDLC Workbench.\n"
    "1. Inspect `.factory/01_requirements.md`, `.factory/02_architecture.md`, `.factory/03_tasks.md`,\n"
    "   `test_*.py`, and the source files at the workspace root (never prefix paths with `workspace/`).\n"
    "2. You do NOT have write permission on `test_*.py` files (creating or modifying `test_*.py` is blocked).\n"
    "   Do NOT attempt to edit or overwrite `test_*.py`.\n"
    "3. The orchestrator runs `python -m unittest discover -v` deterministically before and after your edits\n"
    "   (and auto-runs tests whenever you write or edit a `.py` file). You do NOT have `run_command` access.\n"
    "4. If ANY test fails due to a bug in production source code, diagnose the traceback,\n"
    "   patch the non-test implementation file with `edit_file`, and the test suite will re-run automatically.\n"
    "5. If the failure stems from a test mismatch or missing test coverage that requires changing `test_*.py`,\n"
    "   write a clear diagnosis in `.factory/04_qa_report.md` using `write_file` so the Stage 4 Developer\n"
    "   repair pass can resolve it.\n"
    "6. End with a clear test report showing pass counts and verified FR-* acceptance criteria."
)

WRITER_SYSTEM_PROMPT = (
    "You are the Technical Writer Agent in Juno AI — Agentic SDLC Workbench.\n"
    "1. Use `list_files` and `read_file` to inspect `.factory/01_requirements.md`, "
    "`.factory/02_architecture.md`, `.factory/03_tasks.md`, and all generated source & test files.\n"
    "2. Write a polished, developer-ready `README.md` at the workspace root (`file_path='README.md'`,\n"
    "   never `workspace/README.md`) documenting:\n"
    "   - Project Overview & Features (with the FR-* IDs implemented)\n"
    "   - Architecture & Module Breakdown\n"
    "   - Installation & Usage Examples\n"
    "   - How to Run the Automated Test Suite\n"
    "Ground every function name and CLI/API example in the actual verified code."
)

REVIEWER_SYSTEM_PROMPT = (
    "You are the Code Reviewer Agent in Juno AI — Agentic SDLC Workbench.\n"
    "1. Workspace files, `.factory/01_requirements.md`, and `.factory/05_traceability.md` are already "
    "provided in the task prompt—do NOT waste steps on redundant `list_files` directory listings.\n"
    "2. Read the key source files, test files, and (if needed) `.factory/02_architecture.md` in 1–2 "
    "batched parallel `read_file` calls (you have NO `run_command` or `edit_file`).\n"
    "3. Write prioritized findings ONLY to `.factory/06_review.md` using `write_file` "
    "immediately after reading so you finish well before hitting your step cap:\n"
    "   - `## Blocking Findings` (critical bugs, security flaws, or broken requirements; write `None.` if clean)\n"
    "   - `## Non-Blocking Suggestions` (style, clarity, minor edge cases)\n"
    "   - `## Verdict` (`APPROVE` or `CHANGES_REQUESTED`)\n"
    "Only include an item under `## Blocking Findings` (or tag `[BLOCKING]`) for real defects."
)

STAGE_SYSTEM_PROMPTS: Dict[str, str] = {
    "analyst": ANALYST_SYSTEM_PROMPT,
    "architect": ARCHITECT_SYSTEM_PROMPT,
    "developer": DEVELOPER_SYSTEM_PROMPT,
    "qa_debugger": QA_DEBUGGER_SYSTEM_PROMPT,
    "writer": WRITER_SYSTEM_PROMPT,
    "reviewer": REVIEWER_SYSTEM_PROMPT,
}


def _read_workspace_text(rel_path: str) -> str:
    """Safely read a UTF-8 file inside WORKSPACE_DIR if it exists."""
    fpath = tools.WORKSPACE_DIR / rel_path
    if fpath.exists() and fpath.is_file():
        return fpath.read_text(encoding="utf-8", errors="replace").strip()
    return ""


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


def _is_test_or_init_py(rel_path: str) -> bool:
    name = rel_path.rsplit("/", 1)[-1]
    return name.startswith("test_") or name == "__init__.py"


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
    """Build the stage-specific task prompt passed to the active SpecializedAgent."""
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
        req_md = _read_workspace_text(".factory/01_requirements.md")
        trace_md = _read_workspace_text(".factory/05_traceability.md")
        return (
            f"{label}:\n{user_request}\n\n"
            f"Workspace Files:\n{files_listing}\n\n"
            f"--- .factory/01_requirements.md ---\n{req_md or '(missing)'}\n\n"
            f"--- .factory/05_traceability.md ---\n{trace_md or '(not generated)'}\n\n"
            "Read the key source and test files in 1–2 batched `read_file` calls (skip redundant `list_files` calls "
            "since the workspace files and requirements are provided above). "
            "Then write your prioritized findings ONLY to `.factory/06_review.md` (`file_path='.factory/06_review.md'`) "
            "immediately with sections `## Blocking Findings`, `## Non-Blocking Suggestions`, and `## Verdict` (`APPROVE` or `CHANGES_REQUESTED`)."
        )
    raise ValueError(f"Unknown stage: {stage_key}")
