"""FastAPI web workbench entrypoint, session manager, and HTTP/SSE/WebSocket routes."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
import html as html_lib
import json
import logging
import mimetypes
import os
from pathlib import Path
import re
import secrets
import shutil
import threading
import time
from typing import Any, Callable, Dict, List, Optional
import uuid

from fastapi import FastAPI, HTTPException, Request, WebSocket
from fastapi.responses import HTMLResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles

import tools

tools.load_app_env()

import pipeline.orchestrator  # noqa: E402
from pipeline.orchestrator import STAGE_ORDER, run_software_factory  # noqa: E402
from server.demo_replay import DEMO_DIFF, DEMO_FILES, get_demo_replay_payload  # noqa: E402
from server.slash_commands import (  # noqa: E402
    execute_slash_command,
    parse_slash_command,
)
from server.security import (  # noqa: E402
    ALLOWED_HOST_NAMES,
    ALLOWED_LOCAL_HOSTNAMES,
    APP_PASSWORD_MIN_LEN,
    AUTH_COOKIE_MAX_AGE_SEC,
    AUTH_COOKIE_NAME,
    AUTH_REALM,
    DEMO_READONLY_MSG,
    DEMO_TERMINAL_DISABLED_MSG,
    HOSTED_MISCONFIG_MSG,
    PREVIEW_CSP,
    RENDER_HOST,
    _AUTH_COOKIE_SECRET,
    AgenticApprovePlanRequest,
    AgenticRunRequest,
    ApprovalDecision,
    ExportBranchRequest,
    FactoryRunRequest,
    SlashCommandRequest,
    StartFactoryRequest,
    WorkspaceFixRequest,
    WorkspaceMkdirRequest,
    WorkspacePickNativeRequest,
    WorkspaceRewindRequest,
    WorkspaceSaveRequest,
    WorkspaceSelectRequest,
    _check_request_auth,
    _get_app_password,
    _is_allowed_host,
    _is_allowed_origin,
    _is_demo_mode,
    _is_hosted_deployment,
    _is_hosted_misconfigured,
    _is_https_request,
    _parse_host_header,
    _sign_auth_cookie,
    _verify_auth_cookie,
    _verify_basic_auth,
    register_security_middlewares,
)
from server.terminal_ws import _find_blocked_command_pattern, handle_terminal_websocket  # noqa: E402
from harness.artifacts import inspect_workspace_snapshot  # noqa: E402
from harness.loop import AgenticSDLC  # noqa: E402
from harness.planner import TaskGraph  # noqa: E402
from tooling.git_export import rollback_to_commit  # noqa: E402
from tooling.knowledge_graph import IGNORED_DIRS, CodeKnowledgeGraph  # noqa: E402
from tooling.repo_context import load_repo_context  # noqa: E402

ALLOWED_SAVE_EXTENSIONS = {".py", ".html", ".css", ".js", ".md", ".json", ".csv", ".txt"}
TERMINAL_TIMEOUT_SEC = 60
COMMAND_APPROVAL_TIMEOUT_SEC = 300
SPEC_APPROVAL_TIMEOUT_SEC = 3600
SESSION_STALE_TIMEOUT_SEC = 900
MAX_COMPLETED_SESSIONS = 20
MAX_EVENT_HISTORY = 500
MAX_PROMPT_CHARS = 8000
SESSION_TOKEN = secrets.token_urlsafe(24)

mimetypes.add_type("text/markdown", ".md")
mimetypes.add_type("image/svg+xml", ".svg")
logger = logging.getLogger("juno.web_server")


@asynccontextmanager
async def _lifespan(_app: FastAPI):
    if _is_demo_mode():
        logger.info("Starting in read-only JUNO_DEMO_MODE=1 (live terminal and mutations disabled).")
    elif _is_hosted_misconfigured():
        logger.error(HOSTED_MISCONFIG_MSG)
    if not shutil.which("git"):
        logger.warning("git executable not found on PATH; workspace checkpointing and rollback are unavailable.")
    yield


app = FastAPI(title="Juno AI — Agentic SDLC Workbench", lifespan=_lifespan)
register_security_middlewares(
    app,
    get_session_token=lambda: SESSION_TOKEN,
    get_cookie_secret=lambda: _AUTH_COOKIE_SECRET,
)

STATIC_DIR = Path(__file__).parent / "static"
STATIC_DIR.mkdir(exist_ok=True)
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")
tools.get_workspace_dir().mkdir(parents=True, exist_ok=True)


@app.get("/workspace-preview/{path:path}", response_class=Response)
async def workspace_preview(path: str) -> Response:
    """Serve workspace files in a strict null-origin sandbox before existence checks."""
    rel = path.lstrip("/")
    if not rel or rel.endswith("/"):
        rel = f"{rel}index.html"

    # Validate path and reject .env / .factory BEFORE checking existence (prevents 404 vs 403 leak)
    try:
        file_path = tools._safe_path(rel)
    except ValueError:
        return Response("Access denied", status_code=403, headers={"Content-Security-Policy": PREVIEW_CSP})

    rel_parts = file_path.relative_to(tools.get_workspace_dir().resolve()).parts
    if any(part.rstrip(". ").casefold() == ".factory" for part in rel_parts):
        return Response("Access denied", status_code=403, headers={"Content-Security-Policy": PREVIEW_CSP})

    if not file_path.exists() or not file_path.is_file():
        return Response("Not found", status_code=404, headers={"Content-Security-Policy": PREVIEW_CSP})

    content = file_path.read_bytes()
    guessed_type, _ = mimetypes.guess_type(str(file_path))
    if guessed_type and (
        guessed_type.startswith("text/")
        or guessed_type in ("application/javascript", "application/json")
    ):
        ctype = f"{guessed_type}; charset=utf-8"
    else:
        ctype = guessed_type or "application/octet-stream"
    headers = {
        "Content-Security-Policy": PREVIEW_CSP,
        "X-Content-Type-Options": "nosniff",
        "Cache-Control": "no-store",
    }
    return Response(content=content, media_type=ctype, headers=headers)


SESSIONS: Dict[str, Dict[str, Any]] = {}
_SESSIONS_LOCK = threading.Lock()
_FIX_LOCK = threading.Lock()
_AGENTIC_LOCK = threading.Lock()


def _expire_stale_sessions_locked(
    now: Optional[float] = None,
) -> List[tuple[Optional[Callable[[Dict[str, Any]], None]], str]]:
    """Mark active sessions idle beyond SESSION_STALE_TIMEOUT_SEC as failed/timed out.

    Must be called while holding `_SESSIONS_LOCK`.
    """
    current = time.monotonic() if now is None else now
    expired: List[tuple[Optional[Callable[[Dict[str, Any]], None]], str]] = []
    for sid, state in SESSIONS.items():
        if state.get("done", False):
            continue
        if state.get("pending_gate") is not None:
            continue  # waiting on a human; confirm_fn / spec_approval_fn own their timeouts
        last_act = state.get("last_activity")
        if last_act is None:
            continue
        if (current - last_act) > SESSION_STALE_TIMEOUT_SEC:
            state["done"] = True
            state["status"] = "failed"
            state["error"] = "Session timed out"
            state["pending_gate"] = None
            state["cmd_approved"] = False
            state["spec_approved"] = False
            cancel_ev: Optional[threading.Event] = state.get("cancel_event")
            if cancel_ev is not None:
                cancel_ev.set()
            if "cmd_approval_event" in state:
                state["cmd_approval_event"].set()
            if "spec_approval_event" in state:
                state["spec_approval_event"].set()
            expired.append((state.get("push_event"), sid))
    return expired


def _notify_expired_sessions(
    expired: List[tuple[Optional[Callable[[Dict[str, Any]], None]], str]],
    error_message: str = "Session timed out",
    failed_stage: str = "Watchdog",
) -> None:
    for push_fn, _sid in expired:
        if push_fn:
            push_fn({"type": "pipeline_error", "failed_stage": failed_stage, "error": error_message})
            push_fn({"type": "stream_close"})


def _active_busy_reason() -> Optional[str]:
    """Return a specific conflict reason if a session, quick-fix, or agentic run is active."""
    active_session: Optional[tuple[str, str]] = None
    with _SESSIONS_LOCK:
        expired = _expire_stale_sessions_locked()
        for sid, s in SESSIONS.items():
            if not s.get("done", False):
                active_session = (sid, str(s.get("execution_mode") or "pipeline"))
                break
    if expired:
        _notify_expired_sessions(expired)
    if active_session is not None:
        sid, mode = active_session
        return f"A factory {mode} session ({sid[:8]}) is currently active."
    if _FIX_LOCK.locked():
        return "A workspace quick-fix session is currently active."
    if _AGENTIC_LOCK.locked():
        return "An agentic SDLC run is currently active."
    return None


def _is_factory_busy() -> bool:
    """Return True if any non-stale factory pipeline session, agentic run, or quick-fix is active."""
    return _active_busy_reason() is not None


def _require_writable_mode() -> None:
    """Raise HTTP 403 Forbidden when JUNO_DEMO_MODE=1 is active."""
    if _is_demo_mode():
        raise HTTPException(status_code=403, detail=DEMO_READONLY_MSG)


def _require_factory_idle() -> None:
    """Raise HTTP 409 Conflict if a factory pipeline, quick-fix, or agentic run is active."""
    reason = _active_busy_reason()
    if reason is not None:
        raise HTTPException(status_code=409, detail=reason)


def _prune_completed_sessions(max_completed: int = MAX_COMPLETED_SESSIONS) -> None:
    """Evict completed sessions older than the most recent `max_completed` runs."""
    with _SESSIONS_LOCK:
        completed_ids = [sid for sid, state in SESSIONS.items() if state.get("done", False)]
        excess = len(completed_ids) - max_completed
        if excess > 0:
            for sid in completed_ids[:excess]:
                SESSIONS.pop(sid, None)


def _list_workspace_files() -> List[str]:
    ws = tools.get_workspace_dir()
    ws.mkdir(parents=True, exist_ok=True)
    files: List[str] = []
    for root, dirs, filenames in os.walk(ws):
        dirs[:] = sorted(
            d
            for d in dirs
            if d.rstrip(". ").lower() not in IGNORED_DIRS and not tools._is_env_name(d)
        )
        rel_root = Path(root).relative_to(ws)
        for fname in sorted(filenames):
            if tools._is_env_name(fname):
                continue
            files.append((rel_root / fname).as_posix())
    files.sort()
    return files


def _list_windows_drives() -> List[Dict[str, str]]:
    """Return available Windows drive roots as `{name, path}` entries, or empty list on POSIX."""
    if os.name != "nt":
        return []
    drives: List[Dict[str, str]] = []
    try:
        import ctypes

        mask = ctypes.windll.kernel32.GetLogicalDrives()
        for i in range(26):
            if mask & (1 << i):
                root = f"{chr(65 + i)}:\\"
                if os.path.isdir(root):
                    drives.append({"name": root, "path": root})
    except Exception:
        for i in range(26):
            root = f"{chr(65 + i)}:\\"
            if os.path.isdir(root):
                drives.append({"name": root, "path": root})
    return drives


def _get_recent_workspaces_payload() -> List[Dict[str, Any]]:
    """Return recent workspace entries with metadata, always ensuring default workspace is listed."""
    default_ws = tools.DEFAULT_WORKSPACE_DIR.resolve()
    active_ws = tools.get_workspace_dir().resolve()
    raw_paths = tools.load_recent_workspaces(limit=12)
    ordered: List[Path] = []
    seen: set[str] = set()
    for candidate_str in [str(active_ws), *raw_paths, str(default_ws)]:
        try:
            p = Path(candidate_str).expanduser().resolve()
        except Exception:
            continue
        norm = os.path.normcase(str(p))
        if norm in seen:
            continue
        seen.add(norm)
        ordered.append(p)
    return [
        {
            "name": p.name or str(p),
            "path": str(p),
            "exists": p.is_dir(),
            "is_default": p == default_ws,
            "is_active": p == active_ws,
        }
        for p in ordered
    ]


def _workspace_metadata_payload(files: Optional[List[str]] = None) -> Dict[str, Any]:
    """Build standard workspace metadata response fields."""
    ws = tools.get_workspace_dir().resolve()
    default_ws = tools.DEFAULT_WORKSPACE_DIR.resolve()
    return {
        "files": _list_workspace_files() if files is None else files,
        "workspace_path": str(ws),
        "workspace_name": ws.name or str(ws),
        "is_default": ws == default_ws,
        "recent_workspaces": _get_recent_workspaces_payload(),
    }


def _build_breadcrumbs(target: Path) -> List[Dict[str, str]]:
    """Build ancestor breadcrumb `{name, path}` items from filesystem root down to `target`."""
    chain = list(reversed([target, *target.parents]))
    return [
        {
            "name": part.name or str(part),
            "path": str(part),
        }
        for part in chain
    ]


_BROWSE_SKIP_DIRS = frozenset({
    ".git",
    "__pycache__",
    ".pytest_cache",
    "$recycle.bin",
    "system volume information",
})


def _browse_directories_sync(raw_path: str = "") -> Dict[str, Any]:
    """Safely list subdirectories (plus parent and Windows drive roots) for the folder picker."""
    active_ws = tools.get_workspace_dir().resolve()
    drives = _list_windows_drives()
    cleaned = (raw_path or "").strip()

    if os.name == "nt" and cleaned == "__drives__":
        return {
            "path": "",
            "name": "Computer",
            "parent": None,
            "at_top_level": True,
            "drives": drives,
            "breadcrumbs": [],
            "directories": drives,
            "truncated": False,
            "active_workspace": str(active_ws),
            "recent": _get_recent_workspaces_payload(),
        }

    if not cleaned:
        target = active_ws if active_ws.is_dir() else Path.home().resolve()
    else:
        try:
            target = Path(cleaned).expanduser().resolve()
        except (OSError, ValueError) as exc:
            raise HTTPException(status_code=400, detail=f"Invalid folder path: '{cleaned}'") from exc

    if tools._is_env_name(target.name) or target.name.rstrip(". ").casefold() == ".git":
        raise HTTPException(status_code=403, detail=f"Access denied: Cannot browse '{target.name}'.")

    if not target.exists():
        raise HTTPException(status_code=400, detail=f"Folder does not exist: '{target}'.")
    if not target.is_dir():
        raise HTTPException(status_code=400, detail=f"Path is not a directory: '{target}'.")

    dirs: List[Dict[str, str]] = []
    truncated = False
    try:
        with os.scandir(target) as it:
            entries = list(it)
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=f"Permission denied reading '{target}'.") from exc
    except OSError as exc:
        raise HTTPException(status_code=400, detail=f"Unable to read '{target}': {exc}") from exc

    for entry in entries:
        name = entry.name
        if name.casefold() in _BROWSE_SKIP_DIRS or tools._is_env_name(name):
            continue
        try:
            if not entry.is_dir(follow_symlinks=False):
                continue
            dirs.append({"name": name, "path": str(Path(entry.path).resolve())})
        except OSError:
            continue

    dirs.sort(key=lambda item: item["name"].lower())
    if len(dirs) > 500:
        dirs = dirs[:500]
        truncated = True

    is_fs_root = target.parent == target
    if is_fs_root:
        parent_str = "__drives__" if os.name == "nt" else None
    else:
        parent_str = str(target.parent)

    return {
        "path": str(target),
        "name": target.name or str(target),
        "parent": parent_str,
        "at_top_level": is_fs_root,
        "drives": drives if is_fs_root or os.name == "nt" else [],
        "breadcrumbs": _build_breadcrumbs(target),
        "directories": dirs,
        "truncated": truncated,
        "active_workspace": str(active_ws),
        "recent": _get_recent_workspaces_payload(),
    }


def _pick_native_folder_sync(initial_dir: str = "") -> Dict[str, Any]:
    """Open native OS folder selection dialog via tkinter in a worker thread with headless fallback."""
    start_dir = tools.get_workspace_dir().resolve()
    cleaned_init = (initial_dir or "").strip()
    if cleaned_init and cleaned_init != "__drives__":
        try:
            candidate = Path(cleaned_init).expanduser()
            if candidate.is_dir():
                start_dir = candidate.resolve()
        except OSError:
            pass

    try:
        import tkinter as tk
        from tkinter import filedialog
    except Exception as exc:
        return {
            "ok": False,
            "available": False,
            "cancelled": False,
            "path": None,
            "detail": f"Native folder picker unavailable ({exc}). Use the in-app folder browser.",
        }

    root = None
    try:
        root = tk.Tk()
        root.withdraw()
        try:
            root.attributes("-topmost", True)
        except Exception:
            pass
        selected = filedialog.askdirectory(
            parent=root,
            initialdir=str(start_dir),
            title="Open Project Folder — Juno AI",
            mustexist=False,
        )
    except Exception as exc:
        return {
            "ok": False,
            "available": False,
            "cancelled": False,
            "path": None,
            "detail": f"Native folder picker unavailable ({exc}). Use the in-app folder browser.",
        }
    finally:
        if root is not None:
            try:
                root.destroy()
            except Exception:
                pass

    chosen = str(selected or "").strip()
    if not chosen:
        return {
            "ok": False,
            "available": True,
            "cancelled": True,
            "path": None,
        }
    resolved = str(Path(chosen).expanduser().resolve())
    return {
        "ok": True,
        "available": True,
        "cancelled": False,
        "path": resolved,
    }


@app.get("/", response_class=HTMLResponse)
def index() -> HTMLResponse:
    html_file = STATIC_DIR / "index.html"
    if not html_file.exists():
        return HTMLResponse("<h1>Static UI missing</h1>", status_code=500)
    page_html = html_file.read_text(encoding="utf-8")
    token_meta = f'<meta name="juno-session-token" content="{html_lib.escape(SESSION_TOKEN, quote=True)}" />'
    if '<meta name="juno-session-token"' in page_html:
        page_html = re.sub(
            r'<meta\s+name="juno-session-token"[^>]*>',
            token_meta,
            page_html,
            count=1,
        )
    elif "</head>" in page_html:
        page_html = page_html.replace("</head>", f"  {token_meta}\n</head>", 1)
    else:
        page_html = token_meta + page_html
    return HTMLResponse(page_html, headers={"Cache-Control": "no-store"})


@app.get("/api/health")
def health(request: Request) -> Dict[str, Any]:
    demo_mode = _is_demo_mode()
    expected_password = _get_app_password()
    auth_required = bool(expected_password) and not demo_mode
    if auth_required:
        authenticated, _ = _check_request_auth(
            request.headers.get("authorization"),
            request.cookies.get(AUTH_COOKIE_NAME),
            expected_password,
            secret_key=_AUTH_COOKIE_SECRET,
        )
        if not authenticated:
            return {"status": "ok", "auth_required": True}
    ws = tools.get_workspace_dir().resolve()
    return {
        "status": "ok",
        "auth_required": auth_required,
        "demo_mode": demo_mode,
        "api_key_configured": False if demo_mode else bool(tools.get_gemini_api_key()),
        "git_available": bool(shutil.which("git")),
        "workspace_path": str(ws),
        "workspace_name": ws.name or str(ws),
        "stages": [{"key": k, "title": t} for k, t in STAGE_ORDER],
    }


@app.get("/api/demo/replay")
def demo_replay() -> Dict[str, Any]:
    """Return a pre-recorded verified 6-stage run for read-only public demo replay."""
    return get_demo_replay_payload()


@app.get("/api/workspace")
@app.get("/api/workspace/files")
def get_workspace() -> Dict[str, Any]:
    files = _list_workspace_files()
    if _is_demo_mode() and not files:
        files = sorted(DEMO_FILES.keys())
    return _workspace_metadata_payload(files=files)


@app.get("/api/knowledge-graph")
async def get_knowledge_graph() -> Dict[str, Any]:
    """Read-only inspection endpoint returning the workspace Knowledge Graph and JUNO.md status."""
    def _collect() -> Dict[str, Any]:
        ws = tools.get_workspace_dir().resolve()
        demo = _is_demo_mode()
        has_disk_files = bool(_list_workspace_files()) if demo else True
        if demo and not has_disk_files:
            graph = CodeKnowledgeGraph(workspace_dir=ws).build_from_sources(DEMO_FILES)
        else:
            graph = CodeKnowledgeGraph.from_workspace(ws, persist=False)
        juno_md = load_repo_context(ws, create_if_missing=False, graph=graph)
        payload = graph.to_dict()
        payload["workspace_path"] = str(ws)
        payload["workspace_name"] = ws.name or str(ws)
        payload["graph_file_exists"] = graph.storage_path.is_file()
        payload["juno_md"] = juno_md
        payload["traceability"] = graph.get_requirement_traceability()
        payload["python_files"] = sorted(
            n["path"]
            for n in graph.nodes.values()
            if n.get("kind") == "file" and n.get("path")
        )
        return payload

    return await asyncio.to_thread(_collect)


@app.get("/api/workspace/knowledge-graph/blast-radius")
async def get_knowledge_graph_blast_radius(file: str = "") -> Dict[str, Any]:
    """Return blast-radius dependents, impacted tests, and REQ-* links for a workspace Python file."""
    raw_file = (file or "").strip()
    if not raw_file:
        raise HTTPException(status_code=400, detail="Query parameter 'file' is required.")

    try:
        safe = tools._safe_path(raw_file)
    except ValueError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc

    ws = tools.get_workspace_dir().resolve()
    rel_path = safe.relative_to(ws).as_posix()

    def _collect() -> Dict[str, Any]:
        demo = _is_demo_mode()
        has_disk_files = bool(_list_workspace_files()) if demo else True
        if demo and not has_disk_files:
            graph = CodeKnowledgeGraph(workspace_dir=ws).build_from_sources(DEMO_FILES)
        else:
            graph = CodeKnowledgeGraph.from_workspace(ws, persist=False)
        blast = graph.get_blast_radius(rel_path)
        blast["workspace_path"] = str(ws)
        blast["workspace_name"] = ws.name or str(ws)
        blast["stats"] = graph.summary_stats()
        return blast

    return await asyncio.to_thread(_collect)


@app.get("/api/agentic/state")
async def get_agentic_state() -> Dict[str, Any]:
    """Read-only inspection endpoint returning the current WorkspaceSnapshot and Knowledge Graph stats."""
    def _collect() -> Dict[str, Any]:
        ws = tools.get_workspace_dir().resolve()
        demo = _is_demo_mode()
        has_disk_files = bool(_list_workspace_files()) if demo else True
        if demo and not has_disk_files:
            return inspect_workspace_snapshot(ws, in_memory_files=DEMO_FILES).to_dict()
        return inspect_workspace_snapshot(ws).to_dict()

    return await asyncio.to_thread(_collect)


def _record_completed_agentic_session(prompt_text: str, result_dict: Dict[str, Any]) -> str:
    """Store a completed AgenticSDLC run trace in SESSIONS for `/api/factory/trace/{session_id}`."""
    session_id = str(uuid.uuid4())
    with _SESSIONS_LOCK:
        SESSIONS[session_id] = {
            "prompt": prompt_text,
            "iterate": False,
            "status": str(result_dict.get("status") or "completed"),
            "error": result_dict.get("error"),
            "done": True,
            "trace": result_dict.get("trace") or {"agents": [], "totals": {}},
        }
    _prune_completed_sessions()
    return session_id


@app.post("/api/agentic/run")
async def run_agentic_sdlc(req: AgenticRunRequest) -> Dict[str, Any]:
    """Run the non-linear, artifact-driven AgenticSDLC loop on the active workspace."""
    _require_writable_mode()
    prompt_text = req.prompt.strip()
    if not prompt_text:
        raise HTTPException(status_code=400, detail="Project prompt cannot be empty.")
    if len(prompt_text) > MAX_PROMPT_CHARS:
        raise HTTPException(
            status_code=400,
            detail=f"Project prompt exceeds {MAX_PROMPT_CHARS} character limit.",
        )
    if not tools.get_gemini_api_key():
        raise HTTPException(
            status_code=400,
            detail="GEMINI_API_KEY is missing in environment or .env",
        )

    _require_factory_idle()
    if not _AGENTIC_LOCK.acquire(blocking=False):
        raise HTTPException(
            status_code=409,
            detail="An agentic SDLC run is already in progress.",
        )

    ws = tools.get_workspace_dir().resolve()
    bounded_steps = max(1, min(100, int(req.max_steps)))
    try:
        harness = AgenticSDLC(
            workspace_dir=ws,
            mode=req.mode,
            plan_only=(req.mode == "plan_only"),
            max_steps=bounded_steps,
            use_planner=req.use_planner,
        )
        result = await asyncio.to_thread(harness.run, prompt_text)
        payload = result.to_dict()
        payload["session_id"] = _record_completed_agentic_session(prompt_text, payload)
        return payload
    finally:
        _AGENTIC_LOCK.release()


@app.post("/api/agentic/approve-plan")
async def approve_agentic_plan(req: Optional[AgenticApprovePlanRequest] = None) -> Dict[str, Any]:
    """Approve `plan.md` and optionally resume AgenticSDLC execution."""
    _require_writable_mode()
    _require_factory_idle()
    if not _AGENTIC_LOCK.acquire(blocking=False):
        raise HTTPException(
            status_code=409,
            detail="An agentic SDLC run is already in progress.",
        )

    ws = tools.get_workspace_dir().resolve()
    resume = True if req is None else bool(req.resume)
    prompt_override = req.prompt.strip() if (req is not None and req.prompt) else ""
    max_steps = 50 if req is None else max(1, min(100, int(req.max_steps)))

    try:
        harness = AgenticSDLC(workspace_dir=ws, mode="execute", max_steps=max_steps)
        snapshot = await asyncio.to_thread(harness.approve_plan, persist=True)
        has_prompt = bool(prompt_override or snapshot.pending_prompt)
        if resume and has_prompt:
            if not tools.get_gemini_api_key():
                raise HTTPException(
                    status_code=400,
                    detail="GEMINI_API_KEY is missing in environment or .env",
                )
            res = await asyncio.to_thread(harness.resume, prompt_override or None)
            payload = res.to_dict()
            payload["resumed"] = True
            payload["session_id"] = _record_completed_agentic_session(
                prompt_override or snapshot.pending_prompt, payload
            )
            return payload
        return {
            "ok": True,
            "plan_approved": True,
            "resumed": False,
            "snapshot": snapshot.to_dict(),
        }
    finally:
        _AGENTIC_LOCK.release()


@app.post("/api/slash")
async def run_slash_command(req: SlashCommandRequest) -> Dict[str, Any]:
    """Parse and execute a Claude-Code-style slash command from the workbench prompt bar."""
    _require_writable_mode()
    try:
        parsed = parse_slash_command(req.command)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    if parsed.mutating:
        _require_factory_idle()
        if parsed.name == "plan" and not tools.get_gemini_api_key():
            raise HTTPException(
                status_code=400,
                detail="GEMINI_API_KEY is missing in environment or .env",
            )

    ws = tools.get_workspace_dir().resolve()
    locked = False
    if parsed.name == "plan":
        if not _AGENTIC_LOCK.acquire(blocking=False):
            raise HTTPException(
                status_code=409,
                detail="An agentic SDLC run is already in progress.",
            )
        locked = True

    try:
        result = await asyncio.to_thread(
            execute_slash_command,
            req.command,
            workspace_dir=ws,
            max_steps=max(1, min(100, int(req.max_steps))),
        )
        if parsed.name == "plan" and isinstance(result, dict) and result.get("trace"):
            result["session_id"] = _record_completed_agentic_session(parsed.arg, result)
        return result
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    finally:
        if locked:
            _AGENTIC_LOCK.release()


@app.get("/api/workspace/browse")
async def browse_workspace(path: str = "") -> Dict[str, Any]:
    """Read-only folder browser returning subdirectories, parent, and Windows drive roots."""
    return await asyncio.to_thread(_browse_directories_sync, path)


@app.post("/api/workspace/pick-native")
async def pick_native_workspace(req: Optional[WorkspacePickNativeRequest] = None) -> Dict[str, Any]:
    """Open native OS folder picker dialog in a worker thread with graceful headless fallback."""
    _require_writable_mode()
    _require_factory_idle()
    initial_dir = req.initial_dir if req is not None else ""
    return await asyncio.to_thread(_pick_native_folder_sync, initial_dir)


@app.post("/api/workspace/mkdir")
def mkdir_workspace(req: WorkspaceMkdirRequest) -> Dict[str, Any]:
    """Create a new subfolder inside the browsed parent directory."""
    _require_writable_mode()
    _require_factory_idle()
    folder_name = req.name.strip()
    if (
        not folder_name
        or "/" in folder_name
        or "\\" in folder_name
        or folder_name in {".", ".."}
        or tools._is_env_name(folder_name)
        or folder_name.rstrip(". ").casefold() == ".git"
    ):
        raise HTTPException(status_code=400, detail="Invalid folder name.")

    parent_raw = req.parent.strip()
    if not parent_raw or parent_raw == "__drives__":
        parent_dir = tools.get_workspace_dir().resolve()
    else:
        try:
            parent_dir = Path(parent_raw).expanduser().resolve()
        except (OSError, ValueError) as exc:
            raise HTTPException(status_code=400, detail=f"Invalid parent directory: '{parent_raw}'") from exc
    if not parent_dir.is_dir():
        raise HTTPException(status_code=400, detail=f"Parent directory does not exist: '{parent_dir}'.")

    target = (parent_dir / folder_name).resolve()
    if target.parent != parent_dir:
        raise HTTPException(status_code=400, detail="Invalid folder name.")
    if target.exists() and not target.is_dir():
        raise HTTPException(status_code=400, detail=f"A file named '{folder_name}' already exists.")
    try:
        target.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise HTTPException(status_code=400, detail=f"Could not create folder: {exc}") from exc
    return {"ok": True, "path": str(target), "name": target.name}


@app.post("/api/workspace/select")
def select_workspace(req: WorkspaceSelectRequest) -> Dict[str, Any]:
    """Validate and switch the active workspace directory, returning refreshed files and metadata."""
    _require_writable_mode()
    _require_factory_idle()
    try:
        selected = tools.set_workspace_dir(
            req.path,
            create_if_missing=req.create_if_missing,
            persist_recent=True,
        )
    except FileNotFoundError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except (ValueError, OSError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    payload = _workspace_metadata_payload()
    payload["ok"] = True
    payload["selected"] = str(selected)
    return payload


@app.get("/api/file")
def get_file(path: str) -> Dict[str, Any]:
    try:
        safe = tools._safe_path(path)
        if safe.exists() and safe.is_file():
            return {"path": path, "content": safe.read_text(encoding="utf-8", errors="replace")}
        if _is_demo_mode():
            rel_path = safe.relative_to(tools.get_workspace_dir().resolve()).as_posix()
            if rel_path in DEMO_FILES:
                return {"path": rel_path, "content": DEMO_FILES[rel_path]}
        raise HTTPException(status_code=404, detail="File not found")
    except ValueError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc


_DIFF_EXCLUDE_PATHSPECS = (
    ":(exclude).factory",
    ":(exclude).juno",
    ":(exclude)venv",
    ":(exclude).venv",
    ":(exclude)env",
    ":(exclude)node_modules",
    ":(exclude)__pycache__",
    ":(exclude).pytest_cache",
    ":(exclude).ruff_cache",
)


@app.get("/api/diff")
def get_diff() -> Dict[str, Any]:
    if _is_demo_mode():
        return {"diff": DEMO_DIFF}
    try:
        # Scope checkpoint diff to source changes made in the latest checkpoint,
        # excluding internal metadata (.factory/.juno) and venv/cache directories.
        res = tools._git("diff", "HEAD~1", "HEAD", "--", ".", *_DIFF_EXCLUDE_PATHSPECS)
        diff_text = res.stdout.strip() if res.returncode == 0 else ""
        return {"diff": diff_text or "No checkpoint diff available yet."}
    except Exception as exc:
        return {"diff": f"Diff unavailable: {exc}"}


def _is_external_git_workspace(ws: Path) -> bool:
    """Return True when `ws` is outside `DEFAULT_WORKSPACE_DIR` and contains a `.git` repository."""
    resolved_ws = ws.resolve()
    default_ws = tools.DEFAULT_WORKSPACE_DIR.resolve()
    if os.path.normcase(str(resolved_ws)) == os.path.normcase(str(default_ws)):
        return False
    return (resolved_ws / ".git").exists()


def _require_non_external_git_workspace(action: str = "Workspace clearing") -> None:
    """Block destructive workspace clearing when the active workspace is an external `.git` repo."""
    ws = tools.get_workspace_dir()
    if _is_external_git_workspace(ws):
        raise HTTPException(
            status_code=400,
            detail=(
                f"{action} is blocked because the active workspace '{ws.resolve()}' is an external "
                "Git repository (.git found). Use Iterate mode instead of Reset or New Build "
                "to avoid deleting your repository."
            ),
        )


def _clear_workspace_sync() -> None:
    """Synchronously remove all contents inside WORKSPACE_DIR and recreate it."""
    ws = tools.get_workspace_dir()
    if _is_external_git_workspace(ws):
        raise RuntimeError(
            f"Refusing to clear external Git repository workspace '{ws.resolve()}'."
        )
    if ws.exists():
        for item in ws.iterdir():
            if item.is_dir():
                try:
                    shutil.rmtree(item, onerror=tools._rm_readonly)
                except Exception:
                    shutil.rmtree(item, ignore_errors=True)
            else:
                item.unlink(missing_ok=True)
    ws.mkdir(parents=True, exist_ok=True)


@app.post("/api/undo")
def undo_checkpoint() -> Dict[str, Any]:
    _require_writable_mode()
    _require_factory_idle()
    msg = tools.undo_last_checkpoint()
    return {"message": msg, "files": _list_workspace_files()}


@app.post("/api/workspace/rewind")
def rewind_workspace(req: WorkspaceRewindRequest) -> Dict[str, Any]:
    """Rewind the active workspace to a selected task checkpoint commit."""
    _require_writable_mode()
    _require_factory_idle()
    ws = tools.get_workspace_dir().resolve()
    task_id = req.task_id.strip()
    target_commit = req.commit_hash.strip()

    graph: Optional[TaskGraph] = None
    if TaskGraph.exists(ws):
        try:
            graph = TaskGraph.load(ws)
        except Exception:
            graph = None

    if task_id:
        if graph is None:
            raise HTTPException(status_code=404, detail="No task graph found in active workspace.")
        try:
            node = graph.get_node(task_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=f"Task '{task_id}' not found.") from exc
        if not target_commit:
            target_commit = (node.checkpoint_commit or "").strip()
        if not target_commit:
            raise HTTPException(
                status_code=400,
                detail=f"Task '{task_id}' does not have a checkpoint commit.",
            )

    if not target_commit:
        raise HTTPException(
            status_code=400,
            detail="Either commit_hash or task_id with a checkpoint_commit is required.",
        )

    try:
        message = rollback_to_commit(
            target_commit,
            exclude_factory=True,
            exclude_juno=True,
            workspace_dir=ws,
        )
    except (ValueError, RuntimeError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    if graph is not None:
        if task_id:
            graph.rewind_to_task(task_id, persist=True)
        else:
            matching = next(
                (
                    n
                    for n in graph.nodes
                    if n.checkpoint_commit and n.checkpoint_commit.startswith(target_commit)
                ),
                None,
            )
            if matching is not None:
                graph.rewind_to_task(matching.id, persist=True)

    return {
        "ok": True,
        "message": message,
        "commit_hash": target_commit,
        "task_id": task_id or None,
        "files": _list_workspace_files(),
        "task_graph": graph.to_dict() if graph is not None else None,
    }


@app.post("/api/reset")
async def reset_workspace() -> Dict[str, Any]:
    _require_writable_mode()
    _require_factory_idle()
    _require_non_external_git_workspace("Reset")
    await asyncio.to_thread(_clear_workspace_sync)
    return {"message": "Workspace reset cleanly.", "files": []}


@app.post("/api/workspace/save")
def save_workspace_file(req: WorkspaceSaveRequest) -> Dict[str, Any]:
    """Save a workspace file safely with extension allowlist, .factory/.git/.env* protection, and checkpointing."""
    _require_writable_mode()
    _require_factory_idle()
    raw_path = req.path.strip()
    if not raw_path or raw_path.endswith(("/", "\\")):
        raise HTTPException(status_code=403, detail="Invalid file path.")

    try:
        safe = tools._safe_path(raw_path)
    except ValueError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc

    rel_path = safe.relative_to(tools.get_workspace_dir().resolve()).as_posix()

    try:
        tools.check_user_write_permission(rel_path)
    except (PermissionError, ValueError) as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc

    if safe.suffix.lower() not in ALLOWED_SAVE_EXTENSIONS:
        raise HTTPException(
            status_code=403,
            detail=f"File extension '{safe.suffix or '(none)'}' is not allowed.",
        )

    if safe.exists() and safe.is_dir():
        raise HTTPException(status_code=403, detail="Cannot overwrite a directory.")

    tools.checkpoint_workspace(f"before save_file({rel_path})")
    safe.parent.mkdir(parents=True, exist_ok=True)
    safe.write_text(req.content, encoding="utf-8", newline="")
    tools.checkpoint_workspace(f"after save_file({rel_path})")

    return {"status": "saved", "path": rel_path}


@app.post("/api/workspace/fix")
async def fix_workspace(req: WorkspaceFixRequest) -> Dict[str, Any]:
    """Run a bounded AI repair pass on failing workspace code when no factory run is active."""
    _require_writable_mode()
    if not req.error_output.strip():
        raise HTTPException(status_code=400, detail="Error output cannot be empty.")

    _require_factory_idle()

    if not _FIX_LOCK.acquire(blocking=False):
        raise HTTPException(
            status_code=409,
            detail="A workspace quick-fix is already in progress.",
        )

    try:
        result = await asyncio.to_thread(
            pipeline.orchestrator.run_quick_fix,
            error_output=req.error_output,
            target_file=req.target_file,
        )
    finally:
        _FIX_LOCK.release()

    return {
        "status": result.get("status", "failed"),
        "success": bool(result.get("success", False)),
        "summary": result.get("summary", ""),
        "verification": result.get("verification", ""),
        "artifacts_touched": result.get("artifacts_touched", []),
        "diff": get_diff()["diff"],
        "files": _list_workspace_files(),
    }


@app.post("/api/workspace/export-branch")
async def export_workspace_branch(req: ExportBranchRequest) -> Dict[str, Any]:
    """Export verified workspace files into a Git branch and optional GitHub PR without blocking."""
    _require_writable_mode()
    _require_factory_idle()
    res = await asyncio.to_thread(
        tools.export_workspace_to_branch,
        branch_name=req.branch_name,
        commit_message=req.commit_message,
        push=req.push,
        create_pr=req.create_pr,
        pr_title=req.pr_title,
        base_branch=req.base_branch,
        force=req.force,
    )
    if not res.get("ok"):
        raise HTTPException(
            status_code=400,
            detail=str(res.get("error") or "Workspace export failed."),
        )
    return res


@app.websocket("/ws/terminal")
async def terminal_websocket(websocket: WebSocket) -> None:
    """Interactive WebSocket terminal scoped to WORKSPACE_DIR with scrubbed env and 60s timeout."""
    await handle_terminal_websocket(
        websocket,
        is_factory_busy=_is_factory_busy,
        session_token=SESSION_TOKEN,
        default_timeout_sec=TERMINAL_TIMEOUT_SEC,
        cookie_secret=_AUTH_COOKIE_SECRET,
        log=logger,
    )


@app.post("/api/factory/start")
async def start_factory(req: FactoryRunRequest) -> Dict[str, Any]:
    _require_writable_mode()
    prompt_text = req.prompt.strip()
    if not prompt_text:
        raise HTTPException(status_code=400, detail="Project prompt cannot be empty.")
    if len(prompt_text) > MAX_PROMPT_CHARS:
        raise HTTPException(
            status_code=400,
            detail=f"Project prompt exceeds {MAX_PROMPT_CHARS} character limit.",
        )
    if not tools.get_gemini_api_key():
        raise HTTPException(
            status_code=400,
            detail="GEMINI_API_KEY is missing in environment or .env",
        )

    session_id = str(uuid.uuid4())
    loop = asyncio.get_running_loop()
    cmd_approval_event = threading.Event()
    spec_approval_event = threading.Event()
    cancel_event = threading.Event()
    history_lock = threading.Lock()
    event_history: List[Dict[str, Any]] = []
    subscribers: List[tuple[asyncio.AbstractEventLoop, asyncio.Queue]] = []

    session_state: Dict[str, Any] = {
        "loop": loop,
        "prompt": prompt_text,
        "iterate": req.iterate,
        "execution_mode": req.execution_mode,
        "status": "running",
        "error": None,
        "last_activity": time.monotonic(),
        "pending_gate": None,  # None | "command" | "spec"
        "cmd_approval_event": cmd_approval_event,
        "spec_approval_event": spec_approval_event,
        "cancel_event": cancel_event,
        "cmd_approved": False,
        "spec_approved": False,
        "spec_gate_armed": False,
        "history_lock": history_lock,
        "event_history": event_history,
        "next_index": 0,
        "subscribers": subscribers,
        "done": False,
        "trace": {
            "agents": [],
            "totals": {
                "steps": 0,
                "input_tokens": 0,
                "output_tokens": 0,
                "total_tokens": 0,
                "estimated_cost_usd": 0.0,
                "duration_s": 0.0,
            },
        },
    }

    def push_event(payload: Dict[str, Any]) -> None:
        session_state["last_activity"] = time.monotonic()
        if isinstance(payload.get("trace"), dict):
            session_state["trace"] = payload["trace"]
        ev_type = payload.get("type")
        if ev_type == "pipeline_done":
            session_state["status"] = "completed"
        elif ev_type == "agentic_done":
            session_state["status"] = str(payload.get("status") or "completed")
        elif ev_type == "pipeline_error":
            session_state["status"] = "failed"
            session_state["error"] = payload.get("error")
        elif ev_type == "pipeline_cancelled":
            session_state["status"] = "cancelled"
        if payload.get("type") == "spec_approval_required":
            spec_approval_event.clear()
            session_state["spec_approved"] = False
            session_state["pending_gate"] = "spec"
            session_state["spec_gate_armed"] = True
        with history_lock:
            seq = session_state["next_index"]
            session_state["next_index"] += 1
            entry = {**payload, "event_index": seq}
            event_history.append(entry)
            if len(event_history) > MAX_EVENT_HISTORY:
                del event_history[:-MAX_EVENT_HISTORY]
            subs_snapshot = list(subscribers)
        for sub_loop, sub_queue in subs_snapshot:
            try:
                sub_loop.call_soon_threadsafe(sub_queue.put_nowait, entry)
            except RuntimeError:
                pass

    session_state["push_event"] = push_event

    busy_reason: Optional[str] = None
    with _SESSIONS_LOCK:
        expired = _expire_stale_sessions_locked()
        for sid, s in SESSIONS.items():
            if not s.get("done", False):
                mode = str(s.get("execution_mode") or "pipeline")
                busy_reason = f"A factory {mode} session ({sid[:8]}) is currently active."
                break
        if busy_reason is None:
            if _FIX_LOCK.locked():
                busy_reason = "A workspace quick-fix session is currently active."
            elif _AGENTIC_LOCK.locked():
                busy_reason = "An agentic SDLC run is currently active."
        if busy_reason is None:
            SESSIONS[session_id] = session_state
    if expired:
        _notify_expired_sessions(expired)
    if busy_reason is not None:
        raise HTTPException(
            status_code=409,
            detail=busy_reason,
        )

    if not req.iterate:
        try:
            _require_non_external_git_workspace("New Build")
            await asyncio.to_thread(_clear_workspace_sync)
        except Exception:
            with _SESSIONS_LOCK:
                SESSIONS.pop(session_id, None)
            raise

    _prune_completed_sessions()

    def confirm_fn(command: str) -> bool:
        if cancel_event.is_set():
            return False
        if req.auto_approve_tests:
            push_event({"type": "auto_approved", "command": command})
            return True
        cmd_approval_event.clear()
        session_state["cmd_approved"] = False
        session_state["pending_gate"] = "command"
        push_event({"type": "approval_required", "command": command, "gate": "command"})
        signaled = cmd_approval_event.wait(timeout=COMMAND_APPROVAL_TIMEOUT_SEC)
        if cancel_event.is_set():
            session_state["pending_gate"] = None
            return False
        if not signaled:
            session_state["pending_gate"] = None
            push_event({
                "type": "approval_timeout",
                "gate": "command",
                "command": command,
                "timeout_sec": COMMAND_APPROVAL_TIMEOUT_SEC,
            })
            return False
        return bool(session_state["cmd_approved"])

    def spec_approval_fn() -> bool:
        """Block until the user approves or cancels the spec via the UI."""
        if cancel_event.is_set():
            return False
        if not session_state.get("spec_gate_armed"):
            spec_approval_event.clear()
            session_state["spec_approved"] = False
            session_state["pending_gate"] = "spec"
            session_state["spec_gate_armed"] = True
            push_event({
                "type": "spec_approval_required",
                "session_id": session_id,
                "gate": "spec",
                "message": "Specs are ready for review. Approve to continue to Stage 3 or cancel.",
            })
        signaled = spec_approval_event.wait(timeout=SPEC_APPROVAL_TIMEOUT_SEC)
        session_state["spec_gate_armed"] = False
        if cancel_event.is_set():
            session_state["pending_gate"] = None
            return False
        if not signaled:
            session_state["pending_gate"] = None
            push_event({
                "type": "approval_timeout",
                "gate": "spec",
                "timeout_sec": SPEC_APPROVAL_TIMEOUT_SEC,
            })
            return False
        return bool(session_state["spec_approved"])

    def worker() -> None:
        try:
            if req.execution_mode == "pipeline":
                run_software_factory(
                    user_request=prompt_text,
                    on_event=push_event,
                    confirm_fn=confirm_fn,
                    auto_approve_tests=req.auto_approve_tests,
                    iterate=req.iterate,
                    pause_after_spec=req.pause_after_spec,
                    spec_approval_fn=spec_approval_fn if (req.pause_after_spec and not req.iterate) else None,
                    cancel_event=cancel_event,
                )
            else:
                ws = tools.get_workspace_dir().resolve()
                bounded_steps = max(1, min(100, int(req.max_steps)))
                effective_mode = "plan_only" if (req.pause_after_spec and not req.iterate) else req.mode

                def on_agentic_event(ev: Dict[str, Any]) -> None:
                    if ev.get("type") == "agentic_done":
                        # Emitted once below with execution_mode and full result payload.
                        return
                    if ev.get("type") == "tool_call" and isinstance(ev.get("args"), dict):
                        args = ev["args"]
                        fp = args.get("path") or args.get("file_path") or args.get("name") or ""
                        push_event({**ev, "file_path": fp})
                        return
                    push_event(ev)

                with _AGENTIC_LOCK:
                    harness = AgenticSDLC(
                        workspace_dir=ws,
                        mode=effective_mode,
                        plan_only=(effective_mode == "plan_only"),
                        max_steps=bounded_steps,
                        use_planner=req.use_planner,
                    )
                    res = harness.run(prompt_text, on_event=on_agentic_event, cancel_event=cancel_event)
                    payload = res.to_dict()
                    if res.status == "cancelled":
                        push_event({
                            "type": "pipeline_cancelled",
                            "execution_mode": "agentic",
                            "trace": payload.get("trace"),
                        })
                    elif res.success:
                        push_event({
                            "type": "agentic_done",
                            "execution_mode": "agentic",
                            "status": res.status,
                            "ok": True,
                            "summary": res.summary,
                            "steps_used": res.steps_used,
                            "total_tokens": res.total_tokens,
                            "elapsed_sec": res.elapsed_sec,
                            "files_written": payload.get("files_written", []),
                            "trace": payload.get("trace"),
                        })
                    else:
                        push_event({
                            "type": "pipeline_error",
                            "execution_mode": "agentic",
                            "failed_stage": "AgenticSDLC",
                            "error": res.error or res.summary or "Agentic SDLC run failed.",
                            "trace": payload.get("trace"),
                        })
        except Exception as exc:
            push_event({"type": "pipeline_error", "failed_stage": "Runtime", "error": str(exc)})
        finally:
            session_state["done"] = True
            _prune_completed_sessions()
            push_event({"type": "stream_close"})

    threading.Thread(target=worker, daemon=True).start()
    return {"session_id": session_id}


@app.get("/api/factory/active")
def get_active_factory() -> Dict[str, Any]:
    """Return the currently active factory pipeline session, if any."""
    active_payload: Optional[Dict[str, Any]] = None
    with _SESSIONS_LOCK:
        expired = _expire_stale_sessions_locked()
        for sid, state in SESSIONS.items():
            if not state.get("done", False):
                active_payload = {
                    "active": True,
                    "session_id": sid,
                    "prompt": state.get("prompt", ""),
                    "iterate": bool(state.get("iterate", False)),
                    "execution_mode": state.get("execution_mode", "agentic"),
                    "pending_gate": state.get("pending_gate"),
                    "last_event_index": state.get("next_index", 0) - 1,
                    "trace": state.get("trace"),
                }
                break
    if expired:
        _notify_expired_sessions(expired)
    return active_payload or {
        "active": False,
        "session_id": None,
        "agentic_locked": _AGENTIC_LOCK.locked(),
        "fix_locked": _FIX_LOCK.locked(),
    }


@app.get("/api/factory/trace/{session_id}")
def get_factory_trace(session_id: str) -> Dict[str, Any]:
    """Return per-agent step, token, duration, and cost trace for a factory or agentic session."""
    with _SESSIONS_LOCK:
        session = SESSIONS.get(session_id)
    if not session:
        raise HTTPException(status_code=404, detail="Session not found")
    trace = session.get("trace") or {
        "agents": [],
        "totals": {
            "steps": 0,
            "input_tokens": 0,
            "output_tokens": 0,
            "total_tokens": 0,
            "estimated_cost_usd": 0.0,
            "duration_s": 0.0,
        },
    }
    return {
        "ok": True,
        "session_id": session_id,
        "status": session.get("status", "running"),
        "done": bool(session.get("done", False)),
        "agents": trace.get("agents", []),
        "totals": trace.get("totals", {}),
        "trace": trace,
    }


@app.post("/api/factory/force-reset")
def force_reset_factory() -> Dict[str, Any]:
    """Forcibly terminate any active or hung factory pipeline sessions to clear HTTP 409 locks."""
    _require_writable_mode()
    cancelled: List[tuple[Optional[Callable[[Dict[str, Any]], None]], str]] = []
    with _SESSIONS_LOCK:
        for sid, state in SESSIONS.items():
            if not state.get("done", False):
                state["done"] = True
                state["status"] = "failed"
                state["error"] = "Force-reset by user"
                state["pending_gate"] = None
                state["cmd_approved"] = False
                state["spec_approved"] = False
                cancel_ev: Optional[threading.Event] = state.get("cancel_event")
                if cancel_ev is not None:
                    cancel_ev.set()
                if "cmd_approval_event" in state:
                    state["cmd_approval_event"].set()
                if "spec_approval_event" in state:
                    state["spec_approval_event"].set()
                cancelled.append((state.get("push_event"), sid))
    if cancelled:
        _notify_expired_sessions(
            cancelled,
            error_message="Session force-reset by user",
            failed_stage="Force Reset",
        )
    return {
        "ok": True,
        "cancelled_sessions": [sid for _, sid in cancelled],
    }


@app.post("/api/factory/stop/{session_id}")
def stop_factory(session_id: str) -> Dict[str, Any]:
    """Cooperatively cancel an active factory pipeline session."""
    _require_writable_mode()
    with _SESSIONS_LOCK:
        session = SESSIONS.get(session_id)
    if not session:
        raise HTTPException(status_code=404, detail="Session not found")

    if session.get("done", False):
        return {"ok": True, "stopping": False, "already_done": True, "session_id": session_id}

    cancel_ev: Optional[threading.Event] = session.get("cancel_event")
    if cancel_ev is not None:
        cancel_ev.set()
    session["cmd_approved"] = False
    session["spec_approved"] = False
    session["pending_gate"] = None
    if "cmd_approval_event" in session:
        session["cmd_approval_event"].set()
    if "spec_approval_event" in session:
        session["spec_approval_event"].set()
    push_fn = session.get("push_event")
    if push_fn:
        push_fn({"type": "pipeline_stopping", "session_id": session_id})
    return {"ok": True, "stopping": True, "session_id": session_id}


@app.post("/api/factory/approve/{session_id}")
def approve_command(session_id: str, decision: ApprovalDecision) -> Dict[str, Any]:
    _require_writable_mode()
    with _SESSIONS_LOCK:
        session = SESSIONS.get(session_id)
    if not session:
        raise HTTPException(status_code=404, detail="Session not found")

    gate = session.get("pending_gate")
    if gate == "spec":
        session["last_activity"] = time.monotonic()
        session["spec_approved"] = decision.approved
        session["pending_gate"] = None
        session["spec_approval_event"].set()
        return {"ok": True, "approved": decision.approved, "gate": "spec"}

    if gate == "command":
        session["last_activity"] = time.monotonic()
        session["cmd_approved"] = decision.approved
        session["pending_gate"] = None
        session["cmd_approval_event"].set()
        return {"ok": True, "approved": decision.approved, "gate": "command"}

    raise HTTPException(status_code=409, detail="No approval gate is currently pending.")


@app.get("/api/factory/stream/{session_id}")
async def stream_factory(session_id: str, token: str = "", last_index: int = -1) -> StreamingResponse:
    if not token or not secrets.compare_digest(token.strip(), SESSION_TOKEN):
        raise HTTPException(status_code=403, detail="Forbidden: Missing or invalid session token.")
    with _SESSIONS_LOCK:
        session = SESSIONS.get(session_id)
    if not session:
        raise HTTPException(status_code=404, detail="Session not found")

    loop = asyncio.get_running_loop()
    sub_queue: asyncio.Queue = asyncio.Queue()
    history_lock: threading.Lock = session["history_lock"]
    subscribers: List[tuple[asyncio.AbstractEventLoop, asyncio.Queue]] = session["subscribers"]
    sub_entry = (loop, sub_queue)

    with history_lock:
        replay = [
            ev for ev in session["event_history"]
            if ev.get("event_index", -1) > last_index
        ]
        already_done = bool(session.get("done", False))
        if not already_done:
            subscribers.append(sub_entry)

    async def event_generator():
        sent_up_to = last_index
        try:
            for item in replay:
                idx = item.get("event_index", -1)
                if idx > sent_up_to:
                    sent_up_to = idx
                yield f"id: {idx}\ndata: {json.dumps(item)}\n\n"
                if item.get("type") == "stream_close":
                    return

            if already_done:
                return

            while True:
                try:
                    item = await asyncio.wait_for(sub_queue.get(), timeout=1.0)
                    idx = item.get("event_index", -1)
                    if idx <= sent_up_to:
                        continue
                    sent_up_to = idx
                    yield f"id: {idx}\ndata: {json.dumps(item)}\n\n"
                    if item.get("type") == "stream_close":
                        break
                except asyncio.TimeoutError:
                    yield ": ping\n\n"
        finally:
            with history_lock:
                if sub_entry in subscribers:
                    subscribers.remove(sub_entry)

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache, no-transform",
            "X-Accel-Buffering": "no",
        },
    )


__all__ = [
    "ALLOWED_HOST_NAMES",
    "ALLOWED_LOCAL_HOSTNAMES",
    "ALLOWED_SAVE_EXTENSIONS",
    "APP_PASSWORD_MIN_LEN",
    "AUTH_COOKIE_MAX_AGE_SEC",
    "AUTH_COOKIE_NAME",
    "AUTH_REALM",
    "AgenticApprovePlanRequest",
    "AgenticRunRequest",
    "ApprovalDecision",
    "COMMAND_APPROVAL_TIMEOUT_SEC",
    "DEMO_DIFF",
    "DEMO_FILES",
    "DEMO_READONLY_MSG",
    "DEMO_TERMINAL_DISABLED_MSG",
    "ExportBranchRequest",
    "FactoryRunRequest",
    "HOSTED_MISCONFIG_MSG",
    "MAX_COMPLETED_SESSIONS",
    "MAX_EVENT_HISTORY",
    "MAX_PROMPT_CHARS",
    "PREVIEW_CSP",
    "RENDER_HOST",
    "SESSIONS",
    "SESSION_STALE_TIMEOUT_SEC",
    "SESSION_TOKEN",
    "SPEC_APPROVAL_TIMEOUT_SEC",
    "STATIC_DIR",
    "SlashCommandRequest",
    "StartFactoryRequest",
    "TERMINAL_TIMEOUT_SEC",
    "WorkspaceFixRequest",
    "WorkspaceMkdirRequest",
    "WorkspacePickNativeRequest",
    "WorkspaceRewindRequest",
    "WorkspaceSaveRequest",
    "WorkspaceSelectRequest",
    "_AGENTIC_LOCK",
    "_AUTH_COOKIE_SECRET",
    "_BROWSE_SKIP_DIRS",
    "_FIX_LOCK",
    "_SESSIONS_LOCK",
    "_browse_directories_sync",
    "_build_breadcrumbs",
    "_check_request_auth",
    "_clear_workspace_sync",
    "_expire_stale_sessions_locked",
    "_find_blocked_command_pattern",
    "_get_app_password",
    "_get_recent_workspaces_payload",
    "_is_allowed_host",
    "_is_allowed_origin",
    "_is_demo_mode",
    "_is_factory_busy",
    "_is_hosted_deployment",
    "_is_hosted_misconfigured",
    "_is_https_request",
    "_list_windows_drives",
    "_list_workspace_files",
    "_notify_expired_sessions",
    "_parse_host_header",
    "_pick_native_folder_sync",
    "_prune_completed_sessions",
    "_require_factory_idle",
    "_require_writable_mode",
    "_sign_auth_cookie",
    "_verify_auth_cookie",
    "_verify_basic_auth",
    "_workspace_metadata_payload",
    "app",
    "approve_agentic_plan",
    "approve_command",
    "browse_workspace",
    "demo_replay",
    "export_workspace_branch",
    "fix_workspace",
    "force_reset_factory",
    "get_active_factory",
    "get_agentic_state",
    "get_diff",
    "get_factory_trace",
    "get_file",
    "get_knowledge_graph",
    "get_knowledge_graph_blast_radius",
    "get_workspace",
    "health",
    "index",
    "logger",
    "mkdir_workspace",
    "pick_native_workspace",
    "reset_workspace",
    "rewind_workspace",
    "run_agentic_sdlc",
    "run_slash_command",
    "save_workspace_file",
    "select_workspace",
    "start_factory",
    "stop_factory",
    "stream_factory",
    "terminal_websocket",
    "undo_checkpoint",
    "workspace_preview",
]
