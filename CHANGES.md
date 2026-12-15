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
- Added `scripts/run_baseline.py` (`--compare`) to run the same tasks and total step budget against a single-agent baseline for side-by-side comparison.
