# Hardening & Architecture Changes (`CHANGES.md`)

Each change below includes a 2–3 line interview-ready rationale and the exact unit test in `tests/test_factory.py` covering it.

---

## 1. Reproducible Multi-Run Benchmarks & Harder Task Suite
- **What changed:** Updated `scripts/run_benchmarks.py` (`--runs`, default `3`), `agents/base_agent.py` (`AgentRunResult.model_used`), and `benchmarks/results.json` (explicitly flagged `"legacy_manual_data": true`). Expanded `BENCHMARK_TASKS` from 5 to 8 tasks (multi-file `inventory_pkg/`, iterate planted-bug `invoice_calc.py`, and FastAPI `notes_api.py`), writing raw runs + medians + `[min, max]` ranges to `benchmarks/results/<timestamp>.json`.
- **Why:** Single-run hand-copied numbers hid LLM variance and only exercised simple single-file utilities. Recording `N>=3` isolated runs with medians/ranges and multi-file/iterate/API tasks produces auditable metrics once run against live Gemini.
- **Covering test:** [`test_benchmark_runner_multi_run_median_range_and_harder_tasks`](tests/test_factory.py)

## 2. Single-Agent Baseline & Factory Comparison Table
- **What changed:** Added `scripts/run_baseline.py` executing the exact same tasks through a single `SpecializedAgent` (`role="Single-Agent Baseline"`, full `TOOL_REGISTRY`, unified step budget `compute_factory_step_budget()`, and deterministic `unittest` gate) into `benchmarks/results/baseline_<timestamp>.json`, plus `generate_comparison_table()` (`--compare`).
- **Why:** Multi-agent orchestration only justifies its extra tokens if it outperforms a well-prompted single agent given equal tools and step budget. The comparison script quantifies pass rate, median tokens, and median runtime side-by-side.
- **Covering test:** [`test_baseline_runner_and_comparison_table_generator`](tests/test_factory.py)

## 3. Requirement Traceability Matrix (`FR-*` -> Tasks -> Tests)
- **What changed:** Added `check_requirement_traceability()` and `_emit_traceability_report()` in `pipeline/orchestrator.py` to parse `FR-\d+` IDs from `.factory/01_requirements.md`, check `.factory/03_tasks.md` and workspace `test_*.py` test names/docstrings/comments, and emit `.factory/05_traceability.md` at Stage 4 completion (emitting a warning event if any requirement lacks test coverage).
- **Why:** Passing unit tests only prove what was tested—not that every requested requirement was verified. Automated `FR-*` traceability surfaces silent requirement gaps deterministically without blocking the pipeline.
- **Covering test:** [`test_requirement_traceability_matrix_coverage_and_gap_warnings`](tests/test_factory.py)

## 4. Stage 6 Code Reviewer & Bounded Blocking-Finding Fix Loop
- **What changed:** Added `"Code Reviewer"` (`reviewer`) as Stage 6 in `agents/roles.py`, `tools.py` (write ACL scoped strictly to `.factory/06_review.md`), `pipeline/orchestrator.py` (`_has_blocking_review_findings()`, bounded Developer fix pass + anti-cheat + `unittest` re-run on `BLOCKING:` findings), `static/index.html`, and `static/app.js` (6-stage UI indicators).
- **Why:** Unit tests alone miss edge-case error handling, modularity flaws, and non-functional bugs. A read-only 6th review stage catches blocking defects and loops back to the Developer under the same anti-cheat and test verification gates.
- **Covering test:** [`test_code_reviewer_acl_and_blocking_finding_feedback_loop`](tests/test_factory.py)

## 5. Consistent `juno` Naming Across Runtime & Config
- **What changed:** Replaced residual `aivar` identifiers with `juno` (`X-Juno-Token`, `juno-session-token`, `JUNO_ENV_FILE`, `~/.juno`, `agent@juno.local`, `juno.web_server`, `juno_*` temp dirs) across `tools.py`, `web_server.py`, `static/index.html`, `static/app.js`, `tests/test_factory.py`, `README.md`, and `REPORT.md`.
- **Why:** Mixed Project 1 (`aivar`) and Project 2 (`juno`) headers, env flags, and fallback git metadata create cognitive dissonance during code review. Standardizing on `juno` keeps HTTP headers, env vars, and docs consistent.
- **Covering test:** [`test_csrf_origin_host_and_session_token_enforcement`](tests/test_factory.py)

## 6. Optional Docker Container Sandboxing (`JUNO_DOCKER_SANDBOX=1`)
- **What changed:** Added `is_docker_sandbox_enabled()` and `build_docker_command()` in `tools.py`, wiring optional ephemeral container isolation (`--rm --network none --read-only --tmpfs /tmp:rw,noexec,nosuid,size=64m --pids-limit 128`, workspace mounted at `/workspace`) into both `tools.run_command()` and `web_server.py` `WS /ws/terminal`, with explicit local fallback if Docker is missing.
- **Why:** Env allowlisting and path checks protect accidental credential leaks, but OS-level container boundaries prevent unrestricted localhost/filesystem actions when Docker is available, without breaking zero-daemon setups by default.
- **Covering test:** [`test_docker_sandbox_command_flags_and_missing_docker_fallback`](tests/test_factory.py)

## 7. Opt-In Live Gemini Integration Test
- **What changed:** Added `test_live_gemini_pipeline_tiny_task` in `tests/test_factory.py` guarded by `@unittest.skipUnless(bool(os.environ.get("GEMINI_API_KEY", "").strip()) and os.environ.get("RUN_LIVE") == "1", ...)`.
- **Why:** Mocked LLM tests verify orchestration logic cleanly offline, while an explicit opt-in integration test validates the real Gemini API wire format, tool calling, and end-to-end artifacts on demand without consuming CI quota by default.
- **Covering test:** [`test_live_gemini_pipeline_tiny_task`](tests/test_factory.py)

## 8. Code Hygiene: Full Ruff CI, Frontend ES Modules & Concise Docs
- **What changed:** Added `pyproject.toml` (`E`, `F`, `W`, `B`, ignoring `E501`) and updated `.github/workflows/ci.yml` to run `ruff check .`; extracted syntax highlighting, tool metadata, and `unittest` parsing from `static/app.js` into ES modules (`static/js/highlight.js`, `static/js/tool_meta.js`, `static/js/unittest_parser.js`, loaded via `<script type="module">`); condensed the top of `README.md` and `REPORT.md` to a 5-line summary + 6-stage Mermaid diagram.
- **Why:** Checking only syntax errors missed unused imports and style drift, while a 2,600-line single-file frontend script hindered modularity. Real ruff rules, ES modules without a build step, and concise documentation keep the codebase maintainable.
- **Covering test:** [`test_es_modules_and_ruff_hygiene`](tests/test_factory.py)
