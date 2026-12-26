"""Workspace sandbox, environment scrubbing, ACLs, file tools, and command execution."""

from __future__ import annotations

import difflib
import json
import logging
import os
from pathlib import Path
import re
import shutil
import signal
import stat
import subprocess
import sys
import threading
import time
from typing import Any

from dotenv import load_dotenv
from rich.console import Console
from rich.panel import Panel

# Pattern matching environment variable names that must never be exposed to child processes.
_SENSITIVE_ENV_RE = re.compile(
    r"(GEMINI_API_KEY|GOOGLE_API_KEY|GITHUB_TOKEN|GH_TOKEN|JUNO_APP_PASSWORD|.*_KEY$|.*_SECRET$|.*_TOKEN$|.*_PASSWORD$)",
    re.IGNORECASE,
)

# Explicit sensitive environment variable names stripped from child processes.
_SENSITIVE_ENV_EXACT = frozenset({
    "GEMINI_API_KEY",
    "GOOGLE_API_KEY",
    "GITHUB_TOKEN",
    "GH_TOKEN",
    "JUNO_APP_PASSWORD",
})

# Strict cross-platform allowlist of environment variables exposed to child processes.
# Note: HOME and USERPROFILE are intentionally excluded so child processes cannot
# expand ~ to read ~/.juno/.env or user home secrets.
_SAFE_ENV_ALLOWLIST = frozenset({
    "PATH",
    "SYSTEMROOT",
    "COMSPEC",
    "PATHEXT",
    "WINDIR",
    "TEMP",
    "TMP",
    "LANG",
    "LC_ALL",
    "PYTHONPATH",
    "PYTHONIOENCODING",
    "PYTHONUTF8",
    "VIRTUAL_ENV",
})

BASE_DIR = Path(__file__).resolve().parent.parent
DEFAULT_WORKSPACE_DIR = (BASE_DIR / "workspace").resolve()
WORKSPACE_DIR = DEFAULT_WORKSPACE_DIR
WORKSPACE_DIR.mkdir(parents=True, exist_ok=True)
RECENT_WORKSPACES_FILE = (BASE_DIR / ".factory" / "recent_workspaces.json").resolve()
_WORKSPACE_LOCK = threading.RLock()


def _tools_attr(name: str, default: Any) -> Any:
    """Resolve `name` from the `tools` facade if loaded so test monkeypatches propagate."""
    tools_mod = sys.modules.get("tools")
    if tools_mod is not None and hasattr(tools_mod, name):
        return getattr(tools_mod, name)
    return default


def get_workspace_dir() -> Path:
    """Return the active workspace directory, honoring `tools.WORKSPACE_DIR` overrides."""
    with _WORKSPACE_LOCK:
        return Path(_tools_attr("WORKSPACE_DIR", WORKSPACE_DIR))


def get_recent_workspaces_file() -> Path:
    """Return the path to `.factory/recent_workspaces.json`, honoring `tools` overrides."""
    return Path(_tools_attr("RECENT_WORKSPACES_FILE", RECENT_WORKSPACES_FILE))


def load_recent_workspaces(limit: int = 12) -> list[str]:
    """Load persisted recent workspace directory paths from `.factory/recent_workspaces.json`."""
    recent_file = get_recent_workspaces_file()
    with _WORKSPACE_LOCK:
        if not recent_file.is_file():
            return []
        try:
            raw = json.loads(recent_file.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return []
    entries = raw.get("recent", []) if isinstance(raw, dict) else raw
    if not isinstance(entries, list):
        return []
    seen: set[str] = set()
    cleaned: list[str] = []
    for item in entries:
        if not isinstance(item, str) or not item.strip():
            continue
        norm = os.path.normcase(item.strip())
        if norm in seen:
            continue
        seen.add(norm)
        cleaned.append(item.strip())
        if len(cleaned) >= max(1, int(limit)):
            break
    return cleaned


def save_recent_workspaces(paths: list[str], limit: int = 12) -> list[str]:
    """Persist recent workspace directory paths to `.factory/recent_workspaces.json`."""
    recent_file = get_recent_workspaces_file()
    seen: set[str] = set()
    cleaned: list[str] = []
    for item in paths:
        if not isinstance(item, str) or not item.strip():
            continue
        val = str(Path(item.strip()).expanduser().resolve())
        norm = os.path.normcase(val)
        if norm in seen:
            continue
        seen.add(norm)
        cleaned.append(val)
        if len(cleaned) >= max(1, int(limit)):
            break
    with _WORKSPACE_LOCK:
        recent_file.parent.mkdir(parents=True, exist_ok=True)
        recent_file.write_text(json.dumps(cleaned, indent=2) + "\n", encoding="utf-8")
    return cleaned


def record_recent_workspace(workspace_path: str | Path, limit: int = 12) -> list[str]:
    """Move `workspace_path` to the front of `.factory/recent_workspaces.json`."""
    resolved = str(Path(workspace_path).expanduser().resolve())
    existing = load_recent_workspaces(limit=limit)
    return save_recent_workspaces([resolved, *existing], limit=limit)


def set_workspace_dir(
    new_path: str | Path,
    *,
    create_if_missing: bool = False,
    persist_recent: bool = True,
) -> Path:
    """Validate and switch the active workspace directory across sandbox, tools, and tooling."""
    global WORKSPACE_DIR

    raw_str = str(new_path).strip()
    if not raw_str:
        raise ValueError("Workspace path cannot be empty.")

    target = Path(raw_str).expanduser().resolve()
    if _is_env_name(target.name) or target.name.rstrip(". ").casefold() == ".git":
        raise ValueError(f"Access denied: Cannot select '{target.name}' as a workspace directory.")

    if target.exists():
        if not target.is_dir():
            raise ValueError(f"Selected path is not a directory: '{target}'.")
    else:
        if not create_if_missing:
            raise FileNotFoundError(f"Directory does not exist: '{target}'.")
        target.mkdir(parents=True, exist_ok=True)

    with _WORKSPACE_LOCK:
        WORKSPACE_DIR = target
        tools_mod = sys.modules.get("tools")
        if tools_mod is not None:
            tools_mod.WORKSPACE_DIR = target
        tooling_mod = sys.modules.get("tooling")
        if tooling_mod is not None:
            tooling_mod.WORKSPACE_DIR = target
        if persist_recent:
            record_recent_workspace(target)
    return target


def _make_safe_env() -> dict[str, str]:
    """Return a minimal allowlisted environment with the active Python interpreter on PATH."""
    safe: dict[str, str] = {}
    for k, v in os.environ.items():
        upper_k = k.upper()
        if (
            upper_k in _SAFE_ENV_ALLOWLIST
            and upper_k not in _SENSITIVE_ENV_EXACT
            and not _SENSITIVE_ENV_RE.match(k)
        ):
            safe[upper_k] = v

    for sensitive_key in _SENSITIVE_ENV_EXACT:
        safe.pop(sensitive_key, None)

    py_dir = os.path.dirname(sys.executable)
    if py_dir:
        existing_path = safe.get("PATH", "")
        parts = [p for p in existing_path.split(os.pathsep) if p] if existing_path else []
        norm_py_dir = os.path.normcase(py_dir)
        filtered = [p for p in parts if os.path.normcase(p) != norm_py_dir]
        safe["PATH"] = os.pathsep.join([py_dir, *filtered]) if filtered else py_dir
    # Never reuse/write stale .pyc files: agents often rewrite a file with the same size within one second,
    # and Python (mtime + size check) would then run the OLD cached bytecode.
    safe["PYTHONDONTWRITEBYTECODE"] = "1"
    return safe


def resolve_env_file() -> Path:
    """Resolve .env path: JUNO_ENV_FILE -> ~/.juno/.env -> repo .env."""
    override = os.getenv("JUNO_ENV_FILE", "").strip()
    if override:
        return Path(override).expanduser().resolve()
    try:
        home_env = Path.home() / ".juno" / ".env"
    except RuntimeError:
        home_env = None
    if home_env is not None and home_env.is_file():
        return home_env.resolve()
    return (BASE_DIR / ".env").resolve()


def _strip_env_quotes(value: str) -> str:
    """Strip surrounding whitespace and matching single/double quotes from an env value."""
    cleaned = (value or "").strip()
    if len(cleaned) >= 2 and cleaned[0] == cleaned[-1] and cleaned[0] in {"'", '"'}:
        cleaned = cleaned[1:-1].strip()
    return cleaned


def get_gemini_api_key() -> str:
    """Return sanitized GEMINI_API_KEY or GOOGLE_API_KEY fallback from os.environ."""
    for key_name in ("GEMINI_API_KEY", "GOOGLE_API_KEY"):
        val = _strip_env_quotes(os.environ.get(key_name, ""))
        if val:
            return val
    return ""


def load_app_env() -> Path:
    """Load environment variables from the resolved .env file without clobbering platform env vars."""
    pre_gemini = _strip_env_quotes(os.environ.get("GEMINI_API_KEY", ""))
    pre_google = _strip_env_quotes(os.environ.get("GOOGLE_API_KEY", ""))

    env_path = resolve_env_file()
    if env_path.is_file():
        if not pre_gemini and "GEMINI_API_KEY" in os.environ:
            os.environ.pop("GEMINI_API_KEY", None)
        if not pre_google and "GOOGLE_API_KEY" in os.environ:
            os.environ.pop("GOOGLE_API_KEY", None)
        load_dotenv(dotenv_path=env_path, override=False)

    resolved_gemini = pre_gemini or _strip_env_quotes(os.environ.get("GEMINI_API_KEY", ""))
    resolved_google = pre_google or _strip_env_quotes(os.environ.get("GOOGLE_API_KEY", ""))

    if resolved_gemini:
        os.environ["GEMINI_API_KEY"] = resolved_gemini
    elif resolved_google:
        os.environ["GEMINI_API_KEY"] = resolved_google
    if resolved_google:
        os.environ["GOOGLE_API_KEY"] = resolved_google

    return env_path


def _is_env_name(name: str) -> bool:
    """Return True if a filename/segment is .env or .env.* (case-insensitive)."""
    lower = name.rstrip(". ").lower()
    return lower == ".env" or lower.startswith(".env.")


def _is_blocked_env_path(resolved_target: Path) -> bool:
    """Return True if the resolved path points to any .env/.env.* file or configured env file."""
    if _is_env_name(resolved_target.name):
        return True
    if resolved_target == (BASE_DIR / ".env").resolve():
        return True
    if resolved_target == resolve_env_file():
        return True
    ws_root = get_workspace_dir().resolve()
    if resolved_target.is_relative_to(ws_root):
        for part in resolved_target.relative_to(ws_root).parts:
            if _is_env_name(part):
                return True
    return False


console = Console()
MAX_OUTPUT_CHARS = 8000

COMMAND_DENYLIST = [
    r"\.\.",
    r"\.env",
    r"rm\s+-rf",
    r"\bsudo\b",
    r"\bcurl\b|\bwget\b|\bInvoke-WebRequest\b",
]

# ---------------------------------------------------------------------------
# Per-role write path prefix enforcement
# ---------------------------------------------------------------------------
# Each entry is a list of *allowed* path prefix strings.  The sentinel value
# None means "allow any workspace path" (developer is handled with custom logic).
_ROLE_WRITE_PREFIXES: dict[str, list[str] | None] = {
    "Product Analyst":    [".factory/01_"],
    "System Architect":   [".factory/02_", ".factory/03_tasks"],
    "Senior Developer":   None,          # custom check: allow any EXCEPT .factory/ and existing test_* overwrites
    "QA & Debugger":      None,          # custom check: allow .factory/04_ and non-test bug fixes; block test_* writes/deletes
    "Technical Writer":   ["README.md", "docs/"],
    "Code Reviewer":      [".factory/06_review.md"],
}


def _normalize_workspace_rel_path(file_path: str) -> str:
    """Resolve `file_path` inside WORKSPACE_DIR and return normalized POSIX relative path."""
    resolved = _tools_attr("_safe_path", _safe_path)(file_path)
    ws_root = get_workspace_dir().resolve()
    rel_parts = resolved.relative_to(ws_root).parts
    norm_parts = [part.rstrip(". ") for part in rel_parts]
    if not norm_parts or any(not part for part in norm_parts):
        raise PermissionError(f"[PERMISSION DENIED] Invalid workspace path '{file_path}'.")
    return Path(*norm_parts).as_posix()


PYTEST_CONTROL_FILENAMES = frozenset({
    "conftest.py",
    "pytest.ini",
    ".pytest.ini",
    "pyproject.toml",
    "tox.ini",
    "setup.cfg",
})


def is_pytest_control_file(rel_posix: str) -> bool:
    """Return True for `conftest.py` or pytest config files at any directory depth."""
    if not rel_posix:
        return False
    cleaned = str(rel_posix).strip().replace("\\", "/").rstrip("/")
    if not cleaned:
        return False
    basename = cleaned.rsplit("/", 1)[-1].rstrip(". ").casefold()
    return basename in PYTEST_CONTROL_FILENAMES


def check_write_permission(role: str, file_path: str, operation: str = "write") -> None:
    """Raise PermissionError with a [PERMISSION DENIED] message if `role` cannot
    write/edit/delete `file_path`.

    Args:
        role:       The agent role name, e.g. "Product Analyst".
        file_path:  Workspace-relative path being written.
        operation:  "write" or "delete" (delete has stricter rules for QA).
    """
    resolved = _tools_attr("_safe_path", _safe_path)(file_path)
    norm_rel = _normalize_workspace_rel_path(file_path)
    cf_rel = norm_rel.casefold()
    cf_name = norm_rel.rsplit("/", 1)[-1].casefold()
    prefixes = _ROLE_WRITE_PREFIXES.get(role)

    # --- Senior Developer: cannot touch .factory/ files ---
    if role == "Senior Developer":
        if cf_rel == ".factory" or cf_rel.startswith(".factory/"):
            raise PermissionError(
                f"[PERMISSION DENIED] Role '{role}' cannot write to '.factory/' paths."
            )
        if is_pytest_control_file(norm_rel) and not _get_allow_existing_test_edits():
            raise PermissionError(
                f"[PERMISSION DENIED] Role '{role}' cannot create or modify protected test-control file "
                f"'{file_path}'."
            )
        if cf_name.startswith("test_") and not _get_allow_existing_test_edits():
            norm_target = get_workspace_dir().resolve() / norm_rel
            if resolved.exists() or norm_target.exists():
                raise PermissionError(
                    f"[PERMISSION DENIED] Role '{role}' cannot modify or overwrite existing "
                    f"test file '{file_path}' (only initial creation is permitted; QA owns tests afterwards)."
                )
        return  # all other workspace files are permitted

    # --- QA & Debugger: special logic ---
    if role == "QA & Debugger":
        # Never allow creating, modifying, overwriting, or deleting test_* or pytest control files
        if cf_name.startswith("test_") or is_pytest_control_file(norm_rel):
            raise PermissionError(
                f"[PERMISSION DENIED] Role '{role}' cannot modify, create, or delete test/config file "
                f"'{file_path}'. Fix the bug in the implementation source file or write "
                "'.factory/04_qa_report.md' so the Stage 4 Developer repair pass can resolve it."
            )
        # QA can write to .factory/04_* and non-test source bug-fix files
        # It must NOT create or modify .factory/01_, .factory/02_, or .factory/03_ docs
        if cf_rel == ".factory" or (
            cf_rel.startswith(".factory/") and not cf_rel.startswith(".factory/04_")
        ):
            raise PermissionError(
                f"[PERMISSION DENIED] Role '{role}' cannot modify '{file_path}'."
            )
        return

    # --- Roles with explicit prefix allowlists ---
    if prefixes is None:
        return  # no restriction
    for prefix in prefixes:
        cf_prefix = prefix.casefold()
        if prefix in ("README.md", ".factory/06_review.md"):
            if cf_rel == cf_prefix:
                return
        elif cf_rel.startswith(cf_prefix):
            return
    raise PermissionError(
        f"[PERMISSION DENIED] Role '{role}' is not allowed to write to '{file_path}'. "
        f"Allowed prefixes: {prefixes}"
    )


def check_user_write_permission(rel: str) -> None:
    """Raise PermissionError (or ValueError from _safe_path) if a human save to `rel` is denied.

    Denies only `.factory/`, `.git`, and `.env*` paths; allows all other workspace files,
    including existing `test_*.py` files.
    """
    _tools_attr("_safe_path", _safe_path)(rel)
    norm_rel = _normalize_workspace_rel_path(rel)
    cf_rel = norm_rel.casefold()
    cf_parts = cf_rel.split("/")
    if cf_rel == ".factory" or cf_rel.startswith(".factory/"):
        raise PermissionError(
            f"[PERMISSION DENIED] Cannot write to '.factory/' path '{rel}'."
        )
    if cf_rel == ".git" or cf_rel.startswith(".git/") or ".git" in cf_parts:
        raise PermissionError(
            f"[PERMISSION DENIED] Cannot write to '.git' path '{rel}'."
        )
    if any(part.startswith(".env") for part in cf_parts):
        raise PermissionError(
            f"[PERMISSION DENIED] Cannot write to '.env*' path '{rel}'."
        )


# Thread-local execution context for the active role, plan, and cancel event
_TOOL_CONTEXT = threading.local()


def _get_allow_existing_test_edits() -> bool:
    return bool(getattr(_TOOL_CONTEXT, "allow_existing_test_edits", False))


def set_allow_existing_test_edits(allowed: bool) -> None:
    """Enable or disable existing test_*.py edits for Senior Developer (iterate Stage 3 only)."""
    _TOOL_CONTEXT.allow_existing_test_edits = bool(allowed)


def _get_current_role() -> str | None:
    return getattr(_TOOL_CONTEXT, "current_role", None)


def set_current_role(role: str | None) -> None:
    """Called by base_agent before dispatching write_file / edit_file."""
    _TOOL_CONTEXT.current_role = role


def _get_current_plan() -> list[str]:
    plan = getattr(_TOOL_CONTEXT, "current_plan", None)
    if plan is None:
        plan = []
        _TOOL_CONTEXT.current_plan = plan
    return plan


def set_current_plan(tasks: list[str] | None) -> None:
    """Replace the thread-local step plan for todo_write."""
    _TOOL_CONTEXT.current_plan = list(tasks) if tasks else []


def _get_current_cancel_event() -> threading.Event | None:
    return getattr(_TOOL_CONTEXT, "cancel_event", None)


def set_current_cancel_event(cancel_event: threading.Event | None) -> None:
    """Called by base_agent before dispatching run_command."""
    _TOOL_CONTEXT.cancel_event = cancel_event


def _truncate(text: str, limit: int = MAX_OUTPUT_CHARS) -> str:
    """Truncates oversized outputs to protect the LLM context window."""
    if len(text) <= limit:
        return text
    half = limit // 2
    omitted = len(text) - limit
    return f"{text[:half]}\n\n... [{omitted} characters truncated] ...\n\n{text[-half:]}"


def _safe_path(file_path: str) -> Path:
    """Resolves a path inside WORKSPACE_DIR and blocks traversal, symlinks, .git, and .env files."""
    if not file_path or not file_path.strip():
        raise ValueError("File path cannot be empty.")

    ws_root = get_workspace_dir().resolve()
    raw_target = ws_root / file_path
    for parent in [raw_target, *raw_target.parents]:
        if parent == ws_root:
            break
        if parent.is_symlink():
            raise ValueError(f"Access denied: Symlinks are not allowed ({parent.name}).")

    resolved_target = raw_target.resolve()
    if not resolved_target.is_relative_to(ws_root):
        raise ValueError(f"Access denied: '{file_path}' escapes the workspace sandbox.")
    if resolved_target == ws_root / ".git" or (ws_root / ".git") in resolved_target.parents:
        raise ValueError("Access denied: Direct access to workspace .git metadata is blocked.")
    if _is_blocked_env_path(resolved_target):
        raise ValueError("Access denied: Direct access to .env files is blocked.")
    return resolved_target


def _rm_readonly(func, path, _):
    os.chmod(path, stat.S_IWRITE)
    func(path)


def _kill_windows_tree_kernel32(root_pid: int) -> None:
    """Fallback Windows process-tree terminator using kernel32 toolhelp snapshot."""
    import ctypes
    import ctypes.wintypes as wintypes

    th32cs_snapprocess = 0x00000002
    process_terminate = 0x0001

    class PROCESSENTRY32W(ctypes.Structure):
        _fields_ = [
            ("dwSize", wintypes.DWORD),
            ("cntUsage", wintypes.DWORD),
            ("th32ProcessID", wintypes.DWORD),
            ("th32DefaultHeapID", ctypes.POINTER(ctypes.c_ulong)),
            ("th32ModuleID", wintypes.DWORD),
            ("cntThreads", wintypes.DWORD),
            ("th32ParentProcessID", wintypes.DWORD),
            ("pcPriClassBase", wintypes.LONG),
            ("dwFlags", wintypes.DWORD),
            ("szExeFile", wintypes.WCHAR * 260),
        ]

    kernel32 = ctypes.windll.kernel32
    snap = kernel32.CreateToolhelp32Snapshot(th32cs_snapprocess, 0)
    if snap == wintypes.HANDLE(-1).value:
        return

    children: dict[int, list[int]] = {}
    try:
        entry = PROCESSENTRY32W(dwSize=ctypes.sizeof(PROCESSENTRY32W))
        if kernel32.Process32FirstW(snap, ctypes.byref(entry)):
            while True:
                children.setdefault(entry.th32ParentProcessID, []).append(entry.th32ProcessID)
                if not kernel32.Process32NextW(snap, ctypes.byref(entry)):
                    break
    finally:
        kernel32.CloseHandle(snap)

    tree: list[int] = []
    stack = [root_pid]
    seen = set()
    while stack:
        pid = stack.pop()
        if pid in seen:
            continue
        seen.add(pid)
        tree.append(pid)
        stack.extend(children.get(pid, []))

    for pid in reversed(tree):
        handle = kernel32.OpenProcess(process_terminate, False, pid)
        if handle:
            try:
                kernel32.TerminateProcess(handle, 1)
            finally:
                kernel32.CloseHandle(handle)


def _kill_process_tree(proc: subprocess.Popen) -> None:
    """Terminate a subprocess and all of its child processes cleanly."""
    if proc.poll() is not None:
        return
    try:
        if os.name == "nt":
            res = subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                timeout=3,
                check=False,
            )
            if res.returncode != 0:
                _kill_windows_tree_kernel32(proc.pid)
        else:
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
    except (ProcessLookupError, subprocess.TimeoutExpired, OSError):
        if os.name == "nt":
            _kill_windows_tree_kernel32(proc.pid)
    if proc.poll() is None:
        try:
            proc.kill()
        except OSError:
            pass


def _checkpoint(label: str) -> None:
    from tooling.git_export import checkpoint_workspace

    _tools_attr("checkpoint_workspace", checkpoint_workspace)(label)


_SANDBOX_IGNORED_DIRS = frozenset({
    "__pycache__",
    ".git",
    ".pytest_cache",
    ".ruff_cache",
    ".mypy_cache",
    "venv",
    ".venv",
    "env",
    "node_modules",
})


def list_files(directory: str = ".") -> str:
    """Recursively lists files and folders (marked with '/') inside the workspace."""
    try:
        target = _tools_attr("_safe_path", _safe_path)(directory)
        if not target.exists():
            return f"Error: Directory '{directory}' does not exist."
        if not target.is_dir():
            return f"Error: '{directory}' is a file, not a directory."

        ws_dir = get_workspace_dir()
        entries = []
        for root, dirs, files in os.walk(target):
            dirs[:] = sorted(
                d for d in dirs if d.rstrip(". ").lower() not in _SANDBOX_IGNORED_DIRS
            )
            rel_root = Path(root).relative_to(ws_dir)
            for d in dirs:
                rel_d = (rel_root / d).as_posix()
                entries.append(f"{rel_d}/")
            for f in sorted(files):
                if _is_env_name(f):
                    continue
                rel_f = (rel_root / f).as_posix()
                entries.append(rel_f)

        return _truncate("\n".join(entries)) if entries else "The workspace folder is currently empty."
    except Exception as e:
        return f"Error listing files: {e}"


def read_file(file_path: str) -> str:
    """Reads a UTF-8 text file inside the workspace safely, rejecting binary and .env files."""
    try:
        target = _tools_attr("_safe_path", _safe_path)(file_path)
        if _is_blocked_env_path(target):
            raise ValueError("Access denied: Direct access to .env files is blocked.")
        if not target.exists() or not target.is_file():
            return f"Error: File '{file_path}' not found."

        raw_bytes = target.read_bytes()
        if b"\x00" in raw_bytes[:1024]:
            return f"Error: '{file_path}' appears to be a binary file and cannot be read as text."

        text = raw_bytes.decode("utf-8")
        return _truncate(text)
    except UnicodeDecodeError:
        return f"Error: '{file_path}' is not valid UTF-8 text."
    except Exception as e:
        return f"Error reading file '{file_path}': {e}"


def write_file(file_path: str, content: str) -> str:
    """Creates or overwrites a file inside the workspace after saving a Git checkpoint."""
    try:
        target = _tools_attr("_safe_path", _safe_path)(file_path)
        if _is_blocked_env_path(target):
            raise ValueError("Access denied: Direct access to .env files is blocked.")
        role = _get_current_role()
        if role:
            _tools_attr("check_write_permission", check_write_permission)(role, file_path, operation="write")
        _checkpoint(f"before write_file({file_path})")
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
        _checkpoint(f"after write_file({file_path})")
        return f"Successfully wrote {len(content)} chars to '{file_path}'."
    except Exception as e:
        return f"Error writing file '{file_path}': {e}"


def edit_file(file_path: str, old_str: str, new_str: str) -> str:
    """Replaces an exact unique substring in an existing workspace file and returns a unified diff."""
    try:
        target = _tools_attr("_safe_path", _safe_path)(file_path)
        if _is_blocked_env_path(target):
            raise ValueError("Access denied: Direct access to .env files is blocked.")
        role = _get_current_role()
        if role:
            _tools_attr("check_write_permission", check_write_permission)(role, file_path, operation="write")
        if not target.exists() or not target.is_file():
            return f"Error: File '{file_path}' not found."

        content = target.read_text(encoding="utf-8")
        occurrences = content.count(old_str)
        if occurrences == 0:
            return f"Error: `old_str` not found in '{file_path}'. Read the file first to verify exact text."
        if occurrences > 1:
            return f"Error: `old_str` matched {occurrences} times in '{file_path}'. Provide more surrounding context so the match is unique."

        _checkpoint(f"before edit_file({file_path})")
        updated = content.replace(old_str, new_str, 1)
        target.write_text(updated, encoding="utf-8")
        _checkpoint(f"after edit_file({file_path})")

        diff = "\n".join(
            difflib.unified_diff(
                content.splitlines(),
                updated.splitlines(),
                fromfile=f"a/{file_path}",
                tofile=f"b/{file_path}",
                lineterm="",
            )
        )
        return _truncate(f"Successfully edited '{file_path}' (1 replacement made).\n\nDiff:\n{diff}")
    except Exception as e:
        return f"Error editing file '{file_path}': {e}"


def grep_search(pattern: str, directory: str = ".") -> str:
    """Searches for a regex or text pattern across text files in the workspace."""
    try:
        target = _tools_attr("_safe_path", _safe_path)(directory)
        regex = re.compile(pattern)
        matches = []
        ws_dir = get_workspace_dir()

        for root, dirs, files in os.walk(target):
            dirs[:] = sorted(
                d for d in dirs if d.rstrip(". ").lower() not in _SANDBOX_IGNORED_DIRS
            )
            for fname in sorted(files):
                if _is_env_name(fname):
                    continue
                fpath = Path(root) / fname
                try:
                    lines = fpath.read_text(encoding="utf-8").splitlines()
                except Exception:
                    continue
                rel_path = fpath.relative_to(ws_dir).as_posix()
                for line_no, line in enumerate(lines, start=1):
                    if regex.search(line):
                        matches.append(f"{rel_path}:{line_no}: {line.strip()}")
                        if len(matches) >= 100:
                            break
            if len(matches) >= 100:
                break

        return _truncate("\n".join(matches)) if matches else f"No matches found for '{pattern}'."
    except re.error as e:
        return f"Invalid regex pattern: {e}"
    except Exception as e:
        return f"Error searching files: {e}"


def todo_write(tasks: list[str] | None = None, completed: list[str] | None = None, quiet: bool = False) -> str:
    """Updates and displays the agent's step-by-step execution plan in the terminal."""
    if tasks:
        set_current_plan(tasks)
    active_tasks = _get_current_plan()
    completed_set = set(completed or [])
    lines = []
    for task in active_tasks:
        mark = "[x]" if task in completed_set else "[ ]"
        lines.append(f"{mark} {task}")
    plan_text = "\n".join(lines) if lines else "No tasks listed."
    if not quiet:
        console.print(Panel(plan_text, title="📋 Agent Plan", border_style="cyan"))
    return f"Plan updated ({len(completed_set)}/{len(active_tasks)} completed)."


def get_exec_mode() -> str:
    """Return configured execution mode: 'docker' or 'local'."""
    mode = os.getenv("JUNO_EXEC_MODE", "").strip().lower()
    if mode:
        return "docker" if mode == "docker" else "local"
    if os.getenv("JUNO_DOCKER_SANDBOX", "").strip().lower() in {"1", "true", "yes", "on"}:
        return "docker"
    return "local"


def is_docker_sandbox_enabled() -> bool:
    """Return True when JUNO_EXEC_MODE=docker (or legacy JUNO_DOCKER_SANDBOX) requests container isolation."""
    return get_exec_mode() == "docker"


def get_command_timeout(default: int = 60) -> int:
    """Return command execution timeout in seconds from JUNO_DOCKER_TIMEOUT/JUNO_COMMAND_TIMEOUT."""
    raw = (os.getenv("JUNO_DOCKER_TIMEOUT") or os.getenv("JUNO_COMMAND_TIMEOUT") or "").strip()
    if raw:
        try:
            return max(1, int(raw))
        except ValueError:
            pass
    return max(1, int(default))


def _docker_host_mount_path(workspace_dir: Path | None = None) -> str:
    """Return a Windows-safe POSIX bind-mount host path (forward slashes, resolved)."""
    resolved = (workspace_dir or get_workspace_dir()).resolve()
    return resolved.as_posix()


def build_docker_command(
    command: str,
    workspace_dir: Path | None = None,
    interactive: bool = False,
) -> tuple[list[str], str | None]:
    """Build hardened ``docker run`` arguments or return a fallback warning if docker is missing."""
    docker_bin = shutil.which("docker")
    if not docker_bin:
        return (
            [],
            "Docker sandbox requested (JUNO_EXEC_MODE=docker) but `docker` was not found on PATH; "
            "falling back to local execution.",
        )

    ws_mount = _docker_host_mount_path(workspace_dir)
    image = os.getenv("JUNO_DOCKER_IMAGE", "python:3.12-slim").strip() or "python:3.12-slim"
    memory = os.getenv("JUNO_DOCKER_MEMORY", "512m").strip() or "512m"
    cpus = os.getenv("JUNO_DOCKER_CPUS", "1.0").strip() or "1.0"

    args = [
        docker_bin,
        "run",
        "--rm",
        "--network",
        "none",
        "--read-only",
        "--tmpfs",
        "/tmp:rw,noexec,nosuid,size=64m",
        "--memory",
        memory,
        "--cpus",
        cpus,
        "--pids-limit",
        "128",
        "-e",
        "PYTHONDONTWRITEBYTECODE=1",
        "-e",
        "PYTHONUNBUFFERED=1",
        "-v",
        f"{ws_mount}:/workspace:rw",
        "-w",
        "/workspace",
    ]
    if interactive:
        args.append("-i")
    args.extend([image, "sh", "-c", command])
    return args, None


def run_command(command: str, auto_approve: bool = False) -> str:
    """Runs a shell command inside WORKSPACE_DIR with denylist filtering and HITL approval."""
    for blocked in COMMAND_DENYLIST:
        if re.search(blocked, command, flags=re.IGNORECASE):
            return f"Security Error: Command blocked by denylist policy (matched `{blocked}`)."

    if not auto_approve:
        print(f"\n⚠️  [HIGH RISK] Agent wants to run command: {command}")
        approval = input("Allow execution? [y/n]: ").strip().lower()
        if approval != "y":
            return "Command cancelled by user."

    cancel_ev = _get_current_cancel_event()
    if cancel_ev is not None and cancel_ev.is_set():
        return "Command cancelled by user."

    exec_target: str | list[str] = command
    use_shell = True
    fallback_note = ""
    if _tools_attr("is_docker_sandbox_enabled", is_docker_sandbox_enabled)():
        docker_args, fallback_msg = _tools_attr("build_docker_command", build_docker_command)(
            command, interactive=False
        )
        if docker_args:
            exec_target = docker_args
            use_shell = False
        elif fallback_msg:
            logging.getLogger("juno.tools").warning(fallback_msg)
            fallback_note = f"{fallback_msg}\n"

    timeout_sec = _tools_attr("get_command_timeout", get_command_timeout)(60)
    ws_dir = get_workspace_dir()
    try:
        safe_env = _tools_attr("_make_safe_env", _make_safe_env)()
        if cancel_ev is None:
            result = subprocess.run(
                exec_target,
                shell=use_shell,
                cwd=str(ws_dir),
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=timeout_sec,
                env=safe_env,
            )
            returncode = result.returncode
            stdout = result.stdout
            stderr = result.stderr
        else:
            popen_kwargs: dict = {
                "shell": use_shell,
                "cwd": str(ws_dir),
                "stdin": subprocess.DEVNULL,
                "stdout": subprocess.PIPE,
                "stderr": subprocess.PIPE,
                "text": True,
                "env": safe_env,
            }
            if os.name == "nt":
                popen_kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
            else:
                popen_kwargs["start_new_session"] = True
            proc = subprocess.Popen(exec_target, **popen_kwargs)
            comm_result: dict[str, str] = {}
            comm_done = threading.Event()

            def _reader() -> None:
                try:
                    out_s, err_s = proc.communicate()
                    comm_result["stdout"] = out_s or ""
                    comm_result["stderr"] = err_s or ""
                except Exception:
                    pass
                finally:
                    comm_done.set()

            threading.Thread(target=_reader, daemon=True).start()
            deadline = time.monotonic() + float(timeout_sec)
            while not comm_done.wait(timeout=0.05):
                if cancel_ev.is_set():
                    _kill_process_tree(proc)
                    comm_done.wait(timeout=1.0)
                    return "Command cancelled by user."
                if time.monotonic() >= deadline:
                    _kill_process_tree(proc)
                    comm_done.wait(timeout=1.0)
                    return f"Error: Command timed out after {timeout_sec} seconds."
            returncode = proc.returncode if proc.returncode is not None else -1
            stdout = comm_result.get("stdout", "")
            stderr = comm_result.get("stderr", "")

        output = f"Exit Code: {returncode}\n"
        if fallback_note:
            output += fallback_note
        if stdout:
            output += f"STDOUT:\n{stdout}\n"
        if stderr:
            output += f"STDERR:\n{stderr}\n"
        return _truncate(output)
    except subprocess.TimeoutExpired:
        return f"Error: Command timed out after {timeout_sec} seconds."
    except Exception as e:
        return f"Error running command: {e}"
