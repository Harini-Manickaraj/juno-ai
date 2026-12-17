"""Core 6-stage SDLC pipeline orchestrator, quick-fix runner, and CLI entrypoint."""

from __future__ import annotations

import argparse
from dataclasses import dataclass, field
import sys
import threading
import time
from typing import Any, Callable, Dict, List, Optional

from agents.base_agent import (
    AgentRunResult,
    SpecializedAgent,
    _unittest_passed,
    build_session_trace,
)
from agents.roles import create_sdlc_agents
from pipeline.gates import (
    _SHADOW_NAMES,
    _check_anti_cheat_and_rollback,
    _collect_file_test_hashes,
    _compute_test_ast_hashes,
    _count_tests_and_assertions,
    _emit_traceability_report,
    _extract_test_trace_corpus,
    _has_blocking_review_findings,
    _has_skip_decorator,
    _iter_workspace_test_files,
    _snapshot_test_ast_hashes,
    _suspicious_new_test_files,
    _verify_test_ast_hashes,
    _write_qa_report,
    check_requirement_traceability,
)
from pipeline.prompts import (
    _build_fallback_readme,
    _build_stage_prompt,
    _collect_iterate_context,
    _is_test_or_init_py,
    _list_generated_files,
    _read_workspace_text,
)
import tools

STAGE_ORDER = [
    ("analyst", "Stage 1: Requirements Analysis"),
    ("architect", "Stage 2: System Architecture & Design"),
    ("developer", "Stage 3: Core Implementation"),
    ("qa_debugger", "Stage 4: QA Testing & Self-Healing"),
    ("writer", "Stage 5: Technical Documentation"),
    ("reviewer", "Stage 6: Code Review"),
]

STAGE_PROGRESS_LABELS = {
    "analyst": "Writing requirements\u2026",
    "architect": "Designing file layout\u2026",
    "developer": "Writing code and tests\u2026",
    "qa_debugger": "Running unit tests\u2026",
    "writer": "Writing README\u2026",
    "reviewer": "Reviewing code\u2026",
}


@dataclass
class FactoryPipelineResult:
    project_prompt: str
    success: bool
    stages: List[AgentRunResult] = field(default_factory=list)
    total_steps: int = 0
    total_tokens: int = 0
    total_elapsed_sec: float = 0.0
    failed_stage: Optional[str] = None
    trace: Dict[str, Any] = field(default_factory=dict)


def run_software_factory(
    user_request: str,
    on_event: Optional[Callable[[Dict[str, Any]], None]] = None,
    confirm_fn: Optional[Callable[[str], bool]] = None,
    auto_approve_tests: bool = False,
    iterate: bool = False,
    pause_after_spec: bool = False,
    spec_approval_fn: Optional[Callable[[], bool]] = None,
    cancel_event: Optional[threading.Event] = None,
) -> FactoryPipelineResult:
    """Execute the 6-stage multi-agent SDLC pipeline inside workspace/.

    Args:
        user_request:       Natural-language description of the project to build.
        on_event:           SSE event callback (dict payload).
        confirm_fn:         HITL gate for shell commands; None = auto-approve.
        auto_approve_tests: Convenience shorthand that sets confirm_fn to auto-approve.
        iterate:            If True and existing specs exist, skip Stages 1-2 and reuse them.
        pause_after_spec:   If True (and not iterating), pause after Stage 2 and wait for
                            spec_approval_fn() to return True before Stage 3 begins.
        spec_approval_fn:   Callable that blocks until the user approves or cancels the spec.
                            Return True = approved, False = cancelled.
        cancel_event:       Optional threading.Event checked cooperatively across stages/steps/tools.
    """
    agents = create_sdlc_agents()
    pipeline_start = time.time()
    stage_results: List[AgentRunResult] = []
    trace_entries: List[Dict[str, Any]] = []
    summaries: Dict[str, str] = {}
    is_iterate = iterate and (tools.WORKSPACE_DIR / ".factory" / "01_requirements.md").exists()

    def emit(payload: Dict[str, Any]) -> None:
        if on_event:
            on_event(payload)

    def _is_cancelled() -> bool:
        return cancel_event is not None and cancel_event.is_set()

    def _finish_cancelled(stage_title: Optional[str] = None) -> FactoryPipelineResult:
        total_steps = sum(r.steps_used for r in stage_results)
        total_tokens = sum(r.total_tokens for r in stage_results)
        elapsed = round(time.time() - pipeline_start, 2)
        trace_snapshot = build_session_trace(trace_entries)
        emit({"type": "pipeline_cancelled", "stage": stage_title, "trace": trace_snapshot})
        return FactoryPipelineResult(
            project_prompt=user_request,
            success=False,
            stages=stage_results,
            total_steps=total_steps,
            total_tokens=total_tokens,
            total_elapsed_sec=elapsed,
            failed_stage=stage_title or "Cancelled",
            trace=trace_snapshot,
        )

    if auto_approve_tests and confirm_fn is None:
        def confirm_fn(_cmd: str) -> bool:
            return True

    emit({
        "type": "pipeline_start",
        "request": user_request,
        "total_stages": len(STAGE_ORDER),
        "iterate": is_iterate,
    })

    for idx, (stage_key, stage_title) in enumerate(STAGE_ORDER, start=1):
        if _is_cancelled():
            return _finish_cancelled(stage_title)

        emit({
            "type": "stage_start",
            "stage_index": idx,
            "stage_key": stage_key,
            "stage_title": stage_title,
            "progress_text": STAGE_PROGRESS_LABELS.get(stage_key, "Working\u2026"),
        })

        agent = agents[stage_key]

        # ── Iterate mode: skip analyst + architect if specs exist ──────────
        if is_iterate and stage_key in ("analyst", "architect"):
            spec_path = ".factory/01_requirements.md" if stage_key == "analyst" else ".factory/02_architecture.md"
            spec_file = tools.WORKSPACE_DIR / spec_path
            if spec_file.exists():
                summaries[stage_key] = spec_file.read_text(encoding="utf-8", errors="replace")
            res = AgentRunResult(
                role=agent.role,
                success=True,
                summary="Reused Existing Spec",
                steps_used=0,
                total_tokens=0,
                elapsed_sec=0.0,
            )
            stage_results.append(res)
            trace_entries.append(res.to_trace_dict())
            emit({
                "type": "stage_end",
                "stage_index": idx,
                "stage_key": stage_key,
                "stage_title": stage_title,
                "success": True,
                "skipped": True,
                "steps_used": 0,
                "total_tokens": 0,
                "elapsed_sec": 0.0,
                "artifacts_touched": [],
                "summary": res.summary,
                "trace": build_session_trace(trace_entries),
            })
            continue

        stage_prompt = _build_stage_prompt(stage_key, user_request, summaries, iterate=is_iterate)

        # ── QA / Reviewer stages: checkpoint + anti-cheat snapshot ────────
        stage_start_commit: Optional[str] = None
        qa_pre_ast_hashes: Dict[str, str] = {}
        qa_pre_tests = 0
        qa_pre_asserts = 0
        qa_command_denied = False
        if stage_key == "qa_debugger":
            stage_t0 = time.perf_counter()
            tools.checkpoint_workspace("stage_start: qa_debugger")
            stage_start_commit = tools.get_head_commit()
            qa_pre_ast_hashes = _snapshot_test_ast_hashes()
            qa_pre_tests, qa_pre_asserts = _count_tests_and_assertions()
        elif stage_key == "reviewer":
            stage_t0 = time.perf_counter()
            tools.checkpoint_workspace("stage_start: reviewer")
            stage_start_commit = tools.get_head_commit()
            qa_pre_ast_hashes = _snapshot_test_ast_hashes()
            qa_pre_tests, qa_pre_asserts = _count_tests_and_assertions()

        if stage_key == "qa_debugger":
            test_files = _iter_workspace_test_files()
            workspace_files = _list_generated_files()
            files_listing = "\n".join(f"- {f}" for f in workspace_files) or "(none)"
            code_snapshot = "\n\n".join(
                f"--- {f.name} ---\n{f.read_text(encoding='utf-8', errors='replace')}"
                for f in sorted(tools.WORKSPACE_DIR.glob("*.py"))
            )

            if test_files:
                if _is_cancelled():
                    return _finish_cancelled(stage_title)
                if confirm_fn is None or confirm_fn("python -m unittest discover -v"):
                    if _is_cancelled():
                        return _finish_cancelled(stage_title)
                    emit({"type": "tool_call", "stage_key": stage_key, "role": agent.role,
                          "tool": "run_command", "args": {"command": "python -m unittest discover -v"}})
                    tools.set_current_cancel_event(cancel_event)
                    try:
                        test_out = tools.run_command("python -m unittest discover -v", auto_approve=True)
                    finally:
                        tools.set_current_cancel_event(None)
                    if _is_cancelled():
                        return _finish_cancelled(stage_title)
                    emit({"type": "tool_result", "stage_key": stage_key, "role": agent.role,
                          "tool": "run_command", "result": test_out})

                    if _unittest_passed(test_out):
                        stage_elapsed = round(time.perf_counter() - stage_t0, 2)
                        res = AgentRunResult(
                            role=agent.role,
                            success=True,
                            summary=f"All unit tests passed on first execution.\n{test_out}",
                            steps_used=1,
                            total_tokens=0,
                            elapsed_sec=stage_elapsed,
                        )
                        _emit_traceability_report(stage_key, agent.role, res, emit)
                        stage_results.append(res)
                        trace_entries.append(res.to_trace_dict())
                        summaries[stage_key] = res.summary
                        emit({
                            "type": "stage_end",
                            "stage_index": idx,
                            "stage_key": stage_key,
                            "stage_title": stage_title,
                            "role": agent.role,
                            "success": True,
                            "steps_used": 1,
                            "total_tokens": 0,
                            "elapsed_sec": stage_elapsed,
                            "summary": res.summary,
                            "error": None,
                            "trace": build_session_trace(trace_entries),
                        })
                        continue

                    stage_prompt += (
                        f"\n\nInitial test run output:\n{test_out}"
                        f"\n\nCurrent workspace files:\n{files_listing}"
                        f"\n\nCurrent workspace Python files:\n{code_snapshot}"
                        "\n\nFix bugs directly in the non-test production source files with edit_file/write_file "
                        "(tests re-run automatically), or write `.factory/04_qa_report.md` "
                        "with the failure diagnosis for the Developer repair pass."
                    )
                else:
                    qa_command_denied = True
            elif not test_files:
                stage_prompt += (
                    "\n\nNo `test_*.py` file was found at workspace root."
                    f"\n\nCurrent workspace files:\n{files_listing}"
                    f"\n\nCurrent workspace Python files:\n{code_snapshot}"
                    "\n\nWrite `.factory/04_qa_report.md` reporting the missing `test_*.py` suite "
                    "so the Developer repair pass can create it."
                )

        # ── Writer stage: LLM with deterministic fallback ─────────────────
        if stage_key == "writer":
            writer_t0 = time.perf_counter()
            try:
                res = agent.run(
                    task_prompt=stage_prompt,
                    on_event=on_event,
                    confirm_fn=confirm_fn,
                    cancel_event=cancel_event,
                )
            except Exception as exc:
                res = AgentRunResult(
                    role=agent.role,
                    success=False,
                    summary=f"{agent.role} failed: {exc}",
                    error=str(exc),
                )
            if _is_cancelled() or res.error == "cancelled":
                return _finish_cancelled(stage_title)
            if not res.success:
                readme_text = _build_fallback_readme(user_request, summaries.get("qa_debugger", ""))
                write_res = tools.write_file("README.md", readme_text)
                emit({
                    "type": "tool_result",
                    "stage_key": stage_key,
                    "role": agent.role,
                    "tool": "write_file",
                    "output": write_res,
                })
                res = AgentRunResult(
                    role=agent.role,
                    success=True,
                    summary="DEGRADED (offline fallback): Generated README.md using deterministic template because LLM inference was unavailable.",
                    steps_used=res.steps_used or 1,
                    total_tokens=res.total_tokens,
                    elapsed_sec=round(time.perf_counter() - writer_t0, 2),
                    artifacts_touched=["README.md"],
                )
        elif qa_command_denied:
            if _is_cancelled():
                return _finish_cancelled(stage_title)
            res = AgentRunResult(
                role=agent.role,
                success=False,
                summary="QA test execution cancelled or timed out.",
                elapsed_sec=round(time.perf_counter() - stage_t0, 2),
                error="command_approval_cancelled",
            )
        else:
            allow_test_edits = stage_key == "developer" and is_iterate
            pre_iter_tests, pre_iter_asserts = (
                _count_tests_and_assertions() if allow_test_edits else (0, 0)
            )
            if allow_test_edits:
                tools.set_allow_existing_test_edits(True)
            try:
                res = agent.run(
                    task_prompt=stage_prompt,
                    on_event=on_event,
                    confirm_fn=confirm_fn,
                    cancel_event=cancel_event,
                )
            finally:
                if allow_test_edits:
                    tools.set_allow_existing_test_edits(False)

        if _is_cancelled() or res.error == "cancelled":
            return _finish_cancelled(stage_title)

        if stage_key == "developer" and is_iterate:
            post_iter_tests, post_iter_asserts = _count_tests_and_assertions()
            removed_tests = max(0, pre_iter_tests - post_iter_tests)
            removed_asserts = max(0, pre_iter_asserts - post_iter_asserts)
            if removed_tests > 0 or removed_asserts > 0:
                warn_msg = (
                    f"[ITERATE] Developer removed {removed_tests} tests / "
                    f"{removed_asserts} assertions"
                )
                note = (
                    f"{warn_msg} "
                    f"(tests: {pre_iter_tests} -> {post_iter_tests}, "
                    f"assertions: {pre_iter_asserts} -> {post_iter_asserts})"
                )
                emit({
                    "type": "tool_result",
                    "stage_key": stage_key,
                    "role": agent.role,
                    "tool": warn_msg,
                    "output": note,
                    "detail": warn_msg,
                    "tests_removed": removed_tests,
                    "assertions_removed": removed_asserts,
                })
                res.summary = f"{res.summary}\n{note}" if res.summary else note

        # ── QA post-processing: anti-cheat + bounded Dev feedback loop ────
        qa_extra_traces: List[Dict[str, Any]] = []
        if stage_key == "qa_debugger" and not qa_command_denied:
            qa_base_trace = res.to_trace_dict()
            cheat_msg = _check_anti_cheat_and_rollback(
                qa_pre_ast_hashes,
                qa_pre_tests,
                qa_pre_asserts,
                stage_start_commit,
                context_label="QA stage",
            )
            if cheat_msg:
                emit({"type": "anti_cheat_violation", "stage_key": stage_key, "detail": cheat_msg})
                res = AgentRunResult(
                    role=agent.role,
                    success=False,
                    summary=cheat_msg,
                    steps_used=res.steps_used,
                    total_tokens=res.total_tokens,
                    elapsed_sec=round(time.perf_counter() - stage_t0, 2),
                    error="anti_cheat_violation",
                )

            elif not res.success:
                if _is_cancelled():
                    return _finish_cancelled(stage_title)
                emit({"type": "tool_call", "stage_key": stage_key, "role": agent.role,
                      "tool": "run_command", "args": {"command": "python -m unittest discover -v"}})
                tools.set_current_cancel_event(cancel_event)
                try:
                    verify_out = tools.run_command("python -m unittest discover -v", auto_approve=True)
                finally:
                    tools.set_current_cancel_event(None)
                if _is_cancelled():
                    return _finish_cancelled(stage_title)
                emit({"type": "tool_result", "stage_key": stage_key, "role": agent.role,
                      "tool": "run_command", "result": verify_out})

                if _unittest_passed(verify_out):
                    res.success = True
                    res.error = None
                    res.summary = f"Unit tests verified passing after QA edits.\n{verify_out}"
                else:
                    _write_qa_report(verify_out)
                    emit({"type": "qa_feedback_loop_start",
                          "stage_key": stage_key,
                          "detail": "Tests failed \u2014 fixing code without touching tests\u2026"})

                    tasks_md = _read_workspace_text(".factory/03_tasks.md")
                    qa_report = _read_workspace_text(".factory/04_qa_report.md")
                    dev_repair_prompt = (
                        f"Original Project Request:\n{user_request}\n\n"
                        "URGENT — QA has detected test failures. Read `.factory/04_qa_report.md` for the "
                        "exact failure tracebacks and apply the minimum targeted fixes to the production source "
                        "code (do NOT modify `test_*.py` files) to make all tests pass.\n\n"
                        f"--- .factory/04_qa_report.md ---\n{qa_report}\n\n"
                        f"--- .factory/03_tasks.md ---\n{tasks_md or '(read from workspace)'}"
                    )
                    dev_repair_agent = SpecializedAgent(
                        role="Senior Developer",
                        allowed_tools=["read_file", "write_file", "edit_file", "list_files"],
                        max_steps=6,
                        system_prompt=agents["developer"].system_prompt,
                    )
                    repair_res = dev_repair_agent.run(
                        task_prompt=dev_repair_prompt,
                        on_event=on_event,
                        confirm_fn=confirm_fn,
                        cancel_event=cancel_event,
                    )
                    if _is_cancelled() or repair_res.error == "cancelled":
                        return _finish_cancelled(stage_title)
                    repair_trace = repair_res.to_trace_dict()
                    repair_trace["agent_role"] = "Senior Developer (QA Repair)"
                    qa_extra_traces = [qa_base_trace, repair_trace]
                    emit({"type": "qa_feedback_loop_end",
                          "stage_key": stage_key,
                          "developer_success": repair_res.success,
                          "developer_summary": repair_res.summary})

                    repair_cheat_msg = _check_anti_cheat_and_rollback(
                        qa_pre_ast_hashes,
                        qa_pre_tests,
                        qa_pre_asserts,
                        stage_start_commit,
                        context_label="QA/Developer repair pass",
                    )
                    if repair_cheat_msg:
                        emit({"type": "anti_cheat_violation", "stage_key": stage_key, "detail": repair_cheat_msg})
                        res = AgentRunResult(
                            role=agent.role,
                            success=False,
                            summary=repair_cheat_msg,
                            steps_used=res.steps_used + repair_res.steps_used,
                            total_tokens=res.total_tokens + repair_res.total_tokens,
                            elapsed_sec=round(time.perf_counter() - stage_t0, 2),
                            error="anti_cheat_violation",
                        )
                    else:
                        emit({"type": "tool_call", "stage_key": stage_key, "role": agent.role,
                              "tool": "run_command", "args": {"command": "python -m unittest discover -v"}})
                        tools.set_current_cancel_event(cancel_event)
                        try:
                            final_out = tools.run_command("python -m unittest discover -v", auto_approve=True)
                        finally:
                            tools.set_current_cancel_event(None)
                        if _is_cancelled():
                            return _finish_cancelled(stage_title)
                        emit({"type": "tool_result", "stage_key": stage_key, "role": agent.role,
                              "tool": "run_command", "result": final_out})

                        if _unittest_passed(final_out):
                            res.success = True
                            res.error = None
                            res.summary = (
                                f"Unit tests passed after Developer repair pass.\n{final_out}"
                            )
                            res.steps_used += repair_res.steps_used
                            res.total_tokens += repair_res.total_tokens
                            res.artifacts_touched = sorted(set(
                                res.artifacts_touched + repair_res.artifacts_touched
                            ))
                        else:
                            res.error = "qa_tests_still_failing_after_repair"
                            res.summary = (
                                f"Tests still failing after bounded Developer repair pass.\n{final_out}"
                            )

            res.elapsed_sec = round(time.perf_counter() - stage_t0, 2)
            if res.success:
                _emit_traceability_report(stage_key, agent.role, res, emit)

        # ── Code Reviewer post-processing: blocking findings -> fix + retest ─
        reviewer_extra_traces: List[Dict[str, Any]] = []
        if stage_key == "reviewer":
            rev_base_trace = res.to_trace_dict()
            review_file = tools.WORKSPACE_DIR / ".factory" / "06_review.md"
            if not review_file.exists():
                review_file.parent.mkdir(parents=True, exist_ok=True)
                review_file.write_text(
                    f"# Code Review Report\n\n## Blocking Findings\nNone.\n\n## Summary\n{res.summary}\n\n## Verdict\nAPPROVE\n",
                    encoding="utf-8",
                )
                if ".factory/06_review.md" not in res.artifacts_touched:
                    res.artifacts_touched.append(".factory/06_review.md")
            review_text = _read_workspace_text(".factory/06_review.md")
            has_blocking = _has_blocking_review_findings(review_text)
            if not has_blocking and not res.success and res.error == "max_steps_exceeded":
                res.success = True
                res.error = None
                res.summary = "Code Review completed (.factory/06_review.md written with no blocking findings)."
            if has_blocking:
                if _is_cancelled():
                    return _finish_cancelled(stage_title)
                emit({
                    "type": "code_review_fix_start",
                    "stage_key": stage_key,
                    "detail": "Reviewer found an issue, fixing it\u2026",
                })
                dev_fix_prompt = (
                    f"Original Project Request:\n{user_request}\n\n"
                    "URGENT — Code Review reported blocking findings in `.factory/06_review.md`. "
                    "Address every blocking finding in the non-test production source files "
                    "(do NOT modify `test_*.py` files).\n\n"
                    f"--- .factory/06_review.md ---\n{review_text}"
                )
                dev_fix_agent = SpecializedAgent(
                    role="Senior Developer",
                    allowed_tools=["read_file", "write_file", "edit_file", "list_files"],
                    max_steps=10,
                    system_prompt=agents["developer"].system_prompt,
                )
                fix_res = dev_fix_agent.run(
                    task_prompt=dev_fix_prompt,
                    on_event=on_event,
                    confirm_fn=confirm_fn,
                    cancel_event=cancel_event,
                )
                if _is_cancelled() or fix_res.error == "cancelled":
                    return _finish_cancelled(stage_title)
                fix_trace = fix_res.to_trace_dict()
                fix_trace["agent_role"] = "Senior Developer (Review Fix)"
                reviewer_extra_traces = [rev_base_trace, fix_trace]
                emit({
                    "type": "code_review_fix_end",
                    "stage_key": stage_key,
                    "developer_success": fix_res.success,
                    "developer_summary": fix_res.summary,
                })

                review_cheat_msg = _check_anti_cheat_and_rollback(
                    qa_pre_ast_hashes,
                    qa_pre_tests,
                    qa_pre_asserts,
                    stage_start_commit,
                    context_label="Code review fix pass",
                )
                if review_cheat_msg:
                    emit({"type": "anti_cheat_violation", "stage_key": stage_key, "detail": review_cheat_msg})
                    res = AgentRunResult(
                        role=agent.role,
                        success=False,
                        summary=review_cheat_msg,
                        steps_used=res.steps_used + fix_res.steps_used,
                        total_tokens=res.total_tokens + fix_res.total_tokens,
                        elapsed_sec=round(time.perf_counter() - stage_t0, 2),
                        error="anti_cheat_violation",
                    )
                else:
                    emit({
                        "type": "tool_call",
                        "stage_key": stage_key,
                        "role": agent.role,
                        "tool": "run_command",
                        "args": {"command": "python -m unittest discover -v"},
                    })
                    tools.set_current_cancel_event(cancel_event)
                    try:
                        review_test_out = tools.run_command("python -m unittest discover -v", auto_approve=True)
                    finally:
                        tools.set_current_cancel_event(None)
                    if _is_cancelled():
                        return _finish_cancelled(stage_title)
                    emit({
                        "type": "tool_result",
                        "stage_key": stage_key,
                        "role": agent.role,
                        "tool": "run_command",
                        "result": review_test_out,
                    })
                    res.steps_used += fix_res.steps_used
                    res.total_tokens += fix_res.total_tokens
                    res.artifacts_touched = sorted(set(res.artifacts_touched + fix_res.artifacts_touched))
                    if _unittest_passed(review_test_out):
                        res.success = True
                        res.error = None
                        res.summary = (
                            f"Blocking review findings fixed and unit tests re-verified.\n{review_test_out}"
                        )
                    else:
                        res.success = False
                        res.error = "review_fix_tests_failed"
                        res.summary = (
                            f"Unit tests failed after Code Reviewer fix pass.\n{review_test_out}"
                        )
            res.elapsed_sec = round(time.perf_counter() - stage_t0, 2)

        # ── Spec approval gate: pause after Stage 2 if requested ──────────
        if stage_key == "architect" and pause_after_spec and not is_iterate and res.success:
            req_md = _read_workspace_text(".factory/01_requirements.md")
            arch_md = _read_workspace_text(".factory/02_architecture.md")
            tasks_md = _read_workspace_text(".factory/03_tasks.md")
            emit({
                "type": "spec_approval_required",
                "stage_key": stage_key,
                "artifacts": {
                    ".factory/01_requirements.md": req_md,
                    ".factory/02_architecture.md": arch_md,
                    ".factory/03_tasks.md": tasks_md,
                },
            })
            if spec_approval_fn is not None:
                approved = spec_approval_fn()
            else:
                approved = True

            if not approved:
                if _is_cancelled():
                    return _finish_cancelled(stage_title)
                cancel_res = AgentRunResult(
                    role=agent.role,
                    success=False,
                    summary="Pipeline cancelled by user during spec review.",
                    steps_used=res.steps_used,
                    total_tokens=res.total_tokens,
                    elapsed_sec=res.elapsed_sec,
                    error="spec_review_cancelled",
                    model_used=res.model_used,
                    input_tokens=res.input_tokens,
                    output_tokens=res.output_tokens,
                    estimated_cost_usd=res.estimated_cost_usd,
                )
                stage_results.append(cancel_res)
                trace_entries.append(cancel_res.to_trace_dict())
                trace_snapshot = build_session_trace(trace_entries)
                summaries[stage_key] = cancel_res.summary
                emit({
                    "type": "stage_end",
                    "stage_index": idx,
                    "stage_key": stage_key,
                    "stage_title": stage_title,
                    "success": False,
                    "skipped": False,
                    "steps_used": cancel_res.steps_used,
                    "total_tokens": cancel_res.total_tokens,
                    "elapsed_sec": cancel_res.elapsed_sec,
                    "artifacts_touched": res.artifacts_touched,
                    "summary": cancel_res.summary,
                    "trace": trace_snapshot,
                })
                total_steps = sum(r.steps_used for r in stage_results)
                total_tokens = sum(r.total_tokens for r in stage_results)
                elapsed = round(time.time() - pipeline_start, 2)
                emit({"type": "pipeline_error", "failed_stage": stage_title,
                      "error": cancel_res.error, "trace": trace_snapshot})
                return FactoryPipelineResult(
                    project_prompt=user_request,
                    success=False,
                    stages=stage_results,
                    total_steps=total_steps,
                    total_tokens=total_tokens,
                    total_elapsed_sec=elapsed,
                    failed_stage=stage_title,
                    trace=trace_snapshot,
                )
            emit({"type": "spec_approved", "stage_key": stage_key})

        stage_results.append(res)
        if qa_extra_traces:
            trace_entries.extend(qa_extra_traces)
        elif reviewer_extra_traces:
            trace_entries.extend(reviewer_extra_traces)
        else:
            trace_entries.append(res.to_trace_dict())
        trace_snapshot = build_session_trace(trace_entries)
        summaries[stage_key] = res.summary

        emit({
            "type": "stage_end",
            "stage_index": idx,
            "stage_key": stage_key,
            "stage_title": stage_title,
            "success": res.success,
            "steps_used": res.steps_used,
            "total_tokens": res.total_tokens,
            "elapsed_sec": res.elapsed_sec,
            "artifacts_touched": res.artifacts_touched,
            "summary": res.summary,
            "trace": trace_snapshot,
        })

        if not res.success:
            total_steps = sum(r.steps_used for r in stage_results)
            total_tokens = sum(r.total_tokens for r in stage_results)
            elapsed = round(time.time() - pipeline_start, 2)
            emit({"type": "pipeline_error", "failed_stage": stage_title,
                  "error": res.error or res.summary, "trace": trace_snapshot})
            return FactoryPipelineResult(
                project_prompt=user_request,
                success=False,
                stages=stage_results,
                total_steps=total_steps,
                total_tokens=total_tokens,
                total_elapsed_sec=elapsed,
                failed_stage=stage_title,
                trace=trace_snapshot,
            )

    total_steps = sum(r.steps_used for r in stage_results)
    total_tokens = sum(r.total_tokens for r in stage_results)
    elapsed = round(time.time() - pipeline_start, 2)
    final_trace = build_session_trace(trace_entries)

    emit({
        "type": "pipeline_done",
        "success": True,
        "total_steps": total_steps,
        "total_tokens": total_tokens,
        "total_elapsed_sec": elapsed,
        "trace": final_trace,
    })

    return FactoryPipelineResult(
        project_prompt=user_request,
        success=True,
        stages=stage_results,
        total_steps=total_steps,
        total_tokens=total_tokens,
        total_elapsed_sec=elapsed,
        trace=final_trace,
    )


def run_quick_fix(
    error_output: str,
    target_file: str = "",
    on_event: Optional[Callable[[Dict[str, Any]], None]] = None,
) -> Dict[str, Any]:
    """Run a bounded QA/Developer repair pass on failing workspace code with anti-cheat guardrails."""
    def emit(payload: Dict[str, Any]) -> None:
        if on_event:
            on_event(payload)

    cleaned_error = (error_output or "").strip()
    if not cleaned_error:
        return {
            "status": "error",
            "success": False,
            "summary": "Error output cannot be empty.",
            "verification": "",
            "artifacts_touched": [],
        }

    agents = create_sdlc_agents()
    tools.checkpoint_workspace("stage_start: quick_fix")
    stage_start_commit = tools.get_head_commit()
    pre_ast_hashes = _snapshot_test_ast_hashes()
    pre_tests, pre_asserts = _count_tests_and_assertions()
    _write_qa_report(cleaned_error)

    context = _collect_iterate_context()
    target_hint = f"\nActive / Target File: `{target_file.strip()}`\n" if target_file and target_file.strip() else ""
    fix_prompt = (
        "URGENT — Unit tests or execution failed in `workspace/`.\n"
        f"{target_hint}\n"
        "Diagnose the failure traceback below and inspect the workspace files. "
        "Apply the minimum targeted bug fix using `edit_file` or `write_file` "
        "(do NOT delete or weaken existing `test_*.py` tests or assertions), "
        "then verify with `python -m unittest discover -v`.\n\n"
        f"--- Failure Output ---\n{cleaned_error}\n\n"
        f"--- Current Workspace Context ---\n{context or '(empty)'}"
    )

    repair_agent = SpecializedAgent(
        role="QA & Debugger",
        allowed_tools=agents["qa_debugger"].allowed_tools,
        max_steps=8,
        system_prompt=agents["qa_debugger"].system_prompt,
    )

    emit({"type": "quick_fix_start", "target_file": target_file})
    res = repair_agent.run(
        task_prompt=fix_prompt,
        on_event=on_event,
        confirm_fn=lambda _cmd: True,
    )

    cheat_msg = _check_anti_cheat_and_rollback(
        pre_ast_hashes,
        pre_tests,
        pre_asserts,
        stage_start_commit,
        context_label="Quick fix",
    )
    if cheat_msg:
        emit({"type": "anti_cheat_violation", "detail": cheat_msg})
        return {
            "status": "blocked",
            "success": False,
            "summary": cheat_msg,
            "verification": "",
            "artifacts_touched": [],
        }

    verify_out = tools.run_command("python -m unittest discover -v", auto_approve=True)
    passed = _unittest_passed(verify_out)
    emit({"type": "quick_fix_done", "success": passed, "verification": verify_out})

    return {
        "status": "fixed" if passed else "failed",
        "success": passed,
        "summary": res.summary,
        "verification": verify_out,
        "artifacts_touched": res.artifacts_touched,
    }


def _cli_event_printer(event: Dict[str, Any]) -> None:
    etype = event.get("type")
    if etype == "stage_start":
        print(f"\n{'=' * 65}\n[STAGE] {event.get('stage_title')}\n{'=' * 65}")
    elif etype == "tool_call":
        print(f"  -> Calling {event.get('tool')}({event.get('args')})")
    elif etype == "stage_end":
        status = "PASS" if event.get("success") else "FAIL"
        print(f"[{status}] {event.get('stage_title')} ({event.get('steps_used')} steps)")
    elif etype == "spec_approval_required":
        print("\n[SPEC REVIEW] Specs are ready. Review .factory/ and press Enter to approve (or type 'cancel').")
    elif etype == "qa_feedback_loop_start":
        print(f"  [QA->Dev] {event.get('detail', 'Bounded repair pass starting...')}")
    elif etype == "qa_feedback_loop_end":
        ok = event.get("developer_success")
        print(f"  [QA->Dev] Developer repair {'succeeded' if ok else 'failed'}.")
    elif etype == "code_review_fix_start":
        print(f"  [Review->Dev] {event.get('detail', 'Bounded review fix pass starting...')}")
    elif etype == "code_review_fix_end":
        ok = event.get("developer_success")
        print(f"  [Review->Dev] Developer fix {'succeeded' if ok else 'failed'}.")


def main() -> None:
    parser = argparse.ArgumentParser(description="Juno AI — Agentic SDLC Workbench CLI")
    parser.add_argument("prompt", nargs="*", help="Software project specification to build")
    parser.add_argument("--auto-approve", action="store_true", help="Auto-approve QA test commands")
    parser.add_argument("--pause-after-spec", action="store_true",
                        help="Pause after Stage 2 for manual spec review before Stage 3")
    parser.add_argument("--undo", action="store_true", help="Roll back the last workspace checkpoint")
    parser.add_argument(
        "--agentic",
        action="store_true",
        help="Run the non-linear AgenticSDLC harness instead of the fixed 6-stage pipeline",
    )
    parser.add_argument(
        "--mode",
        choices=("auto", "plan_only", "execute"),
        default="auto",
        help="Execution mode when using --agentic (default: auto)",
    )
    parser.add_argument(
        "--export-branch",
        default=None,
        help="Export verified workspace to a Git branch after a successful factory run",
    )
    parser.add_argument(
        "--push-branch",
        action="store_true",
        help="Push the exported branch to origin (used with --export-branch)",
    )
    parser.add_argument(
        "--create-pr",
        action="store_true",
        help="Create a GitHub Pull Request for the exported branch (used with --export-branch)",
    )
    args = parser.parse_args()

    if args.undo:
        print(tools.undo_last_checkpoint())
        return

    user_prompt = " ".join(args.prompt).strip()
    if not user_prompt:
        user_prompt = input("Describe the software project to build: ").strip()
    if not user_prompt:
        print("Error: Empty project description.")
        sys.exit(1)

    if getattr(args, "agentic", False):
        from harness.loop import AgenticSDLC

        agentic_res = AgenticSDLC(
            workspace_dir=tools.get_workspace_dir().resolve(),
            mode=args.mode,
            plan_only=(args.mode == "plan_only"),
        ).run(user_prompt)
        print("\n" + "=" * 65)
        print(f"AGENTIC SDLC {'SUCCEEDED' if agentic_res.success else 'FAILED'} ({agentic_res.status})")
        print(
            f"Total Steps: {agentic_res.steps_used} | Total Tokens: {agentic_res.total_tokens} | "
            f"Time: {agentic_res.elapsed_sec}s"
        )
        print("=" * 65)
        if args.export_branch and agentic_res.success:
            export_res = tools.export_workspace_to_branch(
                branch_name=args.export_branch,
                push=args.push_branch,
                create_pr=args.create_pr,
            )
            if export_res.get("ok"):
                print(f"Exported Branch: {export_res.get('branch')}")
                print(f"Commit SHA:      {export_res.get('commit_sha')}")
            else:
                print(f"Export Error:    {export_res.get('error', 'Unknown export error.')}")
        return

    def cli_spec_approval() -> bool:
        answer = input("Approve specs and begin implementation? [y/n]: ").strip().lower()
        return answer == "y"

    result = run_software_factory(
        user_request=user_prompt,
        on_event=_cli_event_printer,
        auto_approve_tests=args.auto_approve,
        pause_after_spec=args.pause_after_spec,
        spec_approval_fn=cli_spec_approval if args.pause_after_spec else None,
    )

    print("\n" + "=" * 65)
    print(f"FACTORY RUN {'SUCCEEDED' if result.success else 'FAILED'}")
    print(f"Total Steps: {result.total_steps} | Total Tokens: {result.total_tokens} | Time: {result.total_elapsed_sec}s")
    print("=" * 65)

    if args.export_branch:
        if result.success:
            export_res = tools.export_workspace_to_branch(
                branch_name=args.export_branch,
                push=args.push_branch,
                create_pr=args.create_pr,
            )
            if export_res.get("ok"):
                print(f"Exported Branch: {export_res.get('branch')}")
                print(f"Commit SHA:      {export_res.get('commit_sha')}")
                if export_res.get("pr_url"):
                    print(f"PR URL:          {export_res.get('pr_url')}")
                elif args.create_pr:
                    print("PR URL:          None")
                if export_res.get("pr_warning"):
                    print(f"PR Warning:      {export_res.get('pr_warning')}")
            else:
                print(f"Export Error:    {export_res.get('error', 'Unknown export error.')}")
        else:
            print("Skipping branch export because the factory run failed.")


__all__ = [
    "FactoryPipelineResult",
    "STAGE_ORDER",
    "STAGE_PROGRESS_LABELS",
    "_SHADOW_NAMES",
    "_build_fallback_readme",
    "_build_stage_prompt",
    "_check_anti_cheat_and_rollback",
    "_cli_event_printer",
    "_collect_file_test_hashes",
    "_collect_iterate_context",
    "_compute_test_ast_hashes",
    "_count_tests_and_assertions",
    "_emit_traceability_report",
    "_extract_test_trace_corpus",
    "_has_blocking_review_findings",
    "_has_skip_decorator",
    "_is_test_or_init_py",
    "_iter_workspace_test_files",
    "_list_generated_files",
    "_read_workspace_text",
    "_snapshot_test_ast_hashes",
    "_suspicious_new_test_files",
    "_verify_test_ast_hashes",
    "_write_qa_report",
    "check_requirement_traceability",
    "main",
    "run_quick_fix",
    "run_software_factory",
]

if __name__ == "__main__":
    main()
