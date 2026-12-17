"""Pydantic request schemas, HTTP Basic Auth / signed cookie helpers, and CORS/Host/Origin guards."""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import os
import secrets
import time
from typing import Callable, Literal, Optional
from urllib.parse import urlparse

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.trustedhost import TrustedHostMiddleware
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel

ALLOWED_LOCAL_HOSTNAMES = {"127.0.0.1", "localhost", "::1"}
RENDER_HOST = os.getenv("RENDER_EXTERNAL_HOSTNAME", "").strip().lower()
ALLOWED_HOST_NAMES = {"127.0.0.1", "localhost", "[::1]", "testserver"}
if RENDER_HOST:
    ALLOWED_HOST_NAMES.add(RENDER_HOST)

APP_PASSWORD_MIN_LEN = 12
AUTH_COOKIE_NAME = "juno_auth"
AUTH_COOKIE_MAX_AGE_SEC = 12 * 3600
AUTH_REALM = "Juno AI Workbench"
HOSTED_MISCONFIG_MSG = "Server misconfigured: JUNO_APP_PASSWORD must be set for public/hosted deployments"
DEMO_READONLY_MSG = "Demo mode is read-only"
DEMO_TERMINAL_DISABLED_MSG = "Terminal disabled in demo mode"
_AUTH_COOKIE_SECRET = secrets.token_bytes(32)
PREVIEW_CSP = (
    "sandbox allow-scripts; default-src 'none'; "
    "script-src 'unsafe-inline'; style-src 'unsafe-inline'; "
    "img-src data:; connect-src 'none'"
)


class FactoryRunRequest(BaseModel):
    prompt: str
    auto_approve_tests: bool = False
    iterate: bool = False
    pause_after_spec: bool = False  # Plan-only pause before execution (or Stage 2 pause in pipeline mode)
    execution_mode: Literal["agentic", "pipeline"] = "agentic"
    mode: Literal["auto", "plan_only", "execute"] = "auto"
    max_steps: int = 24
    use_planner: Optional[bool] = None


StartFactoryRequest = FactoryRunRequest


class ApprovalDecision(BaseModel):
    approved: bool


class WorkspaceSaveRequest(BaseModel):
    path: str
    content: str


class WorkspaceFixRequest(BaseModel):
    error_output: str
    target_file: str = ""


class WorkspaceSelectRequest(BaseModel):
    path: str
    create_if_missing: bool = False


class WorkspaceMkdirRequest(BaseModel):
    parent: str = ""
    name: str


class WorkspacePickNativeRequest(BaseModel):
    initial_dir: str = ""


class AgenticRunRequest(BaseModel):
    prompt: str
    mode: Literal["auto", "plan_only", "execute"] = "auto"
    max_steps: int = 24
    use_planner: Optional[bool] = None


class AgenticApprovePlanRequest(BaseModel):
    resume: bool = True
    prompt: str = ""
    max_steps: int = 24


class WorkspaceRewindRequest(BaseModel):
    commit_hash: str = ""
    task_id: str = ""


class SlashCommandRequest(BaseModel):
    command: str
    max_steps: int = 24


class ExportBranchRequest(BaseModel):
    branch_name: str
    commit_message: str = ""
    push: bool = False
    create_pr: bool = False
    pr_title: str = ""
    base_branch: str = "main"
    force: bool = False


def _get_app_password() -> str:
    """Return configured JUNO_APP_PASSWORD (stripped), or empty string if unset."""
    return os.getenv("JUNO_APP_PASSWORD", "").strip()


def _is_demo_mode() -> bool:
    """Return True when safe read-only public demo mode (JUNO_DEMO_MODE=1) is enabled."""
    return os.getenv("JUNO_DEMO_MODE", "").strip().lower() in {"1", "true", "yes"}


def _is_hosted_deployment() -> bool:
    """Return True when running in a hosted/non-local environment."""
    render_val = os.getenv("RENDER", "").strip().lower()
    if render_val in {"1", "true", "yes"}:
        return True
    if os.getenv("RENDER_EXTERNAL_HOSTNAME", "").strip():
        return True
    return bool(os.getenv("PORT", "").strip())


def _is_hosted_misconfigured() -> bool:
    """Return True when hosted mode lacks a >=12-char JUNO_APP_PASSWORD and is not in demo mode."""
    if _is_demo_mode():
        return False
    if not _is_hosted_deployment():
        return False
    return len(_get_app_password()) < APP_PASSWORD_MIN_LEN


def _verify_basic_auth(auth_header: Optional[str], expected_password: str) -> bool:
    """Verify HTTP Basic Auth header against `expected_password` using constant-time comparison."""
    if not auth_header or not expected_password:
        return False
    parts = auth_header.strip().split(" ", 1)
    if len(parts) != 2 or parts[0].lower() != "basic":
        return False
    token_b64 = parts[1].strip()
    if not token_b64:
        return False
    try:
        decoded = base64.b64decode(token_b64, validate=True).decode("utf-8")
    except (binascii.Error, UnicodeDecodeError, ValueError):
        return False
    if ":" not in decoded:
        return False
    _username, password = decoded.split(":", 1)
    return hmac.compare_digest(password.encode("utf-8"), expected_password.encode("utf-8"))


def _sign_auth_cookie(
    expected_password: str,
    now: Optional[int] = None,
    secret_key: Optional[bytes] = None,
) -> str:
    """Create an HMAC-SHA256 signed `juno_auth` cookie value bound to the current password."""
    issued_at = str(int(time.time()) if now is None else int(now))
    nonce = secrets.token_urlsafe(16)
    msg = f"{issued_at}:{nonce}:{expected_password}".encode("utf-8")
    key = _AUTH_COOKIE_SECRET if secret_key is None else secret_key
    sig = hmac.new(key, msg, hashlib.sha256).hexdigest()
    return f"{issued_at}.{nonce}.{sig}"


def _verify_auth_cookie(
    cookie_val: Optional[str],
    expected_password: str,
    now: Optional[int] = None,
    secret_key: Optional[bytes] = None,
) -> bool:
    """Verify a signed `juno_auth` cookie against `_AUTH_COOKIE_SECRET`, TTL, and password."""
    if not cookie_val or not expected_password:
        return False
    parts = cookie_val.strip().split(".")
    if len(parts) != 3:
        return False
    issued_at_str, nonce, provided_sig = parts
    if not issued_at_str.isdigit() or not nonce or not provided_sig:
        return False
    issued_at = int(issued_at_str)
    current = int(time.time()) if now is None else int(now)
    if issued_at - current > 60 or (current - issued_at) > AUTH_COOKIE_MAX_AGE_SEC:
        return False
    msg = f"{issued_at_str}:{nonce}:{expected_password}".encode("utf-8")
    key = _AUTH_COOKIE_SECRET if secret_key is None else secret_key
    expected_sig = hmac.new(key, msg, hashlib.sha256).hexdigest()
    return hmac.compare_digest(provided_sig, expected_sig)


def _is_https_request(request: Request) -> bool:
    """Return True if the incoming HTTP request arrived over HTTPS (directly or via proxy)."""
    if request.url.scheme == "https":
        return True
    forwarded_proto = (request.headers.get("x-forwarded-proto") or "").split(",")[0].strip().lower()
    return forwarded_proto == "https"


def _check_request_auth(
    auth_header: Optional[str],
    cookie_val: Optional[str],
    expected_password: str,
    secret_key: Optional[bytes] = None,
) -> tuple[bool, bool]:
    """Return `(authenticated, used_basic_auth)` for the given credentials."""
    if not expected_password:
        return True, False
    if auth_header is not None:
        if _verify_basic_auth(auth_header, expected_password):
            return True, True
        return False, False
    if _verify_auth_cookie(cookie_val, expected_password, secret_key=secret_key):
        return True, False
    return False, False


def _parse_host_header(host_header: Optional[str]) -> Optional[tuple[str, Optional[int]]]:
    """Parse an HTTP Host header into (normalized_hostname, port) or None if invalid."""
    raw = (host_header or "").strip()
    if not raw:
        return None
    try:
        parsed = urlparse(f"http://{raw}")
    except ValueError:
        return None
    if (
        not parsed.hostname
        or parsed.path
        or parsed.params
        or parsed.query
        or parsed.fragment
        or parsed.username is not None
        or parsed.password is not None
    ):
        return None
    try:
        port = parsed.port
    except ValueError:
        return None
    return parsed.hostname.lower(), port


def _is_allowed_host(host_header: Optional[str]) -> bool:
    """Return True if the Host header targets localhost/loopback, Starlette testserver, or Render."""
    parsed = _parse_host_header(host_header)
    if parsed is None:
        return False
    hostname, _ = parsed
    if hostname in ALLOWED_LOCAL_HOSTNAMES or hostname == "testserver":
        return True
    return bool(RENDER_HOST and hostname == RENDER_HOST)


def _is_allowed_origin(origin: Optional[str], host_header: Optional[str]) -> bool:
    """Accept localhost/loopback HTTP origins or matching Render HTTPS origin."""
    if origin is None:
        return True
    raw_origin = origin.strip()
    if not raw_origin:
        return False
    try:
        parsed_origin = urlparse(raw_origin)
        origin_port = parsed_origin.port
    except ValueError:
        return False
    if (
        not parsed_origin.hostname
        or parsed_origin.path not in ("", "/")
        or parsed_origin.params
        or parsed_origin.query
        or parsed_origin.fragment
        or parsed_origin.username is not None
        or parsed_origin.password is not None
    ):
        return False

    origin_scheme = parsed_origin.scheme.lower()
    origin_host = parsed_origin.hostname.lower()

    parsed_host = _parse_host_header(host_header)
    if parsed_host is None:
        return False
    req_hostname, req_port = parsed_host

    if RENDER_HOST and req_hostname == RENDER_HOST:
        return origin_scheme == "https" and origin_host == RENDER_HOST and origin_port in (None, 443)

    if origin_scheme != "http" or origin_host not in ALLOWED_LOCAL_HOSTNAMES:
        return False

    if req_hostname == "testserver":
        return origin_host in {"127.0.0.1", "localhost"} and (origin_port or 80) == 8000

    return origin_host == req_hostname and (origin_port or 80) == (req_port or 80)


def register_security_middlewares(
    app: FastAPI,
    *,
    get_session_token: Callable[[], str],
    get_cookie_secret: Optional[Callable[[], bytes]] = None,
) -> None:
    """Register CORS, TrustedHost, CSRF/Origin, Basic Auth + cookie, and baseline security header middlewares."""
    cors_origins = [f"https://{RENDER_HOST}"] if RENDER_HOST else []

    app.add_middleware(
        CORSMiddleware,
        allow_origins=cors_origins,
        allow_origin_regex=r"^http://(127\.0\.0\.1|localhost|\[::1\])(:\d+)?$",
        allow_credentials=False,
        allow_methods=["GET", "POST"],
        allow_headers=["Content-Type", "X-Juno-Token"],
    )

    app.add_middleware(
        TrustedHostMiddleware,
        allowed_hosts=list(ALLOWED_HOST_NAMES),
    )

    @app.middleware("http")
    async def origin_and_host_guard(request: Request, call_next):
        """Reject cross-origin CSRF attempts, invalid Host headers, and missing session tokens on /api/*."""
        if request.url.path.startswith("/api/"):
            host = request.headers.get("host")
            if not _is_allowed_host(host):
                return JSONResponse({"detail": "Forbidden: Invalid Host header."}, status_code=403)
            origin = request.headers.get("origin")
            if not _is_allowed_origin(origin, host):
                return JSONResponse({"detail": "Forbidden: Cross-origin request blocked."}, status_code=403)
            if request.method in {"POST", "PUT", "PATCH", "DELETE"}:
                if _is_demo_mode():
                    return JSONResponse({"detail": DEMO_READONLY_MSG}, status_code=403)
                provided = (request.headers.get("x-juno-token") or "").strip()
                expected_token = get_session_token()
                if not provided or not secrets.compare_digest(provided, expected_token):
                    return JSONResponse(
                        {"detail": "Forbidden: Missing or invalid session token."},
                        status_code=403,
                    )
        return await call_next(request)

    @app.middleware("http")
    async def app_auth_middleware(request: Request, call_next):
        """Enforce hosted startup guard, demo read-only rules, and Basic Auth + cookie."""
        if _is_hosted_misconfigured():
            if request.url.path.startswith("/api/"):
                return JSONResponse(
                    {"detail": HOSTED_MISCONFIG_MSG},
                    status_code=503,
                    headers={"Cache-Control": "no-store"},
                )
            return Response(
                HOSTED_MISCONFIG_MSG,
                status_code=503,
                media_type="text/plain",
                headers={"Cache-Control": "no-store"},
            )

        if _is_demo_mode():
            path = request.url.path
            if request.method in {"POST", "PUT", "PATCH", "DELETE"}:
                if path.startswith("/api/"):
                    return await call_next(request)
                return JSONResponse({"detail": DEMO_READONLY_MSG}, status_code=403)
            if request.method in {"GET", "HEAD"} and (
                path == "/"
                or path.startswith("/static/")
                or path == "/api/health"
                or path == "/api/demo/replay"
                or path == "/api/workspace"
                or path.startswith("/api/workspace/")
                or path == "/api/knowledge-graph"
                or path == "/api/agentic/state"
                or path == "/api/file"
                or path == "/api/diff"
                or path == "/api/factory/active"
                or path.startswith("/workspace-preview/")
            ):
                return await call_next(request)

        expected_password = _get_app_password()
        if not expected_password:
            return await call_next(request)

        if request.url.path == "/api/health":
            return await call_next(request)

        cookie_secret = get_cookie_secret() if get_cookie_secret is not None else _AUTH_COOKIE_SECRET
        authenticated, used_basic = _check_request_auth(
            request.headers.get("authorization"),
            request.cookies.get(AUTH_COOKIE_NAME),
            expected_password,
            secret_key=cookie_secret,
        )
        if not authenticated:
            headers = {
                "WWW-Authenticate": f'Basic realm="{AUTH_REALM}"',
                "Cache-Control": "no-store",
            }
            if request.url.path.startswith("/api/"):
                return JSONResponse(
                    {"detail": "Authentication required."},
                    status_code=401,
                    headers=headers,
                )
            return Response(
                "Authentication required.",
                status_code=401,
                media_type="text/plain",
                headers=headers,
            )

        response = await call_next(request)
        if used_basic:
            response.set_cookie(
                key=AUTH_COOKIE_NAME,
                value=_sign_auth_cookie(expected_password, secret_key=cookie_secret),
                max_age=AUTH_COOKIE_MAX_AGE_SEC,
                path="/",
                httponly=True,
                samesite="strict",
                secure=_is_https_request(request),
            )
        return response

    @app.middleware("http")
    async def security_headers_middleware(request: Request, call_next):
        """Apply baseline security headers to main HTML and static asset responses."""
        response = await call_next(request)
        if request.url.path == "/" or request.url.path.startswith("/static/"):
            response.headers.setdefault("X-Content-Type-Options", "nosniff")
            response.headers.setdefault("X-Frame-Options", "DENY")
            response.headers.setdefault("Referrer-Policy", "no-referrer")
        return response
