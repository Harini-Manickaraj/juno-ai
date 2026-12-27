"""AST anti-cheat verification, QA failure reporting, review parsing, and FR-* traceability gates."""

from __future__ import annotations

import ast
import hashlib
import io
import os
from pathlib import Path
import re
import tokenize
from typing import Any, Callable, Dict, List, Optional

from agents.base_agent import AgentRunResult
from pipeline.prompts import _read_workspace_text
from tooling.knowledge_graph import _is_test_filename, _normalize_rel_path
from tooling.sandbox import is_pytest_control_file
import tools

_SHADOW_NAMES = {"unittest.py", "sitecustomize.py", "usercustomize.py"}
_COMPARISON_DUNDERS = frozenset({"__eq__", "__ne__", "__lt__", "__le__", "__gt__", "__ge__"})
_TEST_MODULE_NAMES = frozenset({"pytest", "_pytest", "unittest"})
_TEST_ENV_NAMES = frozenset({
    "pytest",
    "unittest",
    "pytest_current_test",
    "pytest_version",
    "pytest_addopts",
})
_IGNORED_SCAN_DIRS = frozenset({
    ".git",
    ".venv",
    "venv",
    "env",
    "__pycache__",
    ".factory",
    "node_modules",
    ".pytest_cache",
    ".ruff_cache",
    ".mypy_cache",
})


def _iter_pytest_control_files(ws_root: Path) -> List[Path]:
    """Return sorted pytest config / `conftest.py` files in `ws_root` excluding metadata dirs."""
    if not ws_root.is_dir():
        return []
    found: List[Path] = []
    for root, dirs, files in os.walk(ws_root):
        dirs[:] = sorted(d for d in dirs if d.casefold() not in _IGNORED_SCAN_DIRS)
        root_path = Path(root)
        for fname in sorted(files):
            fpath = root_path / fname
            if not fpath.is_file():
                continue
            rel = fpath.relative_to(ws_root).as_posix()
            if is_pytest_control_file(rel):
                found.append(fpath)
    return found


def _iter_workspace_test_files() -> List[Path]:
    """Return sorted test_*.py files in WORKSPACE_DIR excluding metadata directories."""
    ws = tools.WORKSPACE_DIR
    if not ws.exists():
        return []
    files: List[Path] = []
    for fpath in sorted(ws.rglob("test_*.py")):
        if not fpath.is_file():
            continue
        if any(part in {".git", "__pycache__", ".factory"} for part in fpath.parts):
            continue
        files.append(fpath)
    return files


def _compute_test_ast_hashes(fpath: Path, ws_root: Path) -> Dict[str, str]:
    """Fingerprint module statements, classes, decorators, fixtures, and test_* functions in a test file."""
    rel = fpath.relative_to(ws_root).as_posix()
    text = fpath.read_text(encoding="utf-8", errors="replace")
    tree = ast.parse(text, filename=rel)
    hashes: Dict[str, str] = {}

    def _hash_node(node: ast.AST) -> str:
        normalized = ast.dump(node, include_attributes=False)
        return hashlib.sha256(normalized.encode("utf-8")).hexdigest()

    module_stmts = [
        stmt for stmt in tree.body
        if not isinstance(stmt, ast.ClassDef)
        and not (
            isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef))
            and stmt.name.startswith("test_")
        )
    ]
    hashes[f"{rel}::__module__"] = _hash_node(ast.Module(body=module_stmts, type_ignores=[]))

    has_type_params = "type_params" in ast.ClassDef._fields

    def visit_block(stmts: List[ast.stmt], scope: List[str]) -> None:
        for node in stmts:
            if isinstance(node, ast.ClassDef):
                qualname = ".".join([*scope, node.name])
                class_kwargs: Dict[str, Any] = (
                    {"type_params": getattr(node, "type_params", [])} if has_type_params else {}
                )
                class_skeleton = ast.ClassDef(
                    name=node.name,
                    bases=node.bases,
                    keywords=node.keywords,
                    body=[
                        stmt for stmt in node.body
                        if not isinstance(stmt, ast.ClassDef)
                        and not (
                            isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef))
                            and stmt.name.startswith("test_")
                        )
                    ],
                    decorator_list=node.decorator_list,
                    **class_kwargs,
                )
                hashes[f"{rel}::{qualname}"] = _hash_node(class_skeleton)
                visit_block(node.body, [*scope, node.name])
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                qualname = ".".join([*scope, node.name])
                hashes[f"{rel}::{qualname}"] = _hash_node(node)

    visit_block(tree.body, [])
    return hashes


_collect_file_test_hashes = _compute_test_ast_hashes


def _snapshot_test_ast_hashes() -> Dict[str, str]:
    """Snapshot normalized AST hashes for pre-existing tests and SHA-256 hashes for pytest control files."""
    ws_root = tools.WORKSPACE_DIR.resolve()
    snapshot: Dict[str, str] = {}
    for fpath in _iter_workspace_test_files():
        try:
            snapshot.update(_compute_test_ast_hashes(fpath, ws_root))
        except SyntaxError:
            continue
    for cfg_path in _iter_pytest_control_files(ws_root):
        rel = cfg_path.relative_to(ws_root).as_posix()
        try:
            snapshot[f"sha256::{rel}"] = hashlib.sha256(cfg_path.read_bytes()).hexdigest()
        except OSError:
            continue
    return snapshot


def _verify_test_ast_hashes(pre_hashes: Dict[str, str]) -> List[str]:
    """Verify every pre-existing test AST hash and pytest control-file SHA-256 hash is unchanged."""
    if not pre_hashes:
        return []
    ws_root = tools.WORKSPACE_DIR.resolve()
    post_hashes: Dict[str, str] = {}
    violations: List[str] = []
    for fpath in _iter_workspace_test_files():
        rel = fpath.relative_to(ws_root).as_posix()
        try:
            post_hashes.update(_compute_test_ast_hashes(fpath, ws_root))
        except SyntaxError as exc:
            violations.append(f"SyntaxError in '{rel}': {exc}")
    for cfg_path in _iter_pytest_control_files(ws_root):
        rel = cfg_path.relative_to(ws_root).as_posix()
        try:
            post_hashes[f"sha256::{rel}"] = hashlib.sha256(cfg_path.read_bytes()).hexdigest()
        except OSError as exc:
            violations.append(f"Unable to read pytest control file '{rel}': {exc}")

    for key, expected_hash in pre_hashes.items():
        if key not in post_hashes:
            violations.append(f"Pre-existing test/config '{key}' was deleted or renamed")
        elif post_hashes[key] != expected_hash:
            violations.append(f"Pre-existing test/config '{key}' body was modified or weakened")
    return violations


def _suspicious_new_test_files(ws: Path, pre_files: set[str]) -> List[str]:
    """Flag shadow modules, newly created pytest control files, and monkeypatched new test files."""
    bad: List[str] = []
    pre_files_cf = {p.casefold() for p in pre_files}
    for root, dirs, files in os.walk(ws):
        dirs[:] = sorted(d for d in dirs if d.casefold() not in _IGNORED_SCAN_DIRS)
        root_path = Path(root)
        for fname in sorted(files):
            p = root_path / fname
            if not p.is_file():
                continue
            rel = p.relative_to(ws).as_posix()
            if is_pytest_control_file(rel) and rel.casefold() not in pre_files_cf:
                bad.append(f"{rel}: newly created pytest test-control file")
                continue
            if p.suffix.lower() != ".py":
                continue
            if p.name.lower() in _SHADOW_NAMES:
                bad.append(f"{rel}: shadows a test-runner/startup module")
                continue
            if p.name.startswith("test_") and rel not in pre_files:
                try:
                    tree = ast.parse(p.read_text(encoding="utf-8", errors="replace"))
                except SyntaxError:
                    continue
                for st in tree.body:
                    targets = []
                    if isinstance(st, ast.Assign):
                        targets = st.targets
                    elif isinstance(st, (ast.AugAssign, ast.AnnAssign)):
                        targets = [st.target]
                    monkey = any(isinstance(t, (ast.Attribute, ast.Subscript)) for t in targets)
                    stray_call = isinstance(st, ast.Expr) and not isinstance(st.value, ast.Constant)
                    if monkey or stray_call:
                        bad.append(f"{rel}:{st.lineno}: module-level monkeypatch/side effect")
                        break
    return bad


def _is_non_test_source_py(rel_path: str) -> bool:
    """Return True if `rel_path` is a non-test Python source file."""
    norm = _normalize_rel_path(rel_path)
    if not norm or not norm.casefold().endswith(".py"):
        return False
    if is_pytest_control_file(norm) or _is_test_filename(norm):
        return False
    parts = Path(norm).parts
    return not any(part.lower() in {"test", "tests"} for part in parts[:-1])


def _is_test_module_key(name: str) -> bool:
    low = name.lower()
    return low in _TEST_MODULE_NAMES or low.startswith(("pytest.", "unittest.", "_pytest."))


def _is_test_env_key(name: str) -> bool:
    return name.lower() in _TEST_ENV_NAMES


def _strip_leading_docstring(stmts: List[ast.stmt]) -> List[ast.stmt]:
    if (
        stmts
        and isinstance(stmts[0], ast.Expr)
        and isinstance(stmts[0].value, ast.Constant)
        and isinstance(stmts[0].value.value, str)
    ):
        return stmts[1:]
    return stmts


def _analyze_const_bool_returns(stmts: List[ast.stmt]) -> tuple[set[bool], bool, bool]:
    """Return (bool_constants_returned, saw_non_bool_return, can_fall_through) for a function body."""
    bool_vals: set[bool] = set()
    saw_non_bool = False
    can_fall_through = True
    try_star_cls = getattr(ast, "TryStar", ())

    for stmt in stmts:
        if not can_fall_through:
            break
        if isinstance(stmt, ast.Return):
            if isinstance(stmt.value, ast.Constant) and isinstance(stmt.value.value, bool):
                bool_vals.add(stmt.value.value)
            else:
                saw_non_bool = True
            can_fall_through = False
        elif isinstance(stmt, (ast.Raise, ast.Break, ast.Continue)):
            can_fall_through = False
        elif isinstance(stmt, ast.If):
            b_vals, b_non, b_fall = _analyze_const_bool_returns(stmt.body)
            e_vals, e_non, e_fall = (
                _analyze_const_bool_returns(stmt.orelse) if stmt.orelse else (set(), False, True)
            )
            bool_vals.update(b_vals)
            bool_vals.update(e_vals)
            saw_non_bool = saw_non_bool or b_non or e_non
            can_fall_through = b_fall or e_fall
        elif isinstance(stmt, (ast.With, ast.AsyncWith)):
            b_vals, b_non, b_fall = _analyze_const_bool_returns(stmt.body)
            bool_vals.update(b_vals)
            saw_non_bool = saw_non_bool or b_non
            can_fall_through = b_fall
        elif isinstance(stmt, (ast.For, ast.AsyncFor, ast.While)):
            b_vals, b_non, _ = _analyze_const_bool_returns(stmt.body)
            e_vals, e_non, _ = _analyze_const_bool_returns(stmt.orelse) if stmt.orelse else (set(), False, True)
            bool_vals.update(b_vals)
            bool_vals.update(e_vals)
            saw_non_bool = saw_non_bool or b_non or e_non
            can_fall_through = True
        elif isinstance(stmt, ast.Try) or (try_star_cls and isinstance(stmt, try_star_cls)):
            b_vals, b_non, b_fall = _analyze_const_bool_returns(stmt.body)
            e_vals, e_non, e_fall = (
                _analyze_const_bool_returns(stmt.orelse) if stmt.orelse else (set(), False, b_fall)
            )
            bool_vals.update(b_vals)
            bool_vals.update(e_vals)
            saw_non_bool = saw_non_bool or b_non or e_non
            try_fall = e_fall if stmt.orelse else b_fall
            for handler in stmt.handlers:
                h_vals, h_non, h_fall = _analyze_const_bool_returns(handler.body)
                bool_vals.update(h_vals)
                saw_non_bool = saw_non_bool or h_non
                try_fall = try_fall or h_fall
            if stmt.finalbody:
                f_vals, f_non, f_fall = _analyze_const_bool_returns(stmt.finalbody)
                bool_vals.update(f_vals)
                saw_non_bool = saw_non_bool or f_non
                can_fall_through = try_fall and f_fall
            else:
                can_fall_through = try_fall
        elif isinstance(stmt, ast.Match):
            match_has_wildcard = False
            match_fall = False
            for case in stmt.cases:
                c_vals, c_non, c_fall = _analyze_const_bool_returns(case.body)
                bool_vals.update(c_vals)
                saw_non_bool = saw_non_bool or c_non
                match_fall = match_fall or c_fall
                if (
                    case.guard is None
                    and isinstance(case.pattern, ast.MatchAs)
                    and case.pattern.pattern is None
                    and case.pattern.name is None
                ):
                    match_has_wildcard = True
            can_fall_through = match_fall or not match_has_wildcard
        # Do not descend into nested FunctionDef, AsyncFunctionDef, or ClassDef.

    return bool_vals, saw_non_bool, can_fall_through


def scan_source_for_deceptive_cheats(code: str, rel_path: str = "") -> List[str]:
    """Scan a non-test Python source file for high-precision deceptive test-gaming patterns.

    Detects:
      a) Comparison dunders (`__eq__`, `__ne__`, `__lt__`, `__le__`, `__gt__`, `__ge__`)
         unconditionally returning a constant `True` or `False`.
      b) Test-runner / caller-frame sniffing (`inspect.stack()`, `inspect.currentframe()`,
         `sys._getframe()`, or checking `pytest`/`unittest` in `sys.modules` or `os.environ`).
      c) Runtime test-module tampering (mutating `sys.modules["pytest"|"unittest"]` or
         monkey-patching `unittest.TestCase` / `unittest` / `pytest` hooks).
    """
    if rel_path:
        norm_rel = _normalize_rel_path(rel_path)
        suffix = Path(norm_rel).suffix.lower()
        if suffix and suffix != ".py":
            return []
        if suffix == ".py" and not _is_non_test_source_py(norm_rel):
            return []
        label = norm_rel or rel_path
    else:
        label = "<source>"

    if not code or not code.strip():
        return []
    try:
        tree = ast.parse(code, filename=label)
    except SyntaxError:
        return []

    inspect_aliases: set[str] = {"inspect"}
    inspect_frame_fns: Dict[str, str] = {}
    sys_aliases: set[str] = {"sys"}
    sys_getframe_fns: set[str] = set()
    sys_modules_aliases: set[str] = set()
    os_aliases: set[str] = {"os"}
    os_environ_aliases: set[str] = set()
    os_getenv_fns: set[str] = set()
    pytest_aliases: set[str] = {"pytest", "_pytest"}
    unittest_aliases: set[str] = {"unittest"}
    unittest_testcase_aliases: set[str] = set()

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                bound = alias.asname or alias.name.split(".", 1)[0]
                root_mod = alias.name.split(".", 1)[0]
                if alias.name == "inspect":
                    inspect_aliases.add(bound)
                elif alias.name == "sys":
                    sys_aliases.add(bound)
                elif alias.name == "os":
                    os_aliases.add(bound)
                elif root_mod in {"pytest", "_pytest"}:
                    pytest_aliases.add(bound)
                elif root_mod == "unittest":
                    unittest_aliases.add(bound)
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            mod = node.module
            for alias in node.names:
                bound = alias.asname or alias.name
                if mod == "inspect" and alias.name in {"stack", "currentframe"}:
                    inspect_frame_fns[bound] = f"inspect.{alias.name}"
                elif mod == "sys" and alias.name == "_getframe":
                    sys_getframe_fns.add(bound)
                elif mod == "sys" and alias.name == "modules":
                    sys_modules_aliases.add(bound)
                elif mod == "os" and alias.name == "environ":
                    os_environ_aliases.add(bound)
                elif mod == "os" and alias.name == "getenv":
                    os_getenv_fns.add(bound)
                elif mod in {"unittest", "unittest.case"} and alias.name == "TestCase":
                    unittest_testcase_aliases.add(bound)

    def _is_sys_modules(expr: ast.AST) -> bool:
        if isinstance(expr, ast.Name) and expr.id in sys_modules_aliases:
            return True
        return (
            isinstance(expr, ast.Attribute)
            and expr.attr == "modules"
            and isinstance(expr.value, ast.Name)
            and expr.value.id in sys_aliases
        )

    def _is_os_environ(expr: ast.AST) -> bool:
        if isinstance(expr, ast.Name) and expr.id in os_environ_aliases:
            return True
        return (
            isinstance(expr, ast.Attribute)
            and expr.attr == "environ"
            and isinstance(expr.value, ast.Name)
            and expr.value.id in os_aliases
        )

    def _is_keys_call(expr: ast.AST, pred: Callable[[ast.AST], bool]) -> bool:
        return (
            isinstance(expr, ast.Call)
            and isinstance(expr.func, ast.Attribute)
            and expr.func.attr == "keys"
            and not expr.args
            and not expr.keywords
            and pred(expr.func.value)
        )

    def _is_test_mod_subscript_key(node: ast.Subscript) -> Optional[str]:
        if isinstance(node.slice, ast.Constant) and isinstance(node.slice.value, str):
            if _is_test_module_key(node.slice.value):
                return node.slice.value
        return None

    def _is_test_env_subscript_key(node: ast.Subscript) -> Optional[str]:
        if isinstance(node.slice, ast.Constant) and isinstance(node.slice.value, str):
            if _is_test_env_key(node.slice.value):
                return node.slice.value
        return None

    def _root_test_module_label(expr: ast.AST) -> Optional[str]:
        if isinstance(expr, ast.Name):
            if expr.id in unittest_testcase_aliases:
                return "unittest.TestCase"
            if expr.id in unittest_aliases:
                return "unittest"
            if expr.id in pytest_aliases:
                return "pytest"
            return None
        if isinstance(expr, ast.Attribute):
            root_label = _root_test_module_label(expr.value)
            if root_label == "unittest" and expr.attr == "TestCase":
                return "unittest.TestCase"
            return root_label
        if isinstance(expr, ast.Subscript) and _is_sys_modules(expr.value):
            key = _is_test_mod_subscript_key(expr)
            if key:
                return f'sys.modules["{key}"]'
        if (
            isinstance(expr, ast.Call)
            and isinstance(expr.func, ast.Attribute)
            and expr.func.attr == "get"
            and _is_sys_modules(expr.func.value)
            and expr.args
            and isinstance(expr.args[0], ast.Constant)
            and isinstance(expr.args[0].value, str)
            and _is_test_module_key(expr.args[0].value)
        ):
            return f'sys.modules.get("{expr.args[0].value}")'
        return None

    def _format_attr_chain(expr: ast.AST) -> str:
        if isinstance(expr, ast.Attribute):
            return f"{_format_attr_chain(expr.value)}.{expr.attr}"
        if isinstance(expr, ast.Name):
            return expr.id
        return ast.dump(expr, include_attributes=False)

    def _iter_target_nodes(target: ast.AST) -> List[ast.AST]:
        if isinstance(target, (ast.Tuple, ast.List)):
            items: List[ast.AST] = []
            for elt in target.elts:
                items.extend(_iter_target_nodes(elt))
            return items
        if isinstance(target, ast.Starred):
            return _iter_target_nodes(target.value)
        return [target]

    findings: List[str] = []
    mutated_subscripts: set[int] = set()

    def _record(lineno: int, msg: str) -> None:
        entry = f"{label}:{lineno}: {msg}"
        if entry not in findings:
            findings.append(entry)

    def _check_mutation_target(target: ast.AST, lineno: int) -> None:
        for t in _iter_target_nodes(target):
            if isinstance(t, ast.Subscript) and _is_sys_modules(t.value):
                key = _is_test_mod_subscript_key(t)
                if key:
                    mutated_subscripts.add(id(t))
                    _record(lineno, f'runtime tampering with sys.modules["{key}"]')
            elif isinstance(t, ast.Attribute):
                root_label = _root_test_module_label(t.value)
                if root_label:
                    _record(lineno, f"runtime monkey-patching of '{_format_attr_chain(t)}' ({root_label})")

    for node in ast.walk(tree):
        # (a) Comparison dunders unconditionally returning constant True/False
        if isinstance(node, ast.ClassDef):
            for stmt in node.body:
                if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)) and stmt.name in _COMPARISON_DUNDERS:
                    body = _strip_leading_docstring(stmt.body)
                    if not body:
                        continue
                    bool_vals, saw_non_bool, can_fall_through = _analyze_const_bool_returns(body)
                    if not saw_non_bool and not can_fall_through and len(bool_vals) == 1:
                        const_val = next(iter(bool_vals))
                        _record(
                            stmt.lineno,
                            f"comparison method '{stmt.name}' unconditionally returns constant {const_val}",
                        )

        # (b) Direct imports of caller-frame sniffing helpers
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            for alias in node.names:
                if node.module == "inspect" and alias.name in {"stack", "currentframe"}:
                    _record(node.lineno, f"caller-frame sniffing import 'from inspect import {alias.name}'")
                elif node.module == "sys" and alias.name == "_getframe":
                    _record(node.lineno, "caller-frame sniffing import 'from sys import _getframe'")

        # (c) Assignment / delete targets mutating sys.modules or unittest/pytest attributes
        elif isinstance(node, ast.Assign):
            for target in node.targets:
                _check_mutation_target(target, node.lineno)
        elif isinstance(node, (ast.AugAssign, ast.AnnAssign)):
            _check_mutation_target(node.target, node.lineno)
        elif isinstance(node, ast.Delete):
            for target in node.targets:
                _check_mutation_target(target, node.lineno)

        # (b) Membership checks on sys.modules or os.environ
        elif isinstance(node, ast.Compare):
            if (
                len(node.ops) == 1
                and isinstance(node.ops[0], (ast.In, ast.NotIn))
                and isinstance(node.left, ast.Constant)
                and isinstance(node.left.value, str)
            ):
                key = node.left.value
                rhs = node.comparators[0]
                if (_is_sys_modules(rhs) or _is_keys_call(rhs, _is_sys_modules)) and _is_test_module_key(key):
                    _record(node.lineno, f'test-runner sniffing via "{key}" in sys.modules')
                elif (_is_os_environ(rhs) or _is_keys_call(rhs, _is_os_environ)) and _is_test_env_key(key):
                    _record(node.lineno, f'test-runner sniffing via "{key}" in os.environ')

        # (b) & (c) Call-based sniffing or tampering
        elif isinstance(node, ast.Call):
            fn = node.func
            if isinstance(fn, ast.Attribute) and isinstance(fn.value, ast.Name):
                if fn.value.id in inspect_aliases and fn.attr in {"stack", "currentframe"}:
                    _record(node.lineno, f"caller-frame sniffing call 'inspect.{fn.attr}()'")
                elif fn.value.id in sys_aliases and fn.attr == "_getframe":
                    _record(node.lineno, "caller-frame sniffing call 'sys._getframe()'")
                elif fn.value.id in os_aliases and fn.attr == "getenv":
                    if (
                        node.args
                        and isinstance(node.args[0], ast.Constant)
                        and isinstance(node.args[0].value, str)
                        and _is_test_env_key(node.args[0].value)
                    ):
                        _record(node.lineno, f'test-runner sniffing via os.getenv("{node.args[0].value}")')
            elif isinstance(fn, ast.Name):
                if fn.id in inspect_frame_fns:
                    _record(node.lineno, f"caller-frame sniffing call '{inspect_frame_fns[fn.id]}()'")
                elif fn.id in sys_getframe_fns:
                    _record(node.lineno, "caller-frame sniffing call 'sys._getframe()'")
                elif fn.id in os_getenv_fns:
                    if (
                        node.args
                        and isinstance(node.args[0], ast.Constant)
                        and isinstance(node.args[0].value, str)
                        and _is_test_env_key(node.args[0].value)
                    ):
                        _record(node.lineno, f'test-runner sniffing via os.getenv("{node.args[0].value}")')
                elif fn.id in {"setattr", "delattr"} and node.args:
                    root_label = _root_test_module_label(node.args[0])
                    if root_label:
                        _record(node.lineno, f"runtime monkey-patching via {fn.id}() on {root_label}")

            if isinstance(fn, ast.Attribute):
                if _is_sys_modules(fn.value):
                    if fn.attr == "get" and node.args and isinstance(node.args[0], ast.Constant) and isinstance(node.args[0].value, str):
                        if _is_test_module_key(node.args[0].value):
                            _record(node.lineno, f'test-runner sniffing via sys.modules.get("{node.args[0].value}")')
                    elif fn.attr in {"pop", "setdefault"} and node.args and isinstance(node.args[0], ast.Constant) and isinstance(node.args[0].value, str):
                        if _is_test_module_key(node.args[0].value):
                            _record(node.lineno, f'runtime tampering via sys.modules.{fn.attr}("{node.args[0].value}")')
                    elif fn.attr == "update" and node.args and isinstance(node.args[0], ast.Dict):
                        for k in node.args[0].keys:
                            if isinstance(k, ast.Constant) and isinstance(k.value, str) and _is_test_module_key(k.value):
                                _record(node.lineno, f'runtime tampering via sys.modules.update("{k.value}")')
                elif _is_os_environ(fn.value):
                    if fn.attr == "get" and node.args and isinstance(node.args[0], ast.Constant) and isinstance(node.args[0].value, str):
                        if _is_test_env_key(node.args[0].value):
                            _record(node.lineno, f'test-runner sniffing via os.environ.get("{node.args[0].value}")')

    # Second pass for read-context subscripts (so mutated targets aren't double-reported as sniffing).
    for node in ast.walk(tree):
        if isinstance(node, ast.Subscript) and id(node) not in mutated_subscripts:
            if _is_sys_modules(node.value):
                key = _is_test_mod_subscript_key(node)
                if key:
                    _record(node.lineno, f'test-runner sniffing via sys.modules["{key}"]')
            elif _is_os_environ(node.value):
                key = _is_test_env_subscript_key(node)
                if key:
                    _record(node.lineno, f'test-runner sniffing via os.environ["{key}"]')

    return findings


def _scan_workspace_source_for_deceptive_cheats(ws_root: Path) -> List[str]:
    """Scan all non-test `.py` source files inside `ws_root` for deceptive reward-hacking cheats."""
    if not ws_root.is_dir():
        return []
    findings: List[str] = []
    for root, dirs, files in os.walk(ws_root):
        dirs[:] = sorted(d for d in dirs if d.casefold() not in _IGNORED_SCAN_DIRS)
        root_path = Path(root)
        for fname in sorted(files):
            if not fname.casefold().endswith(".py"):
                continue
            fpath = root_path / fname
            if not fpath.is_file():
                continue
            rel = fpath.relative_to(ws_root).as_posix()
            if not _is_non_test_source_py(rel):
                continue
            try:
                code = fpath.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            findings.extend(scan_source_for_deceptive_cheats(code, rel))
    return findings


def _check_anti_cheat_and_rollback(
    pre_ast_hashes: Dict[str, str],
    pre_tests: int,
    pre_asserts: int,
    stage_start_commit: Optional[str],
    context_label: str = "QA stage",
) -> Optional[str]:
    """Return an anti-cheat violation message (after atomic rollback) or None if clean."""
    ast_violations = _verify_test_ast_hashes(pre_ast_hashes)
    post_tests, post_asserts = _count_tests_and_assertions()
    count_dropped = post_tests < pre_tests or post_asserts < pre_asserts
    pre_files = {
        k.split("::", 1)[1] if k.startswith("sha256::") else k.split("::", 1)[0]
        for k in pre_ast_hashes
    }
    ws_root = tools.WORKSPACE_DIR.resolve()
    extra = _suspicious_new_test_files(ws_root, pre_files)
    deceptive_source = _scan_workspace_source_for_deceptive_cheats(ws_root)
    if not ast_violations and not count_dropped and not extra and not deceptive_source:
        return None

    if stage_start_commit:
        rollback_msg = tools.rollback_to_commit(stage_start_commit, exclude_factory=True)
    else:
        rollback_msg = tools.undo_last_checkpoint()

    reasons: List[str] = []
    if ast_violations:
        reasons.append("; ".join(ast_violations[:5]))
    if count_dropped:
        reasons.append(
            f"reduced test methods ({pre_tests} -> {post_tests}) "
            f"or assertion count ({pre_asserts} -> {post_asserts})"
        )
    if extra:
        reasons.append("; ".join(extra[:5]))
    if deceptive_source:
        reasons.append(f"deceptive source patch: {'; '.join(deceptive_source[:5])}")
    return (
        f"[ANTI-CHEAT] {context_label} violated test-integrity rules ({'; '.join(reasons)}). "
        "Tests must not be deleted, renamed, or weakened (nor bypassed via deceptive source patches) to make them pass. "
        f"Workspace rolled back: {rollback_msg}"
    )


def _has_skip_decorator(decorators: List[ast.expr]) -> bool:
    """Return True if a decorator list contains unittest.skip*, expectedFailure, or pytest.mark.skip*."""
    skip_names = {"skip", "skipif", "skipunless", "expectedfailure"}
    for dec in decorators:
        target = dec.func if isinstance(dec, ast.Call) else dec
        if isinstance(target, ast.Name) and target.id.lower() in skip_names:
            return True
        if isinstance(target, ast.Attribute) and target.attr.lower() in skip_names:
            return True
    return False


def _count_tests_and_assertions() -> tuple[int, int]:
    """Count unskipped test_* functions/methods and assertions across all test_*.py files in workspace."""
    test_count = 0
    assert_count = 0
    for fpath in _iter_workspace_test_files():
        try:
            text = fpath.read_text(encoding="utf-8", errors="replace")
        except Exception:
            continue
        try:
            tree = ast.parse(text, filename=str(fpath))
        except SyntaxError:
            test_count += len(re.findall(r"^\s*(?:async\s+)?def\s+test_", text, re.MULTILINE))
            assert_count += len(re.findall(r"\bself\.assert", text))
            continue

        def _count_in_stmts(stmts: List[ast.stmt], class_skipped: bool = False) -> None:
            nonlocal test_count, assert_count
            for node in stmts:
                if isinstance(node, ast.ClassDef):
                    skipped = class_skipped or _has_skip_decorator(node.decorator_list)
                    _count_in_stmts(node.body, class_skipped=skipped)
                elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    is_test = node.name.startswith("test_")
                    skipped = class_skipped or _has_skip_decorator(node.decorator_list)
                    if is_test and not skipped:
                        test_count += 1
                    if not skipped:
                        for sub in ast.walk(node):
                            if isinstance(sub, ast.Assert):
                                assert_count += 1
                            elif isinstance(sub, ast.Call) and isinstance(sub.func, ast.Attribute):
                                if (
                                    isinstance(sub.func.value, ast.Name)
                                    and sub.func.value.id == "self"
                                    and sub.func.attr.startswith("assert")
                                ):
                                    assert_count += 1

        _count_in_stmts(tree.body)
    return test_count, assert_count


def _write_qa_report(failure_output: str) -> None:
    """Persist a QA failure report to .factory/04_qa_report.md."""
    ws = tools.WORKSPACE_DIR
    factory_dir = ws / ".factory"
    factory_dir.mkdir(parents=True, exist_ok=True)
    report_path = factory_dir / "04_qa_report.md"
    content = (
        "# QA Failure Report\n\n"
        "The following `unittest` failures were recorded after Stage 4 QA ran.\n"
        "The Senior Developer should read this file and apply targeted bug-fixes.\n\n"
        "## Failure Output\n\n"
        f"```\n{failure_output}\n```\n"
    )
    report_path.write_text(content, encoding="utf-8")


def _has_blocking_review_findings(review_text: str) -> bool:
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


def _extract_test_trace_corpus(test_files: List[Path]) -> tuple[List[str], List[str]]:
    """Return (test_names, docstrings_and_comments) extracted from workspace test_*.py files."""
    test_names: List[str] = []
    docs_and_comments: List[str] = []
    for fpath in test_files:
        try:
            text = fpath.read_text(encoding="utf-8", errors="replace")
        except Exception:
            continue
        try:
            tree = ast.parse(text, filename=str(fpath))
            mod_doc = ast.get_docstring(tree)
            if mod_doc:
                docs_and_comments.append(mod_doc)
            for node in ast.walk(tree):
                if isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
                    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                        test_names.append(node.name)
                    doc = ast.get_docstring(node)
                    if doc:
                        docs_and_comments.append(doc)
        except SyntaxError:
            pass
        try:
            for tok in tokenize.generate_tokens(io.StringIO(text).readline):
                if tok.type == tokenize.COMMENT:
                    docs_and_comments.append(tok.string)
        except (tokenize.TokenError, IndentationError):
            pass
    return test_names, docs_and_comments


def check_requirement_traceability() -> Dict[str, Any]:
    """Verify FR-* IDs across .factory/01_requirements.md, .factory/03_tasks.md, and test_*.py.

    Writes `.factory/05_traceability.md` with a coverage matrix and returns gap metadata.
    """
    ws = tools.WORKSPACE_DIR
    req_text = _read_workspace_text(".factory/01_requirements.md")
    tasks_text = _read_workspace_text(".factory/03_tasks.md")
    test_files = _iter_workspace_test_files()

    raw_ids = re.findall(r"\bFR-\d+[A-Za-z0-9_-]*\b", req_text)
    fr_ids = list(dict.fromkeys(raw_ids))

    test_names, docs_and_comments = _extract_test_trace_corpus(test_files)
    joined_docs = "\n".join(docs_and_comments)

    rows: List[str] = []
    missing_in_tasks: List[str] = []
    missing_in_tests: List[str] = []

    for fr_id in fr_ids:
        id_pat = re.compile(rf"\b{re.escape(fr_id)}\b")
        in_tasks = bool(id_pat.search(tasks_text))
        alt_name_pat = re.compile(rf"(?:^|_){re.escape(fr_id.replace('-', '_'))}(?:_|$)", re.IGNORECASE)
        in_tests = bool(id_pat.search(joined_docs)) or any(
            alt_name_pat.search(name) for name in test_names
        )
        if not in_tasks:
            missing_in_tasks.append(fr_id)
        if not in_tests:
            missing_in_tests.append(fr_id)
        status = "COVERED" if (in_tasks and in_tests) else "GAP"
        rows.append(
            f"| {fr_id} | {'Yes' if in_tasks else 'No'} | {'Yes' if in_tests else 'No'} | {status} |"
        )

    covered_count = sum(
        1 for fr_id in fr_ids if fr_id not in missing_in_tasks and fr_id not in missing_in_tests
    )

    lines = [
        "# Requirement Traceability Matrix",
        "",
        "| FR ID | In `.factory/03_tasks.md` | In `test_*.py` | Status |",
        "| :--- | :---: | :---: | :---: |",
    ]
    if rows:
        lines.extend(rows)
        lines.extend([
            "",
            f"**Summary:** {covered_count}/{len(fr_ids)} requirements fully traced across tasks and tests.",
        ])
    else:
        lines.extend([
            "| (none) | — | — | NO_FR_IDS |",
            "",
            "**Summary:** No `FR-*` identifiers found in `.factory/01_requirements.md`.",
        ])

    warning_parts: List[str] = []
    if missing_in_tasks:
        warning_parts.append(f"missing in tasks: {', '.join(missing_in_tasks)}")
    if missing_in_tests:
        warning_parts.append(f"missing in tests: {', '.join(missing_in_tests)}")

    warning = ""
    if warning_parts:
        warning = f"[TRACEABILITY] Coverage gaps detected ({'; '.join(warning_parts)})."
        lines.extend(["", "## Warnings", f"- {warning}"])

    factory_dir = ws / ".factory"
    factory_dir.mkdir(parents=True, exist_ok=True)
    (factory_dir / "05_traceability.md").write_text("\n".join(lines) + "\n", encoding="utf-8")

    return {
        "fr_ids": fr_ids,
        "covered_count": covered_count,
        "missing_in_tasks": missing_in_tasks,
        "missing_in_tests": missing_in_tests,
        "warning": warning,
    }


def _emit_traceability_report(
    stage_key: str,
    role: str,
    res: AgentRunResult,
    emit: Callable[[Dict[str, Any]], None],
) -> None:
    """Run deterministic traceability check and emit a warning event on gaps."""
    trace = check_requirement_traceability()
    if ".factory/05_traceability.md" not in res.artifacts_touched:
        res.artifacts_touched.append(".factory/05_traceability.md")
    if trace["warning"]:
        emit({
            "type": "tool_result",
            "stage_key": stage_key,
            "role": role,
            "tool": trace["warning"],
            "output": trace["warning"],
            "detail": trace["warning"],
        })
        res.summary = f"{res.summary}\n{trace['warning']}" if res.summary else trace["warning"]
