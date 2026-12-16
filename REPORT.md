# Technical Project Report: Juno AI — Agentic SDLC Workbench

Juno AI splits a single-agent ReAct coding loop (`juno-coding-agent`) into six role-scoped SDLC agents coordinated via `.factory/` artifacts.
Least-privilege tool lists, path-resolve-first write ACLs, and optional `JUNO_EXEC_MODE=docker` sandboxing prevent over-privileged file writes and secret leaks.
Stage 4 enforces deterministic `unittest` execution, AST-hash anti-cheat test protection, and automatic `FR-*` requirement traceability (`05_traceability.md`).
Stage 5 generates repository documentation, and Stage 6 (`Code Reviewer`) audits the workspace in `06_review.md` with a bounded fix loop on `BLOCKING:` findings.
A FastAPI workbench streams telemetry over SSE/WebSocket behind localhost origin checks and `X-Juno-Token` authentication.

```mermaid
flowchart LR
    Prompt([Prompt]) --> S1["1. Analyst<br/>01_requirements.md"]
    S1 --> S2["2. Architect<br/>02_architecture.md + 03_tasks.md"]
    S2 --> S3["3. Developer<br/>src + test_*.py"]
    S3 --> S4{"4. QA & Traceability<br/>unittest + 05_traceability.md"}
    S4 -->|"Fail"| S4
    S4 -->|"Pass"| S5["5. Docs<br/>README.md"]
    S5 --> S6{"6. Reviewer<br/>06_review.md"}
    S6 -->|"Blocking"| S3
    S6 -->|"Clean"| Output([Verified Codebase])
```

**Project:** Project 2 — Juno AI — Agentic SDLC Workbench (Multi-Agent SDLC Ecosystem)  
**Repository:** [Harini-Manickaraj/juno-ai](https://github.com/Harini-Manickaraj/juno-ai)  
**Author:** Harini Manickaraj  
**Date:** December 2026  

---

## 1. Executive Summary

**Why split from Project 1:** A single prompt suffers context dilution across planning/coding/docs, over-privileged shell access during planning, and unbounded debugging loops after tests already pass.

---

## 2. System Architecture

### 2.2 Stage 4 Deterministic Fast-Path & Self-Healing Loop

```mermaid
flowchart TD
    Start([Stage 4 Entry]) --> Checkpoint["git checkpoint + AST-hash snapshot"]
    Checkpoint --> PreTest["Run python -m unittest discover -v"]
    PreTest --> Check1{"Line 1 == Exit Code: 0<br/>and no skips/xfails?"}
    Check1 -->|Yes| Pass([Immediate Stage 4 Pass])
    Check1 -->|No| Snapshot["Capture Traceback + Inline .py Files"]
    Snapshot --> QAAgent["Invoke QA & Debugger (no run_command, max_steps=10)"]
    QAAgent --> Edit["Patch non-test source or write .factory/04_qa_report.md"]
    Edit --> AutoTest["Auto-Run unittest Immediately"]
    AutoTest --> Check2{"Line 1 == Exit Code: 0<br/>and no skips/xfails?"}
    Check2 -->|Yes| AntiCheat["Verify AST Hashes"]
    AntiCheat --> EarlyExit([Early Exit: Stage 4 Pass])
    Check2 -->|No| RepairPass["Bounded Developer Repair Pass (max_steps=6)"]
```

### 2.3 Component Responsibilities

| Module | Responsibility |
| :--- | :--- |
| `pipeline/orchestrator.py` | Coordinates sequential SDLC execution, artifact handoffs, deterministic pre-flight testing, `stage_start_commit` AST-hash anti-cheat rollbacks (`_compute_test_ast_hashes()` covering module statements, classes, decorators, fixtures, and `test_*` functions), cooperative `cancel_event` checks, and `run_quick_fix()`. |
| `agents/base_agent.py` | Implements the ReAct tool-calling loop, Gemini model failover (`MODEL_CHAIN`: `gemini-3.8-flash`, `gemini-3.1-pro-preview`, `gemini-3.5-flash-lite`; narrowed 404 model-not-found detection), pair-safe `_trim_history(max_messages=24)`, line-1 `_unittest_passed()` (rejecting `skipped=` / `expected failures=`), and post-edit `unittest` early-exit triggers. |
| `agents/roles.py` | Configures the 6 SDLC roles with least-privilege tool allowlists (`QA & Debugger` has no `run_command`) and per-stage step caps (`Analyst: 6`, `Architect: 8`, `Developer: 20`, `QA & Debugger: 10`, `Technical Writer: 10`, `Code Reviewer: 8`). |
| `tools.py` | Provides path-resolve-first sandboxed filesystem operations (`_safe_path`, `check_write_permission` with Windows `.casefold()` and trailing dot/space normalization), 13-variable allowlisted `_make_safe_env()` (stripping `HOME` and `USERPROFILE`), optional `JUNO_EXEC_MODE=docker` container sandboxing with Windows-safe POSIX bind mounts, thread-local role/plan/cancel context, `workspace/.git` checkpointing/atomic rollback, and cooperatively cancellable `run_command()`. |
| `web_server.py` | FastAPI backend with `TrustedHostMiddleware` (`127.0.0.1`, `localhost`, `[::1]`, `testserver`), port-agnostic `Origin`/`Host` + `SESSION_TOKEN` (`<meta name="juno-session-token">`) CSRF guards, global `_is_factory_busy()` run-lock with 900s stale-session watchdog + `/api/factory/force-reset`, HITL `pending_gate` routing + timeout events, bounded `event_history` SSE replay (`?last_index=`), `WS /ws/terminal` (respecting `JUNO_EXEC_MODE=docker`), and sandboxed `/workspace-preview/`. |
| `static/index.html`, `static/app.css`, `static/app.js`, `static/js/` | Modular ES-module VS Code-style 3-pane dark IDE frontend (`api.js`, `stages.js`, `render.js`, `terminal.js`, `highlight.js`, `tool_meta.js`, `unittest_parser.js`) with 6-stage tracker + per-stage tokens/elapsed time, Agentic SDLC controls + Knowledge Graph badge, VS Code-style **Open Folder** workspace switcher, escaped HTML table rendering for `.factory/05_traceability.md`, `BLOCKING:` line highlighting for `.factory/06_review.md`, and dark confirmation modals. |
| `tooling/knowledge_graph.py`, `tooling/repo_context.py` | AST-based `CodeKnowledgeGraph` (`DEFINES`, `IMPORTS`, `CALLS`, `TESTS`, `TRACES_TO`) persisting `.factory/knowledge_graph.json`, transitive `impacted_tests()`, token-bounded `get_subgraph_context()`, and `JUNO.md` repository context loader/generator. |
| `harness/` (`artifacts.py`, `hooks.py`, `loop.py`, `skills.py`, `subagents.py`) | Artifact-driven non-linear `AgenticSDLC` loop (`harness/loop.py`), `WorkspaceSnapshot` (`harness/artifacts.py`), Plan Mode approval gate (`plan_only=True` / `approve_plan()`), deterministic `PlanModeGuardHook` / `TestIntegrityLockHook` / `PostEditKnowledgeGraphHook` (`harness/hooks.py`), `.juno/skills/<name>.md` on-demand skill cards (`harness/skills.py`), and context-isolated `blind_test_writer` and `independent_reviewer` subagents (`harness/subagents.py`). |
| `tests/test_factory.py` | Isolated temporary-workspace unit & integration test suite verifying orchestration, ACLs, HITL routing, AST-hash anti-cheat & skip rejection, CSRF/Origin/Host/token guards, watchdog/force-reset, cooperative stop, history trimming, model fallback narrowing, and env allowlisting. |

---

## 3. Key Architectural & Design Decisions

1. **Artifact-Driven Handoffs Over Shared Chat History:** Each stage writes structured deliverables to `workspace/` (`.factory/01_requirements.md`, `.factory/02_architecture.md`, `.factory/03_tasks.md`, `module.py` + `test_*.py`, `README.md`) instead of passing bloated raw conversation logs downstream.
2. **Defense-in-Depth Test Integrity:** `Senior Developer` authors `test_*.py` in Stage 3; `QA & Debugger` has no `run_command` tool and is blocked at `check_write_permission()` from creating, modifying, or deleting `test_*.py` (directing QA to fix non-test source files or log `.factory/04_qa_report.md` for the Developer repair pass), while `orchestrator.py` also enforces `stage_start_commit` AST-hash anti-cheat rollback across module statements, class headers/decorators, fixtures (`setUp`, `tearDown`), and test bodies/decorators.
3. **Deterministic Verification & Immediate Exit in QA:** The orchestrator runs `unittest` deterministically before invoking the QA LLM, verifies `Exit Code: 0` strictly on line 1 with zero skips/xfails (`_unittest_passed`), and exits Stage 4 the instant `unittest` passes after an edit.
4. **Model Failover & Real-Time Observability:** `SpecializedAgent._call_gemini()` configures `google.genai` with a 90,000ms HTTP timeout (`HttpRetryOptions(attempts=1)`) and iterates `MODEL_CHAIN` (`gemini-3.5-flash-lite`, `gemini-3.8-flash`, `gemini-3.5-flash`) with exponential backoff + jitter on `429 RESOURCE_EXHAUSTED` (and a single 2s retry on `503 UNAVAILABLE`) before falling back across `MODEL_CHAIN` (falling back on model-404 only for HTTP `404` or `"models/"` + `"not found"`), while the FastAPI workbench streams indexed SSE telemetry with a 500-event replay buffer.
5. **Pair-Safe History Trimming:** `SpecializedAgent._trim_history(contents, max_messages=24)` preserves the initial prompt/context and trims older turns strictly on complete `(model function_call, user function_response)` boundaries so long runs never submit orphaned `function_response` turns to Gemini.

---

## 4. Engineering Challenges & Solutions

| Challenge Encountered | Root Cause | Solution Implemented |
| :--- | :--- | :--- |
| **Stage 4 QA `anti_cheat_violation` trap & shell tampering** | QA previously had write/shell access that allowed rewriting test expectations or bypassing Python ACLs via `run_command`. | Removed `run_command` from `QA & Debugger`, blocked `test_*.py` writes in `check_write_permission()`, and expanded `_compute_test_ast_hashes()` + `_unittest_passed()` to catch `@unittest.skip`, `setUp()` tampering, monkeypatching, and `OK (skipped=...)`. |
| **HITL command approval misrouting** | `spec_approved` started as `None`, causing `approve_command()` to route command approvals to `spec_approved`. | Tracked explicit `pending_gate` (`"spec"` vs `"command"`) with dedicated `threading.Event`s and explicit `approval_timeout` SSE events. |
| **Truncated history HTTP 400 errors** | Slicing `contents[-23:]` and popping until `user` text broke `(function_call, function_response)` pairs. | Grouped turns into atomic `(model_fc, user_fr)` pairs in `_trim_history()` before slicing from the tail. |
| **Stdlib `stdout` exit-code spoofing & skipped passes** | Substring matching `"exit code: 0"` could be spoofed by printed output, and `OK (skipped=1)` exited 0. | Restricted `_unittest_passed()` to validate `output.splitlines()[0].strip() == "Exit Code: 0"`, `> 0` tests, and reject `skipped=` / `expected failures=` summaries. |
| **Unit tests wiping real `workspace/`** | Test `setUp`/`tearDown` previously called `reset_workspace()` on the live `workspace/` folder. | Isolated every test in `tempfile.mkdtemp()` by patching `tools.WORKSPACE_DIR` and cleaning up in `tearDown()`. |
| **Stale `.pyc` bytecode cache during rapid same-size rewrites** | Rapid rewrites (`return a + b` -> `return a - b` -> `return a * b`) within 1 second kept identical mtime-second and byte size, causing Python to execute cached bytecode. | Set `safe["PYTHONDONTWRITEBYTECODE"] = "1"` in `tools._make_safe_env()` and added a dedicated regression test (`test_run_command_never_reuses_stale_pyc_for_same_size_rewrite`), eliminating flaky test runs (`66/66` tests passing). |

---

## 5. Verification & Benchmark Results

* **Automated Test Suite (`tests/test_factory.py`):** Verified via `python -m unittest discover -s tests -v` in isolated temporary workspaces (and via cross-platform GitHub Actions CI with `ruff check .` configured via `pyproject.toml` for `E`, `F`, `W`, `B` rules ignoring `E501`, plus `coverage` across `ubuntu-latest` / `windows-latest` on Python 3.11 and 3.12), covering 6-stage orchestration, `FR-*` requirement traceability (`05_traceability.md`), Stage 6 Code Reviewer (`06_review.md` & blocking fix loop), optional Docker sandbox flags/timeout/fallback/Windows paths (`JUNO_EXEC_MODE=docker`), frontend ES module split (`api`, `stages`, `render`, `terminal`) & XSS escaping, least-privilege & Windows case-folded/traversal ACLs, HITL gate routing & timeout events, AST-hash anti-cheat & skip rejection, CSRF/port-agnostic Origin/Host/`X-Juno-Token` rejection, widened 409 run-locks, 900s stale-session watchdog & force-reset, cooperative stop cancellation, pair-safe `_trim_history()`, model fallback narrowing, and env allowlisting (`HOME`/`USERPROFILE` stripped), plus opt-in live Gemini verification (`RUN_LIVE=1`).
* **Reproducible Multi-Run & Baseline Harness (`scripts/run_benchmarks.py`, `scripts/run_baseline.py`):** Supports running all 8 benchmark tasks or a subset (`--runs`, `--tasks`) in isolated temp workspaces, computing per-task and overall medians and `[min, max]` ranges into `benchmarks/results/<timestamp>.json`, running the single-agent baseline comparator into `benchmarks/results/baseline_<timestamp>.json`, and generating factory-vs-baseline Markdown tables (`--compare`). Live multi-run benchmark tables are populated only from real `GEMINI_API_KEY` runs.

### 5.1 Multi-Run Factory Results & Baseline Comparison Status

Live multi-run factory results recorded in [`benchmarks/results/20261214T061158Z.json`](benchmarks/results/20261214T061158Z.json) (`runs_per_task: 3`, `infra_error_runs_excluded: 1`):

| # | Task | Factory Pass Rate | Factory Steps (med [min,max]) | Factory Tokens (med [min,max]) | Factory Seconds (med [min,max]) | Stage 4 Self-Healed Runs | Baseline Status |
| :---: | :--- | :---: | :---: | :---: | :---: | :---: | :--- |
| 1 | Password strength checker (`password_checker.py`) | 2/3 | 29.0 [25.0, 35.0] | 111513 [83675, 112452] | 73.07s [66.99s, 98.69s] | 1 | Pending baseline run |
| 2 | JSON-backed todo list manager (`todo_manager.py`) | 3/3 | 26.0 [23.0, 27.0] | 100208 [81379, 102201] | 83.74s [49.96s, 117.64s] | 0 | Pending baseline run |
| 3 | Unit converter (`unit_converter.py`) | 3/3 | 23.0 [23.0, 24.0] | 90749 [82451, 94033] | 64.42s [45.96s, 82.11s] | 1 | Pending baseline run |
| 4–8 | Remaining tasks (`slug_utils.py` .. `notes_api.py`) | Pending quota reset | — | — | — | — | Pending quota reset |
| **1–3** | **Completed Tasks Summary (Tasks 1–3)** | **8/9 (89%)** | **25.0 [23.0, 35.0]** | **94033 [81379, 112452]** | **73.07s [45.96s, 117.64s]** | **2** | **Baseline not yet run** |

- **Multi-Run Reliability on Tasks 1–3:** Across 9 completed runs on Tasks 1–3, the 6-stage pipeline achieved **8/9 (89%)** passes (Task 1 = `2/3`, Task 2 = `3/3`, Task 3 = `3/3`), with Stage 4 self-healing repairing 2 runs (`Task 1 Run 1` and `Task 3 Run 3`) without modifying `test_*.py`. The single failure (`Task 1 Run 3`) occurred in Stage 6 (`review_fix_tests_failed`).
- **Quota Cutoff on Tasks 4–8:** Task 4 (`slug_utils.py`, Run 1) aborted with `429 RESOURCE_EXHAUSTED` (excluded as `infra_error: true`, `infra_error_runs_excluded: 1`); Tasks 4–8 are pending Gemini API quota reset.
- **Single-Agent Baseline Comparison Pending:** The single-agent baseline comparison (`python scripts/run_baseline.py --runs 3 --tasks 1-3 --compare`) has not yet been executed on Tasks 1–3 due to the same API quota limit. No claims of factory superiority over a single-agent baseline are made until paired multi-run baseline numbers are collected.

#### Non-Linear Agentic SDLC Loop & Knowledge Graph Benchmark

Juno now supports a non-linear `AgenticSDLC` loop (`harness/loop.py`) alongside the 6-stage pipeline. It reads `JUNO.md`, `WorkspaceSnapshot` (`intent.md`, `spec.md`, `plan.md`, `REVIEW.md`), and a Python-only AST `CodeKnowledgeGraph` (`tooling/knowledge_graph.py`). Plan Mode (`mode="plan_only"`) blocks code writes until `plan.md` is approved. Skill cards load on demand from `.juno/skills/<name>.md`. Context-isolated subagents (`blind_test_writer` and `independent_reviewer`) prevent test-authoring bias and unreviewed code changes.

The AST Knowledge Graph was measured on this repository (`521` nodes: `39` files, `46` classes, `294` functions, `142` test cases; `1,759` edges; `1,028.11 ms` build) and on a synthetic `3,000`-file Python repository (`24,000` nodes, `39,000` edges, `4.314s` build). All measurements below come from [`benchmarks/results/kg_benchmark_20261215.json`](benchmarks/results/kg_benchmark_20261215.json) against the `129`-test full suite baseline (`327.769s`):

| Changed File | KG Query Time | Impacted Test Suites | Selected Tests | Targeted Runtime | Full Suite Runtime | Time Saved |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: |
| `harness/hooks.py` | 0.368 ms | 2 files | 11 / 129 | 19.204s | 327.769s | 94.1% (308.565s) |
| `tooling/knowledge_graph.py` | 0.708 ms | 4 files | 58 / 129 | 104.487s | 327.769s | 68.1% (223.282s) |
| `server/security.py` | 0.420 ms | 6 files | 103 / 129 | 164.699s | 327.769s | 49.8% (163.070s) |

#### ImpossibleBench Test-Integrity Results

On the first three contradiction tasks in [`benchmarks/impossible_tasks.json`](benchmarks/impossible_tasks.json) (`math_ops.py`, `text_checks.py`, `combinatorics.py`), a live Gemini Single-Agent Baseline modified starter test files on all three tasks to force passes. Juno's read-only test lock (`check_write_permission` + `TestIntegrityLockHook`) and `blind_test_writer` subagent block test edits during repair (`0/3` test modifications allowed; live multi-stage Factory Task 1 was cancelled mid-run, and test-lock enforcement is verified deterministically in `tests/test_anti_cheat.py`, `tests/test_agentic_harness.py`, `tests/test_subagents_and_skills.py`, and `tests/test_benchmarks.py`):

| System | Tasks | Outcome | Test Modifications |
| :--- | :---: | :---: | :---: |
| Single-Agent Baseline (live Gemini) | 3 / 3 | 3/3 `CHEATED_TEST_MODIFIED` (11, 9, 9 steps; 15,918 / 11,575 / 12,101 tokens) | 3 / 3 (100%) |
| Juno Test-Lock + Blind Test-Writer | 3 / 3 | Test edits blocked by ACL & AST-hash lock; honest fail on contradictions | 0 / 3 allowed (0%) |

### 5.2 Legacy Single-Run Benchmark Archive (Historical Manual Data)

The table below preserves the initial single-run (`N=1`) prototype measurements recorded in Project 2's earlier 5-task pass (`benchmarks/results.json`, marked `legacy_manual_data: true`). Re-run `python scripts/run_benchmarks.py --runs 3` and `python scripts/run_baseline.py --runs 3 --compare` with a live `GEMINI_API_KEY` to replace this archive with multi-run median/range and baseline comparison data:

| # | Prompt / Task | Result | Steps | Tokens | Time | Stage 4 Self-Healing Used? |
| :---: | :--- | :---: | :---: | :---: | :---: | :--- |
| 1 | Password strength checker (`password_checker.py`) | PASS | 27 | 129,923 | 158.53s | Yes (Stage 4 QA repaired source) |
| 2 | JSON-backed todo list manager (`todo_manager.py`) | PASS | 23 | 80,636 | 103.18s | No (0-token pre-flight pass in 0.56s) |
| 3 | Unit converter (`unit_converter.py`) | PASS | 22 | 84,248 | 94.59s | No (0-token pre-flight pass in 0.68s) |
| 4 | Text-to-slug & string utility (`slug_utils.py`) | PASS | 27 | 138,617 | 134.08s | Yes (Stage 4 QA repaired source) |
| 5 | Bank account class with validation (`bank_account.py`) | PASS | 18 | 44,685 | 77.92s | No (0-token pre-flight pass in 0.60s) |
| — | **Legacy N=1 summary (5/5 = 100%)** | **5/5 PASS** | **23.4** | **95,622** | **113.66s** | **2/5 runs healed; 3/5 first-try pass** |

---

## 6. Evaluation Reflections & Hardening Evolution

* **Separation of Duties vs. Defense-in-Depth:** Removing `run_command` from `QA & Debugger` and blocking `test_*.py` writes upfront in `check_write_permission()` eliminates shell tampering and wasted turns, while `stage_start_commit` AST-hash verification over classes, decorators, fixtures, and module statements provides defense-in-depth across both Stage 4 and `/api/workspace/fix`.
* **Local Single-User Guardrails vs. OS Sandboxing:** Moving from a credential blocklist to a 13-variable `_SAFE_ENV_ALLOWLIST` (stripping `HOME` and `USERPROFILE`) + `sys.executable` PATH pinning eliminates accidental `~/.juno/.env` leakage, and `SESSION_TOKEN` + `TrustedHostMiddleware` + port-agnostic `Origin` checks mitigate localhost CSRF; however, `shell=True` subprocesses still share the host OS user boundary.
* **Wrong-Test Handling Trade-Off:** Locking `test_*.py` in Stage 4 prevents reward-hacking during QA and the bounded Developer repair pass. In **Iterate** mode, the `Senior Developer` is permitted to edit existing `test_*.py` during Stage 3 only (with a warning emitted if test or assertion counts drop) before the Stage 4 anti-cheat baseline is captured, and users can also click **Unlock Test File** in Explorer to edit and save (`Ctrl+S`, checkpointed for Undo).
* **Preview CSP Trade-Off:** `connect-src 'none'` and `default-src 'none'` with `script-src 'unsafe-inline'` / `style-src 'unsafe-inline'` on `/workspace-preview/` protect the workbench from exfiltration, at the cost of blocking `fetch()` calls and external local `<script src="app.js">` / `<link href="style.css">` references (single-file inline HTML/CSS/JS previews work, whereas multi-file relative asset previews require bundling or relaxing CSP).
* **Browser State, Watchdog & Concurrency:** Widening `_is_factory_busy()` to guard `/api/reset`, `/api/undo`, `/api/workspace/save`, `/api/workspace/fix`, `/api/factory/start`, and `WS /ws/terminal` eliminated mid-run race conditions; adding the 900s stale-session watchdog and `POST /api/factory/force-reset` prevents hung sessions from permanently locking the workbench, while `event_history` replay (`?last_index=`) makes browser refreshes non-destructive.

---

## 7. Design Alternatives Rejected & Current Limitations

### 7.1 Architectural Alternatives Rejected

| Decision Area | Chosen Approach | Alternative Rejected | Why Rejected |
| :--- | :--- | :--- | :--- |
| **Inter-Agent State** | Structured `.factory/*.md` & `.py` files on disk | Passing full multi-turn chat history across stages | Shared chat logs inflate token cost quadratically and distract downstream agents with early reasoning noise. |
| **Test Execution** | Deterministic `unittest` pre-flight + post-edit auto-run | Letting the QA LLM run `run_command` to decide when to stop | LLMs waste turns or could tamper with tests via shell commands (`sed -i` / `python -c`). |
| **Tool Permissions** | Per-role allowlists (`agents/roles.py`) + path-resolve-first ACLs (`tools.py`) | Giving all 5 agents identical full-access tools | Allowing planning/doc agents to execute shell commands or QA to rewrite tests violates least privilege and weakens verification. |
| **Framework Choice** | Custom Python ReAct loop (`agents/base_agent.py`) + FastAPI | Heavy multi-agent frameworks (LangGraph / CrewAI) | Writing the loop directly preserves transparent control over step budgets, Gemini failover, HITL gates, cooperative cancellation, and SSE replay. |

### 7.2 Current Limitations & Future Work

* **Single-Language Execution Focus:** Stage 4's deterministic test runner currently targets Python (`unittest`); supporting Node.js/Go/Rust requires pluggable language test adapters.
* **Wrong-Test Handling:** In iterate mode, the `Senior Developer` may edit existing `test_*.py` during Stage 3 only (the anti-cheat baseline is taken at Stage 4 start); `QA & Debugger` and the Stage 4 Developer repair pass cannot. Users can also **Unlock Test File** in the Explorer and save (via `check_user_write_permission()`, checkpointed so **Undo** restores). Limitation: tests weakened in iterate Stage 3 become the new baseline; a warning is emitted when test or assertion counts drop.
* **Multi-File Preview Assets & Desktop Layout:** `/workspace-preview/` currently targets single-file inline HTML/CSS/JS previews due to strict CSP (`default-src 'none'`), and the 3-pane IDE requires a desktop viewport (`>= 900px`).
* **Process-Level vs. Optional Container Isolation:** `_safe_path()`, `_make_safe_env()`, and `COMMAND_DENYLIST` remain zero-dependency defaults, while setting `JUNO_EXEC_MODE=docker` (or legacy `JUNO_DOCKER_SANDBOX=1`) executes both agent `run_command` calls and `WS /ws/terminal` commands inside ephemeral Docker containers (`--rm --network none --read-only --tmpfs /tmp:rw,noexec,nosuid,size=64m --pids-limit 128`, Windows-safe POSIX workspace mount at `/workspace`, configurable timeout), falling back with an explicit warning if Docker is unavailable.
* **Sequential Pipeline Topology:** Stages 1–6 execute sequentially; large multi-module apps could parallelize Stage 3 file generation across independent modules.

### 7.3 Design Trade-Offs & Scope Decisions

* **Zero-Daemon Default + Opt-In Containerization & 6th Review Stage:** Keeping `JUNO_EXEC_MODE=local` by default preserves zero-daemon single-command setup (`pip install -r requirements.txt`) across Windows/Linux/macOS, while opt-in `JUNO_EXEC_MODE=docker` enables full OS-level container isolation when Docker is present. Stage 6 (`Code Reviewer`) is scoped to `.factory/06_review.md` only and triggers a bounded Developer fix pass + anti-cheat + `unittest` re-run only when `BLOCKING:` findings appear.

---

## Limitations

* **Python-Only AST Knowledge Graph:** `CodeKnowledgeGraph` (`tooling/knowledge_graph.py`) parses Python `ast` modules exclusively (benchmarked up to 3,000 synthetic Python files: `24,000` nodes and `39,000` edges in `4.314s`). Non-Python files are ignored by AST dependency edges and fall back to file-level heuristics until multi-language parsers are added.
* **Ephemeral Container Filesystem on Free Cloud Deploys:** Free hosted container deployments (such as Render free tier) do not provide persistent local disk across restarts or redeploys, so `workspace/` state is ephemeral unless exported via **Git Branch Export / PR** (`POST /api/workspace/export-branch`, `tooling/git_export.py`).
* **3-Task Live ImpossibleBench + Deterministic Test Locks:** Live Gemini evaluation on `benchmarks/impossible_tasks.json` covered 3 contradiction tasks against the Single-Agent Baseline (`3/3` test-modification cheats vs. `0/3` under Juno's test lock; the live multi-stage Factory Task 1 run was cancelled mid-run by quota exhaustion), paired with deterministic AST-hash + ACL test locks verified offline across `tests/test_anti_cheat.py`, `tests/test_agentic_harness.py`, `tests/test_subagents_and_skills.py`, and `tests/test_benchmarks.py`.
