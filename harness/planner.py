"""Dynamic DAG Task-Graph Planner with JSON persistence, replanning, checkpointing, and rewind."""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
import json
from pathlib import Path
import re
import time
from typing import Any, Callable, Dict, Iterable, List, Optional, Set

from harness.hooks import HookContext, TestIntegrityLockHook
from tooling.knowledge_graph import _is_test_filename, _normalize_rel_path
from tooling.sandbox import _is_env_name, get_workspace_dir, is_pytest_control_file
from tooling.test_runner import detect_test_runner

TASK_GRAPH_REL_PATH = ".juno/task_graph.json"
VALID_TASK_STATUSES = frozenset({"pending", "in_progress", "completed", "failed", "skipped"})
_FILE_REF_RE = re.compile(r"\b([a-zA-Z0-9_./-]+\.(?:py|md|html|css|js|json|txt|yml|yaml))\b")
_NUMBERED_OR_BULLET_LINE_RE = re.compile(r"^([ \t]*)(?:\d+[.)]|[-*+]\s*(?:\[[ xX]\])?)\s+(.+)$")
_MARKDOWN_HR_RE = re.compile(r"^(?:[-*_]\s*){3,}$")
_CODE_FENCE_RE = re.compile(r"^\s*(?:```|~~~)")
MAX_PLAN_TASK_NODES = 6
_PHASE_PREFIX_RE = re.compile(
    r"^(?:(?:phase|step|stage)\s+\d+\s*[:.\-–—]\s*|\d+[.)]\s*)",
    re.IGNORECASE,
)
_BOILERPLATE_HEADLINE_RE = re.compile(
    r"^(?:"
    r"(?:inspect|explore|analyze|analyse|investigate|audit|understand|locate|read|review|verify|validate|confirm|check|run|execute)\b"
    r"(?:\s+(?:the|all|existing|code|codebase|repo|repository|source|files?|modules?|implementation|changes?|diff|fix(?:es)?|patch|tests?|unit\s+tests?|test\s+suite|suite|pytest|unittest|verification|regressions?|results?|output|everything|bug|issue|error|failure|root\s+cause|behavior|behaviour|logic|flow|structure|and|with|for|&|in|of|to|no))*"
    r"|(?:final|code|peer|self)?\s*(?:review|verification|testing|check|summary|wrap[- ]?up)"
    r")\s*[.:!?]*$",
    re.IGNORECASE,
)


@dataclass
class TaskNode:
    """Single node in a dependency DAG execution plan."""

    id: str
    title: str
    description: str = ""
    target_files: List[str] = field(default_factory=list)
    depends_on: List[str] = field(default_factory=list)
    verification_cmd: str = ""
    status: str = "pending"
    checkpoint_commit: Optional[str] = None
    attempts: int = 0
    last_error: str = ""
    replan_source: Optional[str] = None

    def __post_init__(self) -> None:
        self.id = str(self.id).strip()
        self.title = str(self.title).strip()
        self.description = str(self.description or "")
        self.target_files = [str(f).strip() for f in (self.target_files or []) if str(f).strip()]
        self.depends_on = list(dict.fromkeys(str(d).strip() for d in (self.depends_on or []) if str(d).strip()))
        self.verification_cmd = str(self.verification_cmd or "").strip()
        if self.status not in VALID_TASK_STATUSES:
            raise ValueError(f"Invalid TaskNode status '{self.status}'. Must be one of {sorted(VALID_TASK_STATUSES)}.")
        self.attempts = max(0, int(self.attempts or 0))
        self.checkpoint_commit = str(self.checkpoint_commit).strip() if self.checkpoint_commit else None
        self.last_error = str(self.last_error or "")
        self.replan_source = str(self.replan_source).strip() if self.replan_source else None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "id": self.id,
            "title": self.title,
            "description": self.description,
            "target_files": list(self.target_files),
            "depends_on": list(self.depends_on),
            "verification_cmd": self.verification_cmd,
            "status": self.status,
            "checkpoint_commit": self.checkpoint_commit,
            "attempts": self.attempts,
            "last_error": self.last_error,
            "replan_source": self.replan_source,
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "TaskNode":
        return cls(
            id=str(data["id"]),
            title=str(data.get("title") or data["id"]),
            description=str(data.get("description") or ""),
            target_files=list(data.get("target_files") or []),
            depends_on=list(data.get("depends_on") or []),
            verification_cmd=str(data.get("verification_cmd") or ""),
            status=str(data.get("status") or "pending"),
            checkpoint_commit=data.get("checkpoint_commit"),
            attempts=int(data.get("attempts") or 0),
            last_error=str(data.get("last_error") or ""),
            replan_source=data.get("replan_source"),
        )


def validate_replan_subtasks(
    nodes: List[TaskNode],
    workspace_dir: Path,
    *,
    existing_ids: Set[str],
    failed_node_id: str,
) -> None:
    """Validate proposed replan subtasks against path-confinement, test-lock, and ACL guardrails."""
    if not nodes:
        raise ValueError("Proposed replan subtasks cannot be empty.")

    root = workspace_dir.resolve()
    lock_hook = TestIntegrityLockHook()
    seen_new_ids: Set[str] = set()
    allowed_existing = existing_ids - {failed_node_id}

    for node in nodes:
        if not node.id:
            raise ValueError("Proposed subtask id cannot be empty.")
        if node.id in seen_new_ids or node.id in allowed_existing:
            raise ValueError(f"Proposed subtask id '{node.id}' collides with existing task.")
        seen_new_ids.add(node.id)
        if not node.title:
            raise ValueError(f"Proposed subtask '{node.id}' must have a title.")

        for raw_target in node.target_files:
            norm_rel = _normalize_rel_path(raw_target)
            if not norm_rel:
                raise PermissionError(f"[REPLAN BLOCKED] Empty target file in subtask '{node.id}'.")
            raw_path = root / norm_rel
            for parent in [raw_path, *raw_path.parents]:
                if parent == root:
                    break
                if parent.is_symlink():
                    raise PermissionError(f"[REPLAN BLOCKED] Symlink path '{raw_target}' is forbidden.")
            resolved = raw_path.resolve()
            if not resolved.is_relative_to(root):
                raise PermissionError(f"[REPLAN BLOCKED] '{raw_target}' escapes workspace.")

            rel_parts = [p.rstrip(". ").casefold() for p in resolved.relative_to(root).parts]
            if any(p in {".git", ".factory", ".juno"} or _is_env_name(p) for p in rel_parts):
                raise PermissionError(
                    f"[REPLAN BLOCKED] Subtask '{node.id}' cannot target protected path '{raw_target}'."
                )

            if _is_test_filename(norm_rel) or is_pytest_control_file(norm_rel):
                raise PermissionError(
                    f"[REPLAN BLOCKED: TEST-INTEGRITY LOCK] Subtask '{node.id}' cannot modify test/config file '{raw_target}'."
                )

            hook_dec = lock_hook.before_tool(
                HookContext(
                    tool_name="write_code",
                    args={"path": norm_rel, "content": ""},
                    mode="execute",
                    workspace_dir=root,
                    repair_mode=True,
                )
            )
            if not hook_dec.allowed:
                raise PermissionError(hook_dec.reason)


def parse_replan_json(
    raw_text: str,
    *,
    failed_node: TaskNode,
) -> List[TaskNode]:
    """Parse JSON array (or `{'subtasks': [...]}`) proposed by an LLM into `TaskNode` objects."""
    cleaned = (raw_text or "").strip()
    if not cleaned:
        raise ValueError("LLM replan output was empty.")

    fence_match = re.search(r"```(?:json)?\s*(.*?)```", cleaned, flags=re.IGNORECASE | re.DOTALL)
    if fence_match:
        cleaned = fence_match.group(1).strip()

    parsed = json.loads(cleaned)
    if isinstance(parsed, dict):
        items = parsed.get("subtasks") or parsed.get("tasks") or parsed.get("nodes")
    elif isinstance(parsed, list):
        items = parsed
    else:
        raise ValueError("LLM replan JSON must be a list of subtask objects.")

    if not isinstance(items, list) or not items:
        raise ValueError("LLM replan JSON did not contain any subtasks.")

    result: List[TaskNode] = []
    for idx, item in enumerate(items, start=1):
        if not isinstance(item, dict):
            raise ValueError(f"Subtask entry {idx} must be a JSON object.")
        sub_id = str(item.get("id") or f"{failed_node.id}__llm_{idx}").strip()
        title = str(item.get("title") or sub_id).strip()
        description = str(item.get("description") or "").strip()
        raw_targets = item.get("target_files") or []
        if not isinstance(raw_targets, list):
            raise ValueError(f"Subtask '{sub_id}' target_files must be a list.")
        raw_deps = item.get("depends_on") or []
        if not isinstance(raw_deps, list):
            raise ValueError(f"Subtask '{sub_id}' depends_on must be a list.")
        verify_cmd = str(item.get("verification_cmd") or "").strip()
        result.append(
            TaskNode(
                id=sub_id,
                title=title,
                description=description,
                target_files=[str(t) for t in raw_targets],
                depends_on=[str(d) for d in raw_deps],
                verification_cmd=verify_cmd,
                status="pending",
                replan_source="llm",
            )
        )
    return result


class TaskGraph:
    """Dependency DAG of TaskNodes with cycle detection, JSON persistence, replanning, and rewind."""

    def __init__(
        self,
        workspace_dir: Optional[Path | str] = None,
        nodes: Optional[Iterable[TaskNode]] = None,
        *,
        goal: str = "",
        created_at: Optional[float] = None,
        updated_at: Optional[float] = None,
    ) -> None:
        self.workspace_dir: Path = (
            Path(workspace_dir).expanduser().resolve()
            if workspace_dir is not None
            else get_workspace_dir().resolve()
        )
        self.nodes: List[TaskNode] = list(nodes) if nodes is not None else []
        self.goal: str = str(goal or "")
        now = time.time()
        self.created_at: float = float(created_at if created_at is not None else now)
        self.updated_at: float = float(updated_at if updated_at is not None else now)
        self.last_replan_source: Optional[str] = None
        self.last_replan_error: str = ""
        if self.nodes:
            self.validate()

    @property
    def storage_path(self) -> Path:
        return self.workspace_dir / TASK_GRAPH_REL_PATH

    @classmethod
    def storage_path_for(cls, workspace_dir: Path | str) -> Path:
        return Path(workspace_dir).expanduser().resolve() / TASK_GRAPH_REL_PATH

    @classmethod
    def exists(cls, workspace_dir: Path | str) -> bool:
        return cls.storage_path_for(workspace_dir).is_file()

    def _node_map(self) -> Dict[str, TaskNode]:
        return {node.id: node for node in self.nodes}

    def get_node(self, node_id: str) -> TaskNode:
        for node in self.nodes:
            if node.id == node_id:
                return node
        raise KeyError(f"TaskNode '{node_id}' not found in TaskGraph.")

    def add_node(self, node: TaskNode) -> TaskNode:
        if not node.id:
            raise ValueError("TaskNode.id cannot be empty.")
        if any(existing.id == node.id for existing in self.nodes):
            raise ValueError(f"Duplicate TaskNode id '{node.id}'.")
        self.nodes.append(node)
        self.validate()
        self.updated_at = time.time()
        return node

    def validate(self) -> None:
        """Validate node IDs, dependency references, and acyclicity (raises ValueError on error)."""
        seen: Set[str] = set()
        for node in self.nodes:
            if not node.id:
                raise ValueError("TaskNode.id cannot be empty.")
            if node.id in seen:
                raise ValueError(f"Duplicate TaskNode id '{node.id}'.")
            seen.add(node.id)

        for node in self.nodes:
            for dep in node.depends_on:
                if dep == node.id:
                    raise ValueError(f"Cycle detected in task graph: '{node.id}' depends on itself.")
                if dep not in seen:
                    raise ValueError(
                        f"TaskNode '{node.id}' depends on unknown task '{dep}'."
                    )

        self.topological_order()

    def topological_order(self) -> List[TaskNode]:
        """Return nodes in topological order; raise ValueError if the graph contains a cycle."""
        by_id = self._node_map()
        in_degree: Dict[str, int] = {node.id: len(node.depends_on) for node in self.nodes}
        dependents: Dict[str, List[str]] = {node.id: [] for node in self.nodes}
        for node in self.nodes:
            for dep in node.depends_on:
                if dep not in by_id:
                    raise ValueError(f"TaskNode '{node.id}' depends on unknown task '{dep}'.")
                dependents[dep].append(node.id)

        queue: deque[str] = deque(node.id for node in self.nodes if in_degree[node.id] == 0)
        ordered: List[TaskNode] = []
        while queue:
            cur_id = queue.popleft()
            ordered.append(by_id[cur_id])
            for child_id in dependents[cur_id]:
                in_degree[child_id] -= 1
                if in_degree[child_id] == 0:
                    queue.append(child_id)

        if len(ordered) != len(self.nodes):
            cyclic = [node.id for node in self.nodes if in_degree[node.id] > 0]
            raise ValueError(f"Cycle detected in task graph involving: {', '.join(cyclic)}")
        return ordered

    def get_ready_nodes(self) -> List[TaskNode]:
        """Return pending nodes whose dependencies are all completed (or skipped), in topological order."""
        by_id = self._node_map()
        ready: List[TaskNode] = []
        for node in self.topological_order():
            if node.status != "pending":
                continue
            if all(by_id[dep].status in {"completed", "skipped"} for dep in node.depends_on):
                ready.append(node)
        return ready

    def next_ready_node(self) -> Optional[TaskNode]:
        ready = self.get_ready_nodes()
        return ready[0] if ready else None

    def mark_in_progress(self, node_id: str) -> TaskNode:
        node = self.get_node(node_id)
        node.status = "in_progress"
        node.attempts += 1
        self.updated_at = time.time()
        return node

    def mark_completed(self, node_id: str, checkpoint_commit: Optional[str] = None) -> TaskNode:
        node = self.get_node(node_id)
        node.status = "completed"
        if checkpoint_commit:
            node.checkpoint_commit = str(checkpoint_commit).strip()
        node.last_error = ""
        self.updated_at = time.time()
        return node

    def mark_failed(self, node_id: str, error: str = "") -> TaskNode:
        node = self.get_node(node_id)
        if node.status != "in_progress":
            node.attempts += 1
        node.status = "failed"
        node.last_error = str(error or "")
        self.updated_at = time.time()
        return node

    def needs_replan(self, node_id: Optional[str] = None) -> bool:
        if node_id is not None:
            node = self.get_node(node_id)
            return node.status == "failed" and node.attempts >= 2
        return any(node.status == "failed" and node.attempts >= 2 for node in self.nodes)

    def _downstream_ids(self, root_id: str) -> Set[str]:
        dependents: Dict[str, List[str]] = {node.id: [] for node in self.nodes}
        for node in self.nodes:
            for dep in node.depends_on:
                if dep in dependents:
                    dependents[dep].append(node.id)
        visited: Set[str] = set()
        queue: deque[str] = deque(dependents.get(root_id, []))
        while queue:
            cur = queue.popleft()
            if cur in visited:
                continue
            visited.add(cur)
            queue.extend(dependents.get(cur, []))
        return visited

    def _default_replan_nodes(self, failed_node: TaskNode) -> List[TaskNode]:
        existing_ids = {n.id for n in self.nodes if n.id != failed_node.id}
        suffix_num = 1
        while True:
            diag_id = (
                f"{failed_node.id}__repair"
                if suffix_num == 1
                else f"{failed_node.id}__repair_{suffix_num}"
            )
            verify_id = (
                f"{failed_node.id}__verify"
                if suffix_num == 1
                else f"{failed_node.id}__verify_{suffix_num}"
            )
            if diag_id not in existing_ids and verify_id not in existing_ids:
                break
            suffix_num += 1

        err_hint = f" Previous error: {failed_node.last_error}" if failed_node.last_error else ""
        repair_node = TaskNode(
            id=diag_id,
            title=f"Repair: {failed_node.title}",
            description=(
                f"Diagnose root cause and implement a focused fix for '{failed_node.title}'. "
                f"{failed_node.description}{err_hint}"
            ).strip(),
            target_files=list(failed_node.target_files),
            depends_on=list(failed_node.depends_on),
            verification_cmd="",
            status="pending",
            replan_source="fallback",
        )
        verify_node = TaskNode(
            id=verify_id,
            title=f"Verify: {failed_node.title}",
            description=f"Run verification after repairing '{failed_node.title}'.",
            target_files=list(failed_node.target_files),
            depends_on=[diag_id],
            verification_cmd=failed_node.verification_cmd,
            status="pending",
            replan_source="fallback",
        )
        return [repair_node, verify_node]

    def _apply_replacement_nodes(
        self,
        failed_node: TaskNode,
        new_nodes: List[TaskNode],
    ) -> List[TaskNode]:
        """Splice `new_nodes` in place of `failed_node`, rewire dependents, and validate acyclicity."""
        new_ids = {n.id for n in new_nodes}
        for rep in new_nodes:
            if not rep.depends_on and failed_node.depends_on:
                rep.depends_on = list(failed_node.depends_on)
            if rep.status not in VALID_TASK_STATUSES:
                rep.status = "pending"

        internal_deps = {dep for rep in new_nodes for dep in rep.depends_on if dep in new_ids}
        terminal_ids = [rep.id for rep in new_nodes if rep.id not in internal_deps] or [new_nodes[-1].id]

        downstream_ids = self._downstream_ids(failed_node.id)
        snapshot_nodes = [TaskNode.from_dict(n.to_dict()) for n in self.nodes]
        updated_nodes: List[TaskNode] = []
        for node in self.nodes:
            if node.id == failed_node.id:
                updated_nodes.extend(new_nodes)
                continue
            cloned = TaskNode.from_dict(node.to_dict())
            if failed_node.id in cloned.depends_on and failed_node.id not in new_ids:
                rewired: List[str] = []
                for dep in cloned.depends_on:
                    if dep == failed_node.id:
                        rewired.extend(terminal_ids)
                    else:
                        rewired.append(dep)
                cloned.depends_on = list(dict.fromkeys(rewired))
            if cloned.id in downstream_ids and cloned.status in {"failed", "skipped"}:
                cloned.status = "pending"
                cloned.attempts = 0
                cloned.last_error = ""
            updated_nodes.append(cloned)

        self.nodes = updated_nodes
        try:
            self.validate()
        except Exception:
            self.nodes = snapshot_nodes
            raise
        return new_nodes

    def replan_failed_subgraph(
        self,
        failed_node_id: str,
        replacement_nodes: Optional[List[TaskNode]] = None,
        *,
        replanner_fn: Optional[Callable[[TaskNode, "TaskGraph"], List[TaskNode]]] = None,
        llm_replan_fn: Optional[Callable[[TaskNode, "TaskGraph"], str]] = None,
        force: bool = False,
        persist: bool = True,
    ) -> List[TaskNode]:
        """Replace a failed node (when attempts >= 2) using LLM replanning + hook guardrails or fallback."""
        failed_node = self.get_node(failed_node_id)
        if not force and failed_node.attempts < 2:
            raise ValueError(
                f"TaskNode '{failed_node_id}' has only {failed_node.attempts} attempt(s); "
                "replanning triggers at attempts >= 2."
            )

        existing_ids = {n.id for n in self.nodes}
        self.last_replan_error = ""

        if replacement_nodes is not None:
            new_nodes = list(replacement_nodes)
            validate_replan_subtasks(
                new_nodes,
                self.workspace_dir,
                existing_ids=existing_ids,
                failed_node_id=failed_node_id,
            )
            source = new_nodes[0].replan_source or "llm"
            self.last_replan_source = source
            self._apply_replacement_nodes(failed_node, new_nodes)
        elif replanner_fn is not None:
            new_nodes = list(replanner_fn(failed_node, self))
            validate_replan_subtasks(
                new_nodes,
                self.workspace_dir,
                existing_ids=existing_ids,
                failed_node_id=failed_node_id,
            )
            source = new_nodes[0].replan_source or "llm"
            self.last_replan_source = source
            self._apply_replacement_nodes(failed_node, new_nodes)
        elif llm_replan_fn is not None:
            try:
                raw_json = llm_replan_fn(failed_node, self)
                proposed = parse_replan_json(raw_json, failed_node=failed_node)
                validate_replan_subtasks(
                    proposed,
                    self.workspace_dir,
                    existing_ids=existing_ids,
                    failed_node_id=failed_node_id,
                )
                self._apply_replacement_nodes(failed_node, proposed)
                new_nodes = proposed
                self.last_replan_source = "llm"
            except Exception as exc:
                self.last_replan_error = str(exc)
                self.last_replan_source = "fallback"
                new_nodes = self._default_replan_nodes(failed_node)
                self._apply_replacement_nodes(failed_node, new_nodes)
        else:
            self.last_replan_source = "fallback"
            new_nodes = self._default_replan_nodes(failed_node)
            self._apply_replacement_nodes(failed_node, new_nodes)

        self.updated_at = time.time()
        if persist:
            self.save()
        return new_nodes

    def prepare_for_resume(self) -> List[str]:
        """Reset any interrupted `in_progress` nodes to `pending` while keeping completed nodes."""
        resumed_ids: List[str] = []
        for node in self.nodes:
            if node.status == "in_progress":
                node.status = "pending"
                resumed_ids.append(node.id)
        if resumed_ids:
            self.updated_at = time.time()
        return resumed_ids

    def rewind_to_task(self, task_id: str, *, persist: bool = True) -> TaskNode:
        """Reset nodes downstream of or ordered after `task_id` to `pending` after workspace rewind."""
        target = self.get_node(task_id)
        if not target.checkpoint_commit:
            raise ValueError(f"TaskNode '{task_id}' has no checkpoint_commit to rewind to.")

        ordered = self.topological_order()
        target_idx = next(i for i, n in enumerate(ordered) if n.id == task_id)
        downstream = self._downstream_ids(task_id)

        # Keep ancestors and earlier completed tasks; reset target's descendants and tasks after target_idx.
        ancestors: Set[str] = set()
        stack = list(target.depends_on)
        by_id = self._node_map()
        while stack:
            cur = stack.pop()
            if cur in ancestors or cur not in by_id:
                continue
            ancestors.add(cur)
            stack.extend(by_id[cur].depends_on)

        for idx, node in enumerate(ordered):
            if node.id == task_id or node.id in ancestors:
                continue
            if node.id in downstream or idx > target_idx:
                node.status = "pending"
                node.checkpoint_commit = None
                node.attempts = 0
                node.last_error = ""

        self.updated_at = time.time()
        if persist:
            self.save()
        return target

    def is_complete(self) -> bool:
        return bool(self.nodes) and all(n.status in {"completed", "skipped"} for n in self.nodes)

    def has_pending_work(self) -> bool:
        return any(n.status in {"pending", "in_progress"} for n in self.nodes)

    def checkpoints(self) -> List[Dict[str, Any]]:
        """Return ordered checkpoint records for tasks that have a saved `checkpoint_commit`."""
        return [
            {
                "id": node.id,
                "title": node.title,
                "status": node.status,
                "checkpoint_commit": node.checkpoint_commit,
                "attempts": node.attempts,
            }
            for node in self.topological_order()
            if node.checkpoint_commit
        ]

    def to_dict(self) -> Dict[str, Any]:
        counts = {status: 0 for status in VALID_TASK_STATUSES}
        for node in self.nodes:
            counts[node.status] = counts.get(node.status, 0) + 1
        return {
            "goal": self.goal,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "node_count": len(self.nodes),
            "counts": counts,
            "complete": self.is_complete(),
            "nodes": [node.to_dict() for node in self.nodes],
            "checkpoints": self.checkpoints(),
        }

    def save(self, path: Optional[Path] = None) -> Path:
        target = path or self.storage_path
        target.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "goal": self.goal,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "nodes": [node.to_dict() for node in self.nodes],
        }
        tmp_path = target.with_suffix(".tmp")
        tmp_path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
        tmp_path.replace(target)
        return target

    @classmethod
    def load(cls, workspace_dir: Path | str, path: Optional[Path] = None) -> "TaskGraph":
        ws = Path(workspace_dir).expanduser().resolve()
        target = path or cls.storage_path_for(ws)
        raw = json.loads(target.read_text(encoding="utf-8"))
        nodes = [TaskNode.from_dict(item) for item in raw.get("nodes", [])]
        return cls(
            workspace_dir=ws,
            nodes=nodes,
            goal=str(raw.get("goal") or ""),
            created_at=raw.get("created_at"),
            updated_at=raw.get("updated_at"),
        )


def _extract_file_targets(text: str) -> List[str]:
    return list(dict.fromkeys(_FILE_REF_RE.findall(text or "")))


def _extract_list_items(text: str) -> List[str]:
    """Extract only top-level bullet/numbered items, folding indented sub-bullets into parent text."""
    lines: List[tuple[int, str, Optional[str]]] = []
    in_fence = False
    list_indents: List[int] = []

    for raw_line in (text or "").splitlines():
        if _CODE_FENCE_RE.match(raw_line):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        expanded = raw_line.expandtabs(4).rstrip()
        stripped = expanded.strip()
        if not stripped or _MARKDOWN_HR_RE.match(stripped):
            lines.append((-1, "", None))
            continue
        indent = len(expanded) - len(expanded.lstrip(" "))
        match = _NUMBERED_OR_BULLET_LINE_RE.match(expanded)
        if match:
            body = match.group(2).strip()
            if body:
                list_indents.append(indent)
                lines.append((indent, expanded, body))
                continue
        lines.append((indent, expanded, None))

    if not list_indents:
        return []

    base_indent = min(list_indents)
    items: List[str] = []
    active = False
    for indent, expanded, body in lines:
        if indent < 0:
            continue
        if body is not None:
            if indent <= base_indent:
                items.append(body)
                active = True
            elif active:
                sub_line = expanded[base_indent:].rstrip()
                items[-1] = f"{items[-1]}\n{sub_line}"
        elif active and indent > base_indent and not expanded.lstrip().startswith("#"):
            items[-1] = f"{items[-1]}\n{expanded[base_indent:].rstrip()}"
        else:
            active = False
    return items


def _split_prompt_steps(prompt: str) -> List[str]:
    list_items = _extract_list_items(prompt)
    if list_items:
        return list_items

    # Split multi-clause semicolons or explicit "then" chains.
    clauses = [
        part.strip(" .")
        for part in re.split(r";|\band then\b|\bthen\b", (prompt or "").strip(), flags=re.IGNORECASE)
        if part.strip(" .")
    ]
    if len(clauses) >= 2:
        return clauses

    # Keep single-goal prose prompts intact rather than splitting on plain periods.
    cleaned = (prompt or "").strip()
    return [cleaned] if cleaned else []


def _format_verification_cmd(runner: str, test_targets: List[str]) -> str:
    if runner == "pytest":
        return f"pytest -q {' '.join(test_targets)}" if test_targets else "pytest -q"
    return (
        f"python -m unittest -v {' '.join(test_targets)}"
        if test_targets
        else "python -m unittest discover -v"
    )


def is_complex_request(prompt: str, plan_text: str = "") -> bool:
    """Return True when a prompt or `plan.md` describes multiple dependent tasks."""
    if len(_extract_list_items(plan_text)) >= 2:
        return True

    cleaned = (prompt or "").strip()
    if not cleaned:
        return False

    if len(_extract_list_items(cleaned)) >= 2:
        return True

    clauses = _split_prompt_steps(cleaned)
    if len(clauses) >= 2 and len(cleaned) >= 80:
        return True

    refs = _extract_file_targets(cleaned)
    if len(refs) >= 3:
        return True

    return False


def _is_boilerplate_step(step_text: str) -> bool:
    """Return True for pure inspection/review/verify headers with no source or headline file targets."""
    headline = (step_text or "").splitlines()[0].strip()
    cleaned = re.sub(r"[*_`]+", "", headline).strip()
    cleaned = _PHASE_PREFIX_RE.sub("", cleaned).strip()
    if not cleaned or not _BOILERPLATE_HEADLINE_RE.match(cleaned):
        return False
    # Preserve tasks that name any file directly in the headline (e.g. "Verify test_calc.py").
    if _extract_file_targets(headline):
        return False
    # Preserve tasks referencing any non-test source file anywhere in their body.
    all_targets = _extract_file_targets(step_text)
    if any(not _is_test_filename(t) for t in all_targets):
        return False
    return True


def _fold_boilerplate_and_cap_steps(
    steps: List[str],
    *,
    max_nodes: int = MAX_PLAN_TASK_NODES,
) -> List[str]:
    """Fold boilerplate phase items into adjacent concrete tasks and cap total node count."""
    if not steps:
        return []

    is_meta = [_is_boilerplate_step(s) for s in steps]
    concrete_indices = [idx for idx, meta in enumerate(is_meta) if not meta]
    if concrete_indices:
        kept = [steps[idx] for idx in concrete_indices]
        concrete_pos_by_orig = {orig_idx: pos for pos, orig_idx in enumerate(concrete_indices)}
        for orig_idx, meta in enumerate(is_meta):
            if not meta:
                continue
            # Fold inspections/reviews forward into the next concrete task when one exists;
            # otherwise fold trailing review/verify phases backward into the previous task.
            target_pos = None
            for next_orig in concrete_indices:
                if next_orig > orig_idx:
                    target_pos = concrete_pos_by_orig[next_orig]
                    break
            if target_pos is None:
                target_pos = concrete_pos_by_orig[concrete_indices[-1]]
            kept[target_pos] = f"{kept[target_pos]}\n{steps[orig_idx]}"
    else:
        kept = list(steps)

    if len(kept) > max_nodes:
        overflow = kept[max_nodes:]
        kept = kept[:max_nodes]
        kept[-1] = "\n".join([kept[-1], *overflow])
    return kept


def build_task_graph_for_prompt(
    prompt: str,
    workspace_dir: Path | str,
    *,
    plan_text: str = "",
) -> TaskGraph:
    """Decompose a prompt (or `plan.md`) into a validated dependency DAG `TaskGraph`."""
    ws = Path(workspace_dir).expanduser().resolve()
    runner = detect_test_runner(ws)
    plan_steps = _split_prompt_steps(plan_text)
    raw_steps = plan_steps if len(plan_steps) >= 2 else _split_prompt_steps(prompt)

    deduped_steps: List[str] = []
    seen_steps: Set[str] = set()
    for step in raw_steps:
        key = " ".join(step.lower().split())
        if key and key not in seen_steps:
            seen_steps.add(key)
            deduped_steps.append(step)
    deduped_steps = _fold_boilerplate_and_cap_steps(deduped_steps)
    raw_steps = deduped_steps or [prompt.strip() or "Complete workspace task"]

    nodes: List[TaskNode] = []
    prev_id: Optional[str] = None
    for idx, step_text in enumerate(raw_steps, start=1):
        node_id = f"task_{idx}"
        headline = step_text.splitlines()[0].strip() or step_text.strip()
        title = headline if len(headline) <= 72 else headline[:69].rstrip() + "..."
        targets = _extract_file_targets(step_text)
        test_targets = [
            t
            for t in targets
            if t.endswith(".py") and _is_test_filename(t)
        ]
        verify_cmd = _format_verification_cmd(runner, test_targets) if test_targets else ""
        nodes.append(
            TaskNode(
                id=node_id,
                title=title,
                description=step_text,
                target_files=targets,
                depends_on=[prev_id] if prev_id else [],
                verification_cmd=verify_cmd,
            )
        )
        prev_id = node_id

    if len(nodes) >= 2 and not any(n.verification_cmd for n in nodes):
        verify_all_cmd = _format_verification_cmd(runner, [])
        if len(nodes) < MAX_PLAN_TASK_NODES:
            all_targets = list(dict.fromkeys(f for n in nodes for f in n.target_files))
            nodes.append(
                TaskNode(
                    id=f"task_{len(nodes) + 1}",
                    title="Run final verification suite",
                    description="Verify all implemented modules and unit tests pass together.",
                    target_files=all_targets,
                    depends_on=[nodes[-1].id],
                    verification_cmd=verify_all_cmd,
                )
            )
        else:
            nodes[-1].verification_cmd = verify_all_cmd

    return TaskGraph(workspace_dir=ws, nodes=nodes, goal=prompt.strip())
