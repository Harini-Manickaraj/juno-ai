"""Claude-Code-style slash command parser and dispatcher for the Juno AI workbench."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import subprocess
import sys
from typing import Any, Dict, List, Optional

from agents.base_agent import _unittest_passed
from harness.loop import AgenticSDLC
from harness.planner import TaskGraph
from server.demo_replay import DEMO_FILES
from server.security import DEMO_READONLY_MSG, _is_demo_mode
from tooling.git_export import rollback_to_commit
from tooling.knowledge_graph import CodeKnowledgeGraph
from tooling.sandbox import _make_safe_env, get_command_timeout, get_workspace_dir
import tools

SLASH_COMMAND_SPECS: List[Dict[str, Any]] = [
    {
        "command": "/plan",
        "usage": "/plan <goal>",
        "description": "Run Agentic SDLC in Plan Mode only (plan_only=True).",
        "mutating": True,
    },
    {
        "command": "/test",
        "usage": "/test [file]",
        "description": "Run targeted impacted_tests for [file] or full unittest suite.",
        "mutating": True,
    },
    {
        "command": "/blast-radius",
        "usage": "/blast-radius <file>",
        "description": "Inspect Knowledge Graph blast radius & REQ-* links for <file>.",
        "mutating": False,
    },
    {
        "command": "/rewind",
        "usage": "/rewind [task_id]",
        "description": "Rewind workspace to [task_id] or the latest task checkpoint.",
        "mutating": True,
    },
    {
        "command": "/help",
        "usage": "/help",
        "description": "List available slash commands.",
        "mutating": False,
    },
]

_COMMAND_META = {item["command"].lstrip("/"): item for item in SLASH_COMMAND_SPECS}


@dataclass
class ParsedSlashCommand:
    """Structured representation of a parsed `/command [arg]` prompt."""

    name: str
    arg: str
    raw: str
    mutating: bool


def parse_slash_command(raw_text: str) -> ParsedSlashCommand:
    """Parse a slash command string (`/...`), raising ValueError on invalid syntax or unknown command."""
    cleaned = (raw_text or "").strip()
    if not cleaned.startswith("/"):
        raise ValueError("Slash commands must start with '/'.")
    parts = cleaned.split(None, 1)
    cmd_name = parts[0][1:].strip().lower()
    arg = parts[1].strip() if len(parts) > 1 else ""
    if not cmd_name:
        raise ValueError("Slash command name cannot be empty.")
    meta = _COMMAND_META.get(cmd_name)
    if meta is None:
        supported = ", ".join(item["command"] for item in SLASH_COMMAND_SPECS)
        raise ValueError(f"Unknown slash command '/{cmd_name}'. Available: {supported}")

    if cmd_name == "plan" and not arg:
        raise ValueError("Usage: /plan <goal>")
    if cmd_name == "blast-radius" and not arg:
        raise ValueError("Usage: /blast-radius <file>")

    return ParsedSlashCommand(
        name=cmd_name,
        arg=arg,
        raw=cleaned,
        mutating=bool(meta["mutating"]),
    )


def execute_slash_command(
    raw_text: str,
    *,
    workspace_dir: Optional[Path | str] = None,
    max_steps: int = 24,
) -> Dict[str, Any]:
    """Parse and execute a slash command, enforcing read-only demo safety on mutating commands."""
    parsed = parse_slash_command(raw_text)
    if parsed.mutating and _is_demo_mode():
        raise PermissionError(DEMO_READONLY_MSG)

    ws = (
        Path(workspace_dir).expanduser().resolve()
        if workspace_dir is not None
        else get_workspace_dir().resolve()
    )

    if parsed.name == "help":
        lines = [f"{item['usage']} — {item['description']}" for item in SLASH_COMMAND_SPECS]
        return {
            "ok": True,
            "command": "help",
            "mutating": False,
            "commands": list(SLASH_COMMAND_SPECS),
            "summary": "\n".join(lines),
        }

    if parsed.name == "blast-radius":
        try:
            safe = tools._safe_path(parsed.arg)
        except ValueError as exc:
            raise PermissionError(str(exc)) from exc
        rel_path = safe.relative_to(ws).as_posix()
        demo = _is_demo_mode()
        if demo and not any(ws.iterdir()) if ws.is_dir() else demo:
            graph = CodeKnowledgeGraph(workspace_dir=ws).build_from_sources(DEMO_FILES)
        else:
            graph = CodeKnowledgeGraph.from_workspace(ws, persist=False)
        blast = graph.get_blast_radius(rel_path)
        return {
            "ok": True,
            "command": "blast-radius",
            "mutating": False,
            "file": rel_path,
            "blast_radius": blast,
        }

    if parsed.name == "plan":
        harness = AgenticSDLC(
            workspace_dir=ws,
            mode="plan_only",
            plan_only=True,
            max_steps=max(1, min(100, int(max_steps))),
        )
        res = harness.run(parsed.arg)
        payload = res.to_dict()
        payload["command"] = "plan"
        payload["mutating"] = True
        return payload

    if parsed.name == "test":
        targets: List[str] = []
        if parsed.arg:
            try:
                safe = tools._safe_path(parsed.arg)
            except ValueError as exc:
                raise PermissionError(str(exc)) from exc
            rel_path = safe.relative_to(ws).as_posix()
            kg = CodeKnowledgeGraph.from_workspace(ws, persist=False)
            impacted = kg.impacted_tests([rel_path])
            if impacted:
                targets = impacted
            elif Path(rel_path).name.startswith("test_") and safe.is_file():
                targets = [rel_path]
        cmd = (
            [sys.executable, "-m", "unittest", "-v", *targets]
            if targets
            else [sys.executable, "-m", "unittest", "discover", "-v"]
        )
        timeout_sec = get_command_timeout(60)
        try:
            proc = subprocess.run(
                cmd,
                cwd=str(ws),
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=timeout_sec,
                env=_make_safe_env(),
            )
            output = f"Exit Code: {proc.returncode}\n"
            if proc.stdout:
                output += f"STDOUT:\n{proc.stdout}\n"
            if proc.stderr:
                output += f"STDERR:\n{proc.stderr}\n"
        except subprocess.TimeoutExpired:
            output = f"Exit Code: -1\nError: Test command timed out after {timeout_sec}s."
        passed = _unittest_passed(output)
        return {
            "ok": True,
            "command": "test",
            "mutating": True,
            "passed": passed,
            "targets": targets or ["discover"],
            "output": output,
        }

    if parsed.name == "rewind":
        if not TaskGraph.exists(ws):
            raise FileNotFoundError("No task graph found in active workspace.")
        graph = TaskGraph.load(ws)
        task_id = parsed.arg
        if not task_id:
            cps = graph.checkpoints()
            if not cps:
                raise ValueError("No task checkpoints available to rewind.")
            task_id = str(cps[-1]["id"])
        node = graph.get_node(task_id)
        if not node.checkpoint_commit:
            raise ValueError(f"Task '{task_id}' does not have a checkpoint commit.")
        message = rollback_to_commit(
            node.checkpoint_commit,
            exclude_factory=True,
            exclude_juno=True,
            workspace_dir=ws,
        )
        graph.rewind_to_task(task_id, persist=True)
        return {
            "ok": True,
            "command": "rewind",
            "mutating": True,
            "task_id": task_id,
            "commit_hash": node.checkpoint_commit,
            "message": message,
            "task_graph": graph.to_dict(),
        }

    raise ValueError(f"Unsupported slash command '/{parsed.name}'.")
