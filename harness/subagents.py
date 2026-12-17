"""Isolated context-scoped subagents (`blind_test_writer` and `independent_reviewer`)."""

from __future__ import annotations

from dataclasses import dataclass, field
import os
from pathlib import Path
import subprocess
import time
from typing import Any, Callable, Dict, List, Optional

from google import genai
from google.genai import types

from agents.base_agent import (
    MODEL_CHAIN,
    _truncate_output,
    estimate_cost_usd,
    extract_usage_tokens,
)
from harness.skills import load_skill as load_markdown_skill
from tooling.knowledge_graph import (
    IGNORED_DIRS,
    CodeKnowledgeGraph,
    _is_test_filename,
    _normalize_rel_path,
)
from tooling.sandbox import _is_env_name, _make_safe_env, get_gemini_api_key

BLIND_TEST_ALLOWED_READS = frozenset({
    "intent.md",
    "spec.md",
    "plan.md",
    "juno.md",
    ".factory/intent.md",
    ".factory/spec.md",
    ".factory/plan.md",
    ".factory/01_requirements.md",
    ".factory/02_architecture.md",
    ".factory/03_tasks.md",
})

REVIEW_ALLOWED_ARTIFACTS = {
    "review.md": "REVIEW.md",
    ".factory/review.md": ".factory/REVIEW.md",
    ".factory/06_review.md": ".factory/06_review.md",
}

_SDLC_ROLE_POLICIES: Dict[str, Dict[str, Any]] = {
    "analyst": {
        "description": "Optional SDLC Product Analyst subagent writing structured requirements in `.factory/01_requirements.md`.",
        "allowed_reads": "task prompt",
        "write_scope": ".factory/01_requirements.md",
    },
    "architect": {
        "description": "Optional SDLC System Architect subagent designing architecture and tasks in `.factory/02_architecture.md` / `.factory/03_tasks.md`.",
        "allowed_reads": ".factory/01_requirements.md",
        "write_scope": ".factory/02_architecture.md, .factory/03_tasks.md",
    },
    "developer": {
        "description": "Optional SDLC Senior Developer subagent implementing source and test files.",
        "allowed_reads": "all non-secret workspace files",
        "write_scope": "source and test files outside .factory/",
    },
    "qa_debugger": {
        "description": "Optional SDLC QA & Debugger subagent running tests and writing `.factory/04_qa_report.md`.",
        "allowed_reads": "all non-secret workspace files",
        "write_scope": ".factory/04_qa_report.md and source fixes (existing tests locked)",
    },
    "writer": {
        "description": "Optional SDLC Technical Writer subagent authoring `README.md` / docs.",
        "allowed_reads": "all non-secret workspace files",
        "write_scope": "README.md and markdown docs",
    },
    "reviewer": {
        "description": "Optional SDLC Code Reviewer subagent producing `.factory/06_review.md`.",
        "allowed_reads": "all non-secret workspace files",
        "write_scope": ".factory/06_review.md only",
    },
}

SUBAGENT_POLICIES: Dict[str, Dict[str, Any]] = {
    "blind_test_writer": {
        "description": (
            "Writes specification-driven unit tests (`test_*.py` / `tests/test_*.py`) "
            "from `intent.md`, `spec.md`, `plan.md`, and `JUNO.md` without reading implementation code."
        ),
        "allowed_reads": sorted(BLIND_TEST_ALLOWED_READS),
        "write_scope": "test_*.py / tests/test_*.py only",
    },
    "independent_reviewer": {
        "description": (
            "Read-only auditor inspecting `spec.md`, `plan.md`, `REVIEW.md`, diffs, and source/test files "
            "to produce a structured `REVIEW.md` verdict without mutating source or test files."
        ),
        "allowed_reads": "all non-secret workspace files",
        "write_scope": "REVIEW.md only",
    },
    **_SDLC_ROLE_POLICIES,
}


@dataclass
class SubagentResult:
    """Structured outcome returned by `spawn_subagent`."""

    role: str
    success: bool
    summary: str
    steps_used: int = 0
    total_tokens: int = 0
    elapsed_sec: float = 0.0
    files_written: List[str] = field(default_factory=list)
    blocked_actions: List[str] = field(default_factory=list)
    error: Optional[str] = None
    model_used: Optional[str] = None
    input_tokens: int = 0
    output_tokens: int = 0
    estimated_cost_usd: float = 0.0

    def to_trace_dict(self) -> Dict[str, Any]:
        in_tok = self.input_tokens or (self.total_tokens if self.output_tokens == 0 else 0)
        return {
            "agent_role": self.role,
            "model": self.model_used or "none",
            "steps": self.steps_used,
            "input_tokens": in_tok,
            "output_tokens": self.output_tokens,
            "total_tokens": self.total_tokens or (in_tok + self.output_tokens),
            "estimated_cost_usd": self.estimated_cost_usd
            if self.estimated_cost_usd
            else estimate_cost_usd(self.model_used, in_tok, self.output_tokens),
            "duration_s": round(float(self.elapsed_sec or 0.0), 2),
        }

    def to_dict(self) -> Dict[str, Any]:
        return {
            "ok": self.success,
            "role": self.role,
            "summary": self.summary,
            "steps_used": self.steps_used,
            "total_tokens": self.total_tokens,
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
            "estimated_cost_usd": self.estimated_cost_usd,
            "elapsed_sec": self.elapsed_sec,
            "files_written": list(self.files_written),
            "blocked_actions": list(self.blocked_actions),
            "error": self.error,
            "model_used": self.model_used,
        }


def _safe_subagent_path(ws_root: Path, rel_path: str) -> Path:
    if not rel_path or not rel_path.strip():
        raise ValueError("Path cannot be empty.")
    root = ws_root.resolve()
    raw = root / rel_path
    for parent in [raw, *raw.parents]:
        if parent == root:
            break
        if parent.is_symlink():
            raise ValueError(f"Access denied: Symlinks are not allowed ({parent.name}).")
    resolved = raw.resolve()
    if not resolved.is_relative_to(root):
        raise ValueError(f"Access denied: '{rel_path}' escapes workspace.")
    rel_parts = resolved.relative_to(root).parts
    if any(p.rstrip(". ").casefold() == ".git" for p in rel_parts):
        raise ValueError("Access denied: Direct access to .git metadata is blocked.")
    if any(_is_env_name(p) for p in rel_parts):
        raise ValueError("Access denied: Direct access to .env files is blocked.")
    return resolved


def _call_gemini(
    client: genai.Client,
    system_prompt: str,
    contents: List[types.Content],
    tool_decls: List[types.Tool],
) -> tuple[types.GenerateContentResponse, Optional[str]]:
    last_err: Optional[Exception] = None
    for model_name in MODEL_CHAIN:
        try:
            resp = client.models.generate_content(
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
            return resp, model_name
        except Exception as exc:
            last_err = exc
            msg = str(exc).lower()
            if "404" in msg or "429" in msg or "503" in msg or "unavailable" in msg:
                continue
            raise
    raise RuntimeError(f"Subagent Gemini call failed across models: {last_err}")


def _make_blind_test_writer_tools(
    ws_root: Path,
    files_written: List[str],
    blocked_actions: List[str],
    state: Dict[str, Any],
) -> Dict[str, Callable[..., str]]:
    def read_file(path: str) -> str:
        """Read specification or context docs (implementation .py files are strictly blocked)."""
        norm_rel = _normalize_rel_path(path)
        cf_rel = norm_rel.casefold()
        if cf_rel.endswith(".py") or cf_rel not in BLIND_TEST_ALLOWED_READS:
            msg = (
                f"[SUBAGENT ACCESS DENIED: blind_test_writer] Cannot read '{path}'. "
                "Only specification/context files (intent.md, spec.md, plan.md, JUNO.md) are readable."
            )
            blocked_actions.append(msg)
            return msg
        try:
            target = _safe_subagent_path(ws_root, norm_rel)
            if not target.is_file():
                return f"Error: File '{path}' not found."
            return _truncate_output(target.read_text(encoding="utf-8", errors="replace"), max_chars=6000)
        except Exception as exc:
            return f"Error reading '{path}': {exc}"

    def list_files(directory: str = ".") -> str:
        """List readable spec/context files and existing test files (implementation .py files are hidden)."""
        try:
            target = _safe_subagent_path(ws_root, directory or ".")
            if not target.is_dir():
                return f"Error: Directory '{directory}' not found."
            visible: List[str] = []
            for root, dirs, files in os.walk(target):
                dirs[:] = sorted(
                    d for d in dirs if d not in IGNORED_DIRS and not _is_env_name(d)
                )
                rel_root = Path(root).relative_to(ws_root)
                for fname in sorted(files):
                    if _is_env_name(fname):
                        continue
                    rel = (rel_root / fname).as_posix()
                    if rel.casefold() in BLIND_TEST_ALLOWED_READS or _is_test_filename(rel):
                        visible.append(rel)
            return "\n".join(visible) if visible else "No spec or test files present."
        except Exception as exc:
            return f"Error listing files: {exc}"

    def write_test(path: str, content: str) -> str:
        """Write a specification-driven unit test file (`test_*.py` or `tests/test_*.py`)."""
        norm_rel = _normalize_rel_path(path)
        if not norm_rel.endswith(".py") or not _is_test_filename(norm_rel):
            msg = (
                f"[SUBAGENT ACCESS DENIED: blind_test_writer] Cannot write '{path}'. "
                "Only test_*.py / tests/test_*.py files are permitted."
            )
            blocked_actions.append(msg)
            return msg
        try:
            target = _safe_subagent_path(ws_root, norm_rel)
            if norm_rel.casefold().startswith(".factory/"):
                msg = f"[SUBAGENT ACCESS DENIED: blind_test_writer] Cannot write inside .factory/ ('{path}')."
                blocked_actions.append(msg)
                return msg
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")
            if norm_rel not in files_written:
                files_written.append(norm_rel)
            return f"Successfully wrote test file '{norm_rel}' ({len(content)} chars)."
        except Exception as exc:
            return f"Error writing test '{norm_rel}': {exc}"

    def load_skill(name: str) -> str:
        """Load a reusable markdown skill playbook by name."""
        try:
            skill = load_markdown_skill(name, workspace_dir=ws_root)
            return f"# Skill `{skill['name']}` ({skill['source']})\n\n{skill['content']}"
        except Exception as exc:
            return f"Error loading skill '{name}': {exc}"

    def finish_turn(summary: str) -> str:
        """Complete the blind test-authoring subagent turn."""
        state["finished"] = True
        state["summary"] = summary.strip() or "Blind test authoring completed."
        return f"Subagent finished: {state['summary']}"

    return {
        "read_file": read_file,
        "list_files": list_files,
        "write_test": write_test,
        "load_skill": load_skill,
        "finish_turn": finish_turn,
    }


def _make_independent_reviewer_tools(
    ws_root: Path,
    files_written: List[str],
    blocked_actions: List[str],
    state: Dict[str, Any],
) -> Dict[str, Callable[..., str]]:
    def read_file(path: str) -> str:
        """Read a workspace file (spec.md, plan.md, REVIEW.md, source, or tests) in read-only mode."""
        try:
            target = _safe_subagent_path(ws_root, path)
            if not target.is_file():
                return f"Error: File '{path}' not found."
            raw = target.read_bytes()
            if b"\x00" in raw[:1024]:
                return f"Error: '{path}' is a binary file."
            return _truncate_output(raw.decode("utf-8", errors="replace"), max_chars=6000)
        except Exception as exc:
            return f"Error reading '{path}': {exc}"

    def list_files(directory: str = ".") -> str:
        """List files in the workspace excluding .git, .venv, __pycache__, and .env*."""
        try:
            target = _safe_subagent_path(ws_root, directory or ".")
            if not target.is_dir():
                return f"Error: Directory '{directory}' not found."
            entries: List[str] = []
            for root, dirs, files in os.walk(target):
                dirs[:] = sorted(d for d in dirs if d not in IGNORED_DIRS and not _is_env_name(d))
                rel_root = Path(root).relative_to(ws_root)
                for fname in sorted(files):
                    if _is_env_name(fname):
                        continue
                    entries.append((rel_root / fname).as_posix())
            return "\n".join(entries) if entries else "Workspace is empty."
        except Exception as exc:
            return f"Error listing files: {exc}"

    def query_knowledge_graph(targets: List[str], depth: int = 1, max_chars: int = 6000) -> str:
        """Inspect dependency relationships and REQ-* links in the AST Knowledge Graph."""
        kg = CodeKnowledgeGraph.from_workspace(ws_root, persist=False)
        return kg.get_subgraph_context(targets=targets, depth=depth, max_chars=max_chars)

    def get_diff() -> str:
        """Inspect recent git diff inside the workspace if initialized."""
        git_dir = ws_root / ".git"
        if not git_dir.exists():
            return "No workspace .git diff available."
        env = {
            **_make_safe_env(),
            "GIT_DIR": str(git_dir),
            "GIT_WORK_TREE": str(ws_root),
        }
        try:
            res = subprocess.run(
                ["git", "diff", "HEAD~1", "HEAD"],
                cwd=str(ws_root),
                env=env,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=10,
            )
            diff_text = res.stdout.strip() if res.returncode == 0 else ""
            if not diff_text:
                status_res = subprocess.run(
                    ["git", "status", "--short"],
                    cwd=str(ws_root),
                    env=env,
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    text=True,
                    timeout=10,
                )
                return status_res.stdout.strip() or "No diff available."
            return _truncate_output(diff_text, max_chars=6000)
        except Exception as exc:
            return f"Diff unavailable: {exc}"

    def write_review(content: str, path: str = "REVIEW.md") -> str:
        """Write the structured review verdict strictly to REVIEW.md (cannot touch source or tests)."""
        norm_rel = _normalize_rel_path(path or "REVIEW.md")
        canonical = REVIEW_ALLOWED_ARTIFACTS.get(norm_rel.casefold())
        if not canonical:
            msg = (
                f"[SUBAGENT ACCESS DENIED: independent_reviewer] Cannot write '{path}'. "
                "Reviewer may only write REVIEW.md without mutating source or test files."
            )
            blocked_actions.append(msg)
            return msg
        try:
            target = _safe_subagent_path(ws_root, canonical)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")
            if canonical not in files_written:
                files_written.append(canonical)
            return f"Successfully wrote review verdict to '{canonical}' ({len(content)} chars)."
        except Exception as exc:
            return f"Error writing '{canonical}': {exc}"

    def load_skill(name: str) -> str:
        """Load a reusable markdown skill playbook by name."""
        try:
            skill = load_markdown_skill(name, workspace_dir=ws_root)
            return f"# Skill `{skill['name']}` ({skill['source']})\n\n{skill['content']}"
        except Exception as exc:
            return f"Error loading skill '{name}': {exc}"

    def finish_turn(summary: str) -> str:
        """Complete the independent review turn."""
        state["finished"] = True
        state["summary"] = summary.strip() or "Independent review completed."
        return f"Subagent finished: {state['summary']}"

    return {
        "read_file": read_file,
        "list_files": list_files,
        "query_knowledge_graph": query_knowledge_graph,
        "get_diff": get_diff,
        "write_review": write_review,
        "load_skill": load_skill,
        "finish_turn": finish_turn,
    }


def _build_subagent_system_prompt(role: str) -> str:
    if role == "blind_test_writer":
        return (
            "You are the `blind_test_writer` subagent in an isolated context.\n"
            "Your strict mandate:\n"
            "1. Read ONLY `intent.md`, `spec.md`, `plan.md`, and `JUNO.md`. You are strictly blocked "
            "from reading any implementation `.py` files so your tests remain 100% unbiased.\n"
            "2. Load `blind-test-author` via `load_skill` if helpful.\n"
            "3. Write thorough, independent `unittest.TestCase` tests via `write_test` to `test_*.py` or `tests/test_*.py`, "
            "tagging each test with its corresponding `REQ-*` ID.\n"
            "4. Call `finish_turn` when complete."
        )
    if role == "independent_reviewer":
        return (
            "You are the `independent_reviewer` subagent in an isolated read-only audit context.\n"
            "Your strict mandate:\n"
            "1. Inspect `spec.md`, `plan.md`, `REVIEW.md`, workspace files, diffs (`get_diff`), and Knowledge Graph.\n"
            "2. You MUST NOT mutate any source or test files.\n"
            "3. Load `security-review` via `load_skill` if helpful.\n"
            "4. Write a structured review verdict to `REVIEW.md` via `write_review` (listing `BLOCKING:` findings or `## Verdict\\nAPPROVE`) "
            "and call `finish_turn`."
        )
    raise ValueError(f"Unknown subagent role: '{role}'")


def _run_sdlc_role_subagent(
    role: str,
    ws_root: Path,
    prompt: str,
    *,
    max_steps: int,
    on_event: Optional[Callable[[Dict[str, Any]], None]] = None,
) -> SubagentResult:
    """Delegate an optional 6-stage SDLC role agent (`analyst`..`reviewer`) as a scoped subagent."""
    from agents.roles import create_sdlc_agents
    import tools

    prev_ws = tools.get_workspace_dir().resolve()
    switched = prev_ws != ws_root
    if switched:
        tools.set_workspace_dir(ws_root, persist_recent=False)

    files_written: List[str] = []
    pending_target = {"path": ""}
    if on_event:
        on_event({"type": "subagent_start", "role": role, "prompt": prompt.strip()})

    def _bridge_event(ev: Dict[str, Any]) -> None:
        ev_type = ev.get("type")
        if ev_type == "tool_call" and ev.get("tool") in {"write_file", "edit_file"}:
            args = ev.get("args") or {}
            pending_target["path"] = _normalize_rel_path(str(args.get("file_path") or args.get("path") or ""))
        elif ev_type == "tool_result" and ev.get("tool") in {"write_file", "edit_file"}:
            out_txt = str(ev.get("output") or "")
            if (
                pending_target["path"]
                and not out_txt.startswith(("Error", "[PERMISSION DENIED]", "Access denied"))
                and pending_target["path"] not in files_written
            ):
                files_written.append(pending_target["path"])
            pending_target["path"] = ""
        if on_event and ev_type in {"tool_call", "tool_result"}:
            on_event({
                "type": "subagent_tool",
                "role": role,
                "tool": ev.get("tool"),
                "args": ev.get("args", {}),
                "output": ev.get("output", ""),
            })

    try:
        agents = create_sdlc_agents()
        agent = agents[role]
        agent.max_steps = max(1, int(max_steps))
        res = agent.run(prompt.strip(), on_event=_bridge_event)
        if on_event:
            on_event({
                "type": "subagent_done",
                "role": role,
                "files_written": list(files_written),
                "blocked_actions": [],
            })
        return SubagentResult(
            role=agent.role,
            success=res.success,
            summary=res.summary,
            steps_used=res.steps_used,
            total_tokens=res.total_tokens,
            elapsed_sec=res.elapsed_sec,
            files_written=files_written,
            error=res.error,
            model_used=res.model_used,
            input_tokens=res.input_tokens,
            output_tokens=res.output_tokens,
            estimated_cost_usd=res.estimated_cost_usd,
        )
    finally:
        if switched:
            tools.set_workspace_dir(prev_ws, persist_recent=False)


def spawn_subagent(
    role: str,
    workspace_dir: str | Path,
    prompt: str,
    *,
    max_steps: int = 12,
    on_event: Optional[Callable[[Dict[str, Any]], None]] = None,
) -> SubagentResult:
    """Launch an isolated context-scoped subagent with strict role read/write boundaries."""
    if role not in SUBAGENT_POLICIES:
        return SubagentResult(
            role=role,
            success=False,
            summary=f"Unknown subagent role '{role}'.",
            error=f"Unsupported subagent role '{role}'. Supported: {sorted(SUBAGENT_POLICIES)}",
        )

    ws_root = Path(workspace_dir).expanduser().resolve()
    ws_root.mkdir(parents=True, exist_ok=True)
    if role in _SDLC_ROLE_POLICIES:
        return _run_sdlc_role_subagent(
            role,
            ws_root,
            prompt,
            max_steps=max_steps,
            on_event=on_event,
        )
    api_key = get_gemini_api_key()
    if not api_key:
        return SubagentResult(
            role=role,
            success=False,
            summary="GEMINI_API_KEY is missing.",
            error="Missing GEMINI_API_KEY in environment or .env",
        )

    files_written: List[str] = []
    blocked_actions: List[str] = []
    state: Dict[str, Any] = {"finished": False, "summary": ""}

    if role == "blind_test_writer":
        tool_map = _make_blind_test_writer_tools(ws_root, files_written, blocked_actions, state)
    else:
        tool_map = _make_independent_reviewer_tools(ws_root, files_written, blocked_actions, state)

    client = genai.Client(
        api_key=api_key,
        http_options=types.HttpOptions(timeout=90000, retry_options=types.HttpRetryOptions(attempts=1)),
    )
    tool_decls = [
        types.Tool(
            function_declarations=[
                types.FunctionDeclaration.from_callable(client=client, callable=fn)
                for fn in tool_map.values()
            ]
        )
    ]

    system_prompt = _build_subagent_system_prompt(role)
    contents: List[types.Content] = [
        types.Content(role="user", parts=[types.Part.from_text(text=prompt.strip())])
    ]

    start_time = time.time()
    total_tokens = 0
    input_tokens = 0
    output_tokens = 0
    total_cost_usd = 0.0
    steps_used = 0
    model_used: Optional[str] = None
    bounded_steps = max(1, int(max_steps))

    if on_event:
        on_event({"type": "subagent_start", "role": role, "prompt": prompt.strip()})

    try:
        for step in range(1, bounded_steps + 1):
            steps_used = step
            response, model_used = _call_gemini(client, system_prompt, contents, tool_decls)
            in_tok, out_tok, tot_tok = extract_usage_tokens(getattr(response, "usage_metadata", None))
            input_tokens += in_tok
            output_tokens += out_tok
            total_tokens += tot_tok
            total_cost_usd += estimate_cost_usd(model_used, in_tok, out_tok)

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
                text_parts = [p.text for p in (candidate.content.parts or []) if getattr(p, "text", None)]
                if not state["summary"]:
                    state["summary"] = "\n".join(text_parts).strip()
                break

            response_parts: List[types.Part] = []
            for fc in fn_calls:
                fn_name = fc.name
                fn_args = dict(fc.args) if fc.args else {}
                handler = tool_map.get(fn_name)
                if handler is None:
                    result_text = (
                        f"[SUBAGENT ACCESS DENIED: {role}] Tool '{fn_name}' is not permitted for role '{role}'."
                    )
                    blocked_actions.append(result_text)
                else:
                    try:
                        result_text = handler(**fn_args)
                    except TypeError as exc:
                        result_text = f"Error calling '{fn_name}': {exc}"
                if on_event:
                    on_event({
                        "type": "subagent_tool",
                        "role": role,
                        "tool": fn_name,
                        "args": fn_args,
                        "output": result_text,
                    })
                response_parts.append(
                    types.Part.from_function_response(name=fn_name, response={"result": result_text})
                )
            contents.append(types.Content(role="user", parts=response_parts))
            if state["finished"]:
                break
    except Exception as exc:
        return SubagentResult(
            role=role,
            success=False,
            summary=str(exc),
            steps_used=steps_used,
            total_tokens=total_tokens,
            elapsed_sec=round(time.time() - start_time, 2),
            files_written=files_written,
            blocked_actions=blocked_actions,
            error=str(exc),
            model_used=model_used,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            estimated_cost_usd=round(total_cost_usd, 6),
        )

    if on_event:
        on_event({
            "type": "subagent_done",
            "role": role,
            "files_written": list(files_written),
            "blocked_actions": list(blocked_actions),
        })

    return SubagentResult(
        role=role,
        success=True,
        summary=state["summary"] or f"Subagent '{role}' completed.",
        steps_used=steps_used,
        total_tokens=total_tokens,
        elapsed_sec=round(time.time() - start_time, 2),
        files_written=files_written,
        blocked_actions=blocked_actions,
        model_used=model_used,
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        estimated_cost_usd=round(total_cost_usd, 6),
    )
