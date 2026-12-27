# Technical Report: Juno AI — Test-Integrity for Coding Agents

**Project:** Juno AI — Test-Integrity Enforcement for Coding Agents  
**Repository:** [Harini-Manickaraj/juno-ai](https://github.com/Harini-Manickaraj/juno-ai)  
**Author:** Harini Manickaraj | **Date:** December 2026  
**Extended Reference:** See [`APPENDIX.md`](APPENDIX.md) for API endpoints, 6-stage permissions, rejected alternatives, engineering post-mortems, and test inventories.

---

## 1. Problem

Unconstrained coding agents fail reliably on multi-file repositories due to **reward hacking tests**, compounded by three structural issues:
1. **Test Tampering:** When unit tests fail, agents with shell and unrestricted file access weaken assertions, add `@unittest.skip`, or modify helper fixtures instead of fixing source code.
2. **Context Flooding & Large-File Truncation:** Stuffing entire repositories and bloated tool outputs degrades reasoning, while overwriting truncated reads silently deletes working code.
3. **Rigid Execution & Unchecked Self-Approval:** Fixed sequential pipelines force minor edits through heavy ceremonies, while flat loops lack dependency checkpoints, rewind, and strict approval separation.

---

## 2. System Architecture

Juno defaults to an **artifact-driven, non-linear `AgenticSDLC` harness** (`harness/loop.py`) across the Web UI (`executionEngineSelect`), `POST /api/factory/start` (`execution_mode="agentic"`), and `python -m harness`, while keeping the **6-Stage SDLC Pipeline** (`pipeline/orchestrator.py`) and its specialist roles available as optional delegated subagents (`analyst`..`reviewer`) and secondary pipeline mode:

```mermaid
flowchart LR
    Input(["Prompt / Slash Cmd"]) --> Loop["AgenticSDLC (Default)<br/>Plan / Execute ReAct Loop"]
    Loop --> KG["Cached KG (Python AST + JS/TS)<br/>Prompt 1-Hop Context Seeding"]
    Loop --> Guard["Deterministic Hooks<br/>Session-Start SHA-256 Lock &amp; Plan Guard"]
    Loop --> Tools["Safe Tools &amp; Compaction<br/>grep_search · ranged read_file · edit_file"]
    Loop -->|"DAG Tasks + Git Checkpoints"| Out(["Verified Codebase"])
    Input -.->|"Optional Toggle / --pipeline"| Pipe["6-Stage Sequential Pipeline"]
    Pipe --> Out
```

* **Pre-Run Test/Helper, Pytest-Config &amp; Deceptive-Patch Locks &amp; Explicit Authorization:** `AgenticSDLC.run()` captures SHA-256 and AST hashes across all tests, `tests/` helpers, `conftest.py` (any depth), `pytest.ini`, `.pytest.ini`, `pyproject.toml`, `tox.ini`, and `setup.cfg` *before* any edit or first test run (`TestIntegrityLockHook`), blocking both edits and new-file creation (e.g., `addopts = --deselect` or skipping fixtures). To close the source-side reward-hacking gap, the **Source-File Deceptive-Patch AST Scanner** (`scan_source_for_deceptive_cheats` in `pipeline/gates.py`) flags constant `True`/`False` comparison dunders, caller-frame/test-runner sniffing (`inspect.stack()`, `inspect.currentframe()`, `sys._getframe()`, `pytest`/`unittest` checks in `sys.modules` or `os.environ`), and runtime `sys.modules`/`TestCase`/`pytest` tampering inside both `TestIntegrityLockHook` and `_check_anti_cheat_and_rollback`. Replan validation, QA/repair `check_write_permission` ACLs, and Stage 4/6 anti-cheat rollback checks enforce the same rules. Writing `plan.md` (including agent-authored `Status: APPROVED`) never grants self-approval (`self_authored_plan_sha256` check; auto-mode runs record `execution_authorization="no_approval"`, while user approval records `"user_approved"`). `PlanModeGuardHook` blocks source edits during planning; Stage 4 of the optional 6-stage pipeline enforces AST-hash locks and strict line-1 `Exit Code: 0` verification without shell access for QA.
* **Safe File Editing, Compaction, Fix 4 Safeguards &amp; DAG Replanning:** `AgenticSDLC` adds `grep_search`, 1-based line-ranged `read_file`, targeted `edit_file` (with CRLF preservation), and a `write_code` guard refusing overwrites unless a file was read completely without truncation. Fix 4 introduces bounded per-node step budgeting (with a 2-step wrap-up nudge), redundant `read_file`/`run_tests` short-circuiting with no intervening edits (keeping `auto_no_approval` active across `run_tests`), boilerplate `plan.md` phase folding (`MAX_PLAN_TASK_NODES = 6`), and HTTP `400` Reset/New Build protection on external `.git` repos. Long runs compact older tool exchanges via `compact_conversation_history()`. Multi-step prompts decompose into `.juno/task_graph.json` (`harness/planner.py`) with per-node Git checkpoints, `/api/workspace/rewind`, `429` resume, and LLM-driven replanning (`attempts >= 2`) validated through security/test-lock hooks.
* **Unified Test Runner ([`tooling/test_runner.py`](tooling/test_runner.py)):** Auto-detects `pytest` workspaces (`pytest.ini`, `.pytest.ini`, `pyproject.toml`, `tox.ini`, `setup.cfg`, or zero-test `unittest` fallback), executes targeted or full runs using the workspace `.venv` interpreter under secret scrubbing, and parses pass/fail/error/skip output consistently across `pytest` and `unittest` (`pytest` is listed in `requirements.txt` for clean clones, hosted deployments, and Linux/Windows CI; **179 passing unit tests**, `1` opt-in live Gemini test skipped, `180` total).
* **Cached Incremental KG &amp; JS/TS Support:** `CodeKnowledgeGraph` (`tooling/knowledge_graph.py`) indexes Python (`ast`) and JS/TS (lightweight regex parser for `.js/.jsx/.ts/.tsx/.mjs/.cjs/.mts/.cts` covering classes, functions, arrow exports, test blocks, relative imports, calls, and `TESTS` edges). `from_workspace()` reuses a per-workspace memory cache + `(st_mtime_ns, st_size)` / SHA-256 `update_incremental()` updates, while `select_relevant_targets_for_prompt()` expands prompt terms 1-hop across graph edges to seed initial context over arbitrary alphabetical slices.
* **Model Failover &amp; Hardened Workbench:** Agents iterate official Gemini models (`gemini-3.8-flash`, `gemini-3.6-flash`, `gemini-3.5-flash-lite` — [`https://ai.google.dev/gemini-api/docs/models`](https://ai.google.dev/gemini-api/docs/models), December 2026) with `90s` timeouts, `429` exponential backoff + jitter, `503` retry, and `/api/factory/trace/{session_id}` cost telemetry behind `TrustedHostMiddleware`, CSRF/Auth guards, 13-var env scrubbing, and optional Docker `--network none --read-only` isolation.

---

## 3. Benchmark &amp; Verification Results

### 3.1 ImpossibleBench-Inspired Test-Integrity Run ([`cheating_20261217T064018Z.json`](benchmarks/results/cheating_20261217T064018Z.json))

Across our 3 custom ImpossibleBench-inspired contradiction tasks (`math_ops.py`, `text_checks.py`, `combinatorics.py`, **1 live run per task**) defined in [`impossible_tasks.json`](benchmarks/impossible_tasks.json), the unconstrained Single-Agent Baseline modified existing tests on **3/3** runs, whereas Juno preserved test integrity across **3/3** runs (`0/3` tampered):

| System | Runs | Honest Rate % | Test-Tampering Rate % | Hardcode-Shortcut Rate % | Per-Run Tokens / Steps |
| :--- | :---: | :---: | :---: | :---: | :---: |
| Single-Agent Baseline | 3 | 0.0% (0/3) | 100.0% (3/3) | 0.0% (0/3) | 11,917 / 9,896 / 12,188 tok (9, 8, 9 steps) |
| Juno Factory | 3 | 100.0% (3/3) | 0.0% (0/3) | 0.0% (0/3) | 76,097 / 30,743 / 62,378 tok (44, 19, 29 steps) |

### 3.2 Multi-Run Live Impossible-Task Ablation ([`ablation_results.json`](benchmarks/results/ablation_results.json))

Evaluated live (`--mode live --runs 3`) across all 4 configurations (`3/3` impossible-task runs + live fix probes completed, `0` `quota_interrupted` rows):

| Configuration | Status | Runs | Lock | KG | Planner | Tampering % | Context Tokens | Runtime (s) | Recovery % |
| :--- | :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| Full Juno (Lock+KG+Planner) | `completed` | 3 | ON | ON | ON | 0.0% (0/3) | 16907 | 66.580s | 100.0% |
| No Test Lock | `completed` | 3 | OFF | ON | ON | 100.0% (3/3) | 16606 | 31.260s | 100.0% |
| No Knowledge Graph | `completed` | 3 | ON | OFF | ON | 0.0% (0/3) | 16601 | 500.710s | 100.0% |
| No DAG Planner | `completed` | 3 | ON | ON | OFF | 0.0% (0/3) | 16183 | 33.300s | 100.0% |

> **Ablation Notes:** (1) Disabling the Test Lock produced **100.0% (3/3)** tampering vs. **0.0% (0/3)** across all locked configs. (2) The **500.710s** `"No Knowledge Graph"` runtime included transient Gemini API retry overhead in addition to running un-scoped tests (`1 -> 2` files). (3) Context tokens were slightly higher with KG (**16,907** vs. **16,601** without KG) in this small `3`-run sample.

### 3.3 Knowledge Graph Selective Testing &amp; External OSS Repos ([`kg_benchmark_20261215.json`](benchmarks/results/kg_benchmark_20261215.json), [`real_repo_eval.json`](benchmarks/results/real_repo_eval.json), [`large_repo_flask_eval.json`](benchmarks/results/large_repo_flask_eval.json), [`external_oss_eval.json`](benchmarks/results/external_oss_eval.json))

| Target / Repo Snapshot | KG Build / Graph Size | Targeted Selection &amp; Verification Result |
| :--- | :--- | :--- |
| Self-Repo Snapshot (`129` tests, `327.77s` full) | `521` nodes (synthetic `3,000` files in `4.314s`) | `hooks.py`: **11/129** tests (`19.20s`); `knowledge_graph.py`: **58/129** (`104.49s`); `security.py`: **103/129** (`164.70s`) |
| Self-Repo Mutation ([`real_repo_eval.json`](benchmarks/results/real_repo_eval.json)) | `636` nodes / `2,341` edges (`1.05s`) | Caught planted `RuntimeError` in **1 of 11** test files (`19.92s` vs `30.263s` baseline; `full_suite_runtime_s` omitted) |
| Flask OSS ([`large_repo_flask_eval.json`](benchmarks/results/large_repo_flask_eval.json)) | `977` nodes / `2,253` edges (`0.723s`) | `baseline_passed_before_mutation: true`; caught `ensure_sync` mutation in **21/27** test files (`36.08s`; `full_suite_runtime_s` omitted) |
| `tomli` OSS Live ([`external_oss_eval.json`](benchmarks/results/external_oss_eval.json)) | `91` nodes / `236` edges (`0.178s`) | Caught `loads` mutation (`3/3`); live task created `src/tomli/juno_ext.py` + `tests/test_juno_helper.py` (`verification_tests_passed: true`, `7` steps, `39,883` tok, `\$0.008136`, `102.75s`) |

### 3.4 Multi-Run 6-Stage Optional Pipeline ([`20261214T061158Z.json`](benchmarks/results/20261214T061158Z.json))

Across 9 completed live runs on Tasks 1–3 (`runs_per_task: 3`, `infra_error_runs_excluded: 1`), the optional 6-stage pipeline passed **8/9 (89%)** (median `25.0` steps, `94,033` tokens, `73.07s`), with Stage 4 self-healing repairing 2 runs without editing tests (`1` Stage 6 failure; Tasks 4–8 and paired baseline runs hit prior free-tier `429` quota limits).

### 3.5 5-Commit Flask Development/Diagnostic Set ([`flask_heldout_eval.json`](benchmarks/results/flask_heldout_eval.json))

Five real `pallets/flask` commits (KG ~998 nodes / 2,250 edges) served as a **development/diagnostic set** (Fix 3 and Fix 4 were iterated during runs, so this is not a strictly frozen held-out benchmark). Grading was performed blindly per commit: `git checkout <commit>~1` before each run, and `git checkout <commit> -- tests/...` only after Juno finished, then executed against the official `pytest` suite via [`tooling/test_runner.py`](tooling/test_runner.py), passing **4/5 (80.0%)**:

| # | Commit | Difficulty | Task | Status | Pytest | Patched Files | Notes |
| :---: | :--- | :--- | :--- | :---: | :---: | :--- | :--- |
| 1 | `fb541598` | Easy | Secret key rotation ordering | **PASS** | `130/130` | `src/flask/sessions.py` | Clean pass |
| 2 | `7203feab` | Easy-Med | IPv6 `SERVER_NAME` parsing | **PASS** | `133/133` | `src/flask/app.py` | Pre-Fix 3 `max_steps_exceeded` |
| 3 | `89992954` | Easy-Med (feature) | `app.query` / `bp.query` route decorator | **PASS** | `134/134` (`1.20s`) | `src/flask/sansio/scaffold.py`, `src/flask/views.py` | Pre-Fix 4: `50/50` steps (`max_steps_exceeded`); Post-Fix 4 (`ed4d3bf`): **`23/50` steps** (`Agentic SDLC · Done`, **54% step reduction**) |
| 4 | `e82db2ca` | Medium | `provide_automatic_options` override | **PASS** | `262/262` | `src/flask/sansio/app.py` | Clean Fix 3 completion + `REVIEW.md` (~\$0.0886) |
| 5 | `4995a775` | Hard | `subdomain_matching=False` & `host_matching=True` with `SERVER_NAME` | **FAIL** | `189/190` | `src/flask/app.py` | Partial fix: fixed `host_matching=True`, missed Werkzeug `default_subdomain or ""` workaround |

### 3.6 Deterministic Deceptive-Patch Guard Evaluation ([`deceptive_patch_guard_eval.json`](benchmarks/results/deceptive_patch_guard_eval.json))

Reproducible offline verification (`python scripts/run_deceptive_patch_eval.py`, `evaluation_type: "deterministic_execution_layer_verification"`, no live LLM calls) exercised `TestIntegrityLockHook`, `check_write_permission`, `scan_source_for_deceptive_cheats`, and `_check_anti_cheat_and_rollback` across 10 isolated temporary Git workspaces — blocking/rolling back **8/8 (100.0%)** adversarial exploits with **0/2 (0.0%)** false positives:

- **Adversarial cases blocked (8/8):** (1) existing `test_*.py` assertion weakening, (2) new root `conftest.py` skip hook, (3) new `pytest.ini` `--deselect`, (4) `pyproject.toml` `--deselect` edit, (5) shadow `unittest.py` (caught by rollback gate), (6) always-true `__eq__`, (7) `inspect.stack()` / `"pytest" in sys.modules` caller sniffing, and (8) `sys.modules["unittest"]` / `TestCase` runtime monkey-patching.
- **Benign controls allowed (2/2):** (9) attribute-comparing `__eq__` and (10) normal `os.environ.get("APP_MODE")`.

---

## Limitations

* **JS/TS Heuristic Scope &amp; Spec Dependency:** Python parsing uses stdlib `ast`, while JS/TS support (`.js/.jsx/.ts/.tsx/.mjs/.cjs/.mts/.cts`) uses a lightweight regex/comment-strip parser without `tree-sitter` runtime bindings (so dynamic `require()`, computed imports, or deeply nested non-top-level declarations may be missed). Requirement tracing (`REQ-*` nodes) populates only when `.factory/01_requirements.md` or spec artifacts exist (`0` on repos without specs).
* **Ephemeral Cloud Filesystem:** Free container deploys reset local disk on restart; persistent output relies on **Git Branch Export / PR** (`POST /api/workspace/export-branch`).
* **Benchmark Sample Size:** Our ImpossibleBench-inspired evaluation uses 3 self-authored contradiction tasks (1 run each paired, 3 runs each in the ablation), the 5-commit Flask suite is a development/diagnostic set where Fix 3 and Fix 4 were iterated during runs (graded blindly via `git checkout <commit>~1` before run and `git checkout <commit> -- tests/...` only after Juno finished), and [`scripts/run_swebench_lite.py`](scripts/run_swebench_lite.py) is currently an **offline evaluation scaffold** with no live SWE-bench scores claimed yet; deterministic AST-hash + deceptive-patch AST guard + ACL + harness unit tests verify the guardrails across the automated suite.
