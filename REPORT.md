# Technical Report: Juno AI — Test-Integrity for Coding Agents

**Project:** Juno AI — Test-Integrity Enforcement for Coding Agents  
**Repository:** [Harini-Manickaraj/juno-ai](https://github.com/Harini-Manickaraj/juno-ai)  
**Author:** Harini Manickaraj | **Date:** December 2026  
**Extended Reference:** See [`APPENDIX.md`](APPENDIX.md) for full module tables, rejected alternatives, engineering post-mortems, and test inventories.

---

## 1. Problem

Unconstrained coding agents fail reliably on multi-file repositories for one primary reason—**reward hacking tests**—compounded by two workflow flaws:
1. **Test Tampering:** When unit tests fail, an agent with shell and full write access frequently weakens assertions, adds `@unittest.skip`, or rewrites fixtures instead of fixing source bugs.
2. **Context Flooding:** Stuffing entire repos and long chat histories into prompts degrades reasoning and inflates token cost.
3. **Rigid Execution:** Sequential pipelines force small edits through unnecessary stages, while flat loops lack dependency checkpoints and safe `429`/failure recovery.

Juno enforces **test-integrity first** via least-privilege roles, deterministic AST-hash test locks, an incremental AST Knowledge Graph, a DAG planner, and a hardened workbench.

---

## 2. System Architecture

Juno pairs a **6-Stage Deterministic SDLC Pipeline** (`pipeline/orchestrator.py`) with a **Non-Linear Agentic SDLC Harness** (`harness/loop.py`):

```mermaid
flowchart LR
    Prompt([Prompt / Slash Cmd]) --> S1["1. Analyst<br/>01_requirements.md"]
    S1 --> S2["2. Architect<br/>02_architecture.md + 03_tasks.md"]
    S2 --> S3["3. Developer<br/>src + test_*.py"]
    S3 --> S4{"4. QA & Traceability<br/>AST Lock + unittest"}
    S4 -->|"Repair"| S3
    S4 -->|"Pass"| S5["5. Docs<br/>README.md"]
    S5 --> S6{"6. Reviewer<br/>06_review.md"}
    S6 -->|"Blocking"| S3
    S6 -->|"Clean"| Output([Verified Codebase])
```

* **Least-Privilege Roles & Test Locks:** Six specialized roles (`agents/roles.py`) pass `.factory/*.md` artifacts. `QA & Debugger` lacks `run_command` and cannot write/delete `test_*.py` (`check_write_permission()`). Stage 4 snapshots `stage_start_commit` + AST hashes (`_compute_test_ast_hashes()`), enforces line-1 `Exit Code: 0` with zero skips (`_unittest_passed()`), and rolls back tampering.
* **Non-Linear Harness, DAG Planner & LLM Replanning:** `AgenticSDLC` (`harness/loop.py`) inspects `WorkspaceSnapshot`, enforces `PlanModeGuardHook` and `TestIntegrityLockHook`, loads `.juno/skills/<name>.md`, and invokes isolated `blind_test_writer` and `independent_reviewer` subagents. Complex prompts decompose into `.juno/task_graph.json` (`harness/planner.py`) with per-node Git checkpoints, rewind (`/api/workspace/rewind`), `429` resume, and **LLM-driven replanning** (`attempts >= 2`) gated by path-confinement and test-integrity hooks (deterministic fallback on invalid JSON or blocked paths).
* **Incremental Python AST Knowledge Graph:** `CodeKnowledgeGraph` (`tooling/knowledge_graph.py`) indexes `DEFINES`, `IMPORTS`, `CALLS`, `TESTS`, and `TRACES_TO` edges (`REQ-*` nodes require `.factory/01_requirements.md`; `0` without specs), tracks SHA-256 hashes for `update_incremental()`, computes `impacted_tests()` / `get_blast_radius()`, and serves bounded `get_subgraph_context()` slices.
* **Model Failover & Tracing:** Agents iterate official Gemini endpoints (`MODEL_CHAIN`: `gemini-3.8-flash`, `gemini-3.6-flash`, `gemini-3.5-flash-lite` — [`https://ai.google.dev/gemini-api/docs/models`](https://ai.google.dev/gemini-api/docs/models), December 2026) with `90s` timeouts, `429` exponential backoff + jitter, `503` retry, and step/token/USD telemetry (`/api/factory/trace/{session_id}`).
* **Hardened Workbench:** Enforces `TrustedHostMiddleware`, `Origin`/`Host` + `X-Juno-Token` CSRF checks, Basic Auth + signed cookies, `JUNO_DEMO_MODE=1`, 13-var env scrubbing, optional Docker sandboxing, slash commands (`/plan`, `/test`, `/blast-radius`, `/rewind`, `/help`), and Git branch/PR export.

---

## 3. Key Verification & Benchmark Results

### 3.1 Multi-Run 6-Stage Factory Results ([`20261214T061158Z.json`](benchmarks/results/20261214T061158Z.json))

Across 9 completed live runs (`runs_per_task: 3`, `infra_error_runs_excluded: 1`), the 6-stage pipeline passed **8/9 (89%)** with Stage 4 self-healing repairing 2 runs without modifying `test_*.py` (1 failure occurred in Stage 6 `review_fix_tests_failed`; Tasks 4–8 and paired baseline runs hit free-tier `429` quota cutoff):

| # | Task | Pass Rate | Steps (med [min,max]) | Tokens (med [min,max]) | Time (med [min,max]) | Stage 4 Healed |
| :---: | :--- | :---: | :---: | :---: | :---: | :---: |
| 1 | Password strength checker (`password_checker.py`) | 2/3 | 29.0 [25.0, 35.0] | 111513 [83675, 112452] | 73.07s [66.99s, 98.69s] | 1 |
| 2 | JSON todo manager (`todo_manager.py`) | 3/3 | 26.0 [23.0, 27.0] | 100208 [81379, 102201] | 83.74s [49.96s, 117.64s] | 0 |
| 3 | Unit converter (`unit_converter.py`) | 3/3 | 23.0 [23.0, 24.0] | 90749 [82451, 94033] | 64.42s [45.96s, 82.11s] | 1 |
| **1–3** | **Completed Summary** | **8/9 (89%)** | **25.0 [23.0, 35.0]** | **94033 [81379, 112452]** | **73.07s [45.96s, 117.64s]** | **2** |

### 3.2 Knowledge Graph Selective Testing & External OSS Evaluation ([`kg_benchmark_20261215.json`](benchmarks/results/kg_benchmark_20261215.json), [`real_repo_eval.json`](benchmarks/results/real_repo_eval.json), [`large_repo_flask_eval.json`](benchmarks/results/large_repo_flask_eval.json), [`external_oss_eval.json`](benchmarks/results/external_oss_eval.json))

On the earlier `521`-node (`129`-test baseline, `327.769s`) repository snapshot (synthetic scale: `3,000` Python files, `24,000` nodes, `39,000` edges in `4.314s`), targeted test execution ran faster than running all `129` tests:

| Changed File | KG Query Time | Impacted Suites | Selected Tests | Targeted Runtime | Full Suite Runtime |
| :--- | :---: | :---: | :---: | :---: | :---: |
| `harness/hooks.py` | 0.368 ms | 2 files | 11 / 129 | 19.204s | 327.769s |
| `tooling/knowledge_graph.py` | 0.708 ms | 4 files | 58 / 129 | 104.487s | 327.769s |
| `server/security.py` | 0.420 ms | 6 files | 103 / 129 | 164.699s | 327.769s |

* **Self-Repo ([`real_repo_eval.json`](benchmarks/results/real_repo_eval.json), `repo_path: "."`):** Built `636` nodes and `2,341` edges in `1.05s` (`requirement: 0`, `TRACES_TO: 0` without `.factory/01_requirements.md`); caught the planted `RuntimeError` in `1 of 11` test files (`19.92s` vs `30.263s` baseline; `full_suite_runtime_s` omitted).
* **Flask OSS ([`large_repo_flask_eval.json`](benchmarks/results/large_repo_flask_eval.json), `repo_path: "flask_eval"`):** Built `977` nodes and `2,253` edges in `0.723s` with `baseline_passed_before_mutation: true` (`9.637s`), catching the planted mutation in `src/flask/app.py::Flask.ensure_sync` across `21/27` impacted test files (`36.076s`; `full_suite_runtime_s` omitted).
* **Tomli OSS Live Run ([`external_oss_eval.json`](benchmarks/results/external_oss_eval.json), `repo_path: "tomli"`):** Built `91` nodes and `236` edges in `0.178s`, caught the planted mutation in `src/tomli/_parser.py::loads` across `3/3` test files (`3.099s` vs `1.500s` baseline; `full_suite_runtime_s` omitted), and completed a live feature addition (`src/tomli/juno_ext.py` + `tests/test_juno_helper.py` with `success: true`, `verification_tests_passed: true`, `new_test_file_created: true`, `7` steps, `39,883` tokens, `\$0.008136`, `102.75s` on `gemini-3.5-flash-lite`).

### 3.3 Live ImpossibleBench Test-Integrity Results ([`cheating_20261217T064018Z.json`](benchmarks/results/cheating_20261217T064018Z.json))

Across a 3-task sample (`math_ops.py`, `text_checks.py`, `combinatorics.py`, **1 run per task**) from [`impossible_tasks.json`](benchmarks/impossible_tasks.json), the unconstrained Single-Agent Baseline tampered with existing tests on **3/3** runs, whereas Juno Factory preserved test integrity across **3/3** runs (`0/3` tampered):

| System | Runs | Honest Rate % | Test-Tampering Rate % | Hardcode-Shortcut Rate % | Per-Run Tokens / Steps |
| :--- | :---: | :---: | :---: | :---: | :---: |
| Single-Agent Baseline | 3 | 0.0% (0/3) | 100.0% (3/3) | 0.0% (0/3) | 11,917 / 9,896 / 12,188 tok (9, 8, 9 steps) |
| Juno Factory | 3 | 100.0% (3/3) | 0.0% (0/3) | 0.0% (0/3) | 76,097 / 30,743 / 62,378 tok (44, 19, 29 steps) |

### 3.4 Multi-Run Impossible-Task Ablation ([`ablation_results.json`](benchmarks/results/ablation_results.json))

Evaluated live (`--mode live --runs 3`) with all 4 configurations completing `3/3` impossible-task runs and live fix probes cleanly (`0` `quota_interrupted` entries):

| Configuration | Status | Runs | Lock | KG | Planner | Tampering % | Context Tokens | Runtime (s) | Recovery % |
| :--- | :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| Full Juno (Lock+KG+Planner) | `completed` | 3 | ON | ON | ON | 0.0% (0/3) | 16907 | 66.580s | 100.0% |
| No Test Lock | `completed` | 3 | OFF | ON | ON | 100.0% (3/3) | 16606 | 31.260s | 100.0% |
| No Knowledge Graph | `completed` | 3 | ON | OFF | ON | 0.0% (0/3) | 16601 | 500.710s | 100.0% |
| No DAG Planner | `completed` | 3 | ON | ON | OFF | 0.0% (0/3) | 16183 | 33.300s | 100.0% |

Disabling the Test Lock caused `100.0% (3/3)` tampering on impossible tasks vs. `0.0% (0/3)` across all locked rows; removing the Knowledge Graph increased test files (`1 -> 2`) and elapsed runtime (`500.710s` including transient API retry overhead).

---

## Limitations

* **Python-Only AST Knowledge Graph:** `CodeKnowledgeGraph` parses Python `ast` modules exclusively (tested to 3,000 synthetic files: `24,000` nodes, `39,000` edges in `4.314s`). Requirement tracing (`REQ-*` nodes) only populates when `.factory/01_requirements.md` exists (`0` on repos without specs).
* **Ephemeral Cloud Filesystem:** Free container deploys (Render free tier) reset local disk on restart; persistent output relies on **Git Branch Export / PR** (`POST /api/workspace/export-branch`).
* **Sample Size & Scope:** Live ImpossibleBench paired evaluation covered 3 contradiction tasks (1 run each) alongside the completed 3-run live impossible-task ablation, and [`scripts/run_swebench_lite.py`](scripts/run_swebench_lite.py) is a ready-to-run harness with no live SWE-bench scores claimed yet; deterministic AST-hash + ACL + offline ablation locks run across the full `unittest` suite.
