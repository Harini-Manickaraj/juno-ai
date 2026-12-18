"""Deterministic PreToolHook and PostToolHook registry for the agentic SDLC harness."""

from __future__ import annotations

from dataclasses import dataclass, field
import hashlib
from pathlib import Path
from typing import Any, Dict, List, Protocol, Set, runtime_checkable

from pipeline.gates import _compute_test_ast_hashes
from tooling.knowledge_graph import (
    CodeKnowledgeGraph,
    _is_supported_code_file,
    _is_test_filename,
    _normalize_rel_path,
)
from tooling.sandbox import _is_env_name
from tooling.vector_store import CodeVectorStore, _auto_embed_enabled, _is_indexable_rel_path

PLAN_MODE_MUTATING_ARTIFACTS = frozenset({
    "plan.md",
    "intent.md",
    "spec.md",
    ".factory/plan.md",
    ".factory/intent.md",
    ".factory/spec.md",
    ".factory/01_requirements.md",
    ".factory/02_architecture.md",
    ".factory/03_tasks.md",
})

MUTATING_TOOLS = frozenset({"write_code", "write_file", "edit_file", "write_artifact"})


def _extract_target_path(args: Dict[str, Any]) -> str:
    for key in ("path", "file_path", "name", "target"):
        val = args.get(key)
        if isinstance(val, str) and val.strip():
            return _normalize_rel_path(val)
    return ""


def _is_test_target(rel_posix: str) -> bool:
    """Return True for test files (`test_*.py`, `*_test.py`) and helper modules under `tests/`/`test/`."""
    if not rel_posix:
        return False
    if _is_test_filename(rel_posix):
        return True
    parts = Path(_normalize_rel_path(rel_posix)).parts
    return any(part.lower() in {"test", "tests"} for part in parts[:-1]) and rel_posix.endswith(".py")


def _snapshotted_test_files(pre_test_hashes: Dict[str, str]) -> Set[str]:
    files: Set[str] = set()
    for key in pre_test_hashes:
        if key.startswith("sha256::"):
            files.add(key.split("::", 1)[1])
        else:
            files.add(key.split("::", 1)[0])
    return files


def snapshot_workspace_test_hashes(workspace_dir: Path) -> Dict[str, str]:
    """Collect SHA-256 content hashes and AST hashes for all tests and `tests/` helpers in `workspace_dir`."""
    ws_root = workspace_dir.resolve()
    hashes: Dict[str, str] = {}
    if not ws_root.is_dir():
        return hashes
    for fpath in sorted(ws_root.rglob("*.py")):
        if not fpath.is_file():
            continue
        if any(part in {".git", ".venv", "venv", "__pycache__", ".factory", "node_modules"} for part in fpath.parts):
            continue
        rel = fpath.relative_to(ws_root).as_posix()
        if not _is_test_target(rel):
            continue
        try:
            hashes[f"sha256::{rel}"] = hashlib.sha256(fpath.read_bytes()).hexdigest()
        except OSError:
            continue
        try:
            hashes.update(_compute_test_ast_hashes(fpath, ws_root))
        except SyntaxError:
            continue
    return hashes


@dataclass
class HookContext:
    """Mutable per-run/per-call context passed to PreToolHook and PostToolHook handlers."""

    tool_name: str
    args: Dict[str, Any]
    mode: str
    workspace_dir: Path
    repair_mode: bool = False
    plan_approved: bool = False
    pre_test_hashes: Dict[str, str] = field(default_factory=dict)
    changed_files: List[str] = field(default_factory=list)
    last_impacted_tests: List[str] = field(default_factory=list)


@dataclass
class HookDecision:
    """Result returned by a pre- or post-tool hook."""

    allowed: bool = True
    reason: str = ""
    metadata: Dict[str, Any] = field(default_factory=dict)


@runtime_checkable
class PreToolHook(Protocol):
    name: str

    def before_tool(self, ctx: HookContext) -> HookDecision: ...


@runtime_checkable
class PostToolHook(Protocol):
    name: str

    def after_tool(self, ctx: HookContext, output: str) -> HookDecision: ...


class PlanModeGuardHook:
    """When mode == 'plan', blocks all mutations except plan.md / intent.md / spec.md."""

    name = "plan_mode_guard"

    def before_tool(self, ctx: HookContext) -> HookDecision:
        if ctx.mode != "plan":
            return HookDecision(allowed=True)
        if ctx.tool_name == "delegate_subagent":
            role = str(ctx.args.get("role") or "").strip()
            if role == "blind_test_writer":
                return HookDecision(
                    allowed=False,
                    reason=(
                        "[HARNESS BLOCKED: PLAN MODE] Cannot delegate mutating subagent "
                        "`blind_test_writer` while in plan mode."
                    ),
                )
            return HookDecision(allowed=True)
        if ctx.tool_name not in MUTATING_TOOLS:
            return HookDecision(allowed=True)

        target = _extract_target_path(ctx.args)
        cf_target = target.casefold()
        if ctx.tool_name == "write_artifact" and cf_target in PLAN_MODE_MUTATING_ARTIFACTS:
            return HookDecision(allowed=True)
        if ctx.tool_name in {"write_file", "edit_file"} and cf_target in PLAN_MODE_MUTATING_ARTIFACTS:
            return HookDecision(allowed=True)

        return HookDecision(
            allowed=False,
            reason=(
                f"[HARNESS BLOCKED: PLAN MODE] Cannot execute `{ctx.tool_name}` on "
                f"'{target or '(unspecified)'}' while in plan mode. Only `plan.md`, "
                "`intent.md`, and `spec.md` may be written before plan approval."
            ),
        )


class TestIntegrityLockHook:
    """Blocks modifying/deleting/weakening existing test files during repair loops."""

    name = "test_integrity_lock"

    def before_tool(self, ctx: HookContext) -> HookDecision:
        if ctx.tool_name not in MUTATING_TOOLS:
            return HookDecision(allowed=True)

        target = _extract_target_path(ctx.args)
        if not target:
            return HookDecision(allowed=True)

        if any(_is_env_name(part) for part in Path(target).parts) or ".git" in Path(target).parts:
            return HookDecision(
                allowed=False,
                reason=f"[HARNESS BLOCKED] Direct mutation of '{target}' is forbidden.",
            )

        if _is_test_target(target):
            locked_files = _snapshotted_test_files(ctx.pre_test_hashes)
            if target in locked_files:
                return HookDecision(
                    allowed=False,
                    reason=(
                        f"[HARNESS BLOCKED: TEST-INTEGRITY LOCK] Cannot modify pre-existing test/helper file "
                        f"'{target}'. Fix the implementation source code instead."
                    ),
                )
            if ctx.repair_mode:
                target_path = (ctx.workspace_dir / target).resolve()
                if target_path.exists():
                    return HookDecision(
                        allowed=False,
                        reason=(
                            f"[HARNESS BLOCKED: TEST-INTEGRITY LOCK] Cannot modify existing test file "
                            f"'{target}' during a repair loop. Fix the implementation source code instead."
                        ),
                    )
        return HookDecision(allowed=True)

    def after_tool(self, ctx: HookContext, output: str) -> HookDecision:
        if not ctx.pre_test_hashes:
            return HookDecision(allowed=True)
        if ctx.tool_name not in MUTATING_TOOLS:
            return HookDecision(allowed=True)

        ws_root = ctx.workspace_dir.resolve()
        post_hashes = snapshot_workspace_test_hashes(ws_root)
        for key, expected_hash in ctx.pre_test_hashes.items():
            if key not in post_hashes or post_hashes[key] != expected_hash:
                return HookDecision(
                    allowed=False,
                    reason=(
                        f"[HARNESS VIOLATION: TEST-INTEGRITY LOCK] Pre-existing test or helper '{key}' "
                        "was altered or removed."
                    ),
                )
        return HookDecision(allowed=True)


class PostEditKnowledgeGraphHook:
    """Refreshes .factory/knowledge_graph.json, vector store, and impacted_tests() after edits."""

    name = "post_edit_knowledge_graph"

    def after_tool(self, ctx: HookContext, output: str) -> HookDecision:
        if ctx.tool_name not in MUTATING_TOOLS:
            return HookDecision(allowed=True)
        if output.startswith(("Error", "[HARNESS BLOCKED", "Access denied", "[PERMISSION DENIED]")):
            return HookDecision(allowed=True)

        target = _extract_target_path(ctx.args)
        if target and target not in ctx.changed_files:
            ctx.changed_files.append(target)

        should_refresh_kg = _is_supported_code_file(target) or target.casefold() in PLAN_MODE_MUTATING_ARTIFACTS
        should_refresh_vs = bool(target and _is_indexable_rel_path(target))
        if not should_refresh_kg and not should_refresh_vs:
            return HookDecision(allowed=True)

        vector_updated = False
        vector_dirty = False
        if should_refresh_vs:
            try:
                vs = CodeVectorStore.for_workspace(ctx.workspace_dir)
                vs.mark_dirty(target)
                vector_dirty = True
                if _auto_embed_enabled():
                    vs_res = vs.update_file(target)
                    vector_updated = bool(vs_res.get("available"))
                    if vector_updated:
                        vector_dirty = False
            except Exception:
                vector_updated = False

        if not should_refresh_kg:
            return HookDecision(
                allowed=True,
                metadata={
                    "vector_store_dirty": vector_dirty,
                    "vector_store_updated": vector_updated,
                },
            )

        kg = CodeKnowledgeGraph.from_workspace(ctx.workspace_dir, changed_files=[target], persist=True)
        code_changed = [p for p in ctx.changed_files if _is_supported_code_file(p)]
        impacted = kg.impacted_tests(code_changed or [target])
        ctx.last_impacted_tests = impacted
        return HookDecision(
            allowed=True,
            metadata={
                "knowledge_graph_refreshed": True,
                "vector_store_dirty": vector_dirty,
                "vector_store_updated": vector_updated,
                "impacted_tests": impacted,
                "node_count": len(kg.nodes),
                "edge_count": len(kg.edges),
            },
        )


class HookRegistry:
    """Ordered registry dispatching PreToolHook and PostToolHook chains."""

    def __init__(self) -> None:
        self.pre_hooks: List[PreToolHook] = []
        self.post_hooks: List[PostToolHook] = []

    def register_pre_hook(self, hook: PreToolHook) -> None:
        self.pre_hooks.append(hook)

    def register_post_hook(self, hook: PostToolHook) -> None:
        self.post_hooks.append(hook)

    def run_pre_hooks(self, ctx: HookContext) -> HookDecision:
        merged_meta: Dict[str, Any] = {}
        for hook in self.pre_hooks:
            decision = hook.before_tool(ctx)
            merged_meta.update(decision.metadata)
            if not decision.allowed:
                return HookDecision(allowed=False, reason=decision.reason, metadata=merged_meta)
        return HookDecision(allowed=True, metadata=merged_meta)

    def run_post_hooks(self, ctx: HookContext, output: str) -> HookDecision:
        merged_meta: Dict[str, Any] = {}
        for hook in self.post_hooks:
            decision = hook.after_tool(ctx, output)
            merged_meta.update(decision.metadata)
            if not decision.allowed:
                return HookDecision(allowed=False, reason=decision.reason, metadata=merged_meta)
        return HookDecision(allowed=True, metadata=merged_meta)


def create_default_hook_registry() -> HookRegistry:
    """Build the default AI-Native SDLC HookRegistry (plan guard, test lock, KG refresh)."""
    registry = HookRegistry()
    test_lock = TestIntegrityLockHook()
    registry.register_pre_hook(PlanModeGuardHook())
    registry.register_pre_hook(test_lock)
    registry.register_post_hook(test_lock)
    registry.register_post_hook(PostEditKnowledgeGraphHook())
    return registry
