# Juno AI — Agentic SDLC Workbench

![CI](https://github.com/Harini-Manickaraj/juno-ai/actions/workflows/ci.yml/badge.svg)

Juno AI turns a feature prompt into a tested, reviewed, and documented Python codebase via a 6-stage SDLC pipeline.
Each agent operates with least-privilege tool scoping, resolve-first write ACLs, and isolated workspace sandboxing.
Deterministic pre-flight `unittest` execution, AST-hash anti-cheat checks, and `FR-*` traceability reduce hallucinated passes and catch common test-gaming shortcuts.
When QA or Stage 6 Code Review finds blocking issues, bounded repair loops fix source files without weakening tests.
A FastAPI + dark web IDE workbench provides live tool telemetry, checkpoints/undo, and session-token + optional Docker isolation.

## Demo Video

- Live Web Workbench: [https://juno-ai-mw7a.onrender.com/](https://juno-ai-mw7a.onrender.com/)
- Full Walkthrough & Web Workbench Demo: [Watch Video](https://drive.google.com/file/d/1k24Pmb7R5rhFM6EtIa4FC3bxytnrvPNn/view?usp=drive_link)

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

## Evolution: Project 1 -> Project 2

* **Project 1 (`juno-coding-agent`):** Single ReAct execution loop (`plan -> tool call -> observe -> decide -> stop`) editing files and running commands in a workspace.
* **Project 2 (`juno-ai`):** Scales that ReAct loop (`agents/base_agent.py`) into a **6-stage SDLC pipeline** (`pipeline/orchestrator.py`) with strict ACLs (`tools.py`), traceability & review gates, and a FastAPI workbench (`web_server.py`, `static/app.js`).

### Stage Roles & Least-Privilege Permissions

| Stage | Agent Role | Step Cap | Permitted Tools | Write ACL Scope |
| :--- | :--- | :--- | :--- | :--- |
| **1. Requirements** | Product Analyst | 6 | `write_file`, `todo_write` | `.factory/01_*` only |
| **2. Design** | System Architect | 8 | `read_file`, `write_file` | `.factory/02_*`, `.factory/03_tasks*` |
| **3. Implementation** | Senior Developer | 20 | `read_file`, `write_file`, `edit_file`, `list_files` | Workspace source & initial `test_*.py` (blocks `.factory/`; blocks overwriting existing `test_*` except during iterate Stage 3) |
| **4. QA & Self-Healing** | QA & Debugger | 10 | `list_files`, `read_file`, `write_file`, `edit_file`, `grep_search` | Non-test source fixes & `.factory/04_*` (no shell `run_command`; blocked from creating/modifying/deleting `test_*`) |
| **5. Documentation** | Technical Writer | 10 | `list_files`, `read_file`, `write_file` | `README.md`, `docs/` only |
| **6. Code Review** | Code Reviewer | 14 | `list_files`, `read_file`, `grep_search`, `write_file` | `.factory/06_review.md` only (triggers bounded Developer fix on `BLOCKING:` findings) |

---

## Key Engineering Features

* **Least-Privilege Tool Enforcement & Path-Resolve-First ACLs (`agents/roles.py`, `tools.py`):**
  * Tool declarations and runtime dispatch restrict each role to its permitted tools. `QA & Debugger` has no `run_command` access — test execution is orchestrated deterministically before/after QA and automatically after `.py` edits.
  * `check_write_permission()` resolves target paths via `_safe_path()` first, strips trailing dots/spaces per segment, normalizes to POSIX relative paths, and compares via `.casefold()` to block Windows case-folding and traversal bypasses (e.g., `.Factory/`, `./.factory/`, `.factory/01_x/../../evil.py`).
  * `QA & Debugger` cannot create, modify, or delete `test_*.py` files; if a test failure requires test-side or deeper fixes, QA writes `.factory/04_qa_report.md` and hands off to the bounded Stage 4 Developer repair pass (`max_steps=6`).
* **Local Single-User Guardrails (Not a Container or OS Sandbox):**
  * `_safe_path()` confines file operations to `workspace/`, blocking symlinks, `.git/` metadata, and `.env` / `.env.*` files.
  * `_make_safe_env()` filters subprocess environments down to a strict 13-variable cross-platform allowlist (`PATH`, `SYSTEMROOT`, `COMSPEC`, `PATHEXT`, `WINDIR`, `TEMP`, `TMP`, `LANG`, `LC_ALL`, `PYTHONPATH`, `PYTHONIOENCODING`, `PYTHONUTF8`, `VIRTUAL_ENV`), plus `PYTHONDONTWRITEBYTECODE=1` forced — explicitly stripping `HOME` and `USERPROFILE` so child processes cannot expand `~` to read `~/.juno/.env` — and prepends `os.path.dirname(sys.executable)` to `PATH`.
  * Web requests on `/api/*` and `WS /ws/terminal` are protected by `TrustedHostMiddleware` (`127.0.0.1`, `localhost`, `[::1]`, `testserver`), port-agnostic `Origin` validation (matching `http://127.0.0.1:<port>`, `http://localhost:<port>`, or `http://[::1]:<port>` against the request `Host` header), and a per-process `SESSION_TOKEN` injected via `<meta name="juno-session-token">` (`X-Juno-Token` on state-mutating `POST` routes and `?token=` on SSE/WebSocket endpoints), alongside baseline response headers (`X-Content-Type-Options: nosniff`, `X-Frame-Options: DENY`, `Referrer-Policy: no-referrer`).
  * **Deployment Auth & Security Scope:** `JUNO_APP_PASSWORD` is optional for open demo deployments and recommended (minimum 12 characters in hosted deployments) before exposing private instances publicly; set `JUNO_REQUIRE_AUTH=1` in hosted environments (`RENDER=true` or `PORT` without `JUNO_ALLOW_UNAUTHENTICATED=1`) to fail closed (`503` / WebSocket `1008`) if `JUNO_APP_PASSWORD` is unset or under 12 characters. When `JUNO_APP_PASSWORD` is configured, HTTP Basic Auth + an `HttpOnly; SameSite=Strict` signed `juno_auth` cookie protect all HTTP routes (except `GET /api/health`, which omits sensitive details when unauthenticated) and `WS /ws/terminal`, and `JUNO_APP_PASSWORD` is stripped alongside `GEMINI_API_KEY` and `GITHUB_TOKEN` from subprocess environments. Local command execution (`tools.run_command()` and `WS /ws/terminal`) is a workspace guard (`_safe_path()`, `_make_safe_env()`, `COMMAND_DENYLIST`), **not** a kernel-level OS container sandbox—set `JUNO_EXEC_MODE=docker` when container isolation is required.
* **Wrong-Test Handling (Explicit Design Trade-Off / Known Limitation):**
  * In iterate mode, the `Senior Developer` may edit existing `test_*.py` during Stage 3 only (the anti-cheat baseline is captured at Stage 4 start); `QA & Debugger` and the Stage 4 Developer repair pass remain blocked from modifying `test_*.py`.
  * Users can also click **Unlock Test File** in the Explorer editor toolbar to edit and save (`Ctrl+S`), which uses `check_user_write_permission()` and creates checkpoints so **Undo** restores prior versions.
  * **Limitation:** Tests weakened in iterate Stage 3 become the new Stage 4 baseline; the orchestrator emits a warning when test or assertion counts drop during iterate Stage 3.
* **Preview CSP Trade-Off & Isolation Roadmap:**
  * `/workspace-preview/{path}` validates paths before existence checks and serves generated web artifacts with `Content-Security-Policy: sandbox allow-scripts; default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; img-src data:; connect-src 'none'`.
  * **Trade-offs:** `connect-src 'none'` blocks generated previews from calling `fetch()`/XHR against external APIs or localhost backends. Likewise, `default-src 'none'` with `script-src 'unsafe-inline'` and `style-src 'unsafe-inline'` blocks external local `<script src="app.js">` and `<link href="style.css">` references in `/workspace-preview/` — single-file inline HTML/CSS/JS previews work out of the box, while multi-file relative asset previews require bundling or relaxing CSP.
  * **Roadmap:** Multi-tenant or untrusted code execution should run Stage 4/terminal commands inside ephemeral containers (e.g., `docker run --network none --read-only` with memory/CPU quotas).
* **Deterministic QA, AST-Hash Anti-Cheat & Atomic Git Rollback (`pipeline/orchestrator.py`, `tools.py`):**
  * Stage 4 creates a `stage_start_commit` checkpoint and snapshots normalized `ast.dump` SHA-256 hashes covering module-level statements/imports, class definitions/bases/decorators, fixture/helper methods (`setUp`, `tearDown`), and `test_*` functions plus their decorators (`@unittest.skip`, `@unittest.expectedFailure`).
  * `_unittest_passed()` validates `Exit Code: 0` strictly on line 1, requires `> 0` tests run, and rejects `OK (skipped=...)` / `OK (expected failures=...)` summaries.
  * If pre-existing tests, classes, fixtures, or module statements are deleted, skipped, monkeypatched, or weakened, the orchestrator atomically rolls back all multi-file Stage 4 edits via `git reset --hard <stage_start_commit>` and `git clean -fd -e .factory/`.
* **Modular VS Code 3-Pane Dark IDE Workbench (`web_server.py`, `static/index.html`, `static/app.css`, `static/app.js`, `static/js/`):**
  * **3-Pane IDE Layout:** Top title bar with `/api/health` (`API Key`, `Git`) and 6-stage badges (`Analyst` through `Code Reviewer` with per-stage tokens and elapsed time), 46px Activity Bar, resizable Explorer sidebar (`+ New File`, read-only `.factory/` lock, dirty dots, `"Unlock Test File"` toggle, no tab-yanking on background writes), center welcome empty state + tabbed code editor with synchronized line-number gutter (`Ctrl+S` save, `Tab` = 4 spaces), rendered `.factory/05_traceability.md` HTML table and `.factory/06_review.md` `BLOCKING:` highlighter (all file-derived text HTML-escaped), resizable bottom panel (`TERMINAL`, color-coded `DIFF`), collapsible right AI Prompt drawer, in-app confirmation modals, and bottom status bar.
  * **HITL Approval Gates, Watchdog & Cooperative `Stop`:** `auto_approve_tests` defaults to `False`. Explicit `pending_gate` tracking (`"spec"` vs `"command"`) routes approvals unambiguously and emits `approval_timeout` on timeout (300s command / 3600s spec). Clicking **Stop** calls `POST /api/factory/stop/{session_id}` to trigger `cancel_event`, while a 15-minute (`900s`) stale-session watchdog in `_is_factory_busy()` (plus `POST /api/factory/force-reset`) prevents hung workers from leaving HTTP `409` locks stuck.
  * **Global Run-Lock & SSE Replay:** `_is_factory_busy()` returns HTTP `409 Conflict` on concurrent workspace mutations, while `GET /api/factory/active` and `?last_index=` on `GET /api/factory/stream/{session_id}` replay missed events (up to 500 buffered events) on browser refresh.
  * **Interactive Terminal (`WS /ws/terminal`) & `"Ask AI to Fix"` (`/api/workspace/fix`):** Streams live output, supports interactive `stdin` with history, enforces a 60s timeout, and launches bounded quick-fix passes with AST-hash anti-cheat protection.
* **GitHub Branch & Pull Request Export (`tools.py`, `pipeline/orchestrator.py`, `web_server.py`, `static/app.js`):**
  * **CLI:** Pass `--export-branch <branch>` (with optional `--push-branch` and `--create-pr`) to `python -m pipeline.orchestrator` to commit verified workspace files and governance docs (`docs/juno-export/<branch>/01_requirements.md`, `05_traceability.md`, `06_review.md`) after a successful run while preserving the target repo's clean state and original branch.
  * **API & Workbench Modal:** `POST /api/workspace/export-branch` and the top-bar **Export Branch / PR** modal (**Export Workspace to Git Branch / PR**) let users specify branch name, commit message, `Push to origin`, `Open GitHub Pull Request` (`GITHUB_TOKEN`/`GH_TOKEN` REST API or `gh` CLI fallback), and base branch—blocking exports when `.factory/06_review.md` contains `CHANGES_REQUESTED` or blocking findings unless `force=True`.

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

For architectural diagrams, design trade-offs, and evaluation reflections, see [`REPORT.md`](REPORT.md).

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
