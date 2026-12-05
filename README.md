# Juno AI — Agentic SDLC Workbench

![CI](https://github.com/Harini-Manickaraj/juno-ai/actions/workflows/ci.yml/badge.svg)

An autonomous multi-agent Software Development Lifecycle (SDLC) workbench that turns a natural-language feature prompt into a tested, documented Python codebase across five specialized agent stages.

> **Desktop UI Requirement:** The Juno AI web IDE workbench is designed for **desktop viewports (`>= 900px`)**; viewports below `900px` display a responsive notice instead of a cramped layout.

---

## Evolution: Project 1 -> Project 2

* **Project 1 (`aivar-coding-agent`):** Built a single autonomous ReAct execution loop (`plan -> tool call -> observe -> decide -> stop`) capable of reading/editing files and running shell commands inside a workspace directory.
* **Project 2 (`juno-ai` — Juno AI — Agentic SDLC Workbench):** Extracts Project 1's core ReAct loop into `agents/base_agent.py` and scales it into a **5-stage collaborative SDLC ecosystem** (`pipeline/orchestrator.py`), adding role-based least-privilege tool scoping (`agents/roles.py`), path-resolve-first write ACLs (`tools.py`), structured `.factory/` artifact handoffs, deterministic pre-flight `unittest` verification, AST-hash anti-cheat rollbacks, and a FastAPI + VS Code-style dark web workbench (`web_server.py`, `static/index.html`, `static/app.css`, `static/app.js`).

---

## System Architecture

```mermaid
flowchart LR
    Prompt([User Feature Prompt]) --> S1
    subgraph Pipeline["5-Stage SDLC Orchestrator (pipeline/orchestrator.py)"]
        direction LR
        S1["1. Product Analyst<br/><i>agents/roles.py</i>"] -->|".factory/01_requirements.md"| S2["2. System Architect"]
        S2 -->|".factory/02_architecture.md + 03_tasks.md"| S3["3. Senior Developer"]
        S3 -->|"module.py + test_*.py"| S4{"4. QA & Debugger<br/><i>Verification + Repair Loop</i>"}
        S4 -->|"Exit Code: 0"| S5["5. Technical Writer"]
    end
    S5 --> Output(["README.md + Verified Code"])
```

### Stage Roles & Least-Privilege Permissions

| Stage | Agent Role | Step Cap | Permitted Tools | Write ACL Scope |
| :--- | :--- | :--- | :--- | :--- |
| **1. Requirements** | Product Analyst | 6 | `write_file`, `todo_write` | `.factory/01_*` only |
| **2. Design** | System Architect | 8 | `read_file`, `write_file` | `.factory/02_*`, `.factory/03_tasks*` |
| **3. Implementation** | Senior Developer | 20 | `read_file`, `write_file`, `edit_file`, `list_files` | Workspace source & initial `test_*.py` (blocks `.factory/` & overwriting existing `test_*`) |
| **4. QA & Self-Healing** | QA & Debugger | 10 | `list_files`, `read_file`, `write_file`, `edit_file`, `grep_search` | Non-test source fixes & `.factory/04_*` (no shell `run_command`; blocked from creating/modifying/deleting `test_*`) |
| **5. Documentation** | Technical Writer | 10 | `list_files`, `read_file`, `write_file` | `README.md`, `docs/` only |

---

## Key Engineering Features

* **Least-Privilege Tool Enforcement & Path-Resolve-First ACLs (`agents/roles.py`, `tools.py`):**
  * Tool declarations and runtime dispatch restrict each role to its permitted tools. `QA & Debugger` has no `run_command` access — test execution is orchestrated deterministically before/after QA and automatically after `.py` edits.
  * `check_write_permission()` resolves target paths via `_safe_path()` first, strips trailing dots/spaces per segment, normalizes to POSIX relative paths, and compares via `.casefold()` to block Windows case-folding and traversal bypasses (e.g., `.Factory/`, `./.factory/`, `.factory/01_x/../../evil.py`).
  * `QA & Debugger` cannot create, modify, or delete `test_*.py` files; if a test failure requires test-side or deeper fixes, QA writes `.factory/04_qa_report.md` and hands off to the bounded Stage 4 Developer repair pass (`max_steps=6`).
* **Local Single-User Guardrails (Not a Container or OS Sandbox):**
  * `_safe_path()` confines file operations to `workspace/`, blocking symlinks, `.git/` metadata, and `.env` / `.env.*` files.
  * `_make_safe_env()` filters subprocess environments down to a strict 13-variable cross-platform allowlist (`PATH`, `SYSTEMROOT`, `COMSPEC`, `PATHEXT`, `WINDIR`, `TEMP`, `TMP`, `LANG`, `LC_ALL`, `PYTHONPATH`, `PYTHONIOENCODING`, `PYTHONUTF8`, `VIRTUAL_ENV`) — explicitly stripping `HOME` and `USERPROFILE` so child processes cannot expand `~` to read `~/.juno/.env` or `~/.aivar/.env` — and prepends `os.path.dirname(sys.executable)` to `PATH`.
  * Web requests on `/api/*` and `WS /ws/terminal` are protected by `TrustedHostMiddleware` (`127.0.0.1`, `localhost`, `[::1]`, `testserver`), port-agnostic `Origin` validation (matching `http://127.0.0.1:<port>`, `http://localhost:<port>`, or `http://[::1]:<port>` against the request `Host` header), and a per-process `SESSION_TOKEN` injected via `<meta name="aivar-session-token">` (`X-AIVAR-Token` on state-mutating `POST` routes and `?token=` on SSE/WebSocket endpoints), alongside baseline response headers (`X-Content-Type-Options: nosniff`, `X-Frame-Options: DENY`, `Referrer-Policy: no-referrer`).
  * **Honest Security Scope:** `COMMAND_DENYLIST` + `shell=True` subprocess execution in `tools.run_command()` and `WS /ws/terminal` provides local single-user guardrails against accidental hazards, **not** an OS-level or container sandbox. Do not expose this server to untrusted networks or execute untrusted prompts without container isolation.
* **Wrong-Test Handling (Explicit Design Trade-Off / Known Limitation):**
  * Because `test_*.py` files are locked during Stage 4 (`check_write_permission()` + AST-hash anti-cheat) to prevent reward-hacking, if an LLM generates a buggy assertion in Stage 3, Stage 4 cannot rewrite the test file itself.
  * **Workaround & Roadmap:** In the workbench UI, you can manually click **Unlock Test File** in the Explorer editor toolbar to edit and save (`Ctrl+S`) or **Reset** / **Iterate** to regenerate. Interactive user-approved test-unlock prompts during Stage 4 are planned on the roadmap.
* **Preview CSP Trade-Off & Isolation Roadmap:**
  * `/workspace-preview/{path}` validates paths before existence checks and serves generated web artifacts with `Content-Security-Policy: sandbox allow-scripts; default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; img-src data:; connect-src 'none'`.
  * **Trade-offs:** `connect-src 'none'` blocks generated previews from calling `fetch()`/XHR against external APIs or localhost backends. Likewise, `default-src 'none'` with `script-src 'unsafe-inline'` and `style-src 'unsafe-inline'` blocks external local `<script src="app.js">` and `<link href="style.css">` references in `/workspace-preview/` — single-file inline HTML/CSS/JS previews work out of the box, while multi-file relative asset previews require bundling or relaxing CSP.
  * **Roadmap:** Multi-tenant or untrusted code execution should run Stage 4/terminal commands inside ephemeral containers (e.g., `docker run --network none --read-only` with memory/CPU quotas).
* **Deterministic QA, AST-Hash Anti-Cheat & Atomic Git Rollback (`pipeline/orchestrator.py`, `tools.py`):**
  * Stage 4 creates a `stage_start_commit` checkpoint and snapshots normalized `ast.dump` SHA-256 hashes covering module-level statements/imports, class definitions/bases/decorators, fixture/helper methods (`setUp`, `tearDown`), and `test_*` functions plus their decorators (`@unittest.skip`, `@unittest.expectedFailure`).
  * `_unittest_passed()` validates `Exit Code: 0` strictly on line 1, requires `> 0` tests run, and rejects `OK (skipped=...)` / `OK (expected failures=...)` summaries.
  * If pre-existing tests, classes, fixtures, or module statements are deleted, skipped, monkeypatched, or weakened, the orchestrator atomically rolls back all multi-file Stage 4 edits via `git reset --hard <stage_start_commit>` and `git clean -fd -e .factory/`.
* **Modular VS Code 3-Pane Dark IDE Workbench (`web_server.py`, `static/index.html`, `static/app.css`, `static/app.js`):**
  * **3-Pane IDE Layout:** Top title bar with `/api/health` (`API Key`, `Git`) and stage badges, 46px Activity Bar, resizable Explorer sidebar (`+ New File`, read-only `.factory/` lock, dirty dots, `"Unlock Test File"` toggle, no tab-yanking on background writes), center welcome empty state + tabbed code editor with synchronized line-number gutter (`Ctrl+S` save, `Tab` = 4 spaces), resizable bottom panel (`TERMINAL`, `PIPELINE ACTIVITY`, color-coded `DIFF`), collapsible right AI Prompt drawer, in-app confirmation modals, and bottom status bar.
  * **HITL Approval Gates, Watchdog & Cooperative `Stop`:** `auto_approve_tests` defaults to `False`. Explicit `pending_gate` tracking (`"spec"` vs `"command"`) routes approvals unambiguously and emits `approval_timeout` on timeout (300s command / 3600s spec). Clicking **Stop** calls `POST /api/factory/stop/{session_id}` to trigger `cancel_event`, while a 15-minute (`900s`) stale-session watchdog in `_is_factory_busy()` (plus `POST /api/factory/force-reset`) prevents hung workers from leaving HTTP `409` locks stuck.
  * **Global Run-Lock & SSE Replay:** `_is_factory_busy()` returns HTTP `409 Conflict` on concurrent workspace mutations, while `GET /api/factory/active` and `?last_index=` on `GET /api/factory/stream/{session_id}` replay missed events (up to 500 buffered events) on browser refresh.
  * **Interactive Terminal (`WS /ws/terminal`) & `"Ask AI to Fix"` (`/api/workspace/fix`):** Streams live output, supports interactive `stdin` with history, enforces a 60s timeout, and launches bounded quick-fix passes with AST-hash anti-cheat protection.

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

![CI](https://github.com/Harini-Manickaraj/juno-ai/actions/workflows/ci.yml/badge.svg)
git clone https://github.com/Harini-Manickaraj/juno-ai.git
cd juno-ai

# 2. Create and activate a virtual environment, then install dependencies

![CI](https://github.com/Harini-Manickaraj/juno-ai/actions/workflows/ci.yml/badge.svg)
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt

# 3. Configure your Gemini API key (recommended: ~/.juno/.env outside workspace;

![CI](https://github.com/Harini-Manickaraj/juno-ai/actions/workflows/ci.yml/badge.svg)
#    also supports JUNO_ENV_FILE, AIVAR_ENV_FILE, ~/.aivar/.env, or repo .env)

![CI](https://github.com/Harini-Manickaraj/juno-ai/actions/workflows/ci.yml/badge.svg)
New-Item -ItemType Directory -Force "$HOME\.juno" | Out-Null
Copy-Item .env.example "$HOME\.juno\.env"
# Edit $HOME\.juno\.env -> GEMINI_API_KEY=your_api_key_here

![CI](https://github.com/Harini-Manickaraj/juno-ai/actions/workflows/ci.yml/badge.svg)

# 4. Run the 5-Stage SDLC CLI

![CI](https://github.com/Harini-Manickaraj/juno-ai/actions/workflows/ci.yml/badge.svg)
python -m pipeline.orchestrator --auto-approve "Build a Python password strength checker module password_checker.py with unit tests."

# 5. Launch the Juno AI Web Workbench UI (desktop browser >= 900px)

![CI](https://github.com/Harini-Manickaraj/juno-ai/actions/workflows/ci.yml/badge.svg)
python -m uvicorn web_server:app --port 8000
# Open http://127.0.0.1:8000 in your browser

![CI](https://github.com/Harini-Manickaraj/juno-ai/actions/workflows/ci.yml/badge.svg)

# 6. Run the automated unit & integration test suite

![CI](https://github.com/Harini-Manickaraj/juno-ai/actions/workflows/ci.yml/badge.svg)
python -m unittest discover -s tests -v
```

### Linux / macOS (bash)

```bash
# 1. Clone the repository

![CI](https://github.com/Harini-Manickaraj/juno-ai/actions/workflows/ci.yml/badge.svg)
git clone https://github.com/Harini-Manickaraj/juno-ai.git
cd juno-ai

# 2. Create and activate a virtual environment, then install dependencies

![CI](https://github.com/Harini-Manickaraj/juno-ai/actions/workflows/ci.yml/badge.svg)
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt

# 3. Configure your Gemini API key (recommended: ~/.juno/.env outside workspace;

![CI](https://github.com/Harini-Manickaraj/juno-ai/actions/workflows/ci.yml/badge.svg)
#    also supports JUNO_ENV_FILE, AIVAR_ENV_FILE, ~/.aivar/.env, or repo .env)

![CI](https://github.com/Harini-Manickaraj/juno-ai/actions/workflows/ci.yml/badge.svg)
mkdir -p ~/.juno
cp .env.example ~/.juno/.env
# Edit ~/.juno/.env -> GEMINI_API_KEY=your_api_key_here

![CI](https://github.com/Harini-Manickaraj/juno-ai/actions/workflows/ci.yml/badge.svg)

# 4. Run the 5-Stage SDLC CLI

![CI](https://github.com/Harini-Manickaraj/juno-ai/actions/workflows/ci.yml/badge.svg)
python -m pipeline.orchestrator --auto-approve "Build a Python password strength checker module password_checker.py with unit tests."

# 5. Launch the Juno AI Web Workbench UI (desktop browser >= 900px)

![CI](https://github.com/Harini-Manickaraj/juno-ai/actions/workflows/ci.yml/badge.svg)
python -m uvicorn web_server:app --port 8000
# Open http://127.0.0.1:8000 in your browser

![CI](https://github.com/Harini-Manickaraj/juno-ai/actions/workflows/ci.yml/badge.svg)

# 6. Run the automated unit & integration test suite

![CI](https://github.com/Harini-Manickaraj/juno-ai/actions/workflows/ci.yml/badge.svg)
python -m unittest discover -s tests -v
```

Automated CI runs `ruff check --select E9,F63,F7,F82 --exclude workspace .` (syntax and undefined-name checks only, not full style linting) and `coverage` + `unittest` on both `ubuntu-latest` and `windows-latest` across Python 3.11 and 3.12 via [`.github/workflows/ci.yml`](.github/workflows/ci.yml).
