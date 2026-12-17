"""CLI entrypoint (`python -m harness`) for running the non-linear AgenticSDLC loop."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys
from typing import Any, Dict, List, Optional

from harness.loop import AgenticRunResult, AgenticSDLC
import tools


def _cli_agentic_printer(ev: Dict[str, Any]) -> None:
    """Print structured progress lines for AgenticSDLC CLI runs."""
    ev_type = ev.get("type")
    if ev_type == "mode_transition":
        print(f"[mode] {ev.get('from', '')} -> {ev.get('to', '')} ({ev.get('reason', '')})")
    elif ev_type == "tool_call":
        args = ev.get("args") or {}
        target = args.get("path") or args.get("file_path") or args.get("name") or ""
        suffix = f" ({target})" if target else ""
        print(f"[tool] {ev.get('tool', '')}{suffix}")
    elif ev_type == "task_started":
        print(f"[task:start] {ev.get('task_id', '')}: {ev.get('title', '')}")
    elif ev_type == "task_completed":
        status = "ok" if ev.get("ok", True) else "failed"
        print(f"[task:{status}] {ev.get('task_id', '')}: {ev.get('title', '')}")
    elif ev_type == "task_replanned":
        print(f"[task:replan] {ev.get('task_id', '')} ({ev.get('source', 'llm')})")
    elif ev_type == "subagent_start":
        print(f"[subagent:start] {ev.get('role', '')}")
    elif ev_type == "subagent_done":
        print(f"[subagent:done] {ev.get('role', '')}")


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m harness",
        description="Juno AI — AgenticSDLC CLI (default non-linear execution harness)",
    )
    parser.add_argument("prompt", nargs="*", help="Task or software specification for AgenticSDLC")
    parser.add_argument(
        "--mode",
        choices=("auto", "plan_only", "execute"),
        default="auto",
        help="Execution mode (default: auto)",
    )
    parser.add_argument(
        "--workspace",
        default=None,
        help="Workspace directory path (defaults to active Juno workspace)",
    )
    parser.add_argument(
        "--max-steps",
        type=int,
        default=24,
        help="Maximum ReAct steps (default: 24)",
    )
    parser.add_argument(
        "--no-planner",
        action="store_true",
        help="Disable automatic TaskGraph DAG decomposition for multi-step prompts",
    )
    parser.add_argument(
        "--approve-plan",
        action="store_true",
        help="Approve existing plan.md and resume execution",
    )
    parser.add_argument("--undo", action="store_true", help="Roll back the last workspace checkpoint")
    parser.add_argument("--export-branch", default=None, help="Export verified workspace to a Git branch")
    parser.add_argument("--push-branch", action="store_true", help="Push exported branch to origin")
    parser.add_argument("--create-pr", action="store_true", help="Create GitHub PR for exported branch")
    parser.add_argument("--json", action="store_true", help="Print structured JSON result summary")
    return parser


def main(argv: Optional[List[str]] = None) -> int:
    """Run AgenticSDLC from the command line and return an integer exit code."""
    parser = _build_parser()
    args = parser.parse_args(argv)

    if args.undo:
        print(tools.undo_last_checkpoint())
        return 0

    ws_dir = Path(args.workspace).expanduser().resolve() if args.workspace else tools.get_workspace_dir().resolve()
    ws_dir.mkdir(parents=True, exist_ok=True)
    user_prompt = " ".join(args.prompt).strip()

    harness = AgenticSDLC(
        workspace_dir=ws_dir,
        mode="execute" if args.approve_plan else args.mode,
        plan_only=(args.mode == "plan_only" and not args.approve_plan),
        max_steps=max(1, int(args.max_steps)),
        use_planner=False if args.no_planner else None,
    )

    result: AgenticRunResult
    if args.approve_plan:
        snap = harness.approve_plan(persist=True)
        resume_prompt = user_prompt or snap.pending_prompt
        if not resume_prompt:
            if args.json:
                print(json.dumps({"ok": True, "plan_approved": True, "resumed": False}, indent=2))
            else:
                print("plan.md marked approved (no pending prompt to resume).")
            return 0
        result = harness.resume(resume_prompt, on_event=None if args.json else _cli_agentic_printer)
    else:
        if not user_prompt:
            try:
                user_prompt = input("Describe the task or project for AgenticSDLC: ").strip()
            except EOFError:
                user_prompt = ""
        if not user_prompt:
            print("Error: Empty task prompt.", file=sys.stderr)
            return 1
        result = harness.run(user_prompt, on_event=None if args.json else _cli_agentic_printer)

    if args.json:
        print(json.dumps(result.to_dict(), indent=2))
    else:
        print("\n" + "=" * 65)
        print(f"AGENTIC SDLC {'SUCCEEDED' if result.success else 'FAILED'} ({result.status})")
        print(f"Steps: {result.steps_used} | Tokens: {result.total_tokens} | Time: {result.elapsed_sec}s")
        if result.summary:
            print(f"Summary: {result.summary}")
        if result.error:
            print(f"Error: {result.error}")
        print("=" * 65)

    if args.export_branch and result.success:
        prev_ws = tools.get_workspace_dir().resolve()
        switched = prev_ws != ws_dir
        if switched:
            tools.set_workspace_dir(ws_dir, persist_recent=False)
        try:
            export_res = tools.export_workspace_to_branch(
                branch_name=args.export_branch,
                push=args.push_branch,
                create_pr=args.create_pr,
            )
            if export_res.get("ok"):
                print(f"Exported Branch: {export_res.get('branch')} ({export_res.get('commit_sha')})")
                if export_res.get("pr_url"):
                    print(f"PR URL:          {export_res.get('pr_url')}")
            else:
                print(f"Export Error:    {export_res.get('error', 'Unknown export error.')}", file=sys.stderr)
        finally:
            if switched:
                tools.set_workspace_dir(prev_ws, persist_recent=False)

    return 0 if result.success else 1


if __name__ == "__main__":
    raise SystemExit(main())
