"""Non-linear, artifact-driven AgenticSDLC loop with deterministic harness hooks."""

from __future__ import annotations

from dataclasses import dataclass, field
import hashlib
import os
from pathlib import Path
import subprocess
import sys
import threading
import time
from typing import Any, Callable, Dict, List, Optional

from google import genai
from google.genai import types

from agents.base_agent import MODEL_CHAIN, _truncate_output, _unittest_passed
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
from harness.skills import load_skill as load_markdown_skill
from harness.subagents import spawn_subagent
from tooling.knowledge_graph import CodeKnowledgeGraph, _normalize_rel_path
from tooling.sandbox import (
    _is_env_name,
    _make_safe_env,
    get_command_timeout,
    get_gemini_api_key,
    get_workspace_dir,
)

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
    artifacts_touched: List[str] = field(default_factory=list)
    mode_history: List[str] = field(default_factory=list)
    events: List[Dict[str, Any]] = field(default_factory=list)
    snapshot: Dict[str, Any] = field(default_factory=dict)
    error: Optional[str] = None
    model_used: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "ok": self.success,
            "status": self.status,
            "mode": self.mode,
            "plan_approved": self.plan_approved,
            "summary": self.summary,
            "steps_used": self.steps_used,
            "total_tokens": self.total_tokens,
            "elapsed_sec": self.elapsed_sec,
            "artifacts_touched": list(self.artifacts_touched),
            "mode_history": list(self.mode_history),
            "events": list(self.events),
            "snapshot": dict(self.snapshot),
            "error": self.error,
            "model_used": self.model_used,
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


class AgenticSDLC:
    """Artifact-driven, non-linear agentic SDLC harness ("The Loop")."""

    def __init__(
        self,
        workspace_dir: Optional[Path | str] = None,
        *,
        mode: str = "auto",
        plan_only: bool = False,
        max_steps: int = 24,
        hook_registry: Optional[HookRegistry] = None,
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

        self.active_mode: str = "plan" if self.plan_only else "execute"
        self.plan_approved: bool = False
        self.repair_mode: bool = False
        self.pre_test_hashes: Dict[str, str] = {}
        self.changed_files: List[str] = []
        self.last_impacted_tests: List[str] = []
        self.mode_history: List[str] = []
        self._consecutive_test_failures: int = 0
        self._finished: bool = False
        self._finish_summary: str = ""
        self._finish_status: str = "completed"
        self._last_model_used: Optional[str] = None
        self._events: List[Dict[str, Any]] = []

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
        if persist:
            AgenticStateStore(self.workspace_dir).update(
                plan_approved=True,
                approved_plan_sha256=plan_sha,
                approved_at=time.time(),
            )
        if self.active_mode == "plan":
            self._transition_mode("execute", reason="plan_approved")
        return inspect_workspace_snapshot(self.workspace_dir)

    def _build_system_prompt(self, snapshot: WorkspaceSnapshot) -> str:
        juno_text = str(snapshot.juno_md.get("content") or "").strip()
        if len(juno_text) > 2500:
            juno_text = juno_text[:2500].rstrip() + "\n... [truncated]"

        targets = snapshot.source_files[:6] + snapshot.test_files[:4]
        kg = CodeKnowledgeGraph.from_workspace(self.workspace_dir, persist=False)
        kg_slice = (
            kg.get_subgraph_context(targets, depth=1, max_chars=2400)
            if targets
            else "Knowledge Graph is currently empty."
        )

        return (
            "You are Juno AI running inside an artifact-driven, non-linear AI-Native SDLC harness.\n"
            "Instead of following a rigid 1..6 stage pipeline, inspect the workspace snapshot and move "
            "non-linearly to whatever step is needed next:\n"
            "- If in `plan` mode: inspect existing code/graph, update `intent.md`, `spec.md`, or `plan.md` "
            "via `write_artifact`, and call `finish_turn` when `plan.md` is ready.\n"
            "- If in `execute` mode: implement or refine source files and tests with `write_code`, "
            "verify with `run_tests` (targeted `impacted_tests` first, then full suite), optionally write "
            "`REVIEW.md` via `write_artifact`, and call `finish_turn` once tests pass.\n"
            "- Load specialized markdown playbooks on demand via `load_skill`, and delegate unbiased "
            "test authoring or auditing to isolated subagents via `delegate_subagent` "
            "(`blind_test_writer`, `independent_reviewer`).\n"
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

        def read_file(path: str) -> str:
            """Read a UTF-8 file inside the workspace."""
            def _run() -> str:
                try:
                    target = _safe_ws_path(ws_root, path)
                    if not target.is_file():
                        return f"Error: File '{path}' not found."
                    raw = target.read_bytes()
                    if b"\x00" in raw[:1024]:
                        return f"Error: '{path}' is a binary file."
                    return _truncate_output(raw.decode("utf-8", errors="replace"), max_chars=6000)
                except Exception as exc:
                    return f"Error reading '{path}': {exc}"

            return _invoke_with_hooks("read_file", {"path": path}, _run)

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
                        # If running end-to-end (plan_only=False) and a revised/new plan is written,
                        # transition non-linearly into execute mode for subsequent turns.
                        if not self.plan_only and self.active_mode == "plan":
                            self.plan_approved = True
                            self._transition_mode("execute", reason="plan_drafted", on_event=on_event)
                    return f"Successfully wrote artifact '{canonical_rel}' ({len(content)} chars)."
                except Exception as exc:
                    return f"Error writing artifact '{canonical_rel}': {exc}"

            return _invoke_with_hooks("write_artifact", {"name": canonical_rel, "content": content}, _run)

        def write_code(path: str, content: str) -> str:
            """Write or update a source or test file in the workspace."""
            norm_rel = _normalize_rel_path(path)

            def _run() -> str:
                try:
                    target = _safe_ws_path(ws_root, norm_rel)
                    if norm_rel.casefold() in {".factory",} or norm_rel.casefold().startswith(".factory/"):
                        return "Error: Use write_artifact for SDLC artifacts, not write_code on .factory/."
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_text(content, encoding="utf-8")
                    return f"Successfully wrote code file '{norm_rel}' ({len(content)} chars)."
                except Exception as exc:
                    return f"Error writing code file '{norm_rel}': {exc}"

            return _invoke_with_hooks("write_code", {"path": norm_rel, "content": content}, _run)

        def run_tests(targets: Optional[List[str]] = None, full: bool = False) -> str:
            """Run impacted unit tests or full unittest discovery inside the workspace."""
            def _run() -> str:
                selected_targets: List[str] = []
                if not full:
                    candidates = targets if targets else self.last_impacted_tests
                    for t in candidates or []:
                        norm_t = _normalize_rel_path(t)
                        try:
                            resolved_t = _safe_ws_path(ws_root, norm_t)
                            if resolved_t.is_file():
                                selected_targets.append(norm_t)
                        except ValueError:
                            continue

                if selected_targets and not full:
                    cmd = [sys.executable, "-m", "unittest", "-v", *selected_targets]
                else:
                    cmd = [sys.executable, "-m", "unittest", "discover", "-v"]

                timeout_sec = get_command_timeout(60)
                try:
                    res = subprocess.run(
                        cmd,
                        cwd=str(ws_root),
                        stdin=subprocess.DEVNULL,
                        capture_output=True,
                        text=True,
                        timeout=timeout_sec,
                        env=_make_safe_env(),
                    )
                    output = f"Exit Code: {res.returncode}\n"
                    if res.stdout:
                        output += f"STDOUT:\n{res.stdout}\n"
                    if res.stderr:
                        output += f"STDERR:\n{res.stderr}\n"
                except subprocess.TimeoutExpired:
                    output = f"Exit Code: -1\nError: Test run timed out after {timeout_sec} seconds."
                except Exception as exc:
                    output = f"Exit Code: -1\nError running tests: {exc}"

                passed = _unittest_passed(output)
                AgenticStateStore(ws_root).update(
                    last_test_status={
                        "passed": passed,
                        "targets": selected_targets if (selected_targets and not full) else ["discover"],
                        "summary": output.splitlines()[0] if output else "",
                    }
                )
                if passed:
                    self._consecutive_test_failures = 0
                    self.repair_mode = False
                else:
                    self._consecutive_test_failures += 1
                    if not self.repair_mode:
                        self.repair_mode = True
                        self.pre_test_hashes = snapshot_workspace_test_hashes(ws_root)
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
            """Delegate a task to an isolated context-scoped subagent (`blind_test_writer` or `independent_reviewer`)."""
            def _run() -> str:
                sub_res = spawn_subagent(
                    role=role,
                    workspace_dir=ws_root,
                    prompt=prompt,
                    max_steps=max_steps,
                    on_event=on_event,
                )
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
            "list_files": list_files,
            "query_knowledge_graph": query_knowledge_graph,
            "load_skill": load_skill,
            "delegate_subagent": delegate_subagent,
            "write_artifact": write_artifact,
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
        last_err: Optional[Exception] = None
        for model_name in MODEL_CHAIN:
            try:
                self._last_model_used = model_name
                return client.models.generate_content(
                    model=model_name,
                    contents=contents,
                    config=types.GenerateContentConfig(
                        system_instruction=system_prompt,
                        tools=tool_decls if tool_decls else None,
                        automatic_function_calling=types.AutomaticFunctionCallingConfig(disable=True),
                        temperature=0.2,
                        http_options=types.HttpOptions(retry_options=types.HttpRetryOptions(attempts=1)),
                    ),
                )
            except Exception as exc:
                last_err = exc
                msg = str(exc).lower()
                if "404" in msg or "429" in msg or "503" in msg or "unavailable" in msg:
                    continue
                raise
        raise RuntimeError(f"AgenticSDLC Gemini call failed across models: {last_err}")

    def run(
        self,
        prompt: str,
        *,
        on_event: Optional[Callable[[Dict[str, Any]], None]] = None,
        cancel_event: Optional[threading.Event] = None,
    ) -> AgenticRunResult:
        """Execute the non-linear agentic SDLC loop on `self.workspace_dir`."""
        self.workspace_dir.mkdir(parents=True, exist_ok=True)
        self._events = []
        self._finished = False
        self._finish_summary = ""
        self._finish_status = "completed"
        self._consecutive_test_failures = 0
        self.changed_files = []
        self.last_impacted_tests = []

        snapshot = inspect_workspace_snapshot(self.workspace_dir)
        self.active_mode = self._determine_initial_mode(snapshot)
        self.mode_history = [self.active_mode]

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

        system_prompt = self._build_system_prompt(snapshot)
        initial_msg = (
            f"Mode: `{self.active_mode}` (plan_only={self.plan_only}).\n"
            f"User Goal:\n{prompt.strip()}\n"
        )
        contents: List[types.Content] = [
            types.Content(role="user", parts=[types.Part.from_text(text=initial_msg)])
        ]

        start_time = time.time()
        total_tokens = 0
        steps_used = 0
        final_summary = ""

        try:
            for step in range(1, self.max_steps + 1):
                if cancel_event is not None and cancel_event.is_set():
                    snap_after = inspect_workspace_snapshot(self.workspace_dir)
                    return AgenticRunResult(
                        success=False,
                        status="cancelled",
                        mode=self.active_mode,
                        plan_approved=self.plan_approved,
                        summary="Cancelled by user.",
                        steps_used=steps_used,
                        total_tokens=total_tokens,
                        elapsed_sec=round(time.time() - start_time, 2),
                        artifacts_touched=list(self.changed_files),
                        mode_history=list(self.mode_history),
                        events=list(self._events),
                        snapshot=snap_after.to_dict(),
                    )

                steps_used = step
                response = self._call_gemini(client, system_prompt, contents, tool_decls)
                usage = getattr(response, "usage_metadata", None)
                if usage:
                    total_tokens += getattr(usage, "total_token_count", 0) or 0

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

        except Exception as exc:
            snap_err = inspect_workspace_snapshot(self.workspace_dir)
            self._emit(on_event, {"type": "agentic_error", "error": str(exc)})
            return AgenticRunResult(
                success=False,
                status="failed",
                mode=self.active_mode,
                plan_approved=self.plan_approved,
                summary=str(exc),
                steps_used=steps_used,
                total_tokens=total_tokens,
                elapsed_sec=round(time.time() - start_time, 2),
                artifacts_touched=list(self.changed_files),
                mode_history=list(self.mode_history),
                events=list(self._events),
                snapshot=snap_err.to_dict(),
                error=str(exc),
                model_used=self._last_model_used,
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
        else:
            final_status = self._finish_status or "completed"

        if final_status == "completed":
            AgenticStateStore(self.workspace_dir).update(pending_prompt="")

        self._emit(
            on_event,
            {
                "type": "agentic_done",
                "status": final_status,
                "mode": self.active_mode,
                "steps_used": steps_used,
            },
        )

        return AgenticRunResult(
            success=(final_status in {"completed", "awaiting_plan_approval"}),
            status=final_status,
            mode=self.active_mode,
            plan_approved=self.plan_approved,
            summary=final_summary or "Agentic run completed.",
            steps_used=steps_used,
            total_tokens=total_tokens,
            elapsed_sec=round(time.time() - start_time, 2),
            artifacts_touched=list(self.changed_files),
            mode_history=list(self.mode_history),
            events=list(self._events),
            snapshot=snap_final.to_dict(),
            model_used=self._last_model_used,
        )

    def resume(
        self,
        prompt: Optional[str] = None,
        *,
        on_event: Optional[Callable[[Dict[str, Any]], None]] = None,
        cancel_event: Optional[threading.Event] = None,
    ) -> AgenticRunResult:
        """Resume execution after `approve_plan()` using `prompt` or stored `pending_prompt`."""
        stored = AgenticStateStore(self.workspace_dir).load()
        effective_prompt = (prompt or stored.get("pending_prompt") or "Execute approved plan.md").strip()
        self.requested_mode = "execute"
        self.plan_only = False
        self.active_mode = "execute"
        return self.run(effective_prompt, on_event=on_event, cancel_event=cancel_event)
