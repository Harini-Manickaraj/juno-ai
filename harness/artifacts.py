"""Artifact state inspector producing WorkspaceSnapshot for non-linear SDLC routing."""

from __future__ import annotations

from dataclasses import dataclass, field
import hashlib
import json
import os
from pathlib import Path
import re
from typing import Any, Dict, List, Optional, Set

from harness.skills import list_available_skills
from tooling.knowledge_graph import IGNORED_DIRS, CodeKnowledgeGraph
from tooling.repo_context import load_repo_context
from tooling.sandbox import _is_env_name, get_workspace_dir

AGENTIC_STATE_REL_PATH = ".factory/agentic_state.json"

ARTIFACT_CANDIDATES: Dict[str, tuple[str, ...]] = {
    "intent.md": ("intent.md", ".factory/intent.md", ".factory/01_requirements.md"),
    "spec.md": ("spec.md", ".factory/spec.md", ".factory/02_architecture.md"),
    "plan.md": ("plan.md", ".factory/plan.md", ".factory/03_tasks.md"),
    "REVIEW.md": ("REVIEW.md", ".factory/REVIEW.md", ".factory/06_review.md"),
}

_PLAN_APPROVAL_RE = re.compile(
    r"(?:^\s*(?:status|approval)\s*:\s*approved\b|<!--\s*APPROVED\s*-->|\[APPROVED\])",
    re.IGNORECASE | re.MULTILINE,
)


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", errors="replace")).hexdigest()


def _is_test_rel_path(rel_posix: str) -> bool:
    p = Path(rel_posix)
    name = p.name.lower()
    if name.startswith("test_") and name.endswith(".py"):
        return True
    if name.endswith("_test.py"):
        return True
    return any(part.lower() in {"test", "tests"} for part in p.parts[:-1])


@dataclass
class ArtifactInfo:
    """Presence, path, freshness, and hash metadata for a tracked SDLC artifact."""

    name: str
    exists: bool
    path: Optional[str] = None
    mtime: Optional[float] = None
    sha256: Optional[str] = None
    stale: bool = False
    approved: Optional[bool] = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "name": self.name,
            "exists": self.exists,
            "path": self.path,
            "mtime": self.mtime,
            "sha256": self.sha256,
            "stale": self.stale,
            "approved": self.approved,
        }


@dataclass
class WorkspaceSnapshot:
    """Structured snapshot of workspace artifacts, Knowledge Graph, JUNO.md, and coverage."""

    workspace_path: str
    workspace_name: str
    artifacts: Dict[str, ArtifactInfo] = field(default_factory=dict)
    juno_md: Dict[str, Any] = field(default_factory=dict)
    knowledge_graph_stats: Dict[str, Any] = field(default_factory=dict)
    knowledge_graph_persisted: bool = False
    knowledge_graph_stale: bool = False
    plan_approved: bool = False
    stale_artifacts: List[str] = field(default_factory=list)
    uncovered_requirements: List[str] = field(default_factory=list)
    source_files: List[str] = field(default_factory=list)
    test_files: List[str] = field(default_factory=list)
    last_test_status: Optional[Dict[str, Any]] = None
    pending_prompt: str = ""
    recommended_mode: str = "plan"
    available_skills: List[str] = field(default_factory=list)
    task_graph: Optional[Dict[str, Any]] = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "workspace_path": self.workspace_path,
            "workspace_name": self.workspace_name,
            "artifacts": {k: v.to_dict() for k, v in self.artifacts.items()},
            "juno_md": dict(self.juno_md),
            "knowledge_graph": dict(self.knowledge_graph_stats),
            "knowledge_graph_persisted": self.knowledge_graph_persisted,
            "knowledge_graph_stale": self.knowledge_graph_stale,
            "plan_approved": self.plan_approved,
            "stale_artifacts": list(self.stale_artifacts),
            "uncovered_requirements": list(self.uncovered_requirements),
            "source_files": list(self.source_files),
            "test_files": list(self.test_files),
            "last_test_status": self.last_test_status,
            "pending_prompt": self.pending_prompt,
            "recommended_mode": self.recommended_mode,
            "available_skills": list(self.available_skills),
            "task_graph": self.task_graph,
        }

    def to_prompt_summary(self) -> str:
        """Render a concise snapshot block suitable for agent system/task context."""
        art_parts = []
        for name, info in self.artifacts.items():
            if info.exists:
                flags = []
                if info.stale:
                    flags.append("stale")
                if name == "plan.md":
                    flags.append("approved" if self.plan_approved else "unapproved")
                flag_str = f" ({', '.join(flags)})" if flags else ""
                art_parts.append(f"{name} -> {info.path}{flag_str}")
            else:
                art_parts.append(f"{name} -> missing")

        stats = self.knowledge_graph_stats
        lines = [
            "### Workspace Snapshot",
            f"- Workspace: `{self.workspace_name}` ({self.workspace_path})",
            f"- Artifacts: {'; '.join(art_parts)}",
            f"- Plan Approved: {'yes' if self.plan_approved else 'no'}",
            f"- Recommended Mode: `{self.recommended_mode}`",
            f"- Source files ({len(self.source_files)}): {', '.join(self.source_files[:15]) or '(none)'}",
            f"- Test files ({len(self.test_files)}): {', '.join(self.test_files[:15]) or '(none)'}",
            (
                f"- Knowledge Graph: {stats.get('node_count', 0)} nodes, "
                f"{stats.get('edge_count', 0)} edges "
                f"({'stale' if self.knowledge_graph_stale else 'fresh'})"
            ),
            (
                f"- Uncovered REQ-* IDs: {', '.join(self.uncovered_requirements)}"
                if self.uncovered_requirements
                else "- Uncovered REQ-* IDs: none"
            ),
        ]
        if self.stale_artifacts:
            lines.append(f"- Stale Artifacts: {', '.join(self.stale_artifacts)}")
        if self.available_skills:
            lines.append(f"- Available Skills (load on demand via `load_skill`): {', '.join(self.available_skills)}")
        if self.last_test_status:
            lines.append(
                f"- Last Test Status: passed={self.last_test_status.get('passed')} "
                f"summary={self.last_test_status.get('summary', '')}"
            )
        return "\n".join(lines)


class AgenticStateStore:
    """Lightweight JSON store for `.factory/agentic_state.json` (plan approval, test status)."""

    def __init__(self, workspace_dir: Optional[Path | str] = None) -> None:
        self.workspace_dir = (
            Path(workspace_dir).expanduser().resolve()
            if workspace_dir is not None
            else get_workspace_dir().resolve()
        )

    @property
    def path(self) -> Path:
        return self.workspace_dir / AGENTIC_STATE_REL_PATH

    def load(self) -> Dict[str, Any]:
        if not self.path.is_file():
            return {}
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except (OSError, json.JSONDecodeError):
            return {}

    def save(self, data: Dict[str, Any]) -> Path:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
        return self.path

    def update(self, **fields: Any) -> Dict[str, Any]:
        state = self.load()
        state.update(fields)
        self.save(state)
        return state


def _compute_uncovered_requirements(kg: CodeKnowledgeGraph) -> List[str]:
    """Return sorted REQ-* IDs that lack test coverage in `kg`."""
    req_nodes = {
        nid: attrs
        for nid, attrs in kg.nodes.items()
        if attrs.get("kind") == "requirement"
    }
    if not req_nodes:
        return []

    test_node_ids: Set[str] = {
        nid
        for nid, attrs in kg.nodes.items()
        if attrs.get("kind") == "test_case"
        or (attrs.get("kind") == "file" and attrs.get("is_test"))
    }

    # Symbols/files directly tested by any test_case or test_file
    tested_targets: Set[str] = set()
    for edge in kg.edges:
        if edge["type"] == "TESTS" and edge["source"] in test_node_ids:
            tested_targets.add(edge["target"])

    covered_reqs: Set[str] = set()
    for edge in kg.edges:
        if edge["type"] != "TRACES_TO":
            continue
        if edge["source"] in test_node_ids or edge["source"] in tested_targets:
            covered_reqs.add(edge["target"])

    uncovered = [
        attrs.get("name", nid)
        for nid, attrs in req_nodes.items()
        if nid not in covered_reqs
    ]
    return sorted(uncovered)


def _scan_code_files(ws: Path) -> tuple[List[str], List[str], float]:
    """Return `(source_files, test_files, max_code_mtime)` inside `ws`."""
    source_files: List[str] = []
    test_files: List[str] = []
    max_mtime = 0.0
    if not ws.is_dir():
        return source_files, test_files, max_mtime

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
            if not fname.endswith(".py"):
                continue
            try:
                mtime = fpath.stat().st_mtime
                if mtime > max_mtime:
                    max_mtime = mtime
            except OSError:
                pass
            if _is_test_rel_path(rel):
                test_files.append(rel)
            else:
                source_files.append(rel)
    return source_files, test_files, max_mtime


def inspect_workspace_snapshot(
    workspace_dir: Optional[Path | str] = None,
    *,
    in_memory_files: Optional[Dict[str, str]] = None,
) -> WorkspaceSnapshot:
    """Inspect artifacts, JUNO.md, Knowledge Graph, and test coverage without rigid stage state."""
    ws = (
        Path(workspace_dir).expanduser().resolve()
        if workspace_dir is not None
        else get_workspace_dir().resolve()
    )

    if in_memory_files is not None:
        kg = CodeKnowledgeGraph(workspace_dir=ws).build_from_sources(in_memory_files)
        juno_md = load_repo_context(ws, create_if_missing=False, graph=kg)
        source_files = sorted(
            p
            for p in in_memory_files
            if p.endswith(".py") and not p.startswith(".factory/") and not _is_test_rel_path(p)
        )
        test_files = sorted(
            p
            for p in in_memory_files
            if p.endswith(".py") and not p.startswith(".factory/") and _is_test_rel_path(p)
        )
        artifacts: Dict[str, ArtifactInfo] = {}
        for canonical, candidates in ARTIFACT_CANDIDATES.items():
            matched_rel = next((c for c in candidates if c in in_memory_files), None)
            if matched_rel:
                text = in_memory_files[matched_rel]
                approved = bool(_PLAN_APPROVAL_RE.search(text)) if canonical == "plan.md" else None
                artifacts[canonical] = ArtifactInfo(
                    name=canonical,
                    exists=True,
                    path=matched_rel,
                    sha256=_sha256_text(text),
                    approved=approved,
                )
            else:
                artifacts[canonical] = ArtifactInfo(name=canonical, exists=False)

        plan_info = artifacts["plan.md"]
        plan_approved = bool(plan_info.exists and plan_info.approved)
        return WorkspaceSnapshot(
            workspace_path=str(ws),
            workspace_name=ws.name or str(ws),
            artifacts=artifacts,
            juno_md=juno_md,
            knowledge_graph_stats=kg.summary_stats(),
            knowledge_graph_persisted=False,
            knowledge_graph_stale=False,
            plan_approved=plan_approved,
            stale_artifacts=[],
            uncovered_requirements=_compute_uncovered_requirements(kg),
            source_files=source_files,
            test_files=test_files,
            last_test_status=None,
            pending_prompt="",
            recommended_mode="execute" if plan_approved else "plan",
            available_skills=list_available_skills(ws),
        )

    kg = CodeKnowledgeGraph.from_workspace(ws, persist=False)
    juno_md = load_repo_context(ws, create_if_missing=False, graph=kg)
    source_files, test_files, max_code_mtime = _scan_code_files(ws)
    stored_state = AgenticStateStore(ws).load()

    artifacts = {}
    for canonical, candidates in ARTIFACT_CANDIDATES.items():
        found_path: Optional[Path] = None
        found_rel: Optional[str] = None
        for cand in candidates:
            p = ws / cand
            if p.is_file() and not p.is_symlink():
                found_path = p
                found_rel = cand
                break
        if found_path is not None and found_rel is not None:
            text = found_path.read_text(encoding="utf-8", errors="replace")
            mtime = found_path.stat().st_mtime
            sha = _sha256_text(text)
            artifacts[canonical] = ArtifactInfo(
                name=canonical,
                exists=True,
                path=found_rel,
                mtime=mtime,
                sha256=sha,
            )
        else:
            artifacts[canonical] = ArtifactInfo(name=canonical, exists=False)

    # Plan approval: explicit user approval in agentic_state.json OR non-self-authored Status: APPROVED marker
    plan_info = artifacts["plan.md"]
    plan_approved = False
    if plan_info.exists and plan_info.path:
        plan_text = (ws / plan_info.path).read_text(encoding="utf-8", errors="replace")
        is_agent_authored = bool(stored_state.get("self_authored_plan_sha256") == plan_info.sha256)
        marker_approved = bool(_PLAN_APPROVAL_RE.search(plan_text)) and not is_agent_authored
        state_approved = bool(
            stored_state.get("plan_approved")
            and stored_state.get("approved_plan_sha256") == plan_info.sha256
        )
        plan_approved = marker_approved or state_approved
        plan_info.approved = plan_approved

    # Staleness checks
    stale_artifacts: List[str] = []
    spec_info = artifacts["spec.md"]
    intent_info = artifacts["intent.md"]
    review_info = artifacts["REVIEW.md"]

    if plan_info.exists and plan_info.mtime is not None:
        if spec_info.exists and spec_info.mtime is not None and spec_info.mtime > plan_info.mtime + 0.01:
            plan_info.stale = True
        elif intent_info.exists and intent_info.mtime is not None and intent_info.mtime > plan_info.mtime + 0.01:
            plan_info.stale = True
        if plan_info.stale:
            stale_artifacts.append("plan.md")

    if review_info.exists and review_info.mtime is not None and max_code_mtime > review_info.mtime + 0.01:
        review_info.stale = True
        stale_artifacts.append("REVIEW.md")

    kg_persisted = kg.storage_path.is_file()
    kg_stale = (not kg_persisted) or (
        max_code_mtime > 0 and kg.storage_path.stat().st_mtime < max_code_mtime - 0.01
    )

    last_test_status = stored_state.get("last_test_status")
    recommended_mode = "execute" if (plan_info.exists and plan_approved) else "plan"
    task_graph_dict: Optional[Dict[str, Any]] = None
    try:
        from harness.planner import TaskGraph

        if TaskGraph.exists(ws):
            task_graph_dict = TaskGraph.load(ws).to_dict()
    except (OSError, json.JSONDecodeError, ValueError):
        task_graph_dict = None

    return WorkspaceSnapshot(
        workspace_path=str(ws),
        workspace_name=ws.name or str(ws),
        artifacts=artifacts,
        juno_md=juno_md,
        knowledge_graph_stats=kg.summary_stats(),
        knowledge_graph_persisted=kg_persisted,
        knowledge_graph_stale=kg_stale,
        plan_approved=plan_approved,
        stale_artifacts=stale_artifacts,
        uncovered_requirements=_compute_uncovered_requirements(kg),
        source_files=source_files,
        test_files=test_files,
        last_test_status=last_test_status if isinstance(last_test_status, dict) else None,
        pending_prompt=str(stored_state.get("pending_prompt") or ""),
        recommended_mode=recommended_mode,
        available_skills=list_available_skills(ws),
        task_graph=task_graph_dict,
    )
