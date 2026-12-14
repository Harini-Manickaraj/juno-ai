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
from server.security import (  # noqa: E402
    ALLOWED_HOST_NAMES,
    ALLOWED_LOCAL_HOSTNAMES,
    APP_PASSWORD_MIN_LEN,
    AUTH_COOKIE_MAX_AGE_SEC,
    AUTH_COOKIE_NAME,
    AUTH_REALM,
    HOSTED_MISCONFIG_MSG,
    PREVIEW_CSP,
    RENDER_HOST,
    _AUTH_COOKIE_SECRET,
    ApprovalDecision,
    ExportBranchRequest,
    FactoryRunRequest,
    StartFactoryRequest,
    WorkspaceFixRequest,
    WorkspaceSaveRequest,
    _check_request_auth,
    _get_app_password,
    _is_allowed_host,
    _is_allowed_origin,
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
    if _is_hosted_misconfigured():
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
tools.WORKSPACE_DIR.mkdir(parents=True, exist_ok=True)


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

    rel_parts = file_path.relative_to(tools.WORKSPACE_DIR.resolve()).parts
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


def _is_factory_busy() -> bool:
    """Return True if any non-stale factory pipeline session or workspace quick-fix is active."""
    with _SESSIONS_LOCK:
        expired = _expire_stale_sessions_locked()
        busy = any(not s.get("done", False) for s in SESSIONS.values())
    if expired:
        _notify_expired_sessions(expired)
    return busy or _FIX_LOCK.locked()


def _require_factory_idle() -> None:
    """Raise HTTP 409 Conflict if a factory pipeline or quick-fix run is currently active."""
    if _is_factory_busy():
        raise HTTPException(
            status_code=409,
            detail="A factory pipeline or quick-fix session is currently active.",
        )


def _prune_completed_sessions(max_completed: int = MAX_COMPLETED_SESSIONS) -> None:
    """Evict completed sessions older than the most recent `max_completed` runs."""
    with _SESSIONS_LOCK:
        completed_ids = [sid for sid, state in SESSIONS.items() if state.get("done", False)]
        excess = len(completed_ids) - max_completed
        if excess > 0:
            for sid in completed_ids[:excess]:
                SESSIONS.pop(sid, None)


def _list_workspace_files() -> List[str]:
    ws = tools.WORKSPACE_DIR
    ws.mkdir(parents=True, exist_ok=True)
    files: List[str] = []
    for p in sorted(ws.rglob("*")):
        if (
            p.is_file()
            and ".git" not in p.parts
            and "__pycache__" not in p.parts
            and not any(tools._is_env_name(part) for part in p.relative_to(ws).parts)
        ):
            files.append(p.relative_to(ws).as_posix())
    return files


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
    expected_password = _get_app_password()
    auth_required = bool(expected_password)
    if auth_required:
        authenticated, _ = _check_request_auth(
            request.headers.get("authorization"),
            request.cookies.get(AUTH_COOKIE_NAME),
            expected_password,
            secret_key=_AUTH_COOKIE_SECRET,
        )
        if not authenticated:
            return {"status": "ok", "auth_required": True}
    return {
        "status": "ok",
        "auth_required": auth_required,
        "api_key_configured": bool(os.getenv("GEMINI_API_KEY", "").strip()),
        "git_available": bool(shutil.which("git")),
        "stages": [{"key": k, "title": t} for k, t in STAGE_ORDER],
    }


@app.get("/api/workspace")
def get_workspace() -> Dict[str, Any]:
    return {"files": _list_workspace_files()}


@app.get("/api/file")
def get_file(path: str) -> Dict[str, Any]:
    try:
        safe = tools._safe_path(path)
        if not safe.exists() or not safe.is_file():
            raise HTTPException(status_code=404, detail="File not found")
        return {"path": path, "content": safe.read_text(encoding="utf-8", errors="replace")}
    except ValueError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc


@app.get("/api/diff")
def get_diff() -> Dict[str, Any]:
    try:
        res = tools._git("diff", "HEAD~1", "HEAD")
        diff_text = res.stdout.strip() if res.returncode == 0 else ""
        return {"diff": diff_text or "No checkpoint diff available yet."}
    except Exception as exc:
        return {"diff": f"Diff unavailable: {exc}"}


def _clear_workspace_sync() -> None:
    """Synchronously remove all contents inside WORKSPACE_DIR and recreate it."""
    ws = tools.WORKSPACE_DIR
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
    _require_factory_idle()
    msg = tools.undo_last_checkpoint()
    return {"message": msg, "files": _list_workspace_files()}


@app.post("/api/reset")
async def reset_workspace() -> Dict[str, Any]:
    _require_factory_idle()
    await asyncio.to_thread(_clear_workspace_sync)
    return {"message": "Workspace reset cleanly.", "files": []}


@app.post("/api/workspace/save")
def save_workspace_file(req: WorkspaceSaveRequest) -> Dict[str, Any]:
    """Save a workspace file safely with extension allowlist, .factory/.git/.env* protection, and checkpointing."""
    _require_factory_idle()
    raw_path = req.path.strip()
    if not raw_path or raw_path.endswith(("/", "\\")):
        raise HTTPException(status_code=403, detail="Invalid file path.")

    try:
        safe = tools._safe_path(raw_path)
    except ValueError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc

    rel_path = safe.relative_to(tools.WORKSPACE_DIR.resolve()).as_posix()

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
    prompt_text = req.prompt.strip()
    if not prompt_text:
        raise HTTPException(status_code=400, detail="Project prompt cannot be empty.")
    if len(prompt_text) > MAX_PROMPT_CHARS:
        raise HTTPException(
            status_code=400,
            detail=f"Project prompt exceeds {MAX_PROMPT_CHARS} character limit.",
        )
    if not os.getenv("GEMINI_API_KEY", "").strip():
        raise HTTPException(status_code=400, detail="GEMINI_API_KEY is missing in .env")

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
    }

    def push_event(payload: Dict[str, Any]) -> None:
        session_state["last_activity"] = time.monotonic()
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

    with _SESSIONS_LOCK:
        expired = _expire_stale_sessions_locked()
        busy = any(not s.get("done", False) for s in SESSIONS.values()) or _FIX_LOCK.locked()
        if not busy:
            SESSIONS[session_id] = session_state
    if expired:
        _notify_expired_sessions(expired)
    if busy:
        raise HTTPException(
            status_code=409,
            detail="A factory pipeline or quick-fix session is currently active.",
        )

    if not req.iterate:
        try:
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
                    "pending_gate": state.get("pending_gate"),
                    "last_event_index": state.get("next_index", 0) - 1,
                }
                break
    if expired:
        _notify_expired_sessions(expired)
    return active_payload or {"active": False, "session_id": None}


@app.post("/api/factory/force-reset")
def force_reset_factory() -> Dict[str, Any]:
    """Forcibly terminate any active or hung factory pipeline sessions to clear HTTP 409 locks."""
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
    "ApprovalDecision",
    "COMMAND_APPROVAL_TIMEOUT_SEC",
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
    "StartFactoryRequest",
    "TERMINAL_TIMEOUT_SEC",
    "WorkspaceFixRequest",
    "WorkspaceSaveRequest",
    "_AUTH_COOKIE_SECRET",
    "_FIX_LOCK",
    "_SESSIONS_LOCK",
    "_check_request_auth",
    "_clear_workspace_sync",
    "_expire_stale_sessions_locked",
    "_find_blocked_command_pattern",
    "_get_app_password",
    "_is_allowed_host",
    "_is_allowed_origin",
    "_is_factory_busy",
    "_is_hosted_deployment",
    "_is_hosted_misconfigured",
    "_is_https_request",
    "_list_workspace_files",
    "_notify_expired_sessions",
    "_parse_host_header",
    "_prune_completed_sessions",
    "_require_factory_idle",
    "_sign_auth_cookie",
    "_verify_auth_cookie",
    "_verify_basic_auth",
    "app",
    "approve_command",
    "export_workspace_branch",
    "fix_workspace",
    "force_reset_factory",
    "get_active_factory",
    "get_diff",
    "get_file",
    "get_workspace",
    "health",
    "index",
    "logger",
    "reset_workspace",
    "save_workspace_file",
    "start_factory",
    "stop_factory",
    "stream_factory",
    "terminal_websocket",
    "undo_checkpoint",
    "workspace_preview",
]
