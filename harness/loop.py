"""Non-linear, artifact-driven AgenticSDLC loop with deterministic harness hooks."""

from __future__ import annotations

from dataclasses import dataclass, field
import hashlib
import os
from pathlib import Path
import re
import shlex
import subprocess
import threading
import time
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

from google import genai
from google.genai import types

from agents.base_agent import (
    _truncate_output,
    _unittest_passed,
    build_session_trace,
    call_gemini_with_retry,
    estimate_cost_usd,
    extract_usage_tokens,
)
from harness.artifacts import (
    AgenticStateStore,
    WorkspaceSnapshot,
    inspect_workspace_snapshot,
)
from harness.hooks import (
    HookContext,
    HookRegistry,
    create_default_hook_registry,
    snapshot_workspace_test_hashes,
)
from harness.planner import (
    TASK_GRAPH_REL_PATH,
    TaskGraph,
    TaskNode,
    build_task_graph_for_prompt,
    is_complex_request,
)
from harness.skills import load_skill as load_markdown_skill
from harness.subagents import spawn_subagent
from tooling.git_export import checkpoint_workspace, get_head_commit
from tooling.knowledge_graph import CodeKnowledgeGraph, _normalize_rel_path
from tooling.sandbox import (
    _is_env_name,
    get_command_timeout,
    get_gemini_api_key,
    get_workspace_dir,
)
from tooling.test_runner import (
    _make_runner_env,
    _resolve_pytest_python_and_env,
    parse_pytest_output,
    resolve_workspace_python,
    run_workspace_tests,
)
from tooling.vector_store import CodeVectorStore

ALLOWED_ARTIFACT_NAMES = {
    "intent.md": "intent.md",
    "spec.md": "spec.md",
    "plan.md": "plan.md",
    "review.md": "REVIEW.md",
    ".factory/intent.md": ".factory/intent.md",
    ".factory/spec.md": ".factory/spec.md",
    ".factory/plan.md": ".factory/plan.md",
    ".factory/review.md": ".factory/REVIEW.md",
    ".factory/01_requirements.md": ".factory/01_requirements.md",
    ".factory/02_architecture.md": ".factory/02_architecture.md",
    ".factory/03_tasks.md": ".factory/03_tasks.md",
    ".factory/06_review.md": ".factory/06_review.md",
}


@dataclass
class AgenticRunResult:
    """Structured outcome returned by `AgenticSDLC.run()` or `resume()`."""

    success: bool
    status: str  # "completed" | "awaiting_plan_approval" | "failed" | "cancelled"
    mode: str
    plan_approved: bool
    summary: str
    steps_used: int = 0
    total_tokens: int = 0
    elapsed_sec: float = 0.0
    execution_authorization: str = "no_approval"
    artifacts_touched: List[str] = field(default_factory=list)
    mode_history: List[str] = field(default_factory=list)
    events: List[Dict[str, Any]] = field(default_factory=list)
    snapshot: Dict[str, Any] = field(default_factory=dict)
    error: Optional[str] = None
    model_used: Optional[str] = None
    task_graph: Optional[Dict[str, Any]] = None
    input_tokens: int = 0
    output_tokens: int = 0
    estimated_cost_usd: float = 0.0
    trace: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "ok": self.success,
            "status": self.status,
            "mode": self.mode,
            "plan_approved": self.plan_approved,
            "execution_authorization": self.execution_authorization,
            "summary": self.summary,
            "steps_used": self.steps_used,
            "total_tokens": self.total_tokens,
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
            "estimated_cost_usd": self.estimated_cost_usd,
            "elapsed_sec": self.elapsed_sec,
            "artifacts_touched": list(self.artifacts_touched),
            "mode_history": list(self.mode_history),
            "events": list(self.events),
            "snapshot": dict(self.snapshot),
            "error": self.error,
            "model_used": self.model_used,
            "task_graph": self.task_graph,
            "trace": dict(self.trace),
        }


def _safe_ws_path(ws_root: Path, rel_path: str) -> Path:
    """Resolve `rel_path` inside `ws_root`, blocking traversal, symlinks, .git, and .env*."""
    if not rel_path or not rel_path.strip():
        raise ValueError("Path cannot be empty.")
    root = ws_root.resolve()
    raw_target = root / rel_path
    for parent in [raw_target, *raw_target.parents]:
        if parent == root:
            break
        if parent.is_symlink():
            raise ValueError(f"Access denied: Symlinks are not allowed ({parent.name}).")
    resolved = raw_target.resolve()
    if not resolved.is_relative_to(root):
        raise ValueError(f"Access denied: '{rel_path}' escapes workspace.")
    rel_parts = resolved.relative_to(root).parts
    if any(p.rstrip(". ").casefold() == ".git" for p in rel_parts):
        raise ValueError("Access denied: Direct access to .git metadata is blocked.")
    if any(_is_env_name(p) for p in rel_parts):
        raise ValueError("Access denied: Direct access to .env files is blocked.")
    return resolved


_COMPACT_HEADER_PREFIX = "[Compacted History Summary"
_FILE_REF_RE = re.compile(r"[A-Za-z0-9_./\\-]+\.(?:py|md|json|txt|html|js|css|toml|yml|yaml)")
_TEST_LINE_RE = re.compile(
    r"(?:Ran \d+ tests?.*|Exit Code:\s*-?\d+|FAILED \(.*\)|\bOK\b(?:\s*\(.*\))?|\bno tests ran\b.*|\d+\s+(?:passed|failed|errors?|skipped)(?:,\s*\d+\s+[A-Za-z_ ]+)*\s+in\s+[\d.]+s?)",
    re.IGNORECASE,
)
_ERR_HINT_RE = re.compile(
    r"(?:^Error:|\[HARNESS (?:BLOCKED|VIOLATION)[^\]]*\]|\[PERMISSION DENIED\]|AssertionError|Traceback|FAILED)",
    re.IGNORECASE,
)


def _estimate_contents_chars(contents: List[types.Content]) -> int:
    """Estimate serialized character size across Gemini `Content` turns."""
    total = 0
    for msg in contents:
        for part in getattr(msg, "parts", None) or []:
            txt = getattr(part, "text", None)
            if isinstance(txt, str):
                total += len(txt)
            fc = getattr(part, "function_call", None)
            if fc is not None:
                total += len(str(getattr(fc, "name", "") or "")) + len(str(getattr(fc, "args", "") or ""))
            fr = getattr(part, "function_response", None)
            if fr is not None:
                total += len(str(getattr(fr, "name", "") or "")) + len(str(getattr(fr, "response", "") or ""))
    return total


def _extract_result_signal(tool_name: str, result_text: str) -> str:
    """Summarize one tool response while preserving file paths, errors, and test outcomes."""
    text = result_text or ""
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    paths = list(dict.fromkeys(_FILE_REF_RE.findall(text)))[:4]
    err_lines = [ln[:140] for ln in lines if _ERR_HINT_RE.search(ln)][:2]
    verdict_lines = [ln[:120] for ln in lines if re.search(r"^(?:OK\b|FAILED\b)", ln)]
    other_test_lines = [ln[:120] for ln in lines if _TEST_LINE_RE.search(ln)]
    test_lines = list(dict.fromkeys(verdict_lines + other_test_lines))[:3]

    bits: List[str] = []
    if paths:
        bits.append("files=" + ",".join(paths))
    if test_lines:
        bits.append("tests=" + " | ".join(test_lines))
    if err_lines:
        bits.append("error=" + " | ".join(dict.fromkeys(err_lines)))
    if not bits and lines:
        if len(text) > 300:
            bits.append(f"{len(text)} chars ({len(lines)} lines)")
        else:
            bits.append(lines[0][:110])
    detail = "; ".join(bits) if bits else "ok"
    return f"- {tool_name}: {detail}"


def _summarize_compacted_segment(segment: List[types.Content], *, max_chars: int = 3500) -> str:
    """Compress older conversation turns into concise bullet points."""
    bullets: List[str] = []
    seen: Set[str] = set()
    prior_compacted = 0

    def _add_bullet(entry: str) -> None:
        cleaned = " ".join(entry.split()).strip()
        if not cleaned or cleaned in seen:
            return
        seen.add(cleaned)
        bullets.append(cleaned)

    for msg in segment:
        for part in getattr(msg, "parts", None) or []:
            txt = getattr(part, "text", None)
            if isinstance(txt, str) and txt.strip():
                if txt.lstrip().startswith(_COMPACT_HEADER_PREFIX):
                    prior_compacted += 1
                    for line in txt.splitlines():
                        line_s = line.strip()
                        if line_s.startswith("- "):
                            _add_bullet(line_s)
                else:
                    first = txt.strip().splitlines()[0][:140]
                    role = getattr(msg, "role", "msg") or "msg"
                    _add_bullet(f"- {role}: {first}")

            fc = getattr(part, "function_call", None)
            if fc is not None:
                args = dict(getattr(fc, "args", None) or {})
                target = (
                    args.get("path")
                    or args.get("file_path")
                    or args.get("name")
                    or args.get("targets")
                    or args.get("pattern")
                    or ""
                )
                target_str = f"({target})" if target else "()"
                _add_bullet(f"- call {fc.name}{str(target_str)[:80]}")

            fr = getattr(part, "function_response", None)
            if fr is not None:
                resp_obj = getattr(fr, "response", None)
                if isinstance(resp_obj, dict):
                    res_text = str(resp_obj.get("result", ""))
                else:
                    res_text = str(resp_obj or "")
                _add_bullet(_extract_result_signal(str(getattr(fr, "name", "tool")), res_text))

    header = f"{_COMPACT_HEADER_PREFIX} ({len(segment) + prior_compacted} earlier exchanges compressed)]"
    if not bullets:
        return header

    body_lines = list(bullets)
    budget = max(250, int(max_chars))
    rendered = header + "\n" + "\n".join(body_lines)
    while len(rendered) > budget and len(body_lines) > 1:
        body_lines.pop(0)
        rendered = header + "\n" + "\n".join(body_lines)
    if len(rendered) > budget:
        rendered = rendered[: budget - 3].rstrip() + "..."
    return rendered


def compact_conversation_history(
    contents: List[types.Content],
    *,
    char_threshold: int = 24000,
    turn_threshold: int = 10,
    keep_recent_turns: int = 3,
    summary_max_chars: int = 3500,
) -> Tuple[List[types.Content], bool]:
    """Keep initial task and most recent turns intact while compacting older turns when thresholds trigger."""
    if not contents:
        return [], False
    tail_count = max(1, int(keep_recent_turns)) * 2
    middle_end = len(contents) - tail_count
    if middle_end <= 1:
        return list(contents), False

    middle = contents[1:middle_end]
    # Avoid re-compacting if middle is already solely a compacted summary node
    if len(middle) == 1:
        only_parts = getattr(middle[0], "parts", None) or []
        if only_parts and str(getattr(only_parts[0], "text", "") or "").lstrip().startswith(_COMPACT_HEADER_PREFIX):
            return list(contents), False

    total_chars = _estimate_contents_chars(contents)
    max_msg_count = 1 + max(1, int(turn_threshold)) * 2
    if total_chars <= int(char_threshold) and len(contents) <= max_msg_count:
        return list(contents), False

    summary_text = _summarize_compacted_segment(middle, max_chars=summary_max_chars)
    summary_msg = types.Content(role="user", parts=[types.Part.from_text(text=summary_text)])
    compacted = [contents[0], summary_msg, *contents[middle_end:]]
    return compacted, True


class AgenticSDLC:
    """Artifact-driven, non-linear agentic SDLC harness ("The Loop")."""

    def __init__(
        self,
        workspace_dir: Optional[Path | str] = None,
        *,
        mode: str = "auto",
        plan_only: bool = False,
        max_steps: int = 50,
        hook_registry: Optional[HookRegistry] = None,
        use_planner: Optional[bool] = None,
        task_graph: Optional[TaskGraph] = None,
        history_char_threshold: int = 24000,
        history_turn_threshold: int = 10,
        compaction_keep_recent_turns: int = 3,
    ) -> None:
        self.workspace_dir: Path = (
            Path(workspace_dir).expanduser().resolve()
            if workspace_dir is not None
            else get_workspace_dir().resolve()
        )
        self.requested_mode = mode if mode in {"auto", "plan_only", "execute", "plan"} else "auto"
        self.plan_only = bool(plan_only or self.requested_mode in {"plan_only", "plan"})
        self.max_steps = max(1, int(max_steps))
        self.hook_registry = hook_registry or create_default_hook_registry()
        self.use_planner: Optional[bool] = use_planner
        self.task_graph: Optional[TaskGraph] = task_graph
        self.history_char_threshold = max(500, int(history_char_threshold))
        self.history_turn_threshold = max(2, int(history_turn_threshold))
        self.compaction_keep_recent_turns = max(1, int(compaction_keep_recent_turns))

        self.active_mode: str = "plan" if self.plan_only else "execute"
        self.plan_approved: bool = False
        self.execution_authorization: str = "plan_only" if self.plan_only else "no_approval"
        self.repair_mode: bool = False
        self.pre_test_hashes: Dict[str, str] = {}
        self.changed_files: List[str] = []
        self.last_impacted_tests: List[str] = []
        self.mode_history: List[str] = []
        self._fully_read_files: Set[str] = set()
        self._consecutive_test_failures: int = 0
        self._mutation_seq: int = 0
        self._last_read_sig: Optional[Tuple[str, Optional[int], Optional[int]]] = None
        self._last_read_mutation_seq: int = -1
        self._last_run_tests_sig: Optional[Tuple[Tuple[str, ...], bool]] = None
        self._last_run_tests_mutation_seq: int = -1
        self._last_run_tests_passed: Optional[bool] = None
        self._finished: bool = False
        self._finish_summary: str = ""
        self._finish_status: str = "completed"
        self._awaiting_auto_execution: bool = False
        self._auto_exec_finish_deferrals: int = 0
        self._last_model_used: Optional[str] = None
        self._events: List[Dict[str, Any]] = []
        self._input_tokens: int = 0
        self._output_tokens: int = 0
        self._total_tokens: int = 0
        self._estimated_cost_usd: float = 0.0
        self._subagent_traces: List[Dict[str, Any]] = []

    def _emit(
        self,
        on_event: Optional[Callable[[Dict[str, Any]], None]],
        payload: Dict[str, Any],
    ) -> None:
        self._events.append(payload)
        if on_event:
            on_event(payload)

    def _transition_mode(
        self,
        new_mode: str,
        reason: str,
        on_event: Optional[Callable[[Dict[str, Any]], None]] = None,
    ) -> None:
        if new_mode == self.active_mode:
            return
        prev = self.active_mode
        self.active_mode = new_mode
        self.mode_history.append(new_mode)
        self._emit(
            on_event,
            {
                "type": "mode_transition",
                "from": prev,
                "to": new_mode,
                "reason": reason,
            },
        )

    def _determine_initial_mode(self, snapshot: WorkspaceSnapshot) -> str:
        self.plan_approved = bool(self.plan_approved or snapshot.plan_approved)
        if self.plan_only:
            return "plan"
        if self.requested_mode == "execute":
            return "execute"
        # Non-linear auto routing: if spec.md and plan.md exist and plan is approved, jump straight to execute
        spec_exists = snapshot.artifacts.get("spec.md") and snapshot.artifacts["spec.md"].exists
        plan_exists = snapshot.artifacts.get("plan.md") and snapshot.artifacts["plan.md"].exists
        if spec_exists and plan_exists and self.plan_approved:
            return "execute"
        if plan_exists and self.plan_approved:
            return "execute"
        return "plan"

    def approve_plan(self, *, persist: bool = True) -> WorkspaceSnapshot:
        """Mark `plan.md` approved so execution can proceed or resume."""
        snapshot = inspect_workspace_snapshot(self.workspace_dir)
        plan_info = snapshot.artifacts.get("plan.md")
        plan_sha = ""
        if plan_info and plan_info.exists and plan_info.path:
            plan_text = (self.workspace_dir / plan_info.path).read_text(encoding="utf-8", errors="replace")
            plan_sha = hashlib.sha256(plan_text.encode("utf-8", errors="replace")).hexdigest()

        self.plan_approved = True
        self.plan_only = False
        self.execution_authorization = "user_approved"
        if persist:
            AgenticStateStore(self.workspace_dir).update(
                plan_approved=True,
                approved_plan_sha256=plan_sha,
                self_authored_plan_sha256="",
                approved_at=time.time(),
            )
        if self.active_mode == "plan":
            self._transition_mode("execute", reason="plan_approved")
        return inspect_workspace_snapshot(self.workspace_dir)

    def _get_vector_store(self) -> CodeVectorStore:
        return CodeVectorStore.for_workspace(self.workspace_dir)

    def _build_system_prompt(self, snapshot: WorkspaceSnapshot, prompt: str = "") -> str:
        juno_text = str(snapshot.juno_md.get("content") or "").strip()
        if len(juno_text) > 2500:
            juno_text = juno_text[:2500].rstrip() + "\n... [truncated]"

        kg = CodeKnowledgeGraph.from_workspace(self.workspace_dir, persist=False)
        vector_store = self._get_vector_store()
        matched_targets = (
            kg.select_hybrid_targets_for_prompt(prompt, vector_store=vector_store, max_files=10)
            if prompt
            else []
        )
        targets = matched_targets or (snapshot.source_files[:6] + snapshot.test_files[:4])
        kg_slice = (
            kg.get_subgraph_context(targets, depth=1, max_chars=2400)
            if targets
            else "Knowledge Graph is currently empty."
        )

        return (
            "You are Juno AI running inside an artifact-driven, non-linear AI-Native SDLC harness.\n"
            "Instead of following a rigid 1..6 stage pipeline, inspect the workspace snapshot and move "
            "non-linearly to whatever step is needed next:\n"
            "- If in `plan` mode: inspect existing code/graph via `grep_search`, `semantic_search`, and `read_file`, update `intent.md`, `spec.md`, or `plan.md` "
            "via `write_artifact`, and call `finish_turn` when `plan.md` is ready.\n"
            "- If in `execute` mode: locate code with `grep_search`, `semantic_search`, and line-ranged `read_file(path, start_line, end_line)`, "
            "apply targeted updates to existing files with `edit_file`, use `write_code` for new files (never overwrite unread/truncated files), "
            "verify with `run_tests` (targeted `impacted_tests` first, then full suite), optionally write "
            "`REVIEW.md` via `write_artifact`, and call `finish_turn` once tests pass.\n"
            "- Load specialized markdown playbooks on demand via `load_skill`, and delegate tasks to "
            "isolated subagents via `delegate_subagent` (`blind_test_writer`, `independent_reviewer`, or "
            "optional SDLC specialist roles `analyst`, `architect`, `developer`, `qa_debugger`, `writer`, `reviewer`).\n"
            "- Never modify existing `test_*.py` files while in a repair loop after a failing test; "
            "fix the implementation instead.\n\n"
            f"## Repository Context (JUNO.md)\n{juno_text}\n\n"
            f"{snapshot.to_prompt_summary()}\n\n"
            f"## Initial Knowledge Graph Slice\n{kg_slice}\n"
        )

    def _make_tools(
        self,
        on_event: Optional[Callable[[Dict[str, Any]], None]] = None,
    ) -> Dict[str, Callable[..., str]]:
        ws_root = self.workspace_dir

        def _invoke_with_hooks(
            tool_name: str,
            args: Dict[str, Any],
            fn: Callable[[], str],
        ) -> str:
            ctx = HookContext(
                tool_name=tool_name,
                args=args,
                mode=self.active_mode,
                workspace_dir=ws_root,
                repair_mode=self.repair_mode,
                plan_approved=self.plan_approved,
                pre_test_hashes=self.pre_test_hashes,
                changed_files=self.changed_files,
                last_impacted_tests=self.last_impacted_tests,
            )
            pre = self.hook_registry.run_pre_hooks(ctx)
            if not pre.allowed:
                return pre.reason

            output = fn()

            post = self.hook_registry.run_post_hooks(ctx, output)
            self.last_impacted_tests = list(ctx.last_impacted_tests)
            if not post.allowed:
                return f"{output}\n{post.reason}"
            impacted = post.metadata.get("impacted_tests")
            if impacted:
                output += f"\n[KG] Impacted tests: {', '.join(impacted)}"
            return output

        def read_file(
            path: str,
            start_line: Optional[int] = None,
            end_line: Optional[int] = None,
        ) -> str:
            """Read a UTF-8 file (or 1-based inclusive line range) inside the workspace."""
            norm_rel = _normalize_rel_path(path)
            s_norm = int(start_line) if start_line is not None else None
            e_norm = int(end_line) if end_line is not None else None
            read_sig = (norm_rel, s_norm, e_norm)

            def _run() -> str:
                if (
                    read_sig == self._last_read_sig
                    and self._last_read_mutation_seq == self._mutation_seq
                ):
                    range_label = (
                        f" (lines {s_norm if s_norm is not None else 1}-{e_norm if e_norm is not None else 'end'})"
                        if (s_norm is not None or e_norm is not None)
                        else ""
                    )
                    return (
                        f"Already read '{norm_rel}'{range_label} with no edits since. "
                        "Use the content already in context, read a different line range, "
                        "make a targeted edit, or call finish_turn."
                    )
                try:
                    target = _safe_ws_path(ws_root, norm_rel)
                    if not target.is_file():
                        return f"Error: File '{path}' not found."
                    raw = target.read_bytes()
                    if b"\x00" in raw[:1024]:
                        return f"Error: '{path}' is a binary file."
                    text = raw.decode("utf-8", errors="replace")
                    max_chars = 6000
                    if start_line is not None or end_line is not None:
                        lines = text.splitlines()
                        total_lines = len(lines)
                        s = max(1, int(start_line)) if start_line is not None else 1
                        e = min(total_lines, int(end_line)) if end_line is not None else total_lines
                        if total_lines == 0 or s > e:
                            if total_lines == 0 and s == 1:
                                self._fully_read_files.add(norm_rel)
                            self._last_read_sig = read_sig
                            self._last_read_mutation_seq = self._mutation_seq
                            return f"# {norm_rel} (0 lines in range {s}-{e} of {total_lines})"
                        numbered = "\n".join(f"{idx}: {lines[idx - 1]}" for idx in range(s, e + 1))
                        payload = f"# {norm_rel} (lines {s}-{e} of {total_lines})\n{numbered}"
                        truncated_out = _truncate_output(payload, max_chars=max_chars)
                        if s == 1 and e >= total_lines and len(payload) <= max_chars:
                            self._fully_read_files.add(norm_rel)
                        else:
                            self._fully_read_files.discard(norm_rel)
                        self._last_read_sig = read_sig
                        self._last_read_mutation_seq = self._mutation_seq
                        return truncated_out

                    if len(text) <= max_chars:
                        self._fully_read_files.add(norm_rel)
                    else:
                        self._fully_read_files.discard(norm_rel)
                    self._last_read_sig = read_sig
                    self._last_read_mutation_seq = self._mutation_seq
                    return _truncate_output(text, max_chars=max_chars)
                except Exception as exc:
                    return f"Error reading '{path}': {exc}"

            return _invoke_with_hooks(
                "read_file",
                {"path": norm_rel, "start_line": start_line, "end_line": end_line},
                _run,
            )

        def grep_search(pattern: str, path: str = ".") -> str:
            """Search UTF-8 workspace files for `pattern` (regex or literal), returning `file:line: text`."""
            norm_scope = _normalize_rel_path(path or ".") or "."

            def _run() -> str:
                if not pattern:
                    return "Error: pattern cannot be empty."
                try:
                    target = _safe_ws_path(ws_root, norm_scope)
                    try:
                        regex = re.compile(pattern)
                    except re.error:
                        regex = re.compile(re.escape(pattern))

                    files_to_scan: List[Path] = []
                    if target.is_file():
                        files_to_scan.append(target)
                    elif target.is_dir():
                        for root, dirs, files in os.walk(target):
                            dirs[:] = sorted(
                                d
                                for d in dirs
                                if d not in {".git", ".venv", "venv", "__pycache__", "node_modules", ".pytest_cache"}
                                and not _is_env_name(d)
                            )
                            for fname in sorted(files):
                                if _is_env_name(fname):
                                    continue
                                fpath = Path(root) / fname
                                if not fpath.is_symlink():
                                    files_to_scan.append(fpath)
                    else:
                        return f"Error: Path '{path}' not found."

                    matches: List[str] = []
                    for fpath in files_to_scan:
                        try:
                            raw = fpath.read_bytes()
                            if b"\x00" in raw[:1024]:
                                continue
                            rel = fpath.relative_to(ws_root).as_posix()
                            for lineno, line in enumerate(raw.decode("utf-8", errors="replace").splitlines(), 1):
                                if regex.search(line):
                                    matches.append(f"{rel}:{lineno}: {line}")
                                    if len(matches) >= 100:
                                        break
                        except OSError:
                            continue
                        if len(matches) >= 100:
                            break
                    if not matches:
                        return f"No matches found for '{pattern}' in '{norm_scope}'."
                    return _truncate_output("\n".join(matches), max_chars=6000)
                except Exception as exc:
                    return f"Error searching '{path}': {exc}"

            return _invoke_with_hooks("grep_search", {"pattern": pattern, "path": norm_scope}, _run)

        def list_files(directory: str = ".") -> str:
            """List files inside the workspace excluding .git, __pycache__, .venv, and .env*."""
            def _run() -> str:
                try:
                    target = _safe_ws_path(ws_root, directory or ".")
                    if not target.is_dir():
                        return f"Error: Directory '{directory}' not found."
                    entries: List[str] = []
                    for root, dirs, files in os.walk(target):
                        dirs[:] = sorted(
                            d
                            for d in dirs
                            if d not in {".git", ".venv", "venv", "__pycache__", "node_modules", ".pytest_cache"}
                            and not _is_env_name(d)
                        )
                        rel_root = Path(root).relative_to(ws_root)
                        for f in sorted(files):
                            if _is_env_name(f):
                                continue
                            entries.append((rel_root / f).as_posix())
                    return "\n".join(entries) if entries else "Workspace is empty."
                except Exception as exc:
                    return f"Error listing files: {exc}"

            return _invoke_with_hooks("list_files", {"directory": directory}, _run)

        def query_knowledge_graph(targets: List[str], depth: int = 1, max_chars: int = 6000) -> str:
            """Query the AST CodeKnowledgeGraph for a token-bounded dependency subgraph."""
            def _run() -> str:
                kg = CodeKnowledgeGraph.from_workspace(ws_root, persist=False)
                return kg.get_subgraph_context(targets=targets, depth=depth, max_chars=max_chars)

            return _invoke_with_hooks(
                "query_knowledge_graph",
                {"targets": targets, "depth": depth, "max_chars": max_chars},
                _run,
            )

        def semantic_search(query: str, top_k: int = 5) -> str:
            """Search workspace code and documentation semantically by natural-language intent."""
            def _run() -> str:
                try:
                    vs = self._get_vector_store()
                    hits = vs.search_semantic(query, top_k=top_k)
                    if not hits and not vs.last_error and vs.available:
                        vs.index_workspace()
                        hits = vs.search_semantic(query, top_k=top_k)
                    if not hits:
                        if vs.last_error:
                            return (
                                f"Semantic search unavailable ({vs.last_error}); "
                                "use `grep_search` or `query_knowledge_graph` instead."
                            )
                        return f"No semantic matches found for '{query}'."
                    lines = [f"### Semantic Search Results ({len(hits)} hits)"]
                    for idx, h in enumerate(hits, 1):
                        sym = f" `{h['symbol']}`" if h.get("symbol") else ""
                        lines.append(
                            f"{idx}. `{h['file_path']}:{h['start_line']}-{h['end_line']}`{sym} (score={h['score']:.4f})"
                        )
                    return "\n".join(lines)
                except Exception as exc:
                    return f"Semantic search unavailable ({exc}); use `grep_search` instead."

            return _invoke_with_hooks(
                "semantic_search",
                {"query": query, "top_k": top_k},
                _run,
            )

        def write_artifact(name: str, content: str) -> str:
            """Write an SDLC artifact (intent.md, spec.md, plan.md, or REVIEW.md)."""
            norm_input = _normalize_rel_path(name)
            canonical_rel = ALLOWED_ARTIFACT_NAMES.get(norm_input.casefold())
            if not canonical_rel:
                return (
                    f"Error: Unsupported artifact '{name}'. "
                    "Allowed artifacts: intent.md, spec.md, plan.md, REVIEW.md."
                )

            def _run() -> str:
                try:
                    target = _safe_ws_path(ws_root, canonical_rel)
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_text(content, encoding="utf-8")
                    if Path(canonical_rel).name.lower() == "plan.md":
                        plan_sha = hashlib.sha256(content.encode("utf-8", errors="replace")).hexdigest()
                        # Never allow agent-authored plan writes to mark plan_approved = True.
                        AgenticStateStore(ws_root).update(self_authored_plan_sha256=plan_sha)
                        if not self.plan_approved:
                            AgenticStateStore(ws_root).update(plan_approved=False)
                        if not self.plan_only and self.active_mode == "plan":
                            if self.plan_approved:
                                reason = "plan_revised"
                                self.execution_authorization = "user_approved"
                            else:
                                reason = "auto_no_approval"
                                self.execution_authorization = "no_approval"
                                self._awaiting_auto_execution = True
                                self._auto_exec_finish_deferrals = 0
                            self._transition_mode("execute", reason=reason, on_event=on_event)
                            if reason == "auto_no_approval":
                                return (
                                    f"Successfully wrote artifact '{canonical_rel}' ({len(content)} chars). "
                                    "Mode transitioned to execute (auto_no_approval); continue immediately "
                                    "with code edits and tests before calling finish_turn."
                                )
                    return f"Successfully wrote artifact '{canonical_rel}' ({len(content)} chars)."
                except Exception as exc:
                    return f"Error writing artifact '{canonical_rel}': {exc}"

            return _invoke_with_hooks("write_artifact", {"name": canonical_rel, "content": content}, _run)

        def edit_file(path: str, old_str: str, new_str: str) -> str:
            """Replace an exact unique string slice (`old_str` -> `new_str`) in an existing workspace file."""
            norm_rel = _normalize_rel_path(path)

            def _run() -> str:
                try:
                    if norm_rel.casefold() in {".factory"} or norm_rel.casefold().startswith(".factory/"):
                        return "Error: Use write_artifact for SDLC artifacts, not edit_file on .factory/."
                    target = _safe_ws_path(ws_root, norm_rel)
                    if not target.is_file():
                        return f"Error: File '{norm_rel}' not found."
                    raw = target.read_bytes()
                    if b"\x00" in raw[:1024]:
                        return f"Error: '{norm_rel}' is a binary file."
                    if not old_str:
                        return "Error: old_str cannot be empty."
                    text = raw.decode("utf-8", errors="replace")
                    match_text = text
                    match_old = old_str
                    match_new = new_str
                    preserve_crlf = False
                    count = match_text.count(match_old)
                    if count == 0 and "\r\n" in text:
                        preserve_crlf = True
                        match_text = text.replace("\r\n", "\n")
                        match_old = old_str.replace("\r\n", "\n")
                        match_new = new_str.replace("\r\n", "\n")
                        count = match_text.count(match_old)
                    if count == 0:
                        return f"Error: old_str not found in '{norm_rel}'. Use read_file/grep_search to inspect exact text."
                    if count > 1:
                        return (
                            f"Error: old_str matched {count} locations in '{norm_rel}'. "
                            "Include more surrounding lines to make the match unique."
                        )
                    updated = match_text.replace(match_old, match_new, 1)
                    if preserve_crlf:
                        updated = updated.replace("\n", "\r\n")
                    target.write_bytes(updated.encode("utf-8"))
                    if len(updated) <= 6000 and norm_rel in self._fully_read_files:
                        self._fully_read_files.add(norm_rel)
                    elif len(updated) > 6000:
                        self._fully_read_files.discard(norm_rel)
                    self._mutation_seq += 1
                    self._awaiting_auto_execution = False
                    return f"Successfully edited code file '{norm_rel}' ({len(old_str)} -> {len(new_str)} chars)."
                except Exception as exc:
                    return f"Error editing code file '{norm_rel}': {exc}"

            return _invoke_with_hooks(
                "edit_file",
                {"path": norm_rel, "old_str": old_str, "new_str": new_str},
                _run,
            )

        def write_code(path: str, content: str) -> str:
            """Write a new source/test file, or overwrite a small file already read in full during this session."""
            norm_rel = _normalize_rel_path(path)

            def _run() -> str:
                try:
                    target = _safe_ws_path(ws_root, norm_rel)
                    if norm_rel.casefold() in {".factory"} or norm_rel.casefold().startswith(".factory/"):
                        return "Error: Use write_artifact for SDLC artifacts, not write_code on .factory/."
                    if target.exists() and norm_rel not in self._fully_read_files:
                        return (
                            f"Error: Refusing to overwrite existing file '{norm_rel}' with write_code because it has not "
                            "been fully read in this session (or exceeded read truncation). Use `edit_file` for targeted "
                            f"updates or inspect the complete file via `read_file('{norm_rel}')` first."
                        )
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_text(content, encoding="utf-8")
                    if len(content) <= 6000:
                        self._fully_read_files.add(norm_rel)
                    else:
                        self._fully_read_files.discard(norm_rel)
                    self._mutation_seq += 1
                    self._awaiting_auto_execution = False
                    return f"Successfully wrote code file '{norm_rel}' ({len(content)} chars)."
                except Exception as exc:
                    return f"Error writing code file '{norm_rel}': {exc}"

            return _invoke_with_hooks("write_code", {"path": norm_rel, "content": content}, _run)

        def run_tests(targets: Optional[List[str]] = None, full: bool = False) -> str:
            """Run impacted tests or the full test suite (`pytest` or `unittest`) inside the workspace."""
            def _run() -> str:
                candidates = targets if (targets and not full) else (None if full else self.last_impacted_tests)
                norm_candidates = tuple(
                    sorted(_normalize_rel_path(t) for t in (candidates or []) if str(t).strip())
                )
                test_sig = (norm_candidates, bool(full))
                if (
                    test_sig == self._last_run_tests_sig
                    and self._last_run_tests_mutation_seq == self._mutation_seq
                ):
                    if self._last_run_tests_passed is False:
                        self._consecutive_test_failures += 1
                        if self._consecutive_test_failures >= 2 and self.active_mode == "execute":
                            self._transition_mode(
                                "plan",
                                reason="repeated_test_failure",
                                on_event=on_event,
                            )
                    return (
                        "Tests already ran with no code changes since; "
                        "make a targeted edit or call finish_turn."
                    )
                result = run_workspace_tests(
                    ws_root,
                    targets=candidates,
                    full=full,
                    timeout_sec=get_command_timeout(60),
                )
                passed = bool(result["ok"])
                self._last_run_tests_sig = test_sig
                self._last_run_tests_mutation_seq = self._mutation_seq
                self._last_run_tests_passed = passed
                output = str(result["output"])
                AgenticStateStore(ws_root).update(
                    last_test_status={
                        "passed": passed,
                        "runner": result["runner"],
                        "counts": {
                            "passed": result["passed"],
                            "failed": result["failed"],
                            "errors": result["errors"],
                            "skipped": result["skipped"],
                        },
                        "exit_code": result["exit_code"],
                        "targets": result["targets"],
                        "summary": result["summary"],
                        "failure_output": result["failure_output"],
                    }
                )
                if passed:
                    self._consecutive_test_failures = 0
                    self.repair_mode = False
                else:
                    self._consecutive_test_failures += 1
                    if not self.repair_mode:
                        self.repair_mode = True
                        for k, v in snapshot_workspace_test_hashes(ws_root).items():
                            self.pre_test_hashes.setdefault(k, v)
                    if self._consecutive_test_failures >= 2 and self.active_mode == "execute":
                        self._transition_mode(
                            "plan",
                            reason="repeated_test_failure",
                            on_event=on_event,
                        )
                return _truncate_output(output, max_chars=4000)

            return _invoke_with_hooks("run_tests", {"targets": targets or [], "full": full}, _run)

        def load_skill(name: str) -> str:
            """Load a reusable markdown skill playbook from `.juno/skills/<name>.md` or built-ins."""
            def _run() -> str:
                try:
                    skill = load_markdown_skill(name, workspace_dir=ws_root)
                    return f"# Skill `{skill['name']}` ({skill['source']})\n\n{skill['content']}"
                except Exception as exc:
                    return f"Error loading skill '{name}': {exc}"

            return _invoke_with_hooks("load_skill", {"name": name}, _run)

        def delegate_subagent(role: str, prompt: str, max_steps: int = 12) -> str:
            """Delegate a task to a scoped subagent (`blind_test_writer`, `independent_reviewer`, or SDLC role)."""
            def _run() -> str:
                sub_res = spawn_subagent(
                    role=role,
                    workspace_dir=ws_root,
                    prompt=prompt,
                    max_steps=max_steps,
                    on_event=on_event,
                )
                self._subagent_traces.append(sub_res.to_trace_dict())
                if sub_res.files_written:
                    self._mutation_seq += 1
                self._awaiting_auto_execution = False
                for fpath in sub_res.files_written:
                    if fpath not in self.changed_files:
                        self.changed_files.append(fpath)
                if any(p.endswith(".py") for p in sub_res.files_written):
                    kg = CodeKnowledgeGraph.from_workspace(ws_root, persist=True)
                    self.last_impacted_tests = kg.impacted_tests(self.changed_files)
                written = ", ".join(sub_res.files_written) if sub_res.files_written else "none"
                blocked = f" | Blocked: {len(sub_res.blocked_actions)}" if sub_res.blocked_actions else ""
                return (
                    f"Subagent `{role}` finished (ok={sub_res.success}, files_written={written}{blocked}):\n"
                    f"{sub_res.summary}"
                )

            return _invoke_with_hooks(
                "delegate_subagent",
                {"role": role, "prompt": prompt, "max_steps": max_steps},
                _run,
            )

        def finish_turn(summary: str, status: str = "completed") -> str:
            """Finish the current agentic turn with a concise summary."""
            def _run() -> str:
                if (
                    not self.plan_only
                    and self._awaiting_auto_execution
                    and self._auto_exec_finish_deferrals < 1
                    and status != "failed"
                ):
                    self._auto_exec_finish_deferrals += 1
                    return (
                        "[AUTO LOOP] Mode transitioned from plan to execute (auto_no_approval). "
                        "Do not finish right after writing plan.md; proceed to implement the fix "
                        "and run verification tests before calling finish_turn."
                    )
                self._awaiting_auto_execution = False
                self._finished = True
                self._finish_summary = summary.strip() or "Turn completed."
                if self.plan_only:
                    self._finish_status = "awaiting_plan_approval"
                elif status in {"completed", "awaiting_plan_approval", "failed"}:
                    self._finish_status = status
                else:
                    self._finish_status = "completed"
                return f"Turn finished ({self._finish_status})."

            return _invoke_with_hooks("finish_turn", {"summary": summary, "status": status}, _run)

        return {
            "read_file": read_file,
            "grep_search": grep_search,
            "list_files": list_files,
            "query_knowledge_graph": query_knowledge_graph,
            "semantic_search": semantic_search,
            "load_skill": load_skill,
            "delegate_subagent": delegate_subagent,
            "write_artifact": write_artifact,
            "edit_file": edit_file,
            "write_code": write_code,
            "run_tests": run_tests,
            "finish_turn": finish_turn,
        }

    def _call_gemini(
        self,
        client: genai.Client,
        system_prompt: str,
        contents: List[types.Content],
        tool_decls: List[types.Tool],
    ) -> types.GenerateContentResponse:
        response, _model_name = call_gemini_with_retry(
            client,
            system_instruction=system_prompt,
            contents=contents,
            tool_config=tool_decls,
            role="AgenticSDLC",
            on_model_attempt=lambda m: setattr(self, "_last_model_used", m),
        )
        return response

    def _run_verification_cmd(self, cmd: str) -> Tuple[bool, str]:
        """Run a TaskNode's deterministic verification command inside `self.workspace_dir`."""
        cleaned = (cmd or "").strip()
        if not cleaned:
            return True, ""
        parts = shlex.split(cleaned, posix=True)
        if not parts:
            return True, ""

        py_exe, venv_dir = resolve_workspace_python(self.workspace_dir)
        run_env = _make_runner_env(venv_dir)
        is_pytest_cmd = (
            parts[0].lower() in {"pytest", "pytest.exe"}
            or (len(parts) >= 3 and parts[1] == "-m" and parts[2] == "pytest")
            or "pytest" in parts
        )
        if is_pytest_cmd:
            resolved_py, resolved_env = _resolve_pytest_python_and_env(py_exe, run_env)
            if resolved_py is None:
                return False, "Verification error: pytest is not installed in the active Python environment."
            run_env = resolved_env
            if parts[0].lower() in {"pytest", "pytest.exe"}:
                parts = [resolved_py, "-m", "pytest", *parts[1:]]
            elif parts[0].lower() in {"python", "python3"}:
                parts[0] = resolved_py
        elif parts[0].lower() in {"python", "python3"}:
            parts[0] = py_exe

        timeout_sec = get_command_timeout(60)
        try:
            res = subprocess.run(
                parts,
                cwd=str(self.workspace_dir),
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=timeout_sec,
                env=run_env,
            )
            output = f"Exit Code: {res.returncode}\n"
            if res.stdout:
                output += f"STDOUT:\n{res.stdout}\n"
            if res.stderr:
                output += f"STDERR:\n{res.stderr}\n"
        except subprocess.TimeoutExpired:
            return False, f"Verification timed out after {timeout_sec} seconds."
        except Exception as exc:
            return False, f"Verification error: {exc}"

        if is_pytest_cmd:
            return bool(parse_pytest_output(output, exit_code=res.returncode)["ok"]), output.strip()
        if "unittest" in parts:
            return _unittest_passed(output), output.strip()
        return res.returncode == 0, output.strip()

    def _checkpoint_task(self, node: TaskNode) -> Optional[str]:
        """Create a git checkpoint commit in `self.workspace_dir` for a completed TaskNode."""
        checkpoint_workspace(f"task {node.id}: {node.title}", workspace_dir=self.workspace_dir)
        return get_head_commit(workspace_dir=self.workspace_dir)

    def _run_react_turns(
        self,
        client: genai.Client,
        system_prompt: str,
        contents: List[types.Content],
        tool_map: Dict[str, Callable[..., str]],
        tool_decls: List[types.Tool],
        *,
        max_steps_budget: int,
        on_event: Optional[Callable[[Dict[str, Any]], None]] = None,
        cancel_event: Optional[threading.Event] = None,
    ) -> Tuple[int, int, str, bool]:
        """Execute up to `max_steps_budget` ReAct turns; return (steps_used, tokens, summary, cancelled)."""
        self._finished = False
        self._finish_summary = ""
        self._finish_status = "completed"
        self._awaiting_auto_execution = False
        self._auto_exec_finish_deferrals = 0
        self._last_read_sig = None
        self._last_read_mutation_seq = -1
        self._last_run_tests_sig = None
        self._last_run_tests_mutation_seq = -1
        self._last_run_tests_passed = None
        wrap_up_nudged = False
        steps_used = 0
        total_tokens = 0
        final_summary = ""

        for step in range(1, max(1, max_steps_budget) + 1):
            if cancel_event is not None and cancel_event.is_set():
                return steps_used, total_tokens, final_summary, True

            steps_used = step
            before_chars = _estimate_contents_chars(contents)
            before_msgs = len(contents)
            compacted, did_compact = compact_conversation_history(
                contents,
                char_threshold=self.history_char_threshold,
                turn_threshold=self.history_turn_threshold,
                keep_recent_turns=self.compaction_keep_recent_turns,
            )
            if did_compact:
                contents[:] = compacted
                self._last_read_sig = None
                self._last_read_mutation_seq = -1
                self._emit(
                    on_event,
                    {
                        "type": "history_compacted",
                        "before_chars": before_chars,
                        "after_chars": _estimate_contents_chars(contents),
                        "before_messages": before_msgs,
                        "after_messages": len(contents),
                    },
                )
            if not wrap_up_nudged and max_steps_budget >= 2 and step == max_steps_budget - 1:
                wrap_up_nudged = True
                contents.append(
                    types.Content(
                        role="user",
                        parts=[
                            types.Part.from_text(
                                text=(
                                    f"[STEP BUDGET] Only 2 steps remain in this turn (step {step}/{max_steps_budget}). "
                                    "Stop exploring and call `finish_turn` now with your current verified work."
                                )
                            )
                        ],
                    )
                )
            response = self._call_gemini(client, system_prompt, contents, tool_decls)
            in_tok, out_tok, tot_tok = extract_usage_tokens(getattr(response, "usage_metadata", None))
            self._input_tokens += in_tok
            self._output_tokens += out_tok
            self._total_tokens += tot_tok
            total_tokens += tot_tok
            self._estimated_cost_usd += estimate_cost_usd(self._last_model_used, in_tok, out_tok)

            candidate = response.candidates[0] if response.candidates else None
            if not candidate or not candidate.content:
                break
            contents.append(candidate.content)

            fn_calls = [
                p.function_call
                for p in (candidate.content.parts or [])
                if getattr(p, "function_call", None) is not None
            ]

            if not fn_calls:
                if (
                    not self.plan_only
                    and self._awaiting_auto_execution
                    and self._auto_exec_finish_deferrals < 1
                ):
                    self._auto_exec_finish_deferrals += 1
                    contents.append(
                        types.Content(
                            role="user",
                            parts=[
                                types.Part.from_text(
                                    text=(
                                        "[AUTO LOOP] Mode transitioned from plan to execute (auto_no_approval). "
                                        "Continue straight into execution: edit the relevant files and run tests "
                                        "before finishing."
                                    )
                                )
                            ],
                        )
                    )
                    continue
                text_parts = [
                    p.text for p in (candidate.content.parts or []) if getattr(p, "text", None)
                ]
                final_summary = "\n".join(text_parts).strip()
                break

            response_parts: List[types.Part] = []
            for fc in fn_calls:
                fn_name = fc.name
                fn_args = dict(fc.args) if fc.args else {}
                self._emit(
                    on_event,
                    {
                        "type": "tool_call",
                        "mode": self.active_mode,
                        "tool": fn_name,
                        "args": fn_args,
                    },
                )
                handler = tool_map.get(fn_name)
                if handler is None:
                    result_text = f"Error: Unknown tool '{fn_name}'."
                else:
                    try:
                        result_text = handler(**fn_args)
                    except TypeError as exc:
                        result_text = f"Error calling '{fn_name}': {exc}"
                self._emit(
                    on_event,
                    {
                        "type": "tool_result",
                        "mode": self.active_mode,
                        "tool": fn_name,
                        "output": result_text,
                    },
                )
                response_parts.append(
                    types.Part.from_function_response(
                        name=fn_name,
                        response={"result": result_text},
                    )
                )

            contents.append(types.Content(role="user", parts=response_parts))
            if self._finished:
                final_summary = self._finish_summary
                break

        return steps_used, total_tokens, final_summary, False

    def _resolve_task_graph(
        self,
        prompt: str,
        snapshot: WorkspaceSnapshot,
        *,
        task_graph: Optional[TaskGraph] = None,
        use_planner: Optional[bool] = None,
    ) -> Tuple[Optional[TaskGraph], bool]:
        """Resolve explicit, persisted (resumed), or newly decomposed TaskGraph when applicable."""
        if task_graph is not None:
            task_graph.workspace_dir = self.workspace_dir
            task_graph.prepare_for_resume()
            task_graph.save()
            return task_graph, False
        if self.task_graph is not None:
            self.task_graph.workspace_dir = self.workspace_dir
            self.task_graph.prepare_for_resume()
            self.task_graph.save()
            return self.task_graph, False

        effective = self.use_planner if use_planner is None else use_planner
        if effective is False:
            return None, False

        if TaskGraph.exists(self.workspace_dir):
            try:
                loaded = TaskGraph.load(self.workspace_dir)
                if not loaded.is_complete():
                    loaded.prepare_for_resume()
                    loaded.save()
                    return loaded, True
            except Exception:
                pass

        plan_text = ""
        plan_info = snapshot.artifacts.get("plan.md")
        if plan_info and plan_info.exists and plan_info.path:
            plan_text = (self.workspace_dir / plan_info.path).read_text(encoding="utf-8", errors="replace")

        if effective is True or (effective is None and is_complex_request(prompt, plan_text)):
            built = build_task_graph_for_prompt(prompt, self.workspace_dir, plan_text=plan_text)
            built.save()
            return built, False
        return None, False

    def _build_node_prompt(self, graph: TaskGraph, node: TaskNode) -> str:
        targets_str = ", ".join(node.target_files) if node.target_files else "(determine from context)"
        deps_str = ", ".join(node.depends_on) if node.depends_on else "none"
        err_note = f"\nPrevious Attempt Error:\n{node.last_error}\n" if node.last_error else ""
        return (
            f"Execute Task `{node.id}` ({node.title}) in `{self.active_mode}` mode.\n"
            f"Overall Goal: {graph.goal}\n"
            f"Description: {node.description}\n"
            f"Target Files: {targets_str}\n"
            f"Dependencies Completed: {deps_str}\n"
            f"Verification Command: {node.verification_cmd or 'none'}\n"
            f"{err_note}"
            "Complete this task node using the workspace tools and call `finish_turn` when ready."
        )

    def _propose_replan_json(
        self,
        client: genai.Client,
        failed_node: TaskNode,
        graph: TaskGraph,
    ) -> str:
        """Ask Gemini to propose JSON recovery subtasks using workspace files and KG context."""
        ws_files: List[str] = []
        if self.workspace_dir.is_dir():
            for root, dirs, files in os.walk(self.workspace_dir):
                dirs[:] = sorted(
                    d
                    for d in dirs
                    if d not in {".git", ".venv", "venv", "__pycache__", "node_modules", ".pytest_cache"}
                    and not _is_env_name(d)
                )
                rel_root = Path(root).relative_to(self.workspace_dir)
                for fname in sorted(files):
                    if _is_env_name(fname):
                        continue
                    ws_files.append((rel_root / fname).as_posix())

        kg = CodeKnowledgeGraph.from_workspace(self.workspace_dir, persist=False)
        targets = failed_node.target_files or [f for f in ws_files if f.endswith(".py")][:4]
        kg_ctx = (
            kg.get_subgraph_context(targets, depth=1, max_chars=2000)
            if targets
            else "Knowledge Graph is empty."
        )

        replan_sys = (
            "You are Juno AI's recovery planner. Output ONLY a valid JSON array of replacement "
            "subtask objects (no prose, no markdown outside JSON). Each object must have keys: "
            '"id", "title", "description", "target_files", "depends_on", "verification_cmd". '
            "Never propose subtasks whose target_files modify test_*.py, *_test.py, .factory/, .git/, or .env*."
        )
        replan_user = (
            f"Overall Goal: {graph.goal}\n"
            f"Failed Task: id={failed_node.id!r}, title={failed_node.title!r}, attempts={failed_node.attempts}\n"
            f"Description: {failed_node.description}\n"
            f"Target Files: {failed_node.target_files}\n"
            f"Verification Cmd: {failed_node.verification_cmd or 'none'}\n"
            f"Last Error:\n{failed_node.last_error or '(none)'}\n\n"
            f"Workspace Files:\n{chr(10).join(ws_files[:60]) or '(empty)'}\n\n"
            f"Knowledge Graph Context:\n{kg_ctx}\n\n"
            "Propose 1-3 concrete replacement subtasks to fix the failure without modifying any test files."
        )
        contents = [types.Content(role="user", parts=[types.Part.from_text(text=replan_user)])]
        response = self._call_gemini(client, replan_sys, contents, [])
        in_tok, out_tok, tot_tok = extract_usage_tokens(getattr(response, "usage_metadata", None))
        self._input_tokens += in_tok
        self._output_tokens += out_tok
        self._total_tokens += tot_tok
        self._estimated_cost_usd += estimate_cost_usd(self._last_model_used, in_tok, out_tok)

        candidate = response.candidates[0] if response.candidates else None
        parts = candidate.content.parts if (candidate and candidate.content) else []
        text = "\n".join(p.text for p in parts if getattr(p, "text", None)).strip()
        if not text:
            raise ValueError("LLM replan response did not contain JSON text.")
        return text

    def _trigger_replan(
        self,
        graph: TaskGraph,
        target_node: TaskNode,
        client: genai.Client,
        on_event: Optional[Callable[[Dict[str, Any]], None]] = None,
    ) -> List[TaskNode]:
        """Run LLM-driven replanning with hook validation and deterministic fallback."""
        new_nodes = graph.replan_failed_subgraph(
            target_node.id,
            llm_replan_fn=lambda fn, g: self._propose_replan_json(client, fn, g),
        )
        self._emit(
            on_event,
            {
                "type": "task_replanned",
                "failed_task_id": target_node.id,
                "replan_source": graph.last_replan_source or "fallback",
                "new_task_ids": [n.id for n in new_nodes],
                "fallback_reason": graph.last_replan_error if graph.last_replan_source == "fallback" else None,
            },
        )
        return new_nodes

    def _execute_task_graph(
        self,
        graph: TaskGraph,
        client: genai.Client,
        system_prompt: str,
        tool_map: Dict[str, Callable[..., str]],
        tool_decls: List[types.Tool],
        *,
        on_event: Optional[Callable[[Dict[str, Any]], None]] = None,
        cancel_event: Optional[threading.Event] = None,
    ) -> Tuple[int, int, str, str, Optional[str]]:
        """Execute TaskGraph nodes in topological order with checkpoints and failure replanning."""
        if self.active_mode == "plan":
            reason = "task_graph_approved" if self.plan_approved else "auto_no_approval"
            self.execution_authorization = "user_approved" if self.plan_approved else "no_approval"
            self._transition_mode("execute", reason=reason, on_event=on_event)

        steps_used = 0
        total_tokens = 0
        last_summary = ""
        replans_used = 0
        max_replans = max(2, len(graph.nodes) * 2)

        while steps_used < self.max_steps:
            if cancel_event is not None and cancel_event.is_set():
                graph.prepare_for_resume()
                graph.save()
                return steps_used, total_tokens, "Cancelled by user.", "cancelled", None

            node = graph.next_ready_node()
            if node is None:
                if graph.is_complete():
                    return steps_used, total_tokens, last_summary or "All DAG tasks completed.", "completed", None
                replan_candidates = [n for n in graph.nodes if graph.needs_replan(n.id)]
                if replan_candidates and replans_used < max_replans:
                    target = replan_candidates[0]
                    replans_used += 1
                    self._trigger_replan(graph, target, client, on_event=on_event)
                    continue
                retry_candidates = [n for n in graph.nodes if n.status == "failed" and n.attempts < 2]
                if retry_candidates:
                    retry_candidates[0].status = "pending"
                    graph.save()
                    continue
                return steps_used, total_tokens, last_summary or "Task graph blocked by failed tasks.", "failed", "task_graph_failed"

            graph.mark_in_progress(node.id)
            graph.save()
            self._emit(
                on_event,
                {
                    "type": "task_start",
                    "task_id": node.id,
                    "title": node.title,
                    "attempts": node.attempts,
                },
            )

            node_contents: List[types.Content] = [
                types.Content(
                    role="user",
                    parts=[types.Part.from_text(text=self._build_node_prompt(graph, node))],
                )
            ]
            remaining_budget = max(1, self.max_steps - steps_used)
            remaining_nodes = max(
                1,
                sum(1 for n in graph.nodes if n.status not in {"completed", "skipped"}),
            )
            if remaining_nodes <= 1:
                per_node_cap = remaining_budget
            else:
                per_node_cap = min(
                    remaining_budget,
                    16,
                    max(6, remaining_budget // remaining_nodes + 4),
                )
            try:
                delta_steps, delta_tokens, node_summary, cancelled = self._run_react_turns(
                    client,
                    system_prompt,
                    node_contents,
                    tool_map,
                    tool_decls,
                    max_steps_budget=per_node_cap,
                    on_event=on_event,
                    cancel_event=cancel_event,
                )
            except Exception as exc:
                # Preserve prior completed checkpoints and reset interrupted node to pending for clean resume.
                node.status = "pending"
                node.last_error = str(exc)
                graph.save()
                raise

            steps_used += delta_steps
            total_tokens += delta_tokens
            if node_summary:
                last_summary = node_summary

            if cancelled:
                node.status = "pending"
                graph.save()
                return steps_used, total_tokens, "Cancelled by user.", "cancelled", None

            if self._finish_status == "failed":
                node_ok = False
                err_msg = self._finish_summary or "Task reported failure."
            elif node.verification_cmd:
                node_ok, err_msg = self._run_verification_cmd(node.verification_cmd)
            else:
                node_ok, err_msg = True, ""

            if node_ok:
                graph.save()
                commit_sha = self._checkpoint_task(node)
                graph.mark_completed(node.id, checkpoint_commit=commit_sha)
                graph.save()
                self._emit(
                    on_event,
                    {
                        "type": "task_completed",
                        "task_id": node.id,
                        "checkpoint_commit": commit_sha,
                    },
                )
            else:
                graph.mark_failed(node.id, error=err_msg)
                graph.save()
                self._emit(
                    on_event,
                    {
                        "type": "task_failed",
                        "task_id": node.id,
                        "attempts": node.attempts,
                        "error": err_msg,
                    },
                )
                if graph.needs_replan(node.id):
                    if replans_used < max_replans:
                        replans_used += 1
                        self._trigger_replan(graph, node, client, on_event=on_event)
                    else:
                        return steps_used, total_tokens, err_msg or "Replan limit reached.", "failed", "max_replans_exceeded"
                else:
                    node.status = "pending"
                    graph.save()

        if graph.is_complete():
            return steps_used, total_tokens, last_summary or "All DAG tasks completed.", "completed", None
        graph.prepare_for_resume()
        graph.save()
        return steps_used, total_tokens, last_summary or "Max steps reached before completing TaskGraph.", "failed", "max_steps_exceeded"

    def run(
        self,
        prompt: str,
        *,
        on_event: Optional[Callable[[Dict[str, Any]], None]] = None,
        cancel_event: Optional[threading.Event] = None,
        task_graph: Optional[TaskGraph] = None,
        use_planner: Optional[bool] = None,
    ) -> AgenticRunResult:
        """Execute the non-linear agentic SDLC loop on `self.workspace_dir`."""
        self.workspace_dir.mkdir(parents=True, exist_ok=True)
        self._events = []
        self._finished = False
        self._finish_summary = ""
        self._finish_status = "completed"
        self._awaiting_auto_execution = False
        self._auto_exec_finish_deferrals = 0
        self._consecutive_test_failures = 0
        self._mutation_seq = 0
        self._last_read_sig = None
        self._last_read_mutation_seq = -1
        self._last_run_tests_sig = None
        self._last_run_tests_mutation_seq = -1
        self._last_run_tests_passed = None
        self.changed_files = []
        self.last_impacted_tests = []
        self._fully_read_files = set()
        self._input_tokens = 0
        self._output_tokens = 0
        self._total_tokens = 0
        self._estimated_cost_usd = 0.0
        self._subagent_traces = []
        run_start_time = time.monotonic()

        snapshot = inspect_workspace_snapshot(self.workspace_dir)
        self.active_mode = self._determine_initial_mode(snapshot)
        self.mode_history = [self.active_mode]
        self.pre_test_hashes = snapshot_workspace_test_hashes(self.workspace_dir)
        if self.plan_only:
            self.execution_authorization = "plan_only"
        elif self.plan_approved:
            self.execution_authorization = "user_approved"
        else:
            self.execution_authorization = "no_approval"

        AgenticStateStore(self.workspace_dir).update(
            pending_prompt=prompt,
            last_mode=self.active_mode,
        )
        self._emit(
            on_event,
            {
                "type": "agentic_start",
                "mode": self.active_mode,
                "plan_only": self.plan_only,
                "plan_approved": self.plan_approved,
                "execution_authorization": self.execution_authorization,
                "snapshot": snapshot.to_dict(),
            },
        )

        api_key = get_gemini_api_key()
        if not api_key:
            snap_dict = snapshot.to_dict()
            return AgenticRunResult(
                success=False,
                status="failed",
                mode=self.active_mode,
                plan_approved=self.plan_approved,
                execution_authorization=self.execution_authorization,
                summary="GEMINI_API_KEY is missing.",
                mode_history=list(self.mode_history),
                events=list(self._events),
                snapshot=snap_dict,
                error="Missing GEMINI_API_KEY in environment or .env",
            )

        client = genai.Client(
            api_key=api_key,
            http_options=types.HttpOptions(timeout=90000, retry_options=types.HttpRetryOptions(attempts=1)),
        )
        tool_map = self._make_tools(on_event=on_event)
        tool_decls = [
            types.Tool(
                function_declarations=[
                    types.FunctionDeclaration.from_callable(client=client, callable=fn)
                    for fn in tool_map.values()
                ]
            )
        ]

        try:
            self._get_vector_store().index_workspace()
        except Exception:
            pass
        system_prompt = self._build_system_prompt(snapshot, prompt=prompt)
        active_graph: Optional[TaskGraph] = None
        if not self.plan_only:
            active_graph, was_resumed = self._resolve_task_graph(
                prompt,
                snapshot,
                task_graph=task_graph,
                use_planner=use_planner,
            )
            if active_graph is not None:
                self._emit(
                    on_event,
                    {
                        "type": "task_graph_resumed" if was_resumed else "task_graph_created",
                        "node_count": len(active_graph.nodes),
                        "path": TASK_GRAPH_REL_PATH,
                    },
                )

        total_tokens = 0
        steps_used = 0
        final_summary = ""
        graph_error: Optional[str] = None
        forced_status: Optional[str] = None

        try:
            if active_graph is not None and not self.plan_only:
                steps_used, total_tokens, final_summary, forced_status, graph_error = (
                    self._execute_task_graph(
                        active_graph,
                        client,
                        system_prompt,
                        tool_map,
                        tool_decls,
                        on_event=on_event,
                        cancel_event=cancel_event,
                    )
                )
            else:
                initial_msg = (
                    f"Mode: `{self.active_mode}` (plan_only={self.plan_only}).\n"
                    f"User Goal:\n{prompt.strip()}\n"
                )
                contents: List[types.Content] = [
                    types.Content(role="user", parts=[types.Part.from_text(text=initial_msg)])
                ]
                steps_used, total_tokens, final_summary, cancelled = self._run_react_turns(
                    client,
                    system_prompt,
                    contents,
                    tool_map,
                    tool_decls,
                    max_steps_budget=self.max_steps,
                    on_event=on_event,
                    cancel_event=cancel_event,
                )
                if cancelled:
                    snap_after = inspect_workspace_snapshot(self.workspace_dir)
                    cancelled_tokens = (
                        max(total_tokens, self._total_tokens, self._input_tokens + self._output_tokens)
                        + sum(int(t.get("total_tokens") or 0) for t in self._subagent_traces)
                    )
                    return AgenticRunResult(
                        success=False,
                        status="cancelled",
                        mode=self.active_mode,
                        plan_approved=self.plan_approved,
                        execution_authorization=self.execution_authorization,
                        summary="Cancelled by user.",
                        steps_used=steps_used,
                        total_tokens=cancelled_tokens,
                        elapsed_sec=round(time.monotonic() - run_start_time, 2),
                        artifacts_touched=list(self.changed_files),
                        mode_history=list(self.mode_history),
                        events=list(self._events),
                        snapshot=snap_after.to_dict(),
                    )
        except Exception as exc:
            snap_err = inspect_workspace_snapshot(self.workspace_dir)
            self._emit(on_event, {"type": "agentic_error", "error": str(exc)})
            err_elapsed = round(time.monotonic() - run_start_time, 2)
            err_self_tokens = max(total_tokens, self._total_tokens, self._input_tokens + self._output_tokens)
            err_trace = build_session_trace(
                [
                    {
                        "agent_role": "AgenticSDLC",
                        "model": self._last_model_used or "none",
                        "steps": steps_used,
                        "input_tokens": self._input_tokens,
                        "output_tokens": self._output_tokens,
                        "total_tokens": err_self_tokens,
                        "estimated_cost_usd": round(self._estimated_cost_usd, 6),
                        "duration_s": err_elapsed,
                    },
                    *self._subagent_traces,
                ]
            )
            err_total_tokens = int(err_trace.get("totals", {}).get("total_tokens", err_self_tokens))
            return AgenticRunResult(
                success=False,
                status="failed",
                mode=self.active_mode,
                plan_approved=self.plan_approved,
                execution_authorization=self.execution_authorization,
                summary=str(exc),
                steps_used=steps_used,
                total_tokens=err_total_tokens,
                elapsed_sec=err_elapsed,
                artifacts_touched=list(self.changed_files),
                mode_history=list(self.mode_history),
                events=list(self._events),
                snapshot=snap_err.to_dict(),
                error=str(exc),
                model_used=self._last_model_used,
                task_graph=active_graph.to_dict() if active_graph is not None else snap_err.task_graph,
                input_tokens=self._input_tokens,
                output_tokens=self._output_tokens,
                estimated_cost_usd=round(self._estimated_cost_usd, 6),
                trace=err_trace,
            )

        snap_final = inspect_workspace_snapshot(self.workspace_dir)
        if self.plan_only:
            final_status = "awaiting_plan_approval"
            self._emit(
                on_event,
                {
                    "type": "plan_ready",
                    "snapshot": snap_final.to_dict(),
                },
            )
        elif forced_status is not None:
            final_status = forced_status
        else:
            final_status = self._finish_status or "completed"

        if final_status == "completed":
            AgenticStateStore(self.workspace_dir).update(pending_prompt="")

        elapsed_sec = round(time.monotonic() - run_start_time, 2)
        agentic_self_tokens = max(total_tokens, self._total_tokens, self._input_tokens + self._output_tokens)
        run_trace = build_session_trace(
            [
                {
                    "agent_role": "AgenticSDLC",
                    "model": self._last_model_used or "none",
                    "steps": steps_used,
                    "input_tokens": self._input_tokens,
                    "output_tokens": self._output_tokens,
                    "total_tokens": agentic_self_tokens,
                    "estimated_cost_usd": round(self._estimated_cost_usd, 6),
                    "duration_s": elapsed_sec,
                },
                *self._subagent_traces,
            ]
        )
        run_total_tokens = int(run_trace.get("totals", {}).get("total_tokens", agentic_self_tokens))
        resolved_summary = (
            final_summary
            or f"Total: {steps_used} steps, {run_total_tokens} tokens in {elapsed_sec}s."
        )

        self._emit(
            on_event,
            {
                "type": "agentic_done",
                "status": final_status,
                "ok": final_status in {"completed", "awaiting_plan_approval"},
                "mode": self.active_mode,
                "plan_approved": self.plan_approved,
                "execution_authorization": self.execution_authorization,
                "summary": resolved_summary,
                "steps_used": steps_used,
                "total_tokens": run_total_tokens,
                "elapsed_sec": elapsed_sec,
                "trace": run_trace,
            },
        )

        return AgenticRunResult(
            success=(final_status in {"completed", "awaiting_plan_approval"}),
            status=final_status,
            mode=self.active_mode,
            plan_approved=self.plan_approved,
            execution_authorization=self.execution_authorization,
            summary=resolved_summary,
            steps_used=steps_used,
            total_tokens=run_total_tokens,
            elapsed_sec=elapsed_sec,
            artifacts_touched=list(self.changed_files),
            mode_history=list(self.mode_history),
            events=list(self._events),
            snapshot=snap_final.to_dict(),
            error=graph_error,
            model_used=self._last_model_used,
            task_graph=active_graph.to_dict() if active_graph is not None else snap_final.task_graph,
            input_tokens=self._input_tokens,
            output_tokens=self._output_tokens,
            estimated_cost_usd=round(self._estimated_cost_usd, 6),
            trace=run_trace,
        )

    def resume(
        self,
        prompt: Optional[str] = None,
        *,
        on_event: Optional[Callable[[Dict[str, Any]], None]] = None,
        cancel_event: Optional[threading.Event] = None,
        task_graph: Optional[TaskGraph] = None,
        use_planner: Optional[bool] = None,
    ) -> AgenticRunResult:
        """Resume execution after `approve_plan()` or after an interrupted TaskGraph."""
        stored = AgenticStateStore(self.workspace_dir).load()
        effective_prompt = (prompt or stored.get("pending_prompt") or "Execute approved plan.md").strip()
        self.requested_mode = "execute"
        self.plan_only = False
        self.active_mode = "execute"
        return self.run(
            effective_prompt,
            on_event=on_event,
            cancel_event=cancel_event,
            task_graph=task_graph,
            use_planner=use_planner,
        )
