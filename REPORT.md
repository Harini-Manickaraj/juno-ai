# Technical Project Report: Juno AI — Agentic SDLC Workbench

**Project:** Project 2 — Juno AI — Agentic SDLC Workbench (Multi-Agent SDLC Ecosystem)  
**Repository:** [Harini-Manickaraj/juno-ai](https://github.com/Harini-Manickaraj/juno-ai)  
**Author:** Harini Manickaraj  
**Date:** December 2026  

---

## 1. Executive Summary & Evolution from Project 1

In **Project 1 (`aivar-coding-agent`)**, a single autonomous ReAct agent executed iterative file edits and shell commands to solve isolated coding prompts. Scaling a single agent across full software engineering workflows exposes three bottlenecks:

1. **Context Dilution:** Mixing requirements analysis, system design, implementation, debugging, and documentation inside one prompt degrades output structure.
2. **Over-Privileged Execution:** Granting shell execution during planning phases creates unnecessary safety risks.
3. **Unbounded Debugging Loops:** Letting an LLM decide when testing is "finished" often wastes tokens or hits step limits even after all unit tests pass.

**Project 2 (`juno-ai` — Juno AI — Agentic SDLC Workbench)** extends the single-agent loop into a **5-stage role-specialized multi-agent SDLC workbench**. Five distinct agents collaborate across the Software Development Lifecycle (SDLC) through structured file artifacts inside `workspace/`, supervised by a deterministic orchestrator and a FastAPI + VS Code-style dark web workbench.

> **Backward-Compatibility Note:** User-facing branding, CLI titles, and documentation are unified under **Juno AI — Agentic SDLC Workbench**, while internal security and configuration identifiers (`X-AIVAR-Token`, `<meta name="aivar-session-token">`, `AIVAR_ENV_FILE`, and `~/.aivar/.env` alongside `JUNO_ENV_FILE` / `~/.juno/.env`) are preserved for backward compatibility with existing tests, local configurations, and API clients.

---

## 2. System Architecture

### 2.1 End-to-End 5-Stage SDLC Pipeline

```mermaid
flowchart LR
    Prompt([User Feature Prompt]) --> S1
    subgraph Pipeline["5-Stage Orchestrated SDLC Pipeline (pipeline/orchestrator.py)"]
        direction LR
        S1["1. Product Analyst"] -->|".factory/01_requirements.md"| S2["2. System Architect"]
        S2 -->|".factory/02_architecture.md + 03_tasks.md"| S3["3. Senior Developer"]
        S3 -->|"module.py + test_*.py"| S4{"4. QA & Debugger"}
        S4 -->|"Exit Code: 0"| S5["5. Technical Writer"]
    end
    S5 --> Output(["README.md + Verified Codebase"])
```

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
| `agents/base_agent.py` | Implements the ReAct tool-calling loop, Gemini model failover (`MODEL_CHAIN`: `gemini-2.5-flash`, `gemini-2.5-pro`, `gemini-2.5-flash-lite`; narrowed 404 model-not-found detection), pair-safe `_trim_history(max_messages=24)`, line-1 `_unittest_passed()` (rejecting `skipped=` / `expected failures=`), and post-edit `unittest` early-exit triggers. |
| `agents/roles.py` | Configures the 5 SDLC roles with least-privilege tool allowlists (`QA & Debugger` has no `run_command`) and per-stage step caps (`Analyst: 6`, `Architect: 8`, `Developer: 20`, `QA & Debugger: 10`, `Technical Writer: 10`). |
| `tools.py` | Provides path-resolve-first sandboxed filesystem operations (`_safe_path`, `check_write_permission` with Windows `.casefold()` and trailing dot/space normalization), 13-variable allowlisted `_make_safe_env()` (stripping `HOME` and `USERPROFILE`), thread-local role/plan/cancel context, `workspace/.git` checkpointing/atomic rollback, and cooperatively cancellable `run_command()`. |
| `web_server.py` | FastAPI backend with `TrustedHostMiddleware` (`127.0.0.1`, `localhost`, `[::1]`, `testserver`), port-agnostic `Origin`/`Host` + `SESSION_TOKEN` (`<meta name="aivar-session-token">`) CSRF guards, global `_is_factory_busy()` run-lock with 900s stale-session watchdog + `/api/factory/force-reset`, HITL `pending_gate` routing + timeout events, bounded `event_history` SSE replay (`?last_index=`), `WS /ws/terminal`, and sandboxed `/workspace-preview/`. |
| `static/index.html`, `static/app.css`, `static/app.js` | Modular VS Code-style 3-pane dark IDE frontend (desktop `>= 900px` guardrail, center welcome state, in-app confirmation modal, `apiFetch` with `X-AIVAR-Token`, `?token=` SSE/WebSocket auth, line-numbered editor, tabbed bottom terminal/activity/diff panel, and prompt drawer). |
| `tests/test_factory.py` | Isolated temporary-workspace unit & integration test suite verifying orchestration, ACLs, HITL routing, AST-hash anti-cheat & skip rejection, CSRF/Origin/Host/token guards, watchdog/force-reset, cooperative stop, history trimming, model fallback narrowing, and env allowlisting. |

---

## 3. Key Architectural & Design Decisions

1. **Artifact-Driven Handoffs Over Shared Chat History:** Each stage writes structured deliverables to `workspace/` (`.factory/01_requirements.md`, `.factory/02_architecture.md`, `.factory/03_tasks.md`, `module.py` + `test_*.py`, `README.md`) instead of passing bloated raw conversation logs downstream.
2. **Defense-in-Depth Test Integrity:** `Senior Developer` authors `test_*.py` in Stage 3; `QA & Debugger` has no `run_command` tool and is blocked at `check_write_permission()` from creating, modifying, or deleting `test_*.py` (directing QA to fix non-test source files or log `.factory/04_qa_report.md` for the Developer repair pass), while `orchestrator.py` also enforces `stage_start_commit` AST-hash anti-cheat rollback across module statements, class headers/decorators, fixtures (`setUp`, `tearDown`), and test bodies/decorators.
3. **Deterministic Verification & Immediate Exit in QA:** The orchestrator runs `unittest` deterministically before invoking the QA LLM, verifies `Exit Code: 0` strictly on line 1 with zero skips/xfails (`_unittest_passed`), and exits Stage 4 the instant `unittest` passes after an edit.
4. **Model Failover & Real-Time Observability:** `SpecializedAgent._call_gemini()` configures `google.genai` with a 90,000ms HTTP timeout (`HttpRetryOptions(attempts=1)`) and iterates `MODEL_CHAIN` (`gemini-2.5-flash`, `gemini-2.5-pro`, `gemini-2.5-flash-lite`) with `max_attempts = 2` and linear sleep backoff (`min(2.0, 1.0 * (attempt + 1))`) on `429`/`500`/`502`/`503`/`504` (falling back on model-404 only for HTTP `404` or `"models/"` + `"not found"`), while the FastAPI workbench streams indexed SSE telemetry with a 500-event replay buffer.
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

* **Automated Test Suite (`tests/test_factory.py`):** Verified via `python -m unittest discover -s tests -v` in isolated temporary workspaces (and via cross-platform GitHub Actions CI with `ruff check --select E9,F63,F7,F82 --exclude workspace .`—syntax and undefined-name checks only, not full style linting—and `coverage` across `ubuntu-latest` / `windows-latest` on Python 3.11 and 3.12), covering 5-stage orchestration, least-privilege & Windows case-folded/traversal ACLs, HITL gate routing & timeout events, AST-hash anti-cheat & skip rejection, CSRF/port-agnostic Origin/Host/token rejection, widened 409 run-locks, 900s stale-session watchdog & force-reset, cooperative stop cancellation, pair-safe `_trim_history()`, model fallback narrowing, and env allowlisting (`HOME`/`USERPROFILE` stripped).
* **Sample End-to-End Artifact Set (`examples/precision_stopwatch/`):** Demonstrates a full 5-stage run producing `.factory/01_requirements.md`, `.factory/02_architecture.md`, `.factory/03_tasks.md`, `stopwatch_logic.py`, `test_stopwatch.py`, `index.html`, and `README.md`.

### 5.1 End-to-End Pipeline Benchmark Results (5 Tasks)

| # | Prompt / Task | Result | Steps | Tokens | Time | Stage 4 Self-Healing Used? |
| :---: | :--- | :---: | :---: | :---: | :---: | :--- |
| 1 | Password strength checker (`password_checker.py`) | PASS | 27 | 129,923 | 158.53s | Yes (Stage 4 QA repaired source) |
| 2 | JSON-backed todo list manager (`todo_manager.py`) | PASS | 23 | 80,636 | 103.18s | No (0-token pre-flight pass in 0.56s) |
| 3 | Unit converter (`unit_converter.py`) | PASS | 22 | 84,248 | 94.59s | No (0-token pre-flight pass in 0.68s) |
| 4 | Text-to-slug & string utility (`slug_utils.py`) | PASS | 27 | 138,617 | 134.08s | Yes (Stage 4 QA repaired source) |
| 5 | Bank account class with validation (`bank_account.py`) | PASS | 18 | 44,685 | 77.92s | No (0-token pre-flight pass in 0.60s) |
| — | **Mean across 5 runs (5/5 = 100% pass rate)** | **5/5 PASS** | **23.4** | **95,622** | **113.66s** | **2/5 runs healed; 3/5 first-try pass** |

When Stage 3's generated code already passes `unittest`, Stage 4's deterministic pre-flight gate short-circuits with `0` QA LLM tokens (`~0.6s`), whereas Runs 1 and 4 exercised the self-healing loop to resolve initial edge-case failures automatically. Raw recorded metrics are committed in [`benchmarks/results.json`](benchmarks/results.json), and the full 5-task suite can be re-run in isolated temporary workspaces via `python scripts/run_benchmarks.py`.

---

## 6. Evaluation Reflections & Hardening Evolution

* **Separation of Duties vs. Defense-in-Depth:** Removing `run_command` from `QA & Debugger` and blocking `test_*.py` writes upfront in `check_write_permission()` eliminates shell tampering and wasted turns, while `stage_start_commit` AST-hash verification over classes, decorators, fixtures, and module statements provides defense-in-depth across both Stage 4 and `/api/workspace/fix`.
* **Local Single-User Guardrails vs. OS Sandboxing:** Moving from a credential blocklist to a 13-variable `_SAFE_ENV_ALLOWLIST` (stripping `HOME` and `USERPROFILE`) + `sys.executable` PATH pinning eliminates accidental `~/.juno/.env` / `~/.aivar/.env` leakage, and `SESSION_TOKEN` + `TrustedHostMiddleware` + port-agnostic `Origin` checks mitigate localhost CSRF; however, `shell=True` subprocesses still share the host OS user boundary.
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
* **Process-Level vs. Container Isolation:** `_safe_path()`, `_make_safe_env()`, and `COMMAND_DENYLIST` are local single-user guardrails; multi-tenant or untrusted deployments should execute commands inside ephemeral Docker containers (`--network none --read-only`).
* **Sequential Pipeline Topology:** Stages 1–5 execute sequentially; large multi-module apps could parallelize Stage 3 file generation across independent modules.

### 7.3 Design Trade-Offs & Scope Decisions

* **Deferred P1 Roadmap Items (Docker & Code Review Agent):** Docker container sandboxing and a standalone Code Review agent were intentionally deferred in this release. Keeping execution local with zero external daemon dependencies preserves cross-platform single-command setup (`pip install -r requirements.txt` on Windows/Linux/macOS), protected locally via `_safe_path()`, the 13-variable `_SAFE_ENV_ALLOWLIST` + `PYTHONDONTWRITEBYTECODE=1`, `COMMAND_DENYLIST`, and HITL approval gates (while `docker run --network none --read-only` remains the documented production boundary). Similarly, a separate LLM Code Review agent was replaced with deterministic `unittest` verification, AST-hash anti-cheat, and structured `.factory/04_qa_report.md` diagnostics to avoid redundant token latency.
