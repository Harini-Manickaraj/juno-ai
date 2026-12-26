"""Unified pytest/unittest detection, execution, and structured summary parsing."""

from __future__ import annotations

import configparser
import os
from pathlib import Path
import posixpath
import re
import site
import subprocess
import sys
import tomllib
from typing import Any, Dict, List, Optional, Tuple

from tooling.sandbox import _is_env_name, _make_safe_env, get_command_timeout

_ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
_EXIT_CODE_LINE_RE = re.compile(r"^Exit Code:\s*(-?\d+)\s*$")

_PYTEST_SUMMARY_LINE_RE = re.compile(
    r"^\s*(?:=+\s*)?"
    r"(no tests ran|\d+\s+(?:passed|failed|errors?|skipped|xfailed|xpassed|warnings?|deselected|reruns?|subtests?\s+passed)(?:,\s*\d+\s+[A-Za-z_ ]+)*)"
    r"(?:\s+in\s+([\d.]+)s?(?:\s*\(\d+:\d{2}:\d{2}\))?)?"
    r"(?:\s*=+)?\s*$",
    re.IGNORECASE | re.MULTILINE,
)
_PYTEST_COUNT_RE = re.compile(
    r"\b(\d+)\s+(passed|failed|errors?|skipped|xfailed|xpassed|warnings?|deselected)\b",
    re.IGNORECASE,
)
_PYTEST_SHORT_SUMMARY_RE = re.compile(
    r"^=+ short test summary info =+\s*\n(.*)",
    re.IGNORECASE | re.MULTILINE | re.DOTALL,
)
_PYTEST_SECTION_RE = re.compile(
    r"^(?:=+\s*(?:FAILURES|ERRORS)\s*=+)",
    re.IGNORECASE | re.MULTILINE,
)
_PYTEST_STATUS_LINE_RE = re.compile(r"^(?:FAILED|ERROR)\s+\S+", re.MULTILINE)
_PYTEST_NO_TESTS_RE = re.compile(r"\bno tests ran\b", re.IGNORECASE)

_UNITTEST_RAN_RE = re.compile(r"^Ran (\d+) tests? in ([\d.]+)s", re.MULTILINE)
_UNITTEST_OK_RE = re.compile(r"^OK(?:\s*\(([^)]+)\))?\s*$", re.MULTILINE)
_UNITTEST_FAILED_RE = re.compile(r"^FAILED\s*\(([^)]+)\)\s*$", re.MULTILINE)
_UNITTEST_COUNT_RE = re.compile(
    r"(failures|errors|skipped|expected\s+failures|unexpected\s+successes)=(\d+)",
    re.IGNORECASE,
)
_UNITTEST_HEADER_RE = re.compile(r"^(?:FAIL|ERROR):\s+", re.MULTILINE)

_TOML_PYTEST_HEADER_RE = re.compile(r"^\s*\[tool\.pytest(?:\.[^\]]+)?\]", re.MULTILINE)
_INI_PYTEST_HEADER_RE = re.compile(r"^\s*\[(?:tool:pytest|pytest)\]", re.IGNORECASE | re.MULTILINE)
_VENV_DIR_NAMES = (".venv", "venv", "env")


def _strip_ansi_and_normalize(text: str) -> str:
    cleaned = _ANSI_RE.sub("", text or "")
    return cleaned.replace("\r\n", "\n").replace("\r", "\n")


def _strip_wrapper_headers(text: str) -> str:
    lines = _strip_ansi_and_normalize(text).splitlines()
    body: List[str] = []
    for idx, line in enumerate(lines):
        stripped = line.strip()
        if idx == 0 and _EXIT_CODE_LINE_RE.match(stripped):
            continue
        if stripped in {"STDOUT:", "STDERR:"}:
            continue
        body.append(line)
    return "\n".join(body).strip()


def _extract_exit_code(text: str, explicit_exit_code: Optional[int]) -> int:
    if explicit_exit_code is not None:
        return int(explicit_exit_code)
    lines = (text or "").splitlines()
    if not lines:
        return -1
    m = _EXIT_CODE_LINE_RE.match(lines[0].strip())
    return int(m.group(1)) if m else -1


def _trim_excerpt(text: str, max_chars: int = 1500) -> str:
    cleaned = (text or "").strip()
    if len(cleaned) <= max_chars:
        return cleaned
    half = max_chars // 2
    return cleaned[:half].rstrip() + f"\n... [{len(cleaned) - max_chars} chars truncated] ...\n" + cleaned[-half:].lstrip()


def _normalize_target_rel(raw: str) -> str:
    cleaned = str(raw or "").strip().replace("\\", "/")
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    cleaned = cleaned.strip("/")
    if not cleaned:
        return ""
    norm = posixpath.normpath(cleaned)
    if norm == ".":
        return ""
    while norm.startswith("./"):
        norm = norm[2:]
    return norm.strip("/")


def _safe_ws_target(ws_root: Path, rel_path: str) -> Path:
    if not rel_path or not rel_path.strip():
        raise ValueError("Target path cannot be empty.")
    root = ws_root.resolve()
    raw_target = root / rel_path
    for parent in [raw_target, *raw_target.parents]:
        if parent == root:
            break
        if parent.is_symlink():
            raise ValueError(f"Access denied: Symlinks are not allowed ({parent.name}).")
    resolved = raw_target.resolve()
    if not resolved.is_relative_to(root):
        raise ValueError(f"Access denied: '{rel_path}' escapes workspace.")
    rel_parts = resolved.relative_to(root).parts
    if any(p.rstrip(". ").casefold() == ".git" for p in rel_parts):
        raise ValueError("Access denied: Direct access to .git metadata is blocked.")
    if any(_is_env_name(p) for p in rel_parts):
        raise ValueError("Access denied: Direct access to .env files is blocked.")
    return resolved


def _is_regular_file(path: Path) -> bool:
    return path.exists() and not path.is_symlink() and path.is_file()


def detect_test_runner(workspace_dir: Path | str) -> str:
    """Detect whether `workspace_dir` is configured for `pytest` or defaults to `unittest`."""
    ws_root = Path(workspace_dir).expanduser().resolve()
    if not ws_root.is_dir():
        return "unittest"

    # 1. Explicit pytest.ini / .pytest.ini
    for ini_name in ("pytest.ini", ".pytest.ini"):
        if _is_regular_file(ws_root / ini_name):
            return "pytest"

    # 2. pyproject.toml containing [tool.pytest] or [tool.pytest.ini_options]
    pyproject = ws_root / "pyproject.toml"
    if _is_regular_file(pyproject):
        try:
            raw = pyproject.read_text(encoding="utf-8", errors="replace")
            try:
                parsed = tomllib.loads(raw)
                tool_cfg = parsed.get("tool")
                if isinstance(tool_cfg, dict) and "pytest" in tool_cfg:
                    return "pytest"
            except tomllib.TOMLDecodeError:
                if _TOML_PYTEST_HEADER_RE.search(raw):
                    return "pytest"
        except OSError:
            pass

    # 3. tox.ini with [pytest]/[tool:pytest] section or pytest command in [testenv*]
    tox_ini = ws_root / "tox.ini"
    if _is_regular_file(tox_ini):
        try:
            raw = tox_ini.read_text(encoding="utf-8", errors="replace")
            parser = configparser.ConfigParser(interpolation=None, strict=False)
            try:
                parser.read_string(raw)
                for sec in parser.sections():
                    sec_low = sec.strip().lower()
                    if sec_low in {"pytest", "tool:pytest"}:
                        return "pytest"
                    if sec_low.startswith("testenv") and parser.has_option(sec, "commands"):
                        commands = parser.get(sec, "commands", fallback="")
                        for line in commands.splitlines():
                            stripped = line.strip()
                            if stripped and not stripped.startswith(("#", ";")):
                                if re.search(r"(?:^|\s)pytest\b", stripped):
                                    return "pytest"
            except configparser.Error:
                if _INI_PYTEST_HEADER_RE.search(raw):
                    return "pytest"
        except OSError:
            pass

    # 4. setup.cfg with [tool:pytest] or [pytest] section
    setup_cfg = ws_root / "setup.cfg"
    if _is_regular_file(setup_cfg):
        try:
            raw = setup_cfg.read_text(encoding="utf-8", errors="replace")
            parser = configparser.ConfigParser(interpolation=None, strict=False)
            try:
                parser.read_string(raw)
                for sec in parser.sections():
                    if sec.strip().lower() in {"tool:pytest", "pytest"}:
                        return "pytest"
            except configparser.Error:
                if _INI_PYTEST_HEADER_RE.search(raw):
                    return "pytest"
        except OSError:
            pass

    return "unittest"


def resolve_workspace_python(workspace_dir: Path | str) -> Tuple[str, Optional[Path]]:
    """Return `(python_executable, venv_dir_or_None)` for `workspace_dir`."""
    ws_root = Path(workspace_dir).expanduser().resolve()
    candidates = (
        ("Scripts", "python.exe"),
        ("bin", "python"),
        ("bin", "python3"),
    )
    for name in _VENV_DIR_NAMES:
        venv_dir = ws_root / name
        if venv_dir.is_symlink() or not venv_dir.is_dir():
            continue
        if not _is_regular_file(venv_dir / "pyvenv.cfg"):
            continue
        for bin_dir, exe_name in candidates:
            py_path = venv_dir / bin_dir / exe_name
            if py_path.is_file():
                return str(py_path), venv_dir
    return sys.executable, None


def _make_runner_env(venv_dir: Optional[Path]) -> Dict[str, str]:
    safe_env = _make_safe_env()
    if venv_dir is None:
        return safe_env
    safe_env["VIRTUAL_ENV"] = str(venv_dir)
    bin_dir = venv_dir / ("Scripts" if os.name == "nt" else "bin")
    if bin_dir.is_dir():
        bin_str = str(bin_dir)
        existing_path = safe_env.get("PATH", "")
        parts = [p for p in existing_path.split(os.pathsep) if p] if existing_path else []
        norm_bin = os.path.normcase(bin_str)
        filtered = [p for p in parts if os.path.normcase(p) != norm_bin]
        safe_env["PATH"] = os.pathsep.join([bin_str, *filtered]) if filtered else bin_str
    return safe_env


def is_pytest_available(
    python_exe: Optional[str] = None,
    *,
    env: Optional[Dict[str, str]] = None,
) -> bool:
    """Return True if `pytest` is importable in `python_exe` under the scrubbed subprocess env."""
    target = python_exe or sys.executable
    probe_env = env if env is not None else _make_safe_env()
    try:
        proc = subprocess.run(
            [target, "-c", "import pytest"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=5,
            env=probe_env,
        )
        return proc.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def _get_pytest_user_site_dir() -> Optional[str]:
    """Return `site.getusersitepackages()` when user site-packages exist and contain `pytest`."""
    if not getattr(site, "ENABLE_USER_SITE", False):
        return None
    try:
        user_site = site.getusersitepackages()
    except Exception:
        return None
    if isinstance(user_site, str) and os.path.isdir(user_site) and (Path(user_site) / "pytest").is_dir():
        return user_site
    return None


def _resolve_pytest_python_and_env(
    py_exe: str,
    safe_env: Dict[str, str],
) -> Tuple[Optional[str], Dict[str, str]]:
    """Find a Python interpreter + scrubbed env where `import pytest` succeeds."""
    if is_pytest_available(py_exe, env=safe_env):
        return py_exe, safe_env
    base_env = _make_safe_env()
    if py_exe != sys.executable and is_pytest_available(sys.executable, env=base_env):
        return sys.executable, base_env
    # When pytest is installed in user site-packages (e.g., Windows `pip install --user`),
    # _make_safe_env() strips APPDATA/HOME/USERPROFILE so Python disables user site discovery.
    # Expose only the user site-packages directory via PYTHONPATH while keeping HOME/USERPROFILE scrubbed.
    user_site = _get_pytest_user_site_dir()
    if user_site:
        user_env = dict(base_env)
        existing_pp = user_env.get("PYTHONPATH", "")
        user_env["PYTHONPATH"] = f"{existing_pp}{os.pathsep}{user_site}" if existing_pp else user_site
        if is_pytest_available(sys.executable, env=user_env):
            return sys.executable, user_env
    return None, safe_env


def is_zero_tests_output(output: str, exit_code: Optional[int] = None) -> bool:
    """Return True when a unittest run discovered zero tests."""
    clean = _strip_ansi_and_normalize(output)
    lower = clean.lower()
    if "ran 0 tests" in lower or "no tests ran" in lower:
        return True
    code = _extract_exit_code(clean, exit_code)
    if code == 5 and "ran " not in lower:
        return True
    return False


def _extract_pytest_failure_output(clean_output: str, max_chars: int = 1500) -> str:
    body = _strip_wrapper_headers(clean_output)
    if not body:
        return ""

    short_m = _PYTEST_SHORT_SUMMARY_RE.search(body)
    if short_m:
        excerpt = short_m.group(0).strip()
        return _trim_excerpt(excerpt, max_chars=max_chars)

    status_lines = [
        line.strip()
        for line in body.splitlines()
        if _PYTEST_STATUS_LINE_RE.match(line.strip())
    ]
    sec_m = _PYTEST_SECTION_RE.search(body)
    if sec_m:
        section_text = body[sec_m.start():].strip()
        if status_lines and len(section_text) > max_chars:
            summary_block = "\n".join(status_lines)
            remaining = max(200, max_chars - len(summary_block) - 2)
            return _trim_excerpt(section_text, max_chars=remaining) + "\n\n" + summary_block
        return _trim_excerpt(section_text, max_chars=max_chars)

    if status_lines:
        return _trim_excerpt("\n".join(status_lines), max_chars=max_chars)

    return _trim_excerpt(body, max_chars=max_chars)


def parse_pytest_output(output: str, exit_code: Optional[int] = None) -> Dict[str, Any]:
    """Parse pytest output into the structured result dictionary expected by the harness and UI."""
    clean = _strip_ansi_and_normalize(output)
    code = _extract_exit_code(clean, exit_code)

    passed = 0
    failed = 0
    errors = 0
    skipped = 0
    duration_s: Optional[float] = None
    summary_line = ""

    # Match bottom-most summary line so printed output inside tests cannot spoof the verdict.
    matches = list(_PYTEST_SUMMARY_LINE_RE.finditer(clean))
    chosen: Optional[re.Match[str]] = None
    for m in reversed(matches):
        headline = m.group(1).strip()
        has_duration = m.group(2) is not None
        if headline.lower() == "no tests ran" or has_duration:
            chosen = m
            break

    if chosen is not None:
        headline = chosen.group(1).strip()
        if chosen.group(2) is not None:
            try:
                duration_s = float(chosen.group(2))
            except ValueError:
                duration_s = None
        summary_line = f"{headline} in {chosen.group(2)}s" if chosen.group(2) is not None else headline
        if headline.lower() != "no tests ran":
            for count_s, label in _PYTEST_COUNT_RE.findall(headline):
                n = int(count_s)
                lbl = label.lower()
                if lbl == "passed":
                    passed = n
                elif lbl == "failed":
                    failed = n
                elif lbl in {"error", "errors"}:
                    errors = n
                elif lbl == "skipped":
                    skipped = n
    elif _PYTEST_NO_TESTS_RE.search(clean):
        summary_line = "no tests ran"

    ok = (
        code == 0
        and chosen is not None
        and passed > 0
        and failed == 0
        and errors == 0
    )

    if ok:
        failure_output = ""
    elif chosen is not None and failed == 0 and errors == 0 and code == 0:
        # e.g., 2 skipped in 0.01s or no tests ran
        failure_output = summary_line or _extract_pytest_failure_output(clean)
    else:
        failure_output = _extract_pytest_failure_output(clean)

    if not summary_line:
        if code == -1 and "timed out" in clean.lower():
            timeout_lines = [ln.strip() for ln in clean.splitlines() if "timed out" in ln.lower()]
            summary_line = timeout_lines[0] if timeout_lines else "Exit Code: -1"
        else:
            summary_line = f"Exit Code: {code}"

    return {
        "runner": "pytest",
        "ok": ok,
        "passed": passed,
        "failed": failed,
        "errors": errors,
        "skipped": skipped,
        "exit_code": code,
        "duration_s": duration_s,
        "failure_output": failure_output,
        "summary": summary_line,
    }


def _extract_unittest_failure_output(clean_output: str, max_chars: int = 1500) -> str:
    body = _strip_wrapper_headers(clean_output)
    if not body:
        return ""
    header_m = _UNITTEST_HEADER_RE.search(body)
    if header_m:
        start = max(0, body.rfind("====", 0, header_m.start()))
        return _trim_excerpt(body[start:].strip(), max_chars=max_chars)
    return _trim_excerpt(body, max_chars=max_chars)


def parse_unittest_output(output: str, exit_code: Optional[int] = None) -> Dict[str, Any]:
    """Parse unittest output into the same structured result dictionary as `parse_pytest_output`."""
    clean = _strip_ansi_and_normalize(output)
    code = _extract_exit_code(clean, exit_code)

    ran_m = _UNITTEST_RAN_RE.search(clean)
    total = int(ran_m.group(1)) if ran_m else None
    duration_s = float(ran_m.group(2)) if ran_m else None

    failed = 0
    errors = 0
    skipped = 0
    xfail = 0
    xpass = 0
    detail = ""

    fail_m = _UNITTEST_FAILED_RE.search(clean)
    ok_m = _UNITTEST_OK_RE.search(clean)
    if fail_m:
        detail = fail_m.group(1).strip()
    elif ok_m and ok_m.group(1):
        detail = ok_m.group(1).strip()

    if detail:
        for key, count_s in _UNITTEST_COUNT_RE.findall(detail):
            n = int(count_s)
            norm_k = " ".join(key.lower().split())
            if norm_k == "failures":
                failed = n
            elif norm_k == "errors":
                errors = n
            elif norm_k == "skipped":
                skipped = n
            elif norm_k == "expected failures":
                xfail = n
            elif norm_k == "unexpected successes":
                xpass = n

    if total is not None and (ok_m is not None or fail_m is not None):
        passed = max(0, total - failed - errors - skipped - xfail - xpass)
    else:
        passed = 0

    lower = clean.lower()
    has_disallowed_skip_or_xfail = bool(
        re.search(r"^\s*(?:ok|failed)\s*\([^)]*(?:skipped=|expected\s+failures=)", lower, re.MULTILINE)
    )
    ok = (
        code == 0
        and total is not None
        and total >= 1
        and "ran 0 tests" not in lower
        and "no tests ran" not in lower
        and not has_disallowed_skip_or_xfail
        and bool(re.search(r"^OK\s*$", clean, re.MULTILINE))
    )

    if ran_m:
        verdict = (
            f"FAILED ({detail})"
            if fail_m
            else (f"OK ({detail})" if (ok_m and detail) else ("OK" if ok_m else f"Exit Code: {code}"))
        )
        summary_line = f"Ran {total} {'test' if total == 1 else 'tests'} in {ran_m.group(2)}s — {verdict}"
    elif code == -1 and "timed out" in lower:
        timeout_lines = [ln.strip() for ln in clean.splitlines() if "timed out" in ln.lower()]
        summary_line = timeout_lines[0] if timeout_lines else "Exit Code: -1"
    else:
        summary_line = f"Exit Code: {code}"

    failure_output = "" if ok else _extract_unittest_failure_output(clean)

    return {
        "runner": "unittest",
        "ok": ok,
        "passed": passed,
        "failed": failed,
        "errors": errors,
        "skipped": skipped,
        "exit_code": code,
        "duration_s": duration_s,
        "failure_output": failure_output,
        "summary": summary_line,
    }


def parse_test_output(
    output: str,
    *,
    runner: Optional[str] = None,
    exit_code: Optional[int] = None,
) -> Dict[str, Any]:
    """Parse pytest or unittest output into a unified structured result dictionary."""
    chosen = runner
    if chosen is None:
        clean = _strip_ansi_and_normalize(output)
        if _UNITTEST_RAN_RE.search(clean) or _UNITTEST_OK_RE.search(clean) or _UNITTEST_FAILED_RE.search(clean):
            chosen = "unittest"
        elif _PYTEST_SUMMARY_LINE_RE.search(clean) or _PYTEST_SHORT_SUMMARY_RE.search(clean) or _PYTEST_NO_TESTS_RE.search(clean):
            chosen = "pytest"
        else:
            chosen = "unittest"
    if chosen == "pytest":
        return parse_pytest_output(output, exit_code=exit_code)
    return parse_unittest_output(output, exit_code=exit_code)


def _validate_targets(
    ws_root: Path,
    targets: Optional[List[str]],
    *,
    full: bool,
    allow_node_ids: bool,
) -> List[str]:
    if full or not targets:
        return []
    selected: List[str] = []
    for raw_t in targets:
        cleaned = str(raw_t or "").strip()
        if not cleaned or cleaned.startswith("-") or "\x00" in cleaned or "\n" in cleaned or "\r" in cleaned:
            continue
        if "::" in cleaned:
            file_part, node_suffix = cleaned.split("::", 1)
            if not node_suffix or node_suffix.startswith("-"):
                continue
        else:
            file_part, node_suffix = cleaned, ""
        norm_file = _normalize_target_rel(file_part)
        if not norm_file or norm_file.startswith("-"):
            continue
        try:
            resolved_t = _safe_ws_target(ws_root, norm_file)
        except ValueError:
            continue
        if allow_node_ids:
            if node_suffix:
                if resolved_t.is_file():
                    selected.append(f"{norm_file}::{node_suffix}")
            elif resolved_t.is_file() or resolved_t.is_dir():
                selected.append(norm_file)
        elif resolved_t.is_file():
            selected.append(norm_file)
    return selected


def _exec_test_command(
    cmd: List[str],
    ws_root: Path,
    env: Dict[str, str],
    timeout_sec: int,
) -> Tuple[str, int]:
    try:
        res = subprocess.run(
            cmd,
            cwd=str(ws_root),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=timeout_sec,
            env=env,
        )
        output = f"Exit Code: {res.returncode}\n"
        if res.stdout:
            output += f"STDOUT:\n{res.stdout}\n"
        if res.stderr:
            output += f"STDERR:\n{res.stderr}\n"
        return output, res.returncode
    except subprocess.TimeoutExpired:
        return f"Exit Code: -1\nError: Test run timed out after {timeout_sec} seconds.", -1
    except Exception as exc:
        return f"Exit Code: -1\nError running tests: {exc}", -1


def run_workspace_tests(
    workspace_dir: Path | str,
    targets: Optional[List[str]] = None,
    *,
    full: bool = False,
    timeout_sec: Optional[int] = None,
) -> Dict[str, Any]:
    """Auto-detect pytest/unittest, run selected or full tests in the active env, and parse results."""
    ws_root = Path(workspace_dir).expanduser().resolve()
    timeout = int(timeout_sec) if timeout_sec is not None else get_command_timeout(60)
    runner = detect_test_runner(ws_root)
    py_exe, venv_dir = resolve_workspace_python(ws_root)
    safe_env = _make_runner_env(venv_dir)
    fallback_from: Optional[str] = None

    if runner == "pytest":
        resolved_py, resolved_env = _resolve_pytest_python_and_env(py_exe, safe_env)
        if resolved_py is None:
            err_msg = "Exit Code: -1\nError: pytest is not installed in the active Python environment."
            parsed = parse_pytest_output(err_msg, exit_code=-1)
            return {
                **parsed,
                "errors": max(1, parsed["errors"]),
                "failure_output": "pytest is not installed in the active Python environment.",
                "targets": [],
                "output": err_msg,
                "command": [py_exe, "-m", "pytest", "-q"],
                "fallback_from": None,
            }
        py_exe, safe_env = resolved_py, resolved_env
        selected = _validate_targets(ws_root, targets, full=full, allow_node_ids=True)
        cmd = [py_exe, "-m", "pytest", "-q", *selected] if (selected and not full) else [py_exe, "-m", "pytest", "-q"]
        effective_targets = selected if (selected and not full) else ["all"]
        output, exit_code = _exec_test_command(cmd, ws_root, safe_env, timeout)
        parsed = parse_pytest_output(output, exit_code=exit_code)
    else:
        selected = _validate_targets(ws_root, targets, full=full, allow_node_ids=False)
        cmd = (
            [py_exe, "-m", "unittest", "-v", *selected]
            if (selected and not full)
            else [py_exe, "-m", "unittest", "discover", "-v"]
        )
        effective_targets = selected if (selected and not full) else ["discover"]
        output, exit_code = _exec_test_command(cmd, ws_root, safe_env, timeout)
        parsed = parse_unittest_output(output, exit_code=exit_code)

        # Fallback to pytest when unittest discovers 0 tests and pytest is available.
        if is_zero_tests_output(output, exit_code=exit_code):
            fb_py, fb_env = _resolve_pytest_python_and_env(py_exe, safe_env)
            if fb_py is not None:
                fb_targets = _validate_targets(ws_root, targets, full=full, allow_node_ids=True)
                fb_cmd = (
                    [fb_py, "-m", "pytest", "-q", *fb_targets]
                    if (fb_targets and not full)
                    else [fb_py, "-m", "pytest", "-q"]
                )
                fb_output, fb_exit_code = _exec_test_command(fb_cmd, ws_root, fb_env, timeout)
                fb_parsed = parse_pytest_output(fb_output, exit_code=fb_exit_code)
                fb_total = fb_parsed["passed"] + fb_parsed["failed"] + fb_parsed["errors"] + fb_parsed["skipped"]
                if fb_total > 0:
                    runner = "pytest"
                    cmd = fb_cmd
                    output = fb_output
                    parsed = fb_parsed
                    effective_targets = fb_targets if (fb_targets and not full) else ["all"]
                    fallback_from = "unittest"

    return {
        **parsed,
        "runner": runner,
        "targets": effective_targets,
        "output": output,
        "command": cmd,
        "fallback_from": fallback_from,
    }
