"""Git workspace checkpointing, rollback, branch export, and GitHub PR creation."""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import shutil
import subprocess
from typing import Optional
import urllib.error
import urllib.parse
import urllib.request

from tooling.sandbox import (
    _is_env_name,
    _make_safe_env,
    _rm_readonly,
    _tools_attr,
    get_workspace_dir,
)


def _git(*args: str, workspace_dir: Optional[Path] = None) -> subprocess.CompletedProcess:
    """Runs git pinned strictly to workspace/.git so it can never walk up to the parent repo."""
    ws_dir = Path(workspace_dir).resolve() if workspace_dir is not None else get_workspace_dir()
    git_dir = ws_dir / ".git"
    env = {
        **_tools_attr("_make_safe_env", _make_safe_env)(),
        "GIT_DIR": str(git_dir),
        "GIT_WORK_TREE": str(ws_dir),
    }
    return subprocess.run(
        ["git", *args],
        cwd=str(ws_dir),
        env=env,
        capture_output=True,
        text=True,
    )


def _call_ws_git(git_fn, *args: str, workspace_dir: Optional[Path] = None) -> subprocess.CompletedProcess:
    if workspace_dir is not None and git_fn is _git:
        return git_fn(*args, workspace_dir=workspace_dir)
    if workspace_dir is None:
        return git_fn(*args)
    env = {
        **_tools_attr("_make_safe_env", _make_safe_env)(),
        "GIT_DIR": str(Path(workspace_dir).resolve() / ".git"),
        "GIT_WORK_TREE": str(Path(workspace_dir).resolve()),
    }
    return subprocess.run(
        ["git", *args],
        cwd=str(Path(workspace_dir).resolve()),
        env=env,
        capture_output=True,
        text=True,
    )


def _ensure_workspace_git(workspace_dir: Optional[Path] = None) -> None:
    """Initializes or repairs a local Git repository inside workspace/ for automatic checkpoints."""
    ws_dir = Path(workspace_dir).resolve() if workspace_dir is not None else get_workspace_dir()
    git_dir = ws_dir / ".git"
    git_fn = _tools_attr("_git", _git)
    if git_dir.exists():
        probe = _call_ws_git(git_fn, "rev-parse", "--is-inside-work-tree", workspace_dir=workspace_dir)
        if probe.returncode == 0 and probe.stdout.strip() == "true":
            return
        # Broken or empty .git directory left behind by partial cleanup -> wipe and re-init
        if git_dir.is_dir():
            shutil.rmtree(git_dir, onerror=_rm_readonly)
        else:
            git_dir.unlink()

    _call_ws_git(git_fn, "init", workspace_dir=workspace_dir)
    _call_ws_git(git_fn, "config", "user.email", "agent@juno.local", workspace_dir=workspace_dir)
    _call_ws_git(git_fn, "config", "user.name", "Juno Agent", workspace_dir=workspace_dir)
    _call_ws_git(git_fn, "config", "core.autocrlf", "false", workspace_dir=workspace_dir)
    _call_ws_git(git_fn, "add", "-A", workspace_dir=workspace_dir)
    _call_ws_git(git_fn, "commit", "-m", "checkpoint: initial workspace", "--allow-empty", workspace_dir=workspace_dir)


def checkpoint_workspace(label: str, workspace_dir: Optional[Path] = None) -> None:
    """Commits a workspace snapshot pinned strictly to workspace/.git."""
    _ensure_workspace_git(workspace_dir=workspace_dir)
    git_fn = _tools_attr("_git", _git)
    _call_ws_git(git_fn, "add", "-A", workspace_dir=workspace_dir)
    # Always commit (even if empty on 'before') so every mutation has a 1:1 before/after pair
    _call_ws_git(git_fn, "commit", "-m", f"checkpoint: {label}", "--allow-empty", workspace_dir=workspace_dir)


def undo_last_checkpoint() -> str:
    """Rolls back the workspace to the 'before' snapshot of the most recent file edit."""
    git_dir = get_workspace_dir() / ".git"
    if not git_dir.exists():
        return "Nothing to undo: no checkpoints exist yet."

    git_fn = _tools_attr("_git", _git)
    probe = git_fn("rev-parse", "--is-inside-work-tree")
    if probe.returncode != 0 or probe.stdout.strip() != "true":
        return "Nothing to undo: workspace checkpoint repository is uninitialized."

    head_msg = git_fn("log", "-1", "--pretty=format:%s").stdout.strip()
    if not head_msg.startswith("checkpoint:"):
        return "Nothing to undo: no completed agent file edit at HEAD."

    # If HEAD is 'checkpoint: after ...', reset 1 commit to its matching 'before' snapshot.
    # If HEAD is already a 'before' snapshot (from a previous /undo), reset 2 commits to the prior 'before' snapshot.
    steps_back = 1 if head_msg.startswith("checkpoint: after") else 2
    log = git_fn("log", "-n", str(steps_back + 1), "--pretty=format:%h %s")
    commits = [line for line in log.stdout.splitlines() if line.strip()]
    if len(commits) <= steps_back:
        return "Nothing to undo: already at initial workspace state."

    git_fn("reset", "--hard", f"HEAD~{steps_back}")
    git_fn("clean", "-fd")
    return f"Rolled back workspace to checkpoint: {commits[steps_back]}"


def get_head_commit(workspace_dir: Optional[Path] = None) -> str | None:
    """Return the current HEAD commit SHA inside workspace/.git, or None if unavailable."""
    ws_dir = Path(workspace_dir).resolve() if workspace_dir is not None else get_workspace_dir()
    git_dir = ws_dir / ".git"
    if not git_dir.exists():
        return None
    res = _call_ws_git(_tools_attr("_git", _git), "rev-parse", "HEAD", workspace_dir=workspace_dir)
    if res.returncode != 0:
        return None
    return res.stdout.strip() or None


def rollback_to_commit(
    commit_hash: str,
    exclude_factory: bool = True,
    *,
    exclude_juno: bool = False,
    workspace_dir: Optional[Path] = None,
) -> str:
    """Atomically roll back workspace to `commit_hash` and clean untracked files."""
    if not commit_hash or not re.fullmatch(r"[0-9a-fA-F]{7,40}", commit_hash):
        raise ValueError(f"Invalid commit hash: {commit_hash!r}")
    ws_dir = Path(workspace_dir).resolve() if workspace_dir is not None else get_workspace_dir()
    git_dir = ws_dir / ".git"
    if not git_dir.exists():
        return "Nothing to roll back: workspace git repository is uninitialized."
    git_fn = _tools_attr("_git", _git)
    probe = _call_ws_git(git_fn, "rev-parse", "--is-inside-work-tree", workspace_dir=workspace_dir)
    if probe.returncode != 0 or probe.stdout.strip() != "true":
        return "Nothing to roll back: workspace checkpoint repository is uninitialized."

    reset_res = _call_ws_git(git_fn, "reset", "--hard", commit_hash, workspace_dir=workspace_dir)
    if reset_res.returncode != 0:
        raise RuntimeError(f"git reset failed: {reset_res.stderr.strip()}")
    clean_args = ["clean", "-fd"]
    if exclude_factory:
        clean_args.extend(["-e", ".factory/", "-e", ".factory"])
    if exclude_juno:
        clean_args.extend(["-e", ".juno/", "-e", ".juno"])
    _call_ws_git(git_fn, *clean_args, workspace_dir=workspace_dir)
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
    "JUNO_APP_PASSWORD",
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
    target_git_fn = _tools_attr("_target_git", _target_git)
    token = (os.getenv("GITHUB_TOKEN") or os.getenv("GH_TOKEN") or "").strip()
    if token:
        remote_res = target_git_fn(repo_dir, "remote", "get-url", "origin")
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

    ws_root = get_workspace_dir().resolve()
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

    repo_dir = (Path(__file__).resolve().parent.parent if target_repo_dir is None else Path(target_repo_dir)).resolve()
    if not repo_dir.is_dir():
        return {"ok": False, "error": f"Target repository directory does not exist: '{repo_dir}'."}
    if repo_dir == ws_root or repo_dir.is_relative_to(ws_root):
        return {
            "ok": False,
            "error": "Target repository directory cannot be inside the isolated workspace.",
        }

    target_git_fn = _tools_attr("_target_git", _target_git)
    inside_res = target_git_fn(repo_dir, "rev-parse", "--is-inside-work-tree")
    if inside_res.returncode != 0 or inside_res.stdout.strip() != "true":
        return {"ok": False, "error": f"Target directory is not a Git repository: '{repo_dir}'."}

    top_res = target_git_fn(repo_dir, "rev-parse", "--show-toplevel")
    if top_res.returncode != 0 or not top_res.stdout.strip():
        return {"ok": False, "error": f"Unable to determine Git top-level for '{repo_dir}'."}
    if os.path.normcase(str(Path(top_res.stdout.strip()).resolve())) != os.path.normcase(str(repo_dir)):
        return {
            "ok": False,
            "error": f"Target path '{repo_dir}' must be the root of a Git repository.",
        }

    head_verify = target_git_fn(repo_dir, "rev-parse", "--verify", "HEAD")
    if head_verify.returncode != 0:
        return {
            "ok": False,
            "error": "Target repository has no commits yet (unborn HEAD); create an initial commit first.",
        }

    status_res = target_git_fn(repo_dir, "status", "--porcelain")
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

    orig_branch_res = target_git_fn(repo_dir, "symbolic-ref", "--short", "HEAD")
    if orig_branch_res.returncode == 0 and orig_branch_res.stdout.strip():
        original_ref = orig_branch_res.stdout.strip()
    else:
        original_ref = head_verify.stdout.strip()

    branch_exists = (
        target_git_fn(repo_dir, "show-ref", "--verify", "--quiet", f"refs/heads/{branch_name}").returncode
        == 0
    )
    created_new_branch = False
    switched_branch = False
    copied_any = False
    committed = False

    try:
        if branch_exists:
            if original_ref != branch_name:
                co_res = target_git_fn(repo_dir, "checkout", branch_name)
                if co_res.returncode != 0:
                    return {
                        "ok": False,
                        "error": f"Failed to checkout branch '{branch_name}': {co_res.stderr.strip()}",
                    }
                switched_branch = True
        else:
            co_res = target_git_fn(repo_dir, "checkout", "-b", branch_name)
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

        add_res = target_git_fn(repo_dir, "add", "-A")
        if add_res.returncode != 0:
            return {
                "ok": False,
                "error": f"Failed to stage exported files: {add_res.stderr.strip()}",
            }

        commit_args: list[str] = []
        has_name = bool(target_git_fn(repo_dir, "config", "user.name").stdout.strip())
        has_email = bool(target_git_fn(repo_dir, "config", "user.email").stdout.strip())
        if not has_name:
            commit_args.extend(["-c", "user.name=Juno Agent"])
        if not has_email:
            commit_args.extend(["-c", "user.email=agent@juno.local"])
        commit_args.extend(["commit", "-m", commit_msg])

        diff_cached = target_git_fn(repo_dir, "diff", "--cached", "--quiet")
        if diff_cached.returncode == 0:
            commit_args.append("--allow-empty")

        commit_res = target_git_fn(repo_dir, *commit_args)
        if commit_res.returncode != 0:
            err_detail = commit_res.stderr.strip() or commit_res.stdout.strip()
            return {"ok": False, "error": f"Failed to create export commit: {err_detail}"}
        committed = True

        sha_res = target_git_fn(repo_dir, "rev-parse", "HEAD")
        if sha_res.returncode != 0 or not sha_res.stdout.strip():
            return {"ok": False, "error": "Export commit succeeded but failed to resolve HEAD SHA."}
        commit_sha = sha_res.stdout.strip()

        pushed = False
        if push:
            push_res = target_git_fn(repo_dir, "push", "-u", "origin", branch_name)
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
            target_git_fn(repo_dir, "reset", "--hard", "HEAD")
            target_git_fn(repo_dir, "clean", "-fd")
        if switched_branch and original_ref != branch_name:
            target_git_fn(repo_dir, "checkout", original_ref)
            if created_new_branch and not committed:
                target_git_fn(repo_dir, "branch", "-D", branch_name)
