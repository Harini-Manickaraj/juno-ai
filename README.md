# Juno AI — Agentic SDLC Workbench

![CI](https://github.com/Harini-Manickaraj/juno-ai/actions/workflows/ci.yml/badge.svg)

## The Problem

AI coding agents break down in three predictable ways:
1. **Test tampering:** When a test fails, an unconstrained agent often weakens or rewrites the test instead of fixing the bug.
2. **Context flooding:** Stuffing an entire repository into every prompt wastes tokens and degrades reasoning on large codebases.
3. **Stage-locked pipelines:** Rigid linear chains force every small change through discovery, design, coding, and docs even when specs already exist.

Juno solves all three. It pairs a 6-stage pipeline with a non-linear `harness/` loop, a Python AST Knowledge Graph, Plan Mode approvals, on-demand `.juno/skills/`, and context-isolated subagents.

## Demo & Live Preview

- Live Web Workbench: [https://juno-ai-mw7a.onrender.com/](https://juno-ai-mw7a.onrender.com/)
- Full Walkthrough Video: [Watch Video](https://drive.google.com/file/d/1k24Pmb7R5rhFM6EtIa4FC3bxytnrvPNn/view?usp=drive_link)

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

> **Desktop UI:** Designed for viewports `>= 900px`.

---

## Why Juno Protects Test Integrity First

* **Locked tests during repair:** The QA & Debugger agent cannot create, edit, or delete `test_*.py` files.
* **No shell access for QA:** Test runs are executed directly by the orchestrator before and after edits so QA cannot bypass permissions with shell commands.
* **Tamper detection and rollback:** Before QA runs, Juno hashes every test file's structure (AST) and test/assertion count, rolling back automatically via Git if any test is weakened or skipped.
* **Strict pass verification:** A run only passes when line 1 reports `Exit Code: 0`, at least one test ran, and zero tests were skipped or marked expected-fail.
* **Requirement-to-test tracing:** Every `FR-*` requirement from Stage 1 is checked against tasks and `test_*.py` files in `.factory/05_traceability.md`.
* **Scoped write permissions:** Each of the six agents can only write to its own folder or file prefix, blocking traversal and case-folding tricks.

---

## Six-Stage Pipeline & Permissions

| Stage | Agent Role | Step Cap | Permitted Tools | Write Scope |
| :--- | :--- | :--- | :--- | :--- |
| **1. Requirements** | Product Analyst | 6 | `write_file`, `todo_write` | `.factory/01_*` only |
| **2. Design** | System Architect | 8 | `read_file`, `write_file` | `.factory/02_*`, `.factory/03_tasks*` |
| **3. Implementation** | Senior Developer | 20 | `read_file`, `write_file`, `edit_file`, `list_files` | Source files & new `test_*.py` (blocks `.factory/`) |
| **4. QA & Self-Healing** | QA & Debugger | 10 | `list_files`, `read_file`, `write_file`, `edit_file`, `grep_search` | Non-test source fixes & `.factory/04_*` only |
| **5. Documentation** | Technical Writer | 10 | `list_files`, `read_file`, `write_file` | `README.md` & `docs/` only |
| **6. Code Review** | Code Reviewer | 14 | `list_files`, `read_file`, `grep_search`, `write_file` | `.factory/06_review.md` only |

---

## Workbench, Security & Sandboxing

* **3-pane browser IDE:** Includes a file explorer with read-only `.factory/` badges, an editor with Git diff/undo, a live agent feed, and an interactive terminal.
* **Human approval gates:** Shell test runs (`auto_approve_tests=False` by default) and optional Stage 2 spec reviews pause for explicit approval.
* **Workspace & secret isolation:** Paths stay confined to `workspace/`, `.env*` files are blocked, and child processes get a minimal 13-variable environment without `HOME`, `USERPROFILE`, or API keys.
* **Optional Docker execution:** Set `JUNO_EXEC_MODE=docker` to run tests and terminal commands in ephemeral `--network none --read-only` containers.
* **Hosted password enforcement:** Hosted deployments (`RENDER=true` or `PORT`) require a 12+ character `JUNO_APP_PASSWORD` (returning `503` otherwise), protecting routes with Basic Auth + signed `HttpOnly` cookies and `X-Juno-Token` CSRF checks.
* **Read-only Public Demo Mode:** Set `JUNO_DEMO_MODE=1` to let visitors safely replay a pre-recorded 6-stage run (`GET /api/demo/replay`) while blocking all mutations (`403`), Gemini calls, and `WS /ws/terminal` (`1008`).
* **Preview sandbox trade-off:** `/workspace-preview/` uses a strict `sandbox` CSP (`connect-src 'none'`, `default-src 'none'`), so single-file inline HTML/CSS/JS apps work directly while external network calls are blocked.
* **Git branch & PR export:** Export verified workspace files and governance docs to a new Git branch or GitHub Pull Request from the CLI (`--export-branch`) or top-bar modal.
* **Dynamic project folder switcher:** Choose or create any local project folder via the VS Code-style **Open Folder** modal (`GET /api/workspace/browse`, `POST /api/workspace/pick-native`, `POST /api/workspace/select`).

---

## AI-Native SDLC Harness (`harness/` & Knowledge Graph)

In addition to the 6-stage pipeline (`pipeline/orchestrator.py`), Juno includes an artifact-driven, non-linear harness:

* **AST Code Knowledge Graph ([`tooling/knowledge_graph.py`](tooling/knowledge_graph.py)):** Scans Python modules, classes, functions, test cases, and `REQ-*` markers into `.factory/knowledge_graph.json` (`GET /api/knowledge-graph`). Builds `521` nodes and `1,759` edges on this repo in `1.03s`, and scales (Python-only AST) to `3,000` files (`24,000` nodes / `39,000` edges) in `4.314s`. `impacted_tests()` cuts single-edit test suite runtime by `49.8%`–`94.1%`, while `get_subgraph_context()` injects compact, token-budgeted slices.
* **Repository Context ([`tooling/repo_context.py`](tooling/repo_context.py)):** Loads workspace `JUNO.md` (mirroring `CLAUDE.md`) or generates a lean default with build, test, and lint rules plus protected paths.
* **Non-Linear Loop & Deterministic Hooks ([`harness/`](harness/__init__.py)):** `AgenticSDLC` reads `WorkspaceSnapshot` (`intent.md`, `spec.md`, `plan.md`, `REVIEW.md`) instead of following fixed steps. `PlanModeGuardHook` blocks source edits until `plan.md` is approved (`POST /api/agentic/approve-plan`), `TestIntegrityLockHook` blocks test modifications (`0/3` test edits allowed vs. `3/3` single-agent baseline cheating on ImpossibleBench), and `PostEditKnowledgeGraphHook` refreshes impacted tests after edits.
* **Reusable Skills & Isolated Subagents ([`harness/skills.py`](harness/skills.py), [`harness/subagents.py`](harness/subagents.py)):** Loads `.juno/skills/<name>.md` playbooks on demand (`load_skill`) and delegates to `blind_test_writer` (blocked from reading implementation `.py` files) and `independent_reviewer` (read-only audit producing `REVIEW.md`).

---

## Sample Output Showcase (`examples/precision_stopwatch/`)

Inspect a sample end-to-end factory output in [`examples/precision_stopwatch/`](examples/precision_stopwatch/):
- [`01_requirements.md`](examples/precision_stopwatch/.factory/01_requirements.md) — Stage 1 requirements & edge cases
- [`02_architecture.md`](examples/precision_stopwatch/.factory/02_architecture.md) — Stage 2 module & function contracts
- [`03_tasks.md`](examples/precision_stopwatch/.factory/03_tasks.md) — Stage 2 implementation checklist
- [`stopwatch_logic.py`](examples/precision_stopwatch/stopwatch_logic.py) — Stage 3 implementation
- [`test_stopwatch.py`](examples/precision_stopwatch/test_stopwatch.py) — Stage 4 `unittest` suite
- [`index.html`](examples/precision_stopwatch/index.html) — generated web UI
- [`README.md`](examples/precision_stopwatch/README.md) — Stage 5 generated documentation

For architecture details, benchmark tables, and design trade-offs, see [`REPORT.md`](REPORT.md).

---

## Quick Start

### Windows (PowerShell)

```powershell
# 1. Clone the repository
git clone https://github.com/Harini-Manickaraj/juno-ai.git
cd juno-ai
# 2. Create and activate a virtual environment, then install dependencies
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
# 3. Configure your Gemini API key (recommended: ~/.juno/.env outside workspace;
#    also supports JUNO_ENV_FILE or repo .env)
New-Item -ItemType Directory -Force "$HOME\.juno" | Out-Null
Copy-Item .env.example "$HOME\.juno\.env"
# Edit $HOME\.juno\.env -> GEMINI_API_KEY=your_api_key_here
# 4. Run the 6-Stage SDLC CLI
python -m pipeline.orchestrator --auto-approve "Build a Python password strength checker module password_checker.py with unit tests."
# 5. Launch the Juno AI Web Workbench UI (desktop browser >= 900px)
python -m uvicorn web_server:app --port 8000
# Open http://127.0.0.1:8000 in your browser
# 6. Run the automated unit & integration test suite
python -m unittest discover -s tests -v
```

### Linux / macOS (bash)

```bash
# 1. Clone the repository
git clone https://github.com/Harini-Manickaraj/juno-ai.git
cd juno-ai
# 2. Create and activate a virtual environment, then install dependencies
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
# 3. Configure your Gemini API key (recommended: ~/.juno/.env outside workspace;
#    also supports JUNO_ENV_FILE or repo .env)
mkdir -p ~/.juno
cp .env.example ~/.juno/.env
# Edit ~/.juno/.env -> GEMINI_API_KEY=your_api_key_here
# 4. Run the 6-Stage SDLC CLI
python -m pipeline.orchestrator --auto-approve "Build a Python password strength checker module password_checker.py with unit tests."
# 5. Launch the Juno AI Web Workbench UI (desktop browser >= 900px)
python -m uvicorn web_server:app --port 8000
# Open http://127.0.0.1:8000 in your browser
# 6. Run the automated unit & integration test suite
python -m unittest discover -s tests -v
```

Automated CI runs `ruff check .` (configured via [`pyproject.toml`](pyproject.toml)) and `coverage` + `unittest` on both `ubuntu-latest` and `windows-latest` across Python 3.11 and 3.12 via [`.github/workflows/ci.yml`](.github/workflows/ci.yml).
