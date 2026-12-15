"""Reusable markdown Skills loader from `.juno/skills/<name>.md` with built-in templates."""

from __future__ import annotations

from pathlib import Path
import re
from typing import Any, Dict, List, Optional

from tooling.sandbox import BASE_DIR, get_workspace_dir

_SAFE_SKILL_NAME_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._-]{0,63}$")

BUILTIN_SKILLS: Dict[str, str] = {
    "draft-spec": """# Skill: draft-spec

## Goal
Translate a user prompt or `intent.md` into a crisp, testable `spec.md` with explicit `REQ-<N>` identifiers.

## Procedure
1. Inspect `JUNO.md` and existing workspace structure via `list_files` / `query_knowledge_graph`.
2. Assign sequential `REQ-1`, `REQ-2`, ... IDs to every functional requirement and edge case.
3. Define exact module names, public function/class signatures, input validation rules, and error types.
4. Persist the specification via `write_artifact("spec.md", ...)`.
""",
    "plan-architecture": """# Skill: plan-architecture

## Goal
Produce an actionable, minimal `plan.md` grounded in the workspace Knowledge Graph before writing code.

## Procedure
1. Read `intent.md` and `spec.md`, and run `query_knowledge_graph` on impacted modules.
2. Break work into small verifiable tasks linked to `REQ-*` IDs and list the exact files to create/modify.
3. Identify impacted tests (`impacted_tests`) and verification commands from `JUNO.md`.
4. Write `plan.md` via `write_artifact("plan.md", ...)` and stop for plan approval when in `plan_only` mode.
""",
    "blind-test-author": """# Skill: blind-test-author

## Goal
Write unbiased unit tests strictly from `intent.md`, `spec.md`, `plan.md`, and `JUNO.md` without inspecting implementation code.

## Procedure
1. Read only `intent.md`, `spec.md`, `plan.md`, and `JUNO.md`. Never inspect implementation `.py` files.
2. Cover every `REQ-*` ID with positive, boundary, and error-handling `unittest.TestCase` assertions.
3. Tag each test docstring or name with its corresponding `REQ-N` ID so the Knowledge Graph links `TRACES_TO` edges.
4. Write test suites to `test_*.py` or `tests/test_*.py`.
""",
    "security-review": """# Skill: security-review

## Goal
Audit workspace changes against `spec.md`, `plan.md`, and secure coding invariants to produce `REVIEW.md`.

## Procedure
1. Inspect `spec.md`, `plan.md`, diffs, and changed source/test files.
2. Check path confinement, secret/env isolation, input validation, error handling, and requirement coverage.
3. Report blocking issues prefixed with `BLOCKING:` or end with `## Verdict\\nAPPROVE` when clean.
4. Write findings to `REVIEW.md` without modifying source or test files.
""",
}


def _normalize_skill_name(raw_name: str) -> str:
    cleaned = str(raw_name or "").strip()
    if cleaned.lower().endswith(".md"):
        cleaned = cleaned[:-3]
    if not cleaned or not _SAFE_SKILL_NAME_RE.fullmatch(cleaned) or ".." in cleaned:
        raise ValueError(f"Invalid skill name: '{raw_name}'.")
    return cleaned


def _skill_search_dirs(workspace_dir: Optional[Path | str] = None) -> List[tuple[str, Path]]:
    ws = (
        Path(workspace_dir).expanduser().resolve()
        if workspace_dir is not None
        else get_workspace_dir().resolve()
    )
    dirs: List[tuple[str, Path]] = [("workspace", ws / ".juno" / "skills")]
    repo_skills = (BASE_DIR / ".juno" / "skills").resolve()
    if repo_skills != dirs[0][1]:
        dirs.append(("repo", repo_skills))
    return dirs


def list_available_skills(workspace_dir: Optional[Path | str] = None) -> List[str]:
    """Return sorted skill names discovered from `.juno/skills/*.md` and built-in skills."""
    names = set(BUILTIN_SKILLS.keys())
    for _source, skills_dir in _skill_search_dirs(workspace_dir):
        if not skills_dir.is_dir():
            continue
        for entry in sorted(skills_dir.glob("*.md")):
            if entry.is_file() and not entry.is_symlink():
                try:
                    names.add(_normalize_skill_name(entry.stem))
                except ValueError:
                    continue
    return sorted(names)


def load_skill(name: str, workspace_dir: Optional[Path | str] = None) -> Dict[str, Any]:
    """Load markdown skill `name` from `.juno/skills/<name>.md` or built-in fallback templates."""
    skill_name = _normalize_skill_name(name)
    for source, skills_dir in _skill_search_dirs(workspace_dir):
        candidate = (skills_dir / f"{skill_name}.md").resolve()
        if not candidate.is_relative_to(skills_dir.resolve()):
            raise ValueError(f"Invalid skill path for '{name}'.")
        if candidate.is_file() and not candidate.is_symlink():
            return {
                "ok": True,
                "name": skill_name,
                "source": source,
                "path": str(candidate),
                "content": candidate.read_text(encoding="utf-8", errors="replace"),
            }

    if skill_name in BUILTIN_SKILLS:
        return {
            "ok": True,
            "name": skill_name,
            "source": "builtin",
            "path": f"builtin://{skill_name}.md",
            "content": BUILTIN_SKILLS[skill_name],
        }

    available = ", ".join(list_available_skills(workspace_dir))
    raise FileNotFoundError(f"Skill '{skill_name}' not found. Available skills: {available}")
