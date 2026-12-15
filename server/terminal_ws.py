"""Interactive WebSocket terminal handler scoped to WORKSPACE_DIR."""

from __future__ import annotations

import asyncio
import codecs
import json
import logging
import os
import re
import secrets
import subprocess
import threading
import time
from typing import Any, Callable, Dict, Optional

from fastapi import WebSocket, WebSocketDisconnect

from server.security import (
    AUTH_COOKIE_NAME,
    DEMO_TERMINAL_DISABLED_MSG,
    _check_request_auth,
    _get_app_password,
    _is_allowed_host,
    _is_allowed_origin,
    _is_demo_mode,
    _is_hosted_misconfigured,
)
import tools


def _find_blocked_command_pattern(cmd: str) -> Optional[str]:
    """Return the first matching COMMAND_DENYLIST pattern, or None if allowed."""
    for blocked in tools.COMMAND_DENYLIST:
        if re.search(blocked, cmd, flags=re.IGNORECASE):
            return blocked
    return None


async def handle_terminal_websocket(
    websocket: WebSocket,
    *,
    is_factory_busy: Callable[[], bool],
    session_token: str,
    default_timeout_sec: int = 60,
    cookie_secret: Optional[bytes] = None,
    log: Optional[logging.Logger] = None,
) -> None:
    """Interactive WebSocket terminal scoped to WORKSPACE_DIR with scrubbed env and timeout."""
    active_logger = log or logging.getLogger("juno.web_server")
    if _is_demo_mode():
        await websocket.close(code=1008, reason=DEMO_TERMINAL_DISABLED_MSG)
        return
    host = websocket.headers.get("host")
    origin = websocket.headers.get("origin")
    if not _is_allowed_host(host) or not _is_allowed_origin(origin, host):
        await websocket.close(code=1008)
        return
    if _is_hosted_misconfigured():
        await websocket.close(code=1008)
        return
    expected_password = _get_app_password()
    if expected_password:
        authenticated, _ = _check_request_auth(
            websocket.headers.get("authorization"),
            websocket.cookies.get(AUTH_COOKIE_NAME),
            expected_password,
            secret_key=cookie_secret,
        )
        if not authenticated:
            await websocket.close(code=1008)
            return
    token = (websocket.query_params.get("token") or "").strip()
    if not token or not secrets.compare_digest(token, session_token):
        await websocket.close(code=1008)
        return

    await websocket.accept()
    loop = asyncio.get_running_loop()
    out_queue: asyncio.Queue[Optional[Dict[str, Any]]] = asyncio.Queue()

    state: Dict[str, Any] = {
        "proc": None,
        "started_at": 0.0,
        "last_activity": 0.0,
        "timed_out": False,
    }

    def enqueue(payload: Optional[Dict[str, Any]]) -> None:
        try:
            loop.call_soon_threadsafe(out_queue.put_nowait, payload)
        except RuntimeError:
            pass

    async def sender_loop() -> None:
        try:
            while True:
                item = await out_queue.get()
                if item is None:
                    break
                await websocket.send_json(item)
        except (WebSocketDisconnect, RuntimeError):
            pass

    async def timeout_watcher() -> None:
        try:
            while True:
                await asyncio.sleep(0.5)
                proc = state["proc"]
                timeout_sec = tools.get_command_timeout(default_timeout_sec)
                if proc is not None and proc.poll() is None and not state["timed_out"]:
                    now = time.monotonic()
                    if (now - state["started_at"] >= timeout_sec) or (
                        now - state["last_activity"] >= timeout_sec
                    ):
                        state["timed_out"] = True
                        await out_queue.put({
                            "type": "output",
                            "data": f"\n[Process timed out after {timeout_sec}s]\n",
                        })
                        await asyncio.to_thread(tools._kill_process_tree, proc)
        except asyncio.CancelledError:
            pass

    def read_stdout(proc: subprocess.Popen) -> None:
        decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        fd = proc.stdout.fileno() if proc.stdout else None
        try:
            if fd is not None:
                while True:
                    chunk = os.read(fd, 4096)
                    if not chunk:
                        break
                    text = decoder.decode(chunk, final=False)
                    if text:
                        state["last_activity"] = time.monotonic()
                        enqueue({"type": "output", "data": text})
                tail = decoder.decode(b"", final=True)
                if tail:
                    enqueue({"type": "output", "data": tail})
        except OSError:
            pass
        finally:
            if proc.stdout:
                try:
                    proc.stdout.close()
                except OSError:
                    pass
            if proc.stdin:
                try:
                    proc.stdin.close()
                except OSError:
                    pass
            code = proc.wait()
            if state["timed_out"]:
                code = -1
            if state["proc"] is proc:
                state["proc"] = None
            enqueue({"type": "exit", "code": code})

    sender_task = asyncio.create_task(sender_loop())
    watcher_task = asyncio.create_task(timeout_watcher())

    try:
        while True:
            try:
                raw = await websocket.receive_text()
            except WebSocketDisconnect:
                break

            try:
                msg = json.loads(raw)
            except json.JSONDecodeError:
                await out_queue.put({"type": "output", "data": "Error: Invalid JSON frame.\n"})
                continue

            if not isinstance(msg, dict):
                await out_queue.put({"type": "output", "data": "Error: JSON frame must be an object.\n"})
                continue

            msg_type = msg.get("type")
            if msg_type == "start":
                if is_factory_busy():
                    await out_queue.put({
                        "type": "output",
                        "data": "Error: Cannot start terminal command while a factory pipeline or quick-fix is active.\n",
                    })
                    await out_queue.put({"type": "exit", "code": -1})
                    continue

                active = state["proc"]
                if active is not None and active.poll() is None:
                    await out_queue.put({
                        "type": "output",
                        "data": "Error: A process is already running on this connection.\n",
                    })
                    continue

                cmd = str(msg.get("command", "")).strip()
                if not cmd:
                    await out_queue.put({"type": "output", "data": "Error: Command cannot be empty.\n"})
                    await out_queue.put({"type": "exit", "code": -1})
                    continue

                blocked = _find_blocked_command_pattern(cmd)
                if blocked:
                    await out_queue.put({
                        "type": "output",
                        "data": f"Security Error: Command blocked by denylist policy (matched `{blocked}`).\n",
                    })
                    await out_queue.put({"type": "exit", "code": -1})
                    continue

                ws_dir = tools.get_workspace_dir()
                ws_dir.mkdir(parents=True, exist_ok=True)
                safe_env = tools._make_safe_env()
                for sensitive_key in tools._SENSITIVE_ENV_EXACT:
                    safe_env.pop(sensitive_key, None)
                safe_env["PYTHONUNBUFFERED"] = "1"

                term_target: Any = cmd
                term_shell = True
                if tools.is_docker_sandbox_enabled():
                    docker_args, fallback_msg = tools.build_docker_command(cmd, interactive=True)
                    if docker_args:
                        term_target = docker_args
                        term_shell = False
                    elif fallback_msg:
                        active_logger.warning(fallback_msg)
                        await out_queue.put({"type": "output", "data": f"{fallback_msg}\n"})

                popen_kwargs: Dict[str, Any] = {
                    "shell": term_shell,
                    "cwd": str(ws_dir),
                    "stdin": subprocess.PIPE,
                    "stdout": subprocess.PIPE,
                    "stderr": subprocess.STDOUT,
                    "bufsize": 0,
                    "env": safe_env,
                }
                if os.name == "nt":
                    popen_kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
                else:
                    popen_kwargs["start_new_session"] = True

                try:
                    proc = subprocess.Popen(term_target, **popen_kwargs)
                except Exception as exc:
                    await out_queue.put({"type": "output", "data": f"Error starting command: {exc}\n"})
                    await out_queue.put({"type": "exit", "code": -1})
                    continue

                now = time.monotonic()
                state["proc"] = proc
                state["started_at"] = now
                state["last_activity"] = now
                state["timed_out"] = False
                threading.Thread(target=read_stdout, args=(proc,), daemon=True).start()

            elif msg_type == "stdin":
                proc = state["proc"]
                data = str(msg.get("data", ""))
                if proc is not None and proc.poll() is None and proc.stdin is not None:
                    try:
                        proc.stdin.write(data.encode("utf-8"))
                        proc.stdin.flush()
                        state["last_activity"] = time.monotonic()
                    except (BrokenPipeError, OSError, ValueError):
                        pass

            elif msg_type == "stop":
                proc = state["proc"]
                if proc is not None and proc.poll() is None:
                    await asyncio.to_thread(tools._kill_process_tree, proc)

    finally:
        watcher_task.cancel()
        proc = state["proc"]
        if proc is not None and proc.poll() is None:
            tools._kill_process_tree(proc)
        enqueue(None)
        sender_task.cancel()
        await asyncio.gather(watcher_task, sender_task, return_exceptions=True)
