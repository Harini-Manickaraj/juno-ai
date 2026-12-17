# Technical Appendix: Juno AI — Extended Architecture &amp; Verification Reference

This appendix holds granular module inventories, API endpoints, 6-stage permissions, slash commands, rejected alternatives, engineering post-mortems, and benchmark archives referenced from [`README.md`](README.md) and [`REPORT.md`](REPORT.md).

---

## A. Component Responsibilities

| Module | Responsibility |
| :--- | :--- |
| [`harness/loop.py`](harness/loop.py) | Default `AgenticSDLC` non-linear ReAct loop, `grep_search`, ranged `read_file`, CRLF-safe `edit_file`, full-read overwrite guard on `write_code`, `compact_conversation_history()`, prompt-seeded KG slicing, explicit `execution_authorization`, and `resume()`. |
| [`harness/hooks.py`](harness/hooks.py) | Session-start SHA-256 + AST `snapshot_workspace_test_hashes()` covering tests &amp; `tests/` helpers, `TestIntegrityLockHook`, `PlanModeGuardHook`, and incremental cached `PostEditKnowledgeGraphHook`. |
| [`harness/artifacts.py`](harness/artifacts.py) &amp; [`harness/planner.py`](harness/planner.py) | `WorkspaceSnapshot` staleness + uncovered `REQ-*` detection, self-approval blocking (`self_authored_plan_sha256`), `.juno/task_graph.json` topological DAG execution, checkpoint/rewind, and LLM-driven replanning gated by hook validation. |
| [`harness/skills.py`](harness/skills.py), [`harness/subagents.py`](harness/subagents.py), &amp; [`harness/__main__.py`](harness/__main__.py) | `.juno/skills/<name>.md` loader, `blind_test_writer` &amp; `independent_reviewer` plus optional delegated 6-stage roles (`analyst`..`reviewer`), and the `python -m harness` CLI entrypoint. |
| [`pipeline/orchestrator.py`](pipeline/orchestrator.py) &amp; [`agents/`](agents/roles.py) | Optional 6-stage sequential pipeline (`run_software_factory()`, `--agentic` flag), `MODEL_CHAIN` failover (`gemini-3.8-flash`, `gemini-3.6-flash`, `gemini-3.5-flash-lite`), `429` exponential backoff + jitter, `503` retry, strict `_unittest_passed()`, and `FactoryPipelineResult.trace`. |
| [`tooling/knowledge_graph.py`](tooling/knowledge_graph.py) &amp; [`tooling/repo_context.py`](tooling/repo_context.py) | Python AST + lightweight JS/TS `.js/.jsx/.ts/.tsx/.mjs/.cjs/.mts/.cts` `CodeKnowledgeGraph`, per-workspace memory cache with `(st_mtime_ns, st_size)` + SHA-256 `update_incremental()`, `select_relevant_targets_for_prompt()`, `impacted_tests()`, `get_blast_radius()`, `get_requirement_traceability()`, and `JUNO.md` loader. |
| [`tools.py`](tools.py), [`tooling/sandbox.py`](tooling/sandbox.py), &amp; [`tooling/git_export.py`](tooling/git_export.py) | Path-resolve-first ACLs (`_safe_path`, `check_write_permission` with Windows `.casefold()`/trailing-dot checks), 13-variable env scrubbing, optional Docker `--network none --read-only` sandboxing, `workspace/.git` checkpoints, rollback, and GitHub PR export. |
| [`web_server.py`](web_server.py), [`server/`](server/__init__.py), &amp; [`static/`](static/index.html) | FastAPI workbench (`POST /api/factory/start` defaulting to `AgenticSDLC`), indexed SSE stream, `TrustedHostMiddleware`, CSRF/`JUNO_APP_PASSWORD` Auth, `JUNO_DEMO_MODE=1`, slash commands, **Agent Trace**, **KG &amp; Blast Radius** modal, and **Open Folder** workspace switcher. |

---

## B. Optional 6-Stage Role Permissions, Endpoints &amp; Workbench Controls

### 6-Stage Pipeline Role Matrix

| Stage | Agent Role | Step Cap | Permitted Tools | Write Scope |
| :--- | :--- | :---: | :--- | :--- |
| **1. Requirements** | Product Analyst (`analyst`) | 6 | `write_file`, `todo_write` | `.factory/01_*` only |
| **2. Design** | System Architect (`architect`) | 8 | `read_file`, `write_file` | `.factory/02_*`, `.factory/03_tasks*` |
| **3. Implementation** | Senior Developer (`developer`) | 20 | `read_file`, `write_file`, `edit_file`, `list_files` | Source files &amp; new `test_*.py` (blocks `.factory/`) |
| **4. QA &amp; Self-Healing** | QA &amp; Debugger (`qa_debugger`) | 10 | `list_files`, `read_file`, `write_file`, `edit_file`, `grep_search` | Non-test source fixes &amp; `.factory/04_*` only |
| **5. Documentation** | Technical Writer (`writer`) | 10 | `list_files`, `read_file`, `write_file` | `README.md` &amp; `docs/` only |
| **6. Code Review** | Code Reviewer (`reviewer`) | 14 | `list_files`, `read_file`, `grep_search`, `write_file` | `.factory/06_review.md` only |

### Key Endpoints &amp; Slash Commands

- **Execution &amp; Tracing:** `POST /api/factory/start` (`execution_mode: "agentic" | "pipeline"`), `GET /api/factory/stream/{session_id}`, `POST /api/factory/stop/{session_id}`, `GET /api/factory/trace/{session_id}`, `POST /api/agentic/run`, `POST /api/agentic/approve-plan`, `GET /api/agentic/state`.
- **Knowledge Graph &amp; Workspace:** `GET /api/knowledge-graph`, `GET /api/workspace/knowledge-graph/blast-radius`, `POST /api/workspace/rewind`, `POST /api/workspace/export-branch`, `GET /api/workspace/browse`, `POST /api/workspace/pick-native`, `POST /api/workspace/select`, `POST /api/slash`, `WS /ws/terminal`.
- **Slash Commands:** `/plan <goal>`, `/test [file]`, `/blast-radius <file>`, `/rewind [task_id]`, `/help`.
- **Workbench Security Defaults:** Desktop viewports `&gt;= 900px`, strict `/workspace-preview/` CSP (`default-src 'none'`, `connect-src 'none'`), `auto_approve_tests=False`, `503` guard if hosted deployment (`RENDER=true` or `PORT`) lacks a 12+ char `JUNO_APP_PASSWORD`, and `JUNO_DEMO_MODE=1` read-only replay (`GET /api/demo/replay`).
- **Showcase Artifacts:** Sample generated factory run in [`examples/precision_stopwatch/`](examples/precision_stopwatch/) (`01_requirements.md`..`README.md`, `stopwatch_logic.py`, `test_stopwatch.py`, `index.html`).

---

## C. Engineering Challenges &amp; Hardening Solutions

| Challenge Encountered | Root Cause | Solution Implemented |
| :--- | :--- | :--- |
| **Stage 4 QA `anti_cheat_violation` &amp; shell tampering** | QA previously had shell/test write access that allowed rewriting assertions or bypassing Python ACLs via `run_command`. | Removed `run_command` from `QA &amp; Debugger`, blocked `test_*.py` writes in `check_write_permission()`, and added session-start SHA-256 + AST-hash locks catching `@unittest.skip`, `setUp()`, helper edits, and `OK (skipped=...)`. |
| **Truncated large-file overwrites &amp; plan self-approval** | Full `write_code` overwrites on truncated reads could drop tail code, and writing `Status: APPROVED` in `plan.md` could spoof approval. | Added `grep_search`, line-ranged `read_file`, CRLF-safe `edit_file`, full-read guard in `write_code`, and `self_authored_plan_sha256` checks (`no_approval` vs `user_approved`). |
| **HITL command approval misrouting &amp; history HTTP 400** | Ambiguous `spec_approved` state and tail-slicing `(function_call, function_response)` pairs caused timeouts or Gemini 400 errors. | Tracked explicit `pending_gate`, grouped call/response pairs in `_trim_history()`, and added `compact_conversation_history()` for long agentic runs. |
| **Stdlib `stdout` exit-code spoofing &amp; stale `.pyc`** | Substring checks on stdout and cached bytecode on sub-second rewrites produced false passes. | Validated line-1 `Exit Code: 0` with `&gt; 0` unskipped tests in `_unittest_passed()` and set `PYTHONDONTWRITEBYTECODE=1`. |
| **Unit tests wiping real `workspace/`** | Shared global `workspace/` mutations broke test isolation. | Isolated every test in `tempfile.mkdtemp()` via `IsolatedWorkspaceTestCase`. |

---

## D. Rejected Alternatives &amp; Scope Trade-Offs

| Decision Area | Chosen Approach | Alternative Rejected | Rationale |
| :--- | :--- | :--- | :--- |
| **Inter-Agent State** | Structured `.factory/*.md`, `.juno/`, &amp; `.py` files on disk | Passing full multi-turn chat history across stages | Bounded artifacts + compacted history avoid quadratic token growth. |
| **Test Execution** | Deterministic `unittest` pre-flight + post-edit auto-run | Letting QA LLM invoke `run_command` | Prevents shell tampering (`sed -i` / `python -c`) and wasted turns. |
| **KG Multi-Language Support** | Stdlib Python `ast` + lightweight JS/TS regex/comment parser | Adding mandatory heavy `tree-sitter` native bindings | Keeps zero-build pure-Python portability across Windows &amp; Linux CI while indexing JS/TS modules, classes, functions, tests, and imports. |
| **Orchestration** | Custom Python ReAct + DAG loop &amp; FastAPI | Heavy agent frameworks (LangGraph / CrewAI) | Retains deterministic control over step caps, Gemini failover, HITL gates, and SSE replay. |

* **Wrong-Test Handling Trade-Off:** In Iterate mode, `Senior Developer` may edit existing `test_*.py` during Stage 3 only (emitting a warning if test/assertion counts drop) before Stage 4 captures the AST-hash baseline. Users can also click **Unlock Test File** in Explorer to manually edit and save tests (`Ctrl+S`).

---

## E. Automated Test Inventory &amp; Legacy N=1 Archive

* **Test Suites (`tests/`):** Verified via `python -m unittest discover -s tests -v` and GitHub Actions CI (`ruff check .` via `pyproject.toml`, plus `coverage` across `ubuntu-latest` and `windows-latest` on Python 3.11 and 3.12):
  * `tests/test_agentic_harness.py` — `AgenticSDLC` default `/api/factory/start` + `python -m harness` CLI, `WorkspaceSnapshot`, `PlanModeGuardHook`, session-start SHA-256 test &amp; helper lock, ranged `read_file`/`edit_file`/`grep_search`/overwrite guard, explicit approval (no self-approval), history compaction, and prompt-matched 1-hop KG seeding
  * `tests/test_knowledge_graph.py` — Python AST + JS/TS KG construction, per-workspace cache reuse + `(mtime, size)`/SHA-256 incremental updates, `impacted_tests()`, `get_blast_radius()`, `src/` layouts, `JUNO.md`
  * `tests/test_subagents_and_skills.py` — `.juno/skills/`, `blind_test_writer`, `independent_reviewer`, delegated 6-stage subagent roles, UI controls
  * `tests/test_task_planner.py` — `429` exponential backoff + jitter, `TaskGraph` DAG order, LLM replanning + hook guardrails, checkpoint resume, `/api/workspace/rewind`
  * `tests/test_trace_and_slash_commands.py` — per-agent token/cost tracing, `/api/factory/trace/{session_id}`, `/plan`, `/test`, `/blast-radius`, `/rewind`, `/help`
  * `tests/test_factory.py` — 6-stage pipeline, HITL routing, model failover, workspace switcher, branch export
  * `tests/test_anti_cheat.py` — AST-hash anti-cheat, skip rejection, QA/Dev &amp; Reviewer feedback loops, `.pyc` regression
  * `tests/test_security.py` — path traversal, Windows case-fold/trailing-dot ACLs, env allowlisting, CSRF/Origin/Host/Basic Auth, Demo Mode, `WS /ws/terminal`, Docker flags
  * `tests/test_benchmarks.py` — multi-run harness, baseline comparator, ImpossibleBench-inspired classifier, real-repo mutation check, ablation runner

* **Legacy Single-Run (`N=1`) Prototype Archive ([`benchmarks/results.json`](benchmarks/results.json), `legacy_manual_data: true`):**

| # | Task | Result | Steps | Tokens | Time | Stage 4 Self-Healing |
| :---: | :--- | :---: | :---: | :---: | :---: | :--- |
| 1 | Password strength checker (`password_checker.py`) | PASS | 27 | 129,923 | 158.53s | Yes (QA repaired source) |
| 2 | JSON todo manager (`todo_manager.py`) | PASS | 23 | 80,636 | 103.18s | No (pre-flight pass, 0.56s) |
| 3 | Unit converter (`unit_converter.py`) | PASS | 22 | 84,248 | 94.59s | No (pre-flight pass, 0.68s) |
| 4 | Text-to-slug utility (`slug_utils.py`) | PASS | 27 | 138,617 | 134.08s | Yes (QA repaired source) |
| 5 | Bank account (`bank_account.py`) | PASS | 18 | 44,685 | 77.92s | No (pre-flight pass, 0.60s) |
| — | **Legacy N=1 Summary (5/5 = 100%)** | **5/5** | **23.4** | **95,622** | **113.66s** | **2/5 healed; 3/5 first-try** |
