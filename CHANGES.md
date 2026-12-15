# Hardening & Architecture Changes (`CHANGES.md`)

The six core engineering improvements below summarize the major reliability, security, and evaluation upgrades in Juno AI.

---

## 1. Test Integrity & Requirement Traceability Gates
- Locked `test_*.py` against edits or deletion during Stage 4 (`QA & Debugger` and the bounded Developer repair pass) via path-resolve-first write ACLs (`tools.py`) and removed `run_command` from QA.
- Enforced AST-hash anti-cheat checks with atomic Git rollback (`_check_anti_cheat_and_rollback()`), strict line-1 `_unittest_passed()` verification (rejecting skipped/expected-fail summaries), and automated `FR-*` coverage reports in `.factory/05_traceability.md`.

## 2. Stage 6 Code Reviewer & Bounded Fix Loop
- Added `Code Reviewer` (`reviewer`) as Stage 6, scoped strictly to writing `.factory/06_review.md`.
- Blocking findings (`BLOCKING:`) trigger a bounded Developer fix pass (`max_steps=10`) followed by AST-hash anti-cheat checks and `unittest` re-verification.

## 3. Least-Privilege Sandboxing & Optional Docker Isolation
- Filtered subprocess environments down to a 13-variable allowlist (`_make_safe_env()`), stripping `HOME`, `USERPROFILE`, `GEMINI_API_KEY`, `JUNO_APP_PASSWORD`, and `GITHUB_TOKEN`, while forcing `PYTHONDONTWRITEBYTECODE=1`.
- Added opt-in container isolation (`JUNO_EXEC_MODE=docker`) for both agent commands and `WS /ws/terminal` (`--network none --read-only --pids-limit 128`, Windows-safe mounts, clean local fallback if Docker is absent).

## 4. Hosted Password Enforcement & Safe Public Demo Mode
- Re-enforced hosted startup security (`server/security.py`): hosted deployments (`RENDER=true` or `PORT`) return `503` unless `JUNO_APP_PASSWORD` (>=12 characters) is configured or `JUNO_DEMO_MODE=1` is set.
- Added read-only `JUNO_DEMO_MODE=1` (`GET /api/demo/replay`) with a verified 6-stage replay in the UI while blocking all mutating `POST` routes (`403`), disabling Gemini API calls, and closing `WS /ws/terminal` (`1008`).

## 5. Modular 3-Pane Web IDE, Humanized Progress & Git Export
- Split `static/app.js` into ES modules (`api.js`, `stages.js`, `render.js`, `terminal.js`, `highlight.js`, `tool_meta.js`, `unittest_parser.js`) with plain-English stage progress text, friendly quota/503 error messages, XSS-escaped traceability/review renderers, and dark confirmation modals.
- Added Git branch and GitHub Pull Request export (`tools.export_workspace_to_branch()`, CLI `--export-branch`, and workbench modal).

## 6. Reproducible Multi-Run & Baseline Benchmark Harness
- Updated `scripts/run_benchmarks.py` (`--runs`, `--tasks`, infra-error exclusion, medians and `[min, max]` ranges) across 8 tasks including multi-file packages, iterate planted-bug repair, and FastAPI endpoints.
- Added `scripts/run_baseline.py` (`--compare`) and `scripts/run_cheating_benchmark.py` (`benchmarks/impossible_tasks.json`) to compare single-agent baselines against Juno's test-integrity protections.

## 7. AI-Native SDLC Harness, AST Knowledge Graph & `JUNO.md`
- Added Python-only `CodeKnowledgeGraph` (`tooling/knowledge_graph.py`) to index files, classes, functions, test cases, and `REQ-*` markers into `.factory/knowledge_graph.json`, with `impacted_tests()` (49.8%–94.1% test-time savings on this repo) and token-bounded `get_subgraph_context()`.
- Added `JUNO.md` loader/generator (`tooling/repo_context.py`) and read-only `GET /api/knowledge-graph`.
- Added non-linear `AgenticSDLC` (`harness/loop.py`), `WorkspaceSnapshot` (`harness/artifacts.py`), deterministic hooks (`PlanModeGuardHook`, `TestIntegrityLockHook`, `PostEditKnowledgeGraphHook` in `harness/hooks.py`), on-demand `.juno/skills/<name>.md` loader (`harness/skills.py`), and context-isolated `blind_test_writer` / `independent_reviewer` subagents (`harness/subagents.py`) wired to `/api/agentic/*` routes and UI controls.

## 8. Dynamic Project Folder Switcher & Hosted Env Hardening
- Added runtime workspace switching (`tooling/sandbox.py`), folder browser/picker endpoints (`/api/workspace/browse`, `/api/workspace/pick-native`, `/api/workspace/mkdir`, `/api/workspace/select`), `.factory/recent_workspaces.json` persistence, and a VS Code-style **Open Folder** modal in the UI.
- Hardened `load_app_env()` (`tooling/sandbox.py`) and `get_gemini_api_key()` so platform env vars (`GEMINI_API_KEY` or `GOOGLE_API_KEY` fallback, even with surrounding quotes) work cleanly on hosted Render deployments without a `.env` file on disk.
