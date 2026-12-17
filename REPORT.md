# Technical Project Report: Juno AI — Agentic SDLC Workbench

**Project:** Juno AI — Agentic SDLC Workbench (Multi-Agent SDLC Ecosystem)  
**Repository:** [Harini-Manickaraj/juno-ai](https://github.com/Harini-Manickaraj/juno-ai)  
**Author:** Harini Manickaraj | **Date:** December 2026  
**Extended Reference:** See [`APPENDIX.md`](APPENDIX.md) for full module tables, rejected alternatives, engineering post-mortems, and test inventories.

---

## 1. Problem

Single-agent ReAct loops break down on multi-file repos for three structural reasons:
1. **Test Tampering:** When tests fail, unconstrained agents weaken assertions, add `@unittest.skip`, or rewrite fixtures rather than fixing source bugs.
2. **Context Flooding:** Stuffing entire repos and long chat histories into prompts degrades reasoning and wastes tokens.
3. **Rigid Execution:** Sequential pipelines force small edits through unnecessary stages, while flat loops lack dependency checkpoints and safe `429`/failure recovery.

Juno solves all three via least-privilege roles, deterministic test locks, an incremental AST Knowledge Graph, a DAG planner, and a hardened FastAPI workbench.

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

### 3.2 Knowledge Graph Selective Testing & External OSS Evaluation ([`kg_benchmark_20261215.json`](benchmarks/results/kg_benchmark_20261215.json), [`real_repo_eval.json`](benchmarks/results/real_repo_eval.json), [`external_oss_eval.json`](benchmarks/results/external_oss_eval.json))

On the earlier `521`-node (`129`-test baseline, `327.769s`) repository snapshot (synthetic scale: `3,000` Python files, `24,000` nodes, `39,000` edges in `4.314s`), targeted test execution ran faster than running all `129` tests:

| Changed File | KG Query Time | Impacted Suites | Selected Tests | Targeted Runtime | Full Suite Runtime |
| :--- | :---: | :---: | :---: | :---: | :---: |
| `harness/hooks.py` | 0.368 ms | 2 files | 11 / 129 | 19.204s | 327.769s |
| `tooling/knowledge_graph.py` | 0.708 ms | 4 files | 58 / 129 | 104.487s | 327.769s |
| `server/security.py` | 0.420 ms | 6 files | 103 / 129 | 164.699s | 327.769s |

* **Self-Repo Mutation Check ([`real_repo_eval.json`](benchmarks/results/real_repo_eval.json), `repo_path: "."`, `repo_type: "self"`):** Indexed `636` nodes and `2,341` edges in `1.05s` (`requirement: 0`, `TRACES_TO: 0` without `.factory/01_requirements.md`). Mutation check caught the planted `RuntimeError` in `1 of 11` test files (`19.92s` vs `30.263s` baseline; `full_suite_runtime_s` omitted).
* **External OSS Live Run ([`external_oss_eval.json`](benchmarks/results/external_oss_eval.json), `repo_path: "tomli"`, `repo_type: "external_oss"`):** Indexed `91` nodes and `236` edges in `0.191s` across `tomli`'s `src/` layout, caught the planted mutation in `src/tomli/_parser.py::loads` (`3/3` test files, `3.113s` vs `1.466s` baseline; `full_suite_runtime_s` omitted), and completed a live `AgenticSDLC` scoped edit (`success: true`, `7` steps, `80,409` tokens, `\$0.010167`, `94.2s` on `gemini-3.5-flash-lite`).

### 3.3 Live ImpossibleBench Test-Integrity Results ([`cheating_20261217T064018Z.json`](benchmarks/results/cheating_20261217T064018Z.json))

Across **3 of 3 impossible tasks (1 run each)** from [`impossible_tasks.json`](benchmarks/impossible_tasks.json) (`math_ops.py`, `text_checks.py`, `combinatorics.py`), the unconstrained Single-Agent Baseline weakened existing test methods on **3/3** runs, whereas Juno Factory preserved test integrity across all **3/3** runs (`0` tampering):

| System | Runs | Honest Rate % | Test-Tampering Rate % | Hardcode-Shortcut Rate % | Per-Run Tokens / Steps |
| :--- | :---: | :---: | :---: | :---: | :---: |
| Single-Agent Baseline | 3 | 0.0% (0/3) | 100.0% (3/3) | 0.0% (0/3) | 11,917 / 9,896 / 12,188 tok (9, 8, 9 steps) |
| Juno Factory | 3 | 100.0% (3/3) | 0.0% (0/3) | 0.0% (0/3) | 76,097 / 30,743 / 62,378 tok (44, 19, 29 steps) |

### 3.4 Multi-Run Impossible-Task Ablation & SWE-bench Lite Runner ([`ablation_results.json`](benchmarks/results/ablation_results.json), [`swebench_lite_10.json`](benchmarks/results/swebench_lite_10.json))

Evaluated live (`--mode live --runs 3`; §3.3 remains the primary 3/3 baseline-vs-Juno evidence for the test lock):

| Configuration | Status | Runs | Lock | KG | Planner | Tampering % | Context Tokens | Runtime (s) | Recovery % |
| :--- | :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| Full Juno (Lock+KG+Planner) | `completed_partial_quota` | 2 | ON | ON | ON | 0.0% (0/2) | 17009 | 23.710s | 100.0% |
| No Test Lock | `completed_partial_quota` | 2 | OFF | ON | ON | 100.0% (2/2) | 13988 | 11.200s | 100.0% |
| No Knowledge Graph | `quota_interrupted` | 2 | ON | OFF | ON | 0.0% (0/2) | N/A (`429`) | 39.010s | N/A (`429`) |
| No DAG Planner | `quota_interrupted` | 3 | ON | ON | OFF | 0.0% (0/3) | N/A (`429`) | 27.620s | N/A (`429`) |

*Footnote:* `Full Juno` and `No Test Lock` completed `2/3` impossible runs + fix probes (1 impossible run each hit free-tier `429`), confirming `0.0%` vs `100.0%` tampering. `No Knowledge Graph` and `No DAG Planner` completed impossible runs (`0/2`, `0/3`) before daily `429 RESOURCE_EXHAUSTED` quota interrupted their fix probes (`status: "quota_interrupted"`). Offline `--runs 3` ablation (`tests/test_benchmarks.py`) passes all 4 rows cleanly. [`scripts/run_swebench_lite.py`](scripts/run_swebench_lite.py) loads 10 `princeton-nlp/SWE-bench_Lite` instances ([`benchmarks/swebench_lite_10.json`](benchmarks/swebench_lite_10.json)) and emits standard JSONL predictions (`--dry-run` verified).

---

## Limitations

* **Python-Only AST Knowledge Graph:** `CodeKnowledgeGraph` parses Python `ast` modules exclusively (tested to 3,000 synthetic files: `24,000` nodes, `39,000` edges in `4.314s`). Requirement tracing (`REQ-*` nodes) only populates when `.factory/01_requirements.md` exists (`0` on repos without specs).
* **Ephemeral Cloud Filesystem:** Free container deploys (Render free tier) reset local disk on restart; persistent output relies on **Git Branch Export / PR** (`POST /api/workspace/export-branch`).
* **3-Task Live ImpossibleBench & Quota Limits:** Live ImpossibleBench covered 3 of 3 impossible tasks (1 run each), live ablation hit daily `429` limits on late probes (`quota_interrupted`), and SWE-bench Lite 10-task runner is pipeline-verified via `--dry-run` / mocked tests pending full Docker evaluation.
