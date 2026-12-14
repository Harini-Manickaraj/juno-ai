import difflib
import json
import logging
import os
import re
import shutil
import signal
import stat
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Optional

from dotenv import load_dotenv
from rich.console import Console
from rich.panel import Panel

# Pattern matching environment variable names that must never be exposed to child processes.
_SENSITIVE_ENV_RE = re.compile(
    r"(GEMINI_API_KEY|GOOGLE_API_KEY|.*_KEY$|.*_SECRET$|.*_TOKEN$)",
    re.IGNORECASE,
)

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


def _make_safe_env() -> dict[str, str]:
    """Return a minimal allowlisted environment with the active Python interpreter on PATH."""
    safe: dict[str, str] = {}
    for k, v in os.environ.items():
        upper_k = k.upper()
        if upper_k in _SAFE_ENV_ALLOWLIST and not _SENSITIVE_ENV_RE.match(k):
            safe[upper_k] = v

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

BASE_DIR = Path(__file__).resolve().parent
WORKSPACE_DIR = (BASE_DIR / "workspace").resolve()
WORKSPACE_DIR.mkdir(parents=True, exist_ok=True)


def resolve_env_file() -> Path:
    """Resolve .env path: JUNO_ENV_FILE -> ~/.juno/.env -> repo .env."""
    override = os.getenv("JUNO_ENV_FILE", "").strip()
    if override:
        return Path(override).expanduser().resolve()
    home_env = Path.home() / ".juno" / ".env"
    if home_env.is_file():
        return home_env.resolve()
    return (BASE_DIR / ".env").resolve()


def load_app_env() -> Path:
    """Load environment variables from the resolved external or repo .env file."""
    env_path = resolve_env_file()
    if env_path.is_file():
        load_dotenv(dotenv_path=env_path, override=False)
    else:
        load_dotenv(override=False)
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
    ws_root = WORKSPACE_DIR.resolve()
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
    resolved = _safe_path(file_path)
    ws_root = WORKSPACE_DIR.resolve()
    rel_parts = resolved.relative_to(ws_root).parts
    norm_parts = [part.rstrip(". ") for part in rel_parts]
    if not norm_parts or any(not part for part in norm_parts):
        raise PermissionError(f"[PERMISSION DENIED] Invalid workspace path '{file_path}'.")
    return Path(*norm_parts).as_posix()


def check_write_permission(role: str, file_path: str, operation: str = "write") -> None:
    """Raise PermissionError with a [PERMISSION DENIED] message if `role` cannot
    write/edit/delete `file_path`.

    Args:
        role:       The agent role name, e.g. "Product Analyst".
        file_path:  Workspace-relative path being written.
        operation:  "write" or "delete" (delete has stricter rules for QA).
    """
    resolved = _safe_path(file_path)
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
        if cf_name.startswith("test_") and not _get_allow_existing_test_edits():
            norm_target = WORKSPACE_DIR.resolve() / norm_rel
            if resolved.exists() or norm_target.exists():
                raise PermissionError(
                    f"[PERMISSION DENIED] Role '{role}' cannot modify or overwrite existing "
                    f"test file '{file_path}' (only initial creation is permitted; QA owns tests afterwards)."
                )
        return  # all other workspace files are permitted

    # --- QA & Debugger: special logic ---
    if role == "QA & Debugger":
        # Never allow creating, modifying, overwriting, or deleting test_* files
        if cf_name.startswith("test_"):
            raise PermissionError(
                f"[PERMISSION DENIED] Role '{role}' cannot modify, create, or delete test file "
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
    _safe_path(rel)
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

    ws_root = WORKSPACE_DIR.resolve()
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


def _git(*args: str) -> subprocess.CompletedProcess:
    """Runs git pinned strictly to workspace/.git so it can never walk up to the parent repo."""
    git_dir = WORKSPACE_DIR / ".git"
    env = {
        **_make_safe_env(),
        "GIT_DIR": str(git_dir),
        "GIT_WORK_TREE": str(WORKSPACE_DIR),
    }
    return subprocess.run(
        ["git", *args],
        cwd=str(WORKSPACE_DIR),
        env=env,
        capture_output=True,
        text=True,
    )


def _ensure_workspace_git() -> None:
    """Initializes or repairs a local Git repository inside workspace/ for automatic checkpoints."""
    git_dir = WORKSPACE_DIR / ".git"
    if git_dir.exists():
        probe = _git("rev-parse", "--is-inside-work-tree")
        if probe.returncode == 0 and probe.stdout.strip() == "true":
            return
        # Broken or empty .git directory left behind by partial cleanup -> wipe and re-init
        if git_dir.is_dir():
            shutil.rmtree(git_dir, onerror=_rm_readonly)
        else:
            git_dir.unlink()

    _git("init")
    _git("config", "user.email", "agent@juno.local")
    _git("config", "user.name", "Juno Agent")
    _git("config", "core.autocrlf", "false")
    _git("add", "-A")
    _git("commit", "-m", "checkpoint: initial workspace", "--allow-empty")


def checkpoint_workspace(label: str) -> None:
    """Commits a workspace snapshot pinned strictly to workspace/.git."""
    _ensure_workspace_git()
    _git("add", "-A")
    # Always commit (even if empty on 'before') so every mutation has a 1:1 before/after pair
    _git("commit", "-m", f"checkpoint: {label}", "--allow-empty")


def undo_last_checkpoint() -> str:
    """Rolls back the workspace to the 'before' snapshot of the most recent file edit."""
    git_dir = WORKSPACE_DIR / ".git"
    if not git_dir.exists():
        return "Nothing to undo: no checkpoints exist yet."

    probe = _git("rev-parse", "--is-inside-work-tree")
    if probe.returncode != 0 or probe.stdout.strip() != "true":
        return "Nothing to undo: workspace checkpoint repository is uninitialized."

    head_msg = _git("log", "-1", "--pretty=format:%s").stdout.strip()
    if not head_msg.startswith("checkpoint:"):
        return "Nothing to undo: no completed agent file edit at HEAD."

    # If HEAD is 'checkpoint: after ...', reset 1 commit to its matching 'before' snapshot.
    # If HEAD is already a 'before' snapshot (from a previous /undo), reset 2 commits to the prior 'before' snapshot.
    steps_back = 1 if head_msg.startswith("checkpoint: after") else 2
    log = _git("log", "-n", str(steps_back + 1), "--pretty=format:%h %s")
    commits = [line for line in log.stdout.splitlines() if line.strip()]
    if len(commits) <= steps_back:
        return "Nothing to undo: already at initial workspace state."

    _git("reset", "--hard", f"HEAD~{steps_back}")
    _git("clean", "-fd")
    return f"Rolled back workspace to checkpoint: {commits[steps_back]}"


def get_head_commit() -> str | None:
    """Return the current HEAD commit SHA inside workspace/.git, or None if unavailable."""
    git_dir = WORKSPACE_DIR / ".git"
    if not git_dir.exists():
        return None
    res = _git("rev-parse", "HEAD")
    if res.returncode != 0:
        return None
    return res.stdout.strip() or None


def rollback_to_commit(commit_hash: str, exclude_factory: bool = True) -> str:
    """Atomically roll back workspace to `commit_hash` and clean untracked files."""
    if not commit_hash or not re.fullmatch(r"[0-9a-fA-F]{7,40}", commit_hash):
        raise ValueError(f"Invalid commit hash: {commit_hash!r}")
    git_dir = WORKSPACE_DIR / ".git"
    if not git_dir.exists():
        return "Nothing to roll back: workspace git repository is uninitialized."
    probe = _git("rev-parse", "--is-inside-work-tree")
    if probe.returncode != 0 or probe.stdout.strip() != "true":
        return "Nothing to roll back: workspace checkpoint repository is uninitialized."

    reset_res = _git("reset", "--hard", commit_hash)
    if reset_res.returncode != 0:
        raise RuntimeError(f"git reset failed: {reset_res.stderr.strip()}")
    clean_args = ["clean", "-fd"]
    if exclude_factory:
        clean_args.extend(["-e", ".factory/", "-e", ".factory"])
    _git(*clean_args)
    return f"Rolled back workspace to commit {commit_hash[:12]}"


_SAFE_BRANCH_NAME_RE = re.compile(r"^[a-zA-Z0-9._/-]+$")
_EXPORT_SKIP_DIRS = frozenset({".git", "__pycache__", ".pytest_cache"})
_EXPORT_GOVERNANCE_FILES = (
    ".factory/01_requirements.md",
    ".factory/05_traceability.md",
    ".factory/06_review.md",
)
_GIT_OVERRIDE_ENV_KEYS = frozenset({
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_INDEX_FILE",
    "GIT_OBJECT_DIRECTORY",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    "GEMINI_API_KEY",
    "GOOGLE_API_KEY",
})


def _validate_export_branch_name(branch_name: str) -> str | None:
    """Return an error message if `branch_name` is not a safe Git branch ref, else None."""
    if not isinstance(branch_name, str) or not branch_name:
        return "Invalid branch name: branch_name must be a non-empty string."
    if any(ch.isspace() for ch in branch_name):
        return f"Invalid branch name '{branch_name}': spaces/whitespace are not allowed."
    if branch_name.startswith("-"):
        return f"Invalid branch name '{branch_name}': leading '-' is not allowed."
    if ".." in branch_name:
        return f"Invalid branch name '{branch_name}': '..' is not allowed."
    if not _SAFE_BRANCH_NAME_RE.fullmatch(branch_name):
        return (
            f"Invalid branch name '{branch_name}': only [a-zA-Z0-9._/-] characters are allowed."
        )
    if branch_name.startswith("/") or branch_name.endswith("/") or "//" in branch_name:
        return f"Invalid branch name '{branch_name}': malformed '/' path segment."
    if branch_name in {"HEAD", "@"}:
        return f"Invalid branch name '{branch_name}': reserved ref name."
    for segment in branch_name.split("/"):
        if segment.startswith(".") or segment.endswith(".") or segment.endswith(".lock"):
            return f"Invalid branch name '{branch_name}': invalid ref segment '{segment}'."
    return None


def _review_has_blocking_findings(review_text: str) -> bool:
    """Return True if .factory/06_review.md reports blocking findings or requests changes."""
    cleaned = (review_text or "").strip()
    if not cleaned:
        return False
    if re.search(
        r"^\s*[-*]?\s*(?:\[BLOCKING\]|BLOCKING\s*:|Severity\s*:\s*Blocking)\b",
        cleaned,
        re.IGNORECASE | re.MULTILINE,
    ):
        return True
    if re.search(r"\bCHANGES_REQUESTED\b", cleaned):
        return True
    section_match = re.search(
        r"^##\s+Blocking Findings\b(.*?)(?:^##\s+|\Z)",
        cleaned,
        re.IGNORECASE | re.MULTILINE | re.DOTALL,
    )
    if section_match:
        body = section_match.group(1).strip()
        stripped = re.sub(r"^[-*]\s*", "", body).strip().rstrip(".").lower()
        if stripped and stripped not in {"none", "n/a", "(none)", "no blocking findings"}:
            return True
    return False


def _target_git(repo_dir: Path, *args: str) -> subprocess.CompletedProcess:
    """Run git against `repo_dir` without inheriting workspace GIT_DIR/GIT_WORK_TREE overrides."""
    env = {
        k: v
        for k, v in os.environ.items()
        if k.upper() not in _GIT_OVERRIDE_ENV_KEYS
    }
    return subprocess.run(
        ["git", *args],
        cwd=str(repo_dir),
        env=env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
    )


def _collect_workspace_export_files(
    ws_root: Path,
    branch_name: str,
    include_governance: bool,
) -> list[tuple[Path, str]]:
    """Collect `(source_path, target_rel_posix)` pairs from `ws_root` for branch export."""
    by_dest: dict[str, Path] = {}
    for root, dirs, files in os.walk(ws_root):
        root_path = Path(root)
        dirs[:] = sorted(
            d
            for d in dirs
            if d not in _EXPORT_SKIP_DIRS
            and not (d == ".factory" and root_path == ws_root)
            and not (root_path / d).is_symlink()
        )
        for fname in sorted(files):
            src = root_path / fname
            if src.is_symlink() or _is_env_name(fname) or fname.endswith((".pyc", ".pyo")):
                continue
            rel_posix = src.relative_to(ws_root).as_posix()
            by_dest[rel_posix] = src

    if include_governance:
        gov_base = Path("docs") / "juno-export" / branch_name
        for gov_rel in _EXPORT_GOVERNANCE_FILES:
            src = ws_root / gov_rel
            if src.is_file() and not src.is_symlink():
                dest_rel = (gov_base / src.name).as_posix()
                by_dest[dest_rel] = src

    return [(by_dest[dest_rel], dest_rel) for dest_rel in sorted(by_dest)]


_GITHUB_SCP_RE = re.compile(r"^git@github\.com:([^/\s]+)/([^/\s]+?)(?:\.git)?/?$", re.IGNORECASE)


def _parse_github_owner_repo(remote_url: str) -> tuple[str, str] | None:
    """Parse `(owner, repo)` from an HTTPS or SSH GitHub remote URL."""
    url = (remote_url or "").strip()
    if not url:
        return None

    scp_match = _GITHUB_SCP_RE.match(url)
    if scp_match:
        owner, repo = scp_match.group(1), scp_match.group(2)
        return (owner, repo) if owner and repo else None

    parsed = urllib.parse.urlparse(url)
    if parsed.scheme.lower() in {"http", "https", "ssh", "git"} and (parsed.hostname or "").lower() == "github.com":
        path = parsed.path.strip("/")
        if path.endswith(".git"):
            path = path[:-4]
        parts = [p for p in path.split("/") if p]
        if len(parts) == 2:
            return parts[0], parts[1]
    return None


def _read_governance_excerpt(path: Path, max_chars: int = 1200) -> str:
    """Read a UTF-8 governance markdown file and trim cleanly to `max_chars`."""
    if not path.is_file():
        return ""
    text = path.read_text(encoding="utf-8", errors="replace").strip()
    if len(text) <= max_chars:
        return text
    cutoff = text.rfind("\n", 0, max_chars)
    if cutoff < max_chars // 2:
        cutoff = max_chars
    return text[:cutoff].rstrip() + "\n..."


def _extract_review_verdict(review_text: str) -> str:
    """Extract verdict and blocking-findings status from `.factory/06_review.md`."""
    cleaned = (review_text or "").strip()
    if not cleaned:
        return "Not generated."
    verdict_match = re.search(
        r"^##\s+Verdict\b\s*(.*?)(?:^##\s+|\Z)",
        cleaned,
        re.IGNORECASE | re.MULTILINE | re.DOTALL,
    )
    if verdict_match:
        verdict_body = verdict_match.group(1).strip()
        if verdict_body:
            return verdict_body.splitlines()[0].strip()
    if re.search(r"\bCHANGES_REQUESTED\b", cleaned):
        return "CHANGES_REQUESTED"
    if re.search(r"\bAPPROVE\b", cleaned):
        return "APPROVE"
    return cleaned.splitlines()[0].strip()


def _build_pr_body(ws_root: Path, branch_name: str, files_exported: list[str]) -> str:
    """Build a concise Markdown PR description from workspace governance artifacts."""
    factory_dir = ws_root / ".factory"

    req_excerpt = _read_governance_excerpt(factory_dir / "01_requirements.md", max_chars=1200)
    req_section = req_excerpt or "_`.factory/01_requirements.md` not present._"

    trace_path = factory_dir / "05_traceability.md"
    if trace_path.is_file():
        trace_text = trace_path.read_text(encoding="utf-8", errors="replace").strip()
        summary_lines = [
            line.strip()
            for line in trace_text.splitlines()
            if line.strip().startswith("**Summary:**")
        ]
        if summary_lines:
            trace_section = f"{summary_lines[0]}\n\n{_read_governance_excerpt(trace_path, max_chars=900)}"
        else:
            trace_section = _read_governance_excerpt(trace_path, max_chars=900)
    else:
        trace_section = "_`.factory/05_traceability.md` not present._"

    review_path = factory_dir / "06_review.md"
    if review_path.is_file():
        review_text = review_path.read_text(encoding="utf-8", errors="replace")
        verdict = _extract_review_verdict(review_text)
        review_section = f"**Verdict:** `{verdict}`\n\n{_read_governance_excerpt(review_path, max_chars=700)}"
    else:
        review_section = "_`.factory/06_review.md` not present._"

    preview_limit = 25
    file_lines = [f"- `{p}`" for p in files_exported[:preview_limit]]
    if len(files_exported) > preview_limit:
        file_lines.append(f"- _... and {len(files_exported) - preview_limit} more file(s)_")

    return (
        f"## Juno AI Verified Build Export (`{branch_name}`)\n\n"
        f"### Project Summary & Requirements\n{req_section}\n\n"
        f"### Requirement Coverage\n{trace_section}\n\n"
        f"### Code Review Verdict\n{review_section}\n\n"
        f"### Exported Files ({len(files_exported)})\n"
        + "\n".join(file_lines)
    )


def _create_github_pr(
    repo_dir: Path,
    branch_name: str,
    base_branch: str,
    pr_title: str,
    pr_body: str,
) -> tuple[str | None, str | None]:
    """Create a GitHub PR via REST API (GITHUB_TOKEN/GH_TOKEN) or `gh` CLI fallback.

    Returns `(pr_url, pr_warning)`.
    """
    token = (os.getenv("GITHUB_TOKEN") or os.getenv("GH_TOKEN") or "").strip()
    if token:
        remote_res = _target_git(repo_dir, "remote", "get-url", "origin")
        if remote_res.returncode != 0 or not remote_res.stdout.strip():
            err = remote_res.stderr.strip() or "origin remote is not configured"
            return None, f"Branch pushed, but PR creation skipped: {err}."

        slug = _parse_github_owner_repo(remote_res.stdout.strip())
        if not slug:
            return (
                None,
                f"Branch pushed, but origin URL '{remote_res.stdout.strip()}' is not a supported GitHub repository.",
            )

        owner, repo = slug
        api_url = f"https://api.github.com/repos/{owner}/{repo}/pulls"
        payload = json.dumps(
            {
                "title": pr_title,
                "head": branch_name,
                "base": base_branch,
                "body": pr_body,
            }
        ).encode("utf-8")
        req = urllib.request.Request(
            api_url,
            data=payload,
            headers={
                "Accept": "application/vnd.github+json",
                "Authorization": f"Bearer {token}",
                "X-GitHub-Api-Version": "2022-11-28",
                "Content-Type": "application/json; charset=utf-8",
                "User-Agent": "juno-ai-software-factory",
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                body_raw = resp.read().decode("utf-8", errors="replace")
            parsed = json.loads(body_raw)
            pr_url = parsed.get("html_url")
            if pr_url:
                return str(pr_url), None
            return None, "Branch pushed, but GitHub PR response did not include html_url."
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace").strip()
            return None, f"Branch pushed, but GitHub PR API returned HTTP {exc.code}: {detail or exc.reason}"
        except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError) as exc:
            return None, f"Branch pushed, but GitHub PR API request failed: {exc}"

    gh_bin = shutil.which("gh")
    if not gh_bin:
        return (
            None,
            "Branch pushed, but PR creation skipped: neither GITHUB_TOKEN/GH_TOKEN nor the 'gh' CLI is available.",
        )

    clean_env = {
        k: v
        for k, v in os.environ.items()
        if k.upper() not in _GIT_OVERRIDE_ENV_KEYS
    }
    try:
        gh_res = subprocess.run(
            [
                gh_bin,
                "pr",
                "create",
                "--base",
                base_branch,
                "--head",
                branch_name,
                "--title",
                pr_title,
                "--body",
                pr_body,
            ],
            cwd=str(repo_dir),
            env=clean_env,
            shell=False,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=30,
        )
    except (subprocess.TimeoutExpired, OSError) as exc:
        return None, f"Branch pushed, but 'gh pr create' failed: {exc}"

    if gh_res.returncode != 0:
        detail = gh_res.stderr.strip() or gh_res.stdout.strip() or f"exit code {gh_res.returncode}"
        return None, f"Branch pushed, but 'gh pr create' failed: {detail}"

    stdout_text = (gh_res.stdout or "").strip()
    url_match = re.search(r"https://\S+", stdout_text)
    pr_url = url_match.group(0) if url_match else (stdout_text.splitlines()[-1].strip() if stdout_text else None)
    if not pr_url:
        return None, "Branch pushed, but 'gh pr create' did not return a PR URL."
    return pr_url, None


def export_workspace_to_branch(
    branch_name: str,
    commit_message: str = "",
    target_repo_dir: Optional[Path] = None,
    include_governance: bool = True,
    push: bool = False,
    force: bool = False,
    create_pr: bool = False,
    pr_title: str = "",
    base_branch: str = "main",
) -> dict[str, object]:
    """Export verified workspace files into a branch of `target_repo_dir` without disturbing workspace/.git."""
    branch_err = _validate_export_branch_name(branch_name)
    if branch_err:
        return {"ok": False, "error": branch_err}

    if create_pr:
        push = True
        base_err = _validate_export_branch_name(base_branch)
        if base_err:
            return {"ok": False, "error": f"Invalid base_branch: {base_err}"}
        if branch_name == base_branch:
            return {
                "ok": False,
                "error": f"Cannot create a pull request where branch_name and base_branch are both '{branch_name}'.",
            }

    commit_msg = (commit_message or "").strip() or "feat(juno-ai): export verified workspace build"
    effective_pr_title = (pr_title or "").strip() or commit_msg

    ws_root = WORKSPACE_DIR.resolve()
    if not ws_root.is_dir():
        return {"ok": False, "error": f"Workspace directory does not exist: '{ws_root}'."}

    review_path = ws_root / ".factory" / "06_review.md"
    if not force and review_path.is_file():
        review_text = review_path.read_text(encoding="utf-8", errors="replace")
        if _review_has_blocking_findings(review_text):
            return {
                "ok": False,
                "error": (
                    "Export blocked: .factory/06_review.md contains CHANGES_REQUESTED or "
                    "blocking findings. Resolve them or pass force=True to override."
                ),
            }

    export_pairs = _collect_workspace_export_files(
        ws_root=ws_root,
        branch_name=branch_name,
        include_governance=include_governance,
    )
    if not export_pairs:
        return {"ok": False, "error": "No exportable files found in workspace."}

    repo_dir = (Path(__file__).resolve().parent if target_repo_dir is None else Path(target_repo_dir)).resolve()
    if not repo_dir.is_dir():
        return {"ok": False, "error": f"Target repository directory does not exist: '{repo_dir}'."}
    if repo_dir == ws_root or repo_dir.is_relative_to(ws_root):
        return {
            "ok": False,
            "error": "Target repository directory cannot be inside the isolated workspace.",
        }

    inside_res = _target_git(repo_dir, "rev-parse", "--is-inside-work-tree")
    if inside_res.returncode != 0 or inside_res.stdout.strip() != "true":
        return {"ok": False, "error": f"Target directory is not a Git repository: '{repo_dir}'."}

    top_res = _target_git(repo_dir, "rev-parse", "--show-toplevel")
    if top_res.returncode != 0 or not top_res.stdout.strip():
        return {"ok": False, "error": f"Unable to determine Git top-level for '{repo_dir}'."}
    if os.path.normcase(str(Path(top_res.stdout.strip()).resolve())) != os.path.normcase(str(repo_dir)):
        return {
            "ok": False,
            "error": f"Target path '{repo_dir}' must be the root of a Git repository.",
        }

    head_verify = _target_git(repo_dir, "rev-parse", "--verify", "HEAD")
    if head_verify.returncode != 0:
        return {
            "ok": False,
            "error": "Target repository has no commits yet (unborn HEAD); create an initial commit first.",
        }

    status_res = _target_git(repo_dir, "status", "--porcelain")
    if status_res.returncode != 0:
        return {
            "ok": False,
            "error": f"Failed to inspect target repository status: {status_res.stderr.strip()}",
        }
    if status_res.stdout.strip():
        return {
            "ok": False,
            "error": (
                "Target repository working tree is not clean. Commit or stash local changes "
                "before exporting."
            ),
        }

    orig_branch_res = _target_git(repo_dir, "symbolic-ref", "--short", "HEAD")
    if orig_branch_res.returncode == 0 and orig_branch_res.stdout.strip():
        original_ref = orig_branch_res.stdout.strip()
    else:
        original_ref = head_verify.stdout.strip()

    branch_exists = (
        _target_git(repo_dir, "show-ref", "--verify", "--quiet", f"refs/heads/{branch_name}").returncode
        == 0
    )
    created_new_branch = False
    switched_branch = False
    copied_any = False
    committed = False

    try:
        if branch_exists:
            if original_ref != branch_name:
                co_res = _target_git(repo_dir, "checkout", branch_name)
                if co_res.returncode != 0:
                    return {
                        "ok": False,
                        "error": f"Failed to checkout branch '{branch_name}': {co_res.stderr.strip()}",
                    }
                switched_branch = True
        else:
            co_res = _target_git(repo_dir, "checkout", "-b", branch_name)
            if co_res.returncode != 0:
                return {
                    "ok": False,
                    "error": f"Failed to create branch '{branch_name}': {co_res.stderr.strip()}",
                }
            created_new_branch = True
            switched_branch = True

        files_exported: list[str] = []
        for src_path, dest_rel in export_pairs:
            dest_path = (repo_dir / dest_rel).resolve()
            if not dest_path.is_relative_to(repo_dir):
                return {"ok": False, "error": f"Unsafe export destination path '{dest_rel}'."}
            dest_path.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src_path, dest_path)
            copied_any = True
            files_exported.append(dest_rel)

        add_res = _target_git(repo_dir, "add", "-A")
        if add_res.returncode != 0:
            return {
                "ok": False,
                "error": f"Failed to stage exported files: {add_res.stderr.strip()}",
            }

        commit_args: list[str] = []
        has_name = bool(_target_git(repo_dir, "config", "user.name").stdout.strip())
        has_email = bool(_target_git(repo_dir, "config", "user.email").stdout.strip())
        if not has_name:
            commit_args.extend(["-c", "user.name=Juno Agent"])
        if not has_email:
            commit_args.extend(["-c", "user.email=agent@juno.local"])
        commit_args.extend(["commit", "-m", commit_msg])

        diff_cached = _target_git(repo_dir, "diff", "--cached", "--quiet")
        if diff_cached.returncode == 0:
            commit_args.append("--allow-empty")

        commit_res = _target_git(repo_dir, *commit_args)
        if commit_res.returncode != 0:
            err_detail = commit_res.stderr.strip() or commit_res.stdout.strip()
            return {"ok": False, "error": f"Failed to create export commit: {err_detail}"}
        committed = True

        sha_res = _target_git(repo_dir, "rev-parse", "HEAD")
        if sha_res.returncode != 0 or not sha_res.stdout.strip():
            return {"ok": False, "error": "Export commit succeeded but failed to resolve HEAD SHA."}
        commit_sha = sha_res.stdout.strip()

        pushed = False
        if push:
            push_res = _target_git(repo_dir, "push", "-u", "origin", branch_name)
            if push_res.returncode != 0:
                err_detail = push_res.stderr.strip() or push_res.stdout.strip()
                return {
                    "ok": False,
                    "error": (
                        f"Exported commit {commit_sha[:12]} to '{branch_name}', "
                        f"but git push failed: {err_detail}"
                    ),
                }
            pushed = True

        pr_url: str | None = None
        pr_warning: str | None = None
        if create_pr:
            pr_body = _build_pr_body(ws_root, branch_name, files_exported)
            pr_url, pr_warning = _create_github_pr(
                repo_dir=repo_dir,
                branch_name=branch_name,
                base_branch=base_branch,
                pr_title=effective_pr_title,
                pr_body=pr_body,
            )

        result: dict[str, object] = {
            "ok": True,
            "branch": branch_name,
            "commit_sha": commit_sha,
            "files_exported": files_exported,
            "pushed": pushed,
            "pr_url": pr_url,
        }
        if pr_warning:
            result["pr_warning"] = pr_warning
        return result
    finally:
        if copied_any and not committed:
            _target_git(repo_dir, "reset", "--hard", "HEAD")
            _target_git(repo_dir, "clean", "-fd")
        if switched_branch and original_ref != branch_name:
            _target_git(repo_dir, "checkout", original_ref)
            if created_new_branch and not committed:
                _target_git(repo_dir, "branch", "-D", branch_name)


def list_files(directory: str = ".") -> str:
    """Recursively lists files and folders (marked with '/') inside the workspace."""
    try:
        target = _safe_path(directory)
        if not target.exists():
            return f"Error: Directory '{directory}' does not exist."
        if not target.is_dir():
            return f"Error: '{directory}' is a file, not a directory."

        entries = []
        for root, dirs, files in os.walk(target):
            dirs[:] = sorted(d for d in dirs if d not in {"__pycache__", ".git", ".pytest_cache"})
            rel_root = Path(root).relative_to(WORKSPACE_DIR)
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
        target = _safe_path(file_path)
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
        target = _safe_path(file_path)
        if _is_blocked_env_path(target):
            raise ValueError("Access denied: Direct access to .env files is blocked.")
        role = _get_current_role()
        if role:
            check_write_permission(role, file_path, operation="write")
        checkpoint_workspace(f"before write_file({file_path})")
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
        checkpoint_workspace(f"after write_file({file_path})")
        return f"Successfully wrote {len(content)} chars to '{file_path}'."
    except Exception as e:
        return f"Error writing file '{file_path}': {e}"


def edit_file(file_path: str, old_str: str, new_str: str) -> str:
    """Replaces an exact unique substring in an existing workspace file and returns a unified diff."""
    try:
        target = _safe_path(file_path)
        if _is_blocked_env_path(target):
            raise ValueError("Access denied: Direct access to .env files is blocked.")
        role = _get_current_role()
        if role:
            check_write_permission(role, file_path, operation="write")
        if not target.exists() or not target.is_file():
            return f"Error: File '{file_path}' not found."

        content = target.read_text(encoding="utf-8")
        occurrences = content.count(old_str)
        if occurrences == 0:
            return f"Error: `old_str` not found in '{file_path}'. Read the file first to verify exact text."
        if occurrences > 1:
            return f"Error: `old_str` matched {occurrences} times in '{file_path}'. Provide more surrounding context so the match is unique."

        checkpoint_workspace(f"before edit_file({file_path})")
        updated = content.replace(old_str, new_str, 1)
        target.write_text(updated, encoding="utf-8")
        checkpoint_workspace(f"after edit_file({file_path})")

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
        target = _safe_path(directory)
        regex = re.compile(pattern)
        matches = []

        for root, dirs, files in os.walk(target):
            dirs[:] = [d for d in dirs if d not in {"__pycache__", ".git", ".pytest_cache"}]
            for fname in sorted(files):
                if _is_env_name(fname):
                    continue
                fpath = Path(root) / fname
                try:
                    lines = fpath.read_text(encoding="utf-8").splitlines()
                except Exception:
                    continue
                rel_path = fpath.relative_to(WORKSPACE_DIR).as_posix()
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
    resolved = (workspace_dir or WORKSPACE_DIR).resolve()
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
    if is_docker_sandbox_enabled():
        docker_args, fallback_msg = build_docker_command(command, interactive=False)
        if docker_args:
            exec_target = docker_args
            use_shell = False
        elif fallback_msg:
            logging.getLogger("juno.tools").warning(fallback_msg)
            fallback_note = f"{fallback_msg}\n"

    timeout_sec = get_command_timeout(60)
    try:
        safe_env = _make_safe_env()
        if cancel_ev is None:
            result = subprocess.run(
                exec_target,
                shell=use_shell,
                cwd=str(WORKSPACE_DIR),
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
                "cwd": str(WORKSPACE_DIR),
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
