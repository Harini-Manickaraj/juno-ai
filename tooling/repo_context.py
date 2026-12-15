"""Repository context loader and lean JUNO.md generator (mirroring CLAUDE.md)."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Dict, List, Optional

from tooling.knowledge_graph import IGNORED_DIRS, CodeKnowledgeGraph
from tooling.sandbox import _is_env_name, get_workspace_dir

JUNO_MD_FILENAME = "JUNO.md"

DEFAULT_PROTECTED_PATHS = (
    ".factory/ (governance specs; role-scoped writes only)",
    ".git/ (internal checkpoint metadata)",
    ".env and .env.* (secrets; never read or expose)",
    "test_*.py (immutable during QA repair passes)",
)


def get_juno_md_path(workspace_dir: Optional[Path | str] = None) -> Path:
    """Return the path to `JUNO.md` at the root of `workspace_dir`."""
    ws = (
        Path(workspace_dir).expanduser().resolve()
        if workspace_dir is not None
        else get_workspace_dir().resolve()
    )
    return ws / JUNO_MD_FILENAME


def _scan_workspace_summary(ws: Path) -> Dict[str, Any]:
    """Inspect top-level structure and tool configs in `ws` without reading secrets."""
    py_files: List[str] = []
    test_files: List[str] = []
    html_files: List[str] = []
    has_pyproject = False
    has_pytest_ini = False
    has_requirements = False

    if ws.is_dir():
        for root, dirs, filenames in os.walk(ws):
            root_path = Path(root)
            dirs[:] = sorted(
                d
                for d in dirs
                if d not in IGNORED_DIRS
                and d != ".factory"
                and not (root_path / d).is_symlink()
                and not _is_env_name(d)
            )
            for fname in sorted(filenames):
                fpath = root_path / fname
                if fpath.is_symlink() or _is_env_name(fname):
                    continue
                rel = fpath.relative_to(ws).as_posix()
                lower = fname.lower()
                if lower == "pyproject.toml":
                    has_pyproject = True
                elif lower in {"pytest.ini", "conftest.py"}:
                    has_pytest_ini = True
                elif lower == "requirements.txt":
                    has_requirements = True
                elif lower.endswith(".py"):
                    if lower.startswith("test_") or lower.endswith("_test.py") or "/tests/" in f"/{rel}":
                        test_files.append(rel)
                    else:
                        py_files.append(rel)
                elif lower.endswith((".html", ".htm")):
                    html_files.append(rel)

    return {
        "py_files": py_files,
        "test_files": test_files,
        "html_files": html_files,
        "has_pyproject": has_pyproject,
        "has_pytest_ini": has_pytest_ini,
        "has_requirements": has_requirements,
    }


def _detect_commands(ws: Path, scan: Dict[str, Any]) -> Dict[str, str]:
    """Infer build, test, and lint commands from workspace files."""
    test_cmd = "python -m unittest discover -v"
    if scan["has_pytest_ini"]:
        test_cmd = "pytest -q"
    elif scan["has_pyproject"]:
        try:
            pyproject_text = (ws / "pyproject.toml").read_text(encoding="utf-8", errors="replace")
            if "[tool.pytest" in pyproject_text:
                test_cmd = "pytest -q"
        except OSError:
            pass

    lint_cmd = "python -m py_compile"
    if scan["has_pyproject"]:
        try:
            pyproject_text = (ws / "pyproject.toml").read_text(encoding="utf-8", errors="replace")
            if "ruff" in pyproject_text.lower():
                lint_cmd = "ruff check ."
        except OSError:
            pass

    run_cmd = "python -u main.py"
    py_files = scan["py_files"]
    if "main.py" in py_files:
        run_cmd = "python -u main.py"
    elif "app.py" in py_files:
        run_cmd = "python -u app.py"
    elif py_files:
        run_cmd = f"python -u {py_files[0]}"
    elif scan["html_files"]:
        run_cmd = f"Open /workspace-preview/{scan['html_files'][0]}"

    return {
        "build": "pip install -r requirements.txt" if scan["has_requirements"] else "No build step (pure Python/static)",
        "test": test_cmd,
        "lint": lint_cmd,
        "run": run_cmd,
    }


def generate_default_juno_md(
    workspace_dir: Optional[Path | str] = None,
    graph: Optional[CodeKnowledgeGraph] = None,
) -> str:
    """Generate a lean default `JUNO.md` from workspace structure and Knowledge Graph."""
    ws = (
        Path(workspace_dir).expanduser().resolve()
        if workspace_dir is not None
        else get_workspace_dir().resolve()
    )
    kg = graph if graph is not None else CodeKnowledgeGraph.from_workspace(ws, persist=False)
    stats = kg.summary_stats()
    scan = _scan_workspace_summary(ws)
    cmds = _detect_commands(ws, scan)

    project_name = ws.name or "workspace"
    modules_preview = ", ".join(f"`{p}`" for p in scan["py_files"][:8]) or "_none detected yet_"
    tests_preview = ", ".join(f"`{p}`" for p in scan["test_files"][:8]) or "_none detected yet_"
    reqs = [
        node.get("name", "")
        for node in kg.nodes.values()
        if node.get("kind") == "requirement" and node.get("name")
    ]
    reqs_line = ", ".join(f"`{r}`" for r in sorted(reqs)[:12]) if reqs else "_none linked yet_"

    lines = [
        f"# JUNO.md — {project_name}",
        "",
        "## Overview",
        f"- Workspace: `{project_name}`",
        f"- Source modules ({len(scan['py_files'])}): {modules_preview}",
        f"- Test suites ({len(scan['test_files'])}): {tests_preview}",
        f"- Requirements: {reqs_line}",
        "",
        "## Commands",
        f"- **Build / Deps:** `{cmds['build']}`",
        f"- **Test:** `{cmds['test']}`",
        f"- **Lint:** `{cmds['lint']}`",
        f"- **Run:** `{cmds['run']}`",
        "",
        "## Coding Rules",
        "- Keep changes small, modular, and backed by deterministic tests.",
        "- Use `CodeKnowledgeGraph.impacted_tests()` for fast inner-loop feedback before running the full suite.",
        "- Never weaken, skip, or delete assertions in existing `test_*.py` files to force a pass.",
        "",
        "## Protected Paths",
        *[f"- `{p.split(' ', 1)[0]}` — {p.split(' ', 1)[1]}" for p in DEFAULT_PROTECTED_PATHS],
        "",
        "## Knowledge Graph Snapshot",
        (
            f"- Nodes: {stats['node_count']} "
            f"(files={stats['nodes_by_kind'].get('file', 0)}, "
            f"classes={stats['nodes_by_kind'].get('class', 0)}, "
            f"functions={stats['nodes_by_kind'].get('function', 0)}, "
            f"tests={stats['nodes_by_kind'].get('test_case', 0)}, "
            f"requirements={stats['nodes_by_kind'].get('requirement', 0)})"
        ),
        f"- Edges: {stats['edge_count']}",
    ]
    return "\n".join(lines) + "\n"


def load_repo_context(
    workspace_dir: Optional[Path | str] = None,
    *,
    create_if_missing: bool = False,
    graph: Optional[CodeKnowledgeGraph] = None,
) -> Dict[str, Any]:
    """Load `JUNO.md` from workspace root if present, or synthesize a lean default."""
    ws = (
        Path(workspace_dir).expanduser().resolve()
        if workspace_dir is not None
        else get_workspace_dir().resolve()
    )
    juno_path = get_juno_md_path(ws)

    if juno_path.exists() and not juno_path.is_symlink() and juno_path.is_file():
        content = juno_path.read_text(encoding="utf-8", errors="replace")
        return {
            "exists": True,
            "generated": False,
            "path": JUNO_MD_FILENAME,
            "content": content,
        }

    default_content = generate_default_juno_md(ws, graph=graph)
    if create_if_missing:
        ws.mkdir(parents=True, exist_ok=True)
        juno_path.write_text(default_content, encoding="utf-8")
        return {
            "exists": True,
            "generated": True,
            "path": JUNO_MD_FILENAME,
            "content": default_content,
        }

    return {
        "exists": False,
        "generated": False,
        "path": JUNO_MD_FILENAME,
        "content": default_content,
    }


def init_juno_md(
    workspace_dir: Optional[Path | str] = None,
    *,
    overwrite: bool = False,
    graph: Optional[CodeKnowledgeGraph] = None,
) -> Path:
    """Ensure `JUNO.md` exists at the root of `workspace_dir` and return its path."""
    juno_path = get_juno_md_path(workspace_dir)
    if juno_path.exists() and not overwrite:
        return juno_path
    content = generate_default_juno_md(workspace_dir, graph=graph)
    juno_path.parent.mkdir(parents=True, exist_ok=True)
    juno_path.write_text(content, encoding="utf-8")
    return juno_path
