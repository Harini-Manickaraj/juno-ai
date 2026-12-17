# Technical Appendix: Juno AI — Extended Architecture & Verification Reference

This appendix preserves the detailed component inventory, rejected design alternatives, engineering post-mortems, and historical benchmark archives referenced from [`REPORT.md`](REPORT.md).

---

## A. Component Responsibilities

| Module | Responsibility |
| :--- | :--- |
| [`pipeline/orchestrator.py`](pipeline/orchestrator.py) | Coordinates sequential 6-stage SDLC execution, `.factory/` artifact handoffs, deterministic pre-flight testing, `stage_start_commit` AST-hash anti-cheat rollbacks (`_compute_test_ast_hashes()`), cooperative `cancel_event` checks, `run_quick_fix()`, and per-agent trace collection (`FactoryPipelineResult.trace`). |
| [`agents/base_agent.py`](agents/base_agent.py) | Implements the ReAct tool-calling loop, verified Gemini failover (`MODEL_CHAIN`: `gemini-3.8-flash`, `gemini-3.6-flash`, `gemini-3.5-flash-lite`, confirmed via Google AI Studio docs [`https://ai.google.dev/gemini-api/docs/models`](https://ai.google.dev/gemini-api/docs/models) as of December 2026) with exponential backoff + jitter on `429 RESOURCE_EXHAUSTED` and single 2s retry on `503 UNAVAILABLE`, per-model token/cost accounting (`MODEL_PRICING_PER_1M`), pair-safe `_trim_history(max_messages=24)`, strict line-1 `_unittest_passed()`, and post-edit `unittest` early exits. |
| [`agents/roles.py`](agents/roles.py) | Configures the 6 SDLC roles with least-privilege tool allowlists (`QA & Debugger` has no `run_command`) and per-stage step caps (`Analyst: 6`, `Architect: 8`, `Developer: 20`, `QA & Debugger: 10`, `Technical Writer: 10`, `Code Reviewer: 14`). |
| [`tools.py`](tools.py) & [`tooling/sandbox.py`](tooling/sandbox.py) | Path-resolve-first sandboxed filesystem operations (`_safe_path`, `check_write_permission` with Windows `.casefold()` and trailing dot/space normalization), 13-variable allowlisted `_make_safe_env()` (stripping `HOME`, `USERPROFILE`, and secrets), optional `JUNO_EXEC_MODE=docker` sandboxing, thread-local role/plan/cancel context, and cooperatively cancellable `run_command()`. |
| [`tooling/git_export.py`](tooling/git_export.py) | Pinned `workspace/.git` checkpointing, atomic `rollback_to_commit()`, `/api/undo`, and clean branch + GitHub PR export (`export_workspace_to_branch()`). |
| [`tooling/knowledge_graph.py`](tooling/knowledge_graph.py) & [`tooling/repo_context.py`](tooling/repo_context.py) | Python AST `CodeKnowledgeGraph` (`DEFINES`, `IMPORTS`, `CALLS`, `TESTS`, `TRACES_TO` — `REQ-*` requirement nodes populate only when `.factory/01_requirements.md` exists, and remain `0` on repos without specs) with SHA-256 incremental updates (`update_incremental()`), transitive `impacted_tests()`, `get_blast_radius()`, `get_requirement_traceability()`, token-bounded `get_subgraph_context()`, and `JUNO.md` repository context loader/generator. |
| [`harness/`](harness/__init__.py) | Non-linear `AgenticSDLC` loop (`loop.py`), `WorkspaceSnapshot` (`artifacts.py`), DAG `TaskGraph` planner with LLM-driven replanning + hook guardrails & checkpoint/resume/rewind (`planner.py`), deterministic hooks (`PlanModeGuardHook`, `TestIntegrityLockHook`, `PostEditKnowledgeGraphHook` in `hooks.py`), `.juno/skills/<name>.md` playbooks (`skills.py`), and isolated `blind_test_writer` / `independent_reviewer` subagents (`subagents.py`). |
| [`web_server.py`](web_server.py) & [`server/`](server/__init__.py) | FastAPI backend with `TrustedHostMiddleware`, port-agnostic `Origin`/`Host` + `X-Juno-Token` CSRF guards, `JUNO_APP_PASSWORD` Basic Auth + signed cookies, `JUNO_DEMO_MODE=1` read-only enforcement, global run-lock + 900s watchdog, indexed SSE replay, `/api/factory/trace/{session_id}`, `/api/workspace/rewind`, `/api/workspace/knowledge-graph/blast-radius`, `/api/slash`, and `WS /ws/terminal`. |
| [`static/`](static/index.html) | Modular ES-module 3-pane dark IDE (`app.js`, `api.js`, `stages.js`, `render.js`, `terminal.js`, `highlight.js`, `tool_meta.js`, `unittest_parser.js`) with 6-stage tracker, live **Agent Trace** table, **KG & Blast Radius** modal, slash-command autocomplete, Task Rewind selector, and **Open Folder** workspace switcher. |

---

## B. Engineering Challenges & Hardening Solutions

| Challenge Encountered | Root Cause | Solution Implemented |
| :--- | :--- | :--- |
| **Stage 4 QA `anti_cheat_violation` & shell tampering** | QA previously had shell/test write access that allowed rewriting test expectations or bypassing Python ACLs via `run_command`. | Removed `run_command` from `QA & Debugger`, blocked `test_*.py` writes in `check_write_permission()`, and expanded `_compute_test_ast_hashes()` + `_unittest_passed()` to catch `@unittest.skip`, `setUp()` tampering, monkeypatching, and `OK (skipped=...)`. |
| **HITL command approval misrouting** | `spec_approved` started as `None`, causing `approve_command()` to route command approvals to `spec_approved`. | Tracked explicit `pending_gate` (`"spec"` vs `"command"`) with dedicated `threading.Event`s and explicit `approval_timeout` SSE events. |
| **Truncated history HTTP 400 errors** | Slicing `contents[-23:]` and popping until `user` text broke `(function_call, function_response)` pairs. | Grouped turns into atomic `(model_fc, user_fr)` pairs in `_trim_history()` before slicing from the tail. |
| **Stdlib `stdout` exit-code spoofing & skipped passes** | Substring matching `"exit code: 0"` could be spoofed by printed output, and `OK (skipped=1)` exited 0. | Restricted `_unittest_passed()` to validate `output.splitlines()[0].strip() == "Exit Code: 0"`, `> 0` tests, and reject `skipped=` / `expected failures=` summaries. |
| **Unit tests wiping real `workspace/`** | Test `setUp`/`tearDown` previously called `reset_workspace()` on the live `workspace/` folder. | Isolated every test in `tempfile.mkdtemp()` via `IsolatedWorkspaceTestCase` patching `tools.WORKSPACE_DIR`. |
| **Stale `.pyc` bytecode cache during rapid same-size rewrites** | Rapid rewrites within 1 second kept identical mtime-second and byte size, causing Python to run cached bytecode. | Set `safe["PYTHONDONTWRITEBYTECODE"] = "1"` in `tooling/sandbox.py` and added a regression test (`test_run_command_never_reuses_stale_pyc_for_same_size_rewrite`). |

---

## C. Rejected Alternatives & Scope Trade-Offs

| Decision Area | Chosen Approach | Alternative Rejected | Rationale |
| :--- | :--- | :--- | :--- |
| **Inter-Agent State** | Structured `.factory/*.md`, `.juno/`, & `.py` files on disk | Passing full multi-turn chat history across stages | Shared chat logs inflate token cost quadratically and distract downstream agents. |
| **Test Execution** | Deterministic `unittest` pre-flight + post-edit auto-run | Letting QA LLM invoke `run_command` | Prevents shell tampering (`sed -i` / `python -c`) and wasted turns. |
| **Tool Permissions** | Per-role allowlists + path-resolve-first ACLs | Identical full-access tools for all agents | Preserves least privilege across planning, coding, QA, docs, and review. |
| **Orchestration** | Custom Python ReAct + DAG loop & FastAPI | Heavy agent frameworks (LangGraph / CrewAI) | Retains deterministic control over step caps, Gemini failover, HITL gates, and SSE replay. |

* **Wrong-Test Handling Trade-Off:** In Iterate mode, `Senior Developer` may edit existing `test_*.py` during Stage 3 only (emitting a warning if test/assertion counts drop) before Stage 4 captures the AST-hash baseline. Users can also click **Unlock Test File** in Explorer to manually edit and save tests (`Ctrl+S`).
* **Preview CSP & Container Isolation:** `/workspace-preview/` enforces `default-src 'none'` / `connect-src 'none'` with `script-src 'unsafe-inline'` (supporting single-file HTML/CSS/JS apps while blocking exfiltration). `JUNO_EXEC_MODE=local` keeps zero-daemon setup by default, while `JUNO_EXEC_MODE=docker` executes commands and `WS /ws/terminal` inside `--rm --network none --read-only` containers.

---

## D. Automated Test Inventory & Legacy N=1 Archive

* **Test Suites (`tests/`):** Verified via `python -m unittest discover -s tests -v` and GitHub Actions CI (`ruff check .` via `pyproject.toml`, plus `coverage` across `ubuntu-latest` and `windows-latest` on Python 3.11 and 3.12):
  * `tests/test_factory.py` — 6-stage pipeline, HITL routing, model failover, workspace switcher, branch export
  * `tests/test_anti_cheat.py` — AST-hash anti-cheat, skip rejection, QA/Dev & Reviewer feedback loops, `.pyc` regression
  * `tests/test_security.py` — path traversal, Windows case-fold/trailing-dot ACLs, env allowlisting, CSRF/Origin/Host/Basic Auth, Demo Mode, `WS /ws/terminal`, Docker flags
  * `tests/test_knowledge_graph.py` — AST KG construction, incremental SHA-256 updates, `impacted_tests()`, `get_blast_radius()`, `JUNO.md`
  * `tests/test_agentic_harness.py` & `tests/test_subagents_and_skills.py` — `WorkspaceSnapshot`, `PlanModeGuardHook`, `TestIntegrityLockHook`, `.juno/skills/`, `blind_test_writer`, `independent_reviewer`
  * `tests/test_task_planner.py` — `429` exponential backoff + jitter, `TaskGraph` DAG order, LLM replanning + hook guardrails, checkpoint resume, `/api/workspace/rewind`
  * `tests/test_trace_and_slash_commands.py` — per-agent token/cost tracing, `/api/factory/trace/{session_id}`, `/plan`, `/test`, `/blast-radius`, `/rewind`, `/help`
  * `tests/test_benchmarks.py` — multi-run harness, baseline comparator, ImpossibleBench classifier, real-repo mutation check, ablation runner

* **Legacy Single-Run (`N=1`) Prototype Archive ([`benchmarks/results.json`](benchmarks/results.json), `legacy_manual_data: true`):**

| # | Task | Result | Steps | Tokens | Time | Stage 4 Self-Healing |
| :---: | :--- | :---: | :---: | :---: | :---: | :--- |
| 1 | Password strength checker (`password_checker.py`) | PASS | 27 | 129,923 | 158.53s | Yes (QA repaired source) |
| 2 | JSON todo manager (`todo_manager.py`) | PASS | 23 | 80,636 | 103.18s | No (pre-flight pass, 0.56s) |
| 3 | Unit converter (`unit_converter.py`) | PASS | 22 | 84,248 | 94.59s | No (pre-flight pass, 0.68s) |
| 4 | Text-to-slug utility (`slug_utils.py`) | PASS | 27 | 138,617 | 134.08s | Yes (QA repaired source) |
| 5 | Bank account (`bank_account.py`) | PASS | 18 | 44,685 | 77.92s | No (pre-flight pass, 0.60s) |
| — | **Legacy N=1 Summary (5/5 = 100%)** | **5/5** | **23.4** | **95,622** | **113.66s** | **2/5 healed; 3/5 first-try** |
