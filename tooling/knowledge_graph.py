"""AST-based Code Knowledge Graph for dependency-aware agents and targeted test selection."""

from __future__ import annotations

import ast
import hashlib
from html.parser import HTMLParser
import json
import os
from pathlib import Path
import posixpath
import re
import threading
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple

from tooling.sandbox import _is_env_name, get_workspace_dir

IGNORED_DIRS = frozenset({
    ".git",
    ".venv",
    "venv",
    "env",
    "__pycache__",
    "node_modules",
    ".pytest_cache",
    ".ruff_cache",
    ".mypy_cache",
})


def _is_ignored_dir(name: str) -> bool:
    """Return True if a directory segment should be excluded from indexing."""
    cleaned = str(name or "").rstrip(". ").lower()
    return cleaned in IGNORED_DIRS or _is_env_name(name)


def _has_ignored_part(rel_posix: str) -> bool:
    """Return True if any path segment in `rel_posix` matches an ignored dir or `.env*`."""
    norm = _normalize_rel_path(rel_posix)
    if not norm:
        return False
    return any(_is_ignored_dir(part) for part in norm.split("/"))

REQ_MARKER_RE = re.compile(r"\bREQ-\d+[A-Za-z0-9_-]*\b")
REQUIREMENT_DOC_PATHS = (
    ".factory/01_requirements.md",
    "intent.md",
    "spec.md",
    ".factory/intent.md",
    ".factory/spec.md",
)
KNOWLEDGE_GRAPH_REL_PATH = ".factory/knowledge_graph.json"
JUNO_KNOWLEDGE_GRAPH_REL_PATH = ".juno/knowledge_graph.json"

JS_TS_EXTENSIONS = frozenset({".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs", ".mts", ".cts"})
HTML_EXTENSIONS = frozenset({".html", ".htm"})
CSS_EXTENSIONS = frozenset({".css"})
SUPPORTED_CODE_EXTENSIONS = frozenset({".py", *JS_TS_EXTENSIONS, *HTML_EXTENSIONS, *CSS_EXTENSIONS})

NODE_KINDS = ("file", "class", "function", "test_case", "requirement")
EDGE_TYPES = ("DEFINES", "IMPORTS", "CALLS", "TESTS", "TRACES_TO")

_GRAPH_CACHE: Dict[Path, "CodeKnowledgeGraph"] = {}
_GRAPH_CACHE_LOCK = threading.RLock()


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", errors="replace")).hexdigest()


def _is_js_ts_filename(rel_posix: str) -> bool:
    return Path(rel_posix).suffix.lower() in JS_TS_EXTENSIONS


def _is_html_filename(rel_posix: str) -> bool:
    return Path(rel_posix).suffix.lower() in HTML_EXTENSIONS


def _is_css_filename(rel_posix: str) -> bool:
    return Path(rel_posix).suffix.lower() in CSS_EXTENSIONS


def _is_supported_code_file(rel_posix: str) -> bool:
    return Path(rel_posix).suffix.lower() in SUPPORTED_CODE_EXTENSIONS


def _is_test_filename(rel_posix: str) -> bool:
    """Return True if `rel_posix` is a Python or JS/TS test file."""
    p = Path(rel_posix)
    name = p.name.lower()
    suffix = p.suffix.lower()
    if suffix == ".py":
        return name.startswith("test_") or name.endswith("_test.py")
    if suffix in JS_TS_EXTENSIONS:
        stem = p.stem.lower()
        if ".test." in name or ".spec." in name or stem.startswith("test_") or stem.endswith("_test"):
            return True
        return any(part.lower() == "__tests__" for part in p.parts[:-1])
    return False


def _normalize_rel_path(raw: str) -> str:
    """Normalize a workspace-relative path string to canonical POSIX form without leading `./`."""
    cleaned = str(raw or "").strip().replace("\\", "/")
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    cleaned = cleaned.strip("/")
    if not cleaned:
        return ""
    normalized = posixpath.normpath(cleaned)
    if normalized == ".":
        return ""
    while normalized.startswith("./"):
        normalized = normalized[2:]
    return normalized.strip("/")


def _format_signature(node: ast.FunctionDef | ast.AsyncFunctionDef) -> str:
    """Build a compact readable signature for a function or method AST node."""
    args = node.args
    parts: List[str] = []
    for a in args.posonlyargs:
        parts.append(a.arg)
    if args.posonlyargs:
        parts.append("/")
    for a in args.args:
        parts.append(a.arg)
    if args.vararg:
        parts.append(f"*{args.vararg.arg}")
    elif args.kwonlyargs:
        parts.append("*")
    for a in args.kwonlyargs:
        parts.append(a.arg)
    if args.kwarg:
        parts.append(f"**{args.kwarg.arg}")
    prefix = "async def " if isinstance(node, ast.AsyncFunctionDef) else "def "
    return f"{prefix}{node.name}({', '.join(parts)})"


_PROMPT_STOPWORDS = frozenset({
    "the", "and", "for", "with", "that", "this", "from", "into", "your", "have",
    "has", "are", "was", "were", "will", "would", "could", "should", "can",
    "fix", "add", "update", "create", "build", "implement", "make", "change",
    "modify", "edit", "write", "read", "check", "verify", "ensure", "use",
    "using", "file", "files", "code", "bug", "error", "issue", "feature",
    "function", "class", "method", "module", "test", "tests", "spec", "plan",
    "only", "when", "where", "python", "py", "all", "new", "existing",
})


def _extract_prompt_terms(prompt: str) -> Tuple[Set[str], Set[str]]:
    """Return `(exact_terms, sub_terms)` extracted from a user prompt."""
    exact_terms: Set[str] = set()
    sub_terms: Set[str] = set()
    for raw_tok in re.findall(r"[A-Za-z0-9_./\\-]+", prompt or ""):
        norm = raw_tok.replace("\\", "/").strip(".,:;!?()[]{}\"'`")
        if not norm:
            continue
        low = norm.lower()
        if low not in _PROMPT_STOPWORDS and len(low) >= 2:
            exact_terms.add(low)
            exact_terms.add(Path(low).name)
        for seg in re.split(r"[/._-]+", norm):
            if not seg:
                continue
            seg_low = seg.lower()
            if seg_low not in _PROMPT_STOPWORDS and len(seg_low) >= 2:
                sub_terms.add(seg_low)
            for camel in re.findall(r"[A-Z]?[a-z]+|[A-Z]+(?=[A-Z][a-z]|\b)|[0-9]+", seg):
                c_low = camel.lower()
                if c_low not in _PROMPT_STOPWORDS and len(c_low) >= 3:
                    sub_terms.add(c_low)
    return exact_terms, sub_terms


def _dotted_name(node: ast.AST) -> Optional[str]:
    """Return dotted attribute chain for `Name` / `Attribute` AST expressions."""
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        base = _dotted_name(node.value)
        if base:
            return f"{base}.{node.attr}"
        return node.attr
    return None


_JS_CLASS_RE = re.compile(
    r"^\s*(?:export\s+(?:default\s+)?)?(?:abstract\s+)?class\s+([A-Za-z_$][A-Za-z0-9_$]*)\b"
)
_JS_FUNC_RE = re.compile(
    r"^\s*(?:export\s+(?:default\s+)?)?(?:async\s+)?function\s*\*?\s*([A-Za-z_$][A-Za-z0-9_$]*)\s*(?:<[^>]+>)?\s*\(([^)]*)\)"
)
_JS_ARROW_RE = re.compile(
    r"^\s*(?:export\s+)?(?:const|let|var)\s+([A-Za-z_$][A-Za-z0-9_$]*)\s*(?::[^=]+)?=\s*(?:async\s*)?(?:<[^>]+>)?\s*(?:\(([^)]*)\)|([A-Za-z_$][A-Za-z0-9_$]*))(?:\s*:\s*[^={;\n]+)?\s*=>"
)
_JS_CONST_FN_RE = re.compile(
    r"^\s*(?:export\s+)?(?:const|let|var)\s+([A-Za-z_$][A-Za-z0-9_$]*)\s*(?::[^=]+)?=\s*(?:async\s+)?function\b[^(]*\(([^)]*)\)"
)
_JS_TEST_CASE_RE = re.compile(
    r"""^\s*(?:it|test|describe)\s*(?:\.\s*(?:only|skip|todo))?\s*\(\s*(['"`])(.+?)\1"""
)
_JS_IMPORT_FROM_RE = re.compile(
    r"""import\s+(?:type\s+)?([^;]*?)\s+from\s+['"]([^'"]+)['"]"""
)
_JS_IMPORT_SIDE_RE = re.compile(r"""^\s*import\s+['"]([^'"]+)['"]""", re.MULTILINE)
_JS_EXPORT_FROM_RE = re.compile(
    r"""export\s+(?:type\s+)?(\*(?:\s+as\s+[A-Za-z_$][A-Za-z0-9_$]*)?|\{[^}]*\})\s+from\s+['"]([^'"]+)['"]"""
)
_JS_REQUIRE_RE = re.compile(
    r"""(?:(?:const|let|var)\s+(\{[^}]+\}|[A-Za-z_$][A-Za-z0-9_$]*)\s*=\s*)?require\(\s*['"]([^'"]+)['"]\s*\)"""
)
_JS_CALL_RE = re.compile(r"\b([A-Za-z_$][A-Za-z0-9_$]*)\s*\(")
_JS_MEMBER_CALL_RE = re.compile(r"\b([A-Za-z_$][A-Za-z0-9_$]*)\.([A-Za-z_$][A-Za-z0-9_$]*)\s*\(")
_JS_KEYWORDS = frozenset({
    "if", "else", "for", "while", "switch", "catch", "return", "throw", "typeof", "await", "new",
})
_CSS_IMPORT_RE = re.compile(
    r"""@import\s+(?:url\(\s*(?:(['"])([^'"]+)\1|([^)\s'"]+))\s*\)|(['"])([^'"]+)\4)""",
    re.IGNORECASE,
)
_EXTERNAL_URL_RE = re.compile(r"^(?:[a-zA-Z][a-zA-Z0-9+.-]*:|//)")


class _HTMLAssetParser(HTMLParser):
    """Extract local `<script src=...>` and `<link href=...>` references from HTML."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.refs: List[Tuple[str, str]] = []

    def handle_starttag(self, tag: str, attrs: List[Tuple[str, Optional[str]]]) -> None:
        self._handle_tag(tag, attrs)

    def handle_startendtag(self, tag: str, attrs: List[Tuple[str, Optional[str]]]) -> None:
        self._handle_tag(tag, attrs)

    def _handle_tag(self, tag: str, attrs: List[Tuple[str, Optional[str]]]) -> None:
        tag_low = tag.lower()
        attr_map = {k.lower(): (v or "").strip() for k, v in attrs if k}
        if tag_low == "script":
            src = attr_map.get("src", "")
            if src:
                self.refs.append(("script", src))
        elif tag_low == "link":
            href = attr_map.get("href", "")
            if href:
                rel_tokens = attr_map.get("rel", "").lower().split()
                if not rel_tokens or any(
                    tok in rel_tokens for tok in ("stylesheet", "modulepreload", "preload", "icon")
                ):
                    self.refs.append(("link", href))


class CodeKnowledgeGraph:
    """AST-based dependency, call, test-impact, and requirement traceability graph."""

    def __init__(self, workspace_dir: Optional[Path | str] = None) -> None:
        self.workspace_dir: Path = (
            Path(workspace_dir).expanduser().resolve()
            if workspace_dir is not None
            else get_workspace_dir().resolve()
        )
        self.nodes: Dict[str, Dict[str, Any]] = {}
        self.edges: List[Dict[str, str]] = []
        self.file_hashes: Dict[str, str] = {}
        self.file_mtimes: Dict[str, Tuple[int, int]] = {}
        self._edge_keys: Set[Tuple[str, str, str]] = set()
        self._outgoing: Dict[str, List[Dict[str, str]]] = {}
        self._incoming: Dict[str, List[Dict[str, str]]] = {}

    @property
    def storage_path(self) -> Path:
        return self.workspace_dir / KNOWLEDGE_GRAPH_REL_PATH

    @property
    def juno_storage_path(self) -> Path:
        return self.workspace_dir / JUNO_KNOWLEDGE_GRAPH_REL_PATH

    def clear(self) -> None:
        self.nodes.clear()
        self.edges.clear()
        self.file_hashes.clear()
        self.file_mtimes.clear()
        self._edge_keys.clear()
        self._outgoing.clear()
        self._incoming.clear()

    def _clone(self) -> "CodeKnowledgeGraph":
        """Return an isolated in-memory copy of this graph preserving cached hashes and mtimes."""
        copy_graph = CodeKnowledgeGraph(workspace_dir=self.workspace_dir)
        copy_graph.nodes = {k: dict(v) for k, v in self.nodes.items()}
        copy_graph.edges = [dict(e) for e in self.edges]
        copy_graph.file_hashes = dict(self.file_hashes)
        copy_graph.file_mtimes = dict(self.file_mtimes)
        copy_graph._rebuild_edge_indices()
        return copy_graph

    @classmethod
    def invalidate_cache(cls, workspace_dir: Optional[Path | str] = None) -> None:
        """Clear cached graph state for `workspace_dir`, or for all workspaces if None."""
        with _GRAPH_CACHE_LOCK:
            if workspace_dir is None:
                _GRAPH_CACHE.clear()
            else:
                ws_root = Path(workspace_dir).expanduser().resolve()
                _GRAPH_CACHE.pop(ws_root, None)

    def add_node(self, node_id: str, **attrs: Any) -> Dict[str, Any]:
        existing = self.nodes.get(node_id)
        if existing is not None:
            existing.update(attrs)
            return existing
        record = {"id": node_id, **attrs}
        self.nodes[node_id] = record
        return record

    def add_edge(self, source: str, target: str, edge_type: str) -> None:
        if source not in self.nodes or target not in self.nodes:
            return
        key = (source, target, edge_type)
        if key in self._edge_keys:
            return
        self._edge_keys.add(key)
        edge = {"source": source, "target": target, "type": edge_type}
        self.edges.append(edge)
        self._outgoing.setdefault(source, []).append(edge)
        self._incoming.setdefault(target, []).append(edge)

    def build(self, *, persist: bool = True) -> "CodeKnowledgeGraph":
        """Scan the workspace filesystem and build the complete AST/JS-TS knowledge graph."""
        files: Dict[str, str] = {}
        mtimes: Dict[str, Tuple[int, int]] = {}
        if self.workspace_dir.is_dir():
            for root, dirs, filenames in os.walk(self.workspace_dir):
                root_path = Path(root)
                dirs[:] = sorted(
                    d
                    for d in dirs
                    if not _is_ignored_dir(d)
                    and not (root_path / d).is_symlink()
                )
                for fname in sorted(filenames):
                    fpath = root_path / fname
                    if fpath.is_symlink() or _is_env_name(fname):
                        continue
                    rel = _normalize_rel_path(fpath.relative_to(self.workspace_dir).as_posix())
                    if not rel or _has_ignored_part(rel):
                        continue
                    if _is_supported_code_file(fname) or rel in REQUIREMENT_DOC_PATHS or rel.startswith(".factory/"):
                        try:
                            stat = fpath.stat()
                            raw = fpath.read_bytes()
                            if b"\x00" in raw[:1024]:
                                continue
                            files[rel] = raw.decode("utf-8", errors="replace")
                            mtimes[rel] = (stat.st_mtime_ns, stat.st_size)
                        except OSError:
                            continue

        self.build_from_sources(files)
        self.file_mtimes = mtimes
        if persist:
            self.save()
        with _GRAPH_CACHE_LOCK:
            _GRAPH_CACHE[self.workspace_dir] = self._clone()
        return self

    @classmethod
    def from_workspace(
        cls,
        workspace_dir: Optional[Path | str] = None,
        *,
        persist: bool = False,
        changed_files: Optional[List[str]] = None,
    ) -> "CodeKnowledgeGraph":
        """Return an incrementally updated `CodeKnowledgeGraph` using the per-workspace cache."""
        ws_root = (
            Path(workspace_dir).expanduser().resolve()
            if workspace_dir is not None
            else get_workspace_dir().resolve()
        )
        with _GRAPH_CACHE_LOCK:
            cached = _GRAPH_CACHE.get(ws_root)
            if cached is not None:
                cached.update_incremental(changed_files=changed_files, persist=persist, _from_cache=True)
                return cached._clone()

            graph = cls(workspace_dir=ws_root)
            if graph._load_persisted_into_self():
                graph.update_incremental(changed_files=changed_files, persist=persist, _from_cache=True)
            else:
                graph.build(persist=persist)
            _GRAPH_CACHE[ws_root] = graph._clone()
            return graph._clone()

    def build_from_sources(self, files: Dict[str, str]) -> "CodeKnowledgeGraph":
        """Construct the knowledge graph from an in-memory `{rel_posix_path: text}` map."""
        self.clear()

        norm_files: Dict[str, str] = {}
        for raw_rel, content in sorted(files.items()):
            rel = _normalize_rel_path(raw_rel)
            if rel:
                norm_files[rel] = content

        # 1. Extract requirement nodes from .factory/01_requirements.md, intent.md, spec.md
        self._extract_requirements(norm_files)

        # 2. Index Python modules and extract file/class/function/test_case nodes
        py_files: Dict[str, str] = {
            rel: text
            for rel, text in norm_files.items()
            if rel.endswith(".py")
            and not rel.startswith(".factory/")
            and not _has_ignored_part(rel)
        }
        js_files: Dict[str, str] = {
            rel: text
            for rel, text in norm_files.items()
            if _is_js_ts_filename(rel)
            and not rel.startswith(".factory/")
            and not _has_ignored_part(rel)
        }
        html_files: Dict[str, str] = {
            rel: text
            for rel, text in norm_files.items()
            if _is_html_filename(rel)
            and not rel.startswith(".factory/")
            and not _has_ignored_part(rel)
        }
        css_files: Dict[str, str] = {
            rel: text
            for rel, text in norm_files.items()
            if _is_css_filename(rel)
            and not rel.startswith(".factory/")
            and not _has_ignored_part(rel)
        }
        module_map = self._build_module_index(py_files.keys())

        parsed_trees: Dict[str, ast.Module] = {}
        symbol_index: Dict[str, Dict[str, str]] = {}
        file_req_mentions: Dict[str, Set[str]] = {}

        for rel, source in py_files.items():
            self.file_hashes[rel] = _sha256_text(source)
            is_test = _is_test_filename(rel)
            self.add_node(
                f"file:{rel}",
                kind="file",
                name=Path(rel).name,
                path=rel,
                is_test=is_test,
                lines=len(source.splitlines()),
            )
            file_req_mentions[rel] = set(REQ_MARKER_RE.findall(source))
            try:
                tree = ast.parse(source, filename=rel)
            except SyntaxError:
                continue
            parsed_trees[rel] = tree
            symbol_index[rel] = self._extract_file_symbols(rel, tree, is_test=is_test)

        for rel, source in js_files.items():
            self.file_hashes[rel] = _sha256_text(source)
            is_test = _is_test_filename(rel)
            self.add_node(
                f"file:{rel}",
                kind="file",
                name=Path(rel).name,
                path=rel,
                is_test=is_test,
                lines=len(source.splitlines()),
            )
            file_req_mentions[rel] = set(REQ_MARKER_RE.findall(source))
            symbol_index[rel] = self._extract_js_ts_symbols(rel, source, is_test=is_test)

        for rel, source in html_files.items():
            self.file_hashes[rel] = _sha256_text(source)
            self.add_node(
                f"file:{rel}",
                kind="file",
                name=Path(rel).name,
                path=rel,
                is_test=False,
                lines=len(source.splitlines()),
            )
            file_req_mentions[rel] = set(REQ_MARKER_RE.findall(source))

        for rel, source in css_files.items():
            self.file_hashes[rel] = _sha256_text(source)
            self.add_node(
                f"file:{rel}",
                kind="file",
                name=Path(rel).name,
                path=rel,
                is_test=False,
                lines=len(source.splitlines()),
            )
            file_req_mentions[rel] = set(REQ_MARKER_RE.findall(source))

        for req_rel in REQUIREMENT_DOC_PATHS:
            if req_rel in norm_files:
                self.file_hashes[req_rel] = _sha256_text(norm_files[req_rel])

        # 3. Extract IMPORTS, CALLS, TESTS, and TRACES_TO edges
        import_tables: Dict[str, Dict[str, Tuple[str, Optional[str]]]] = {}
        for rel, tree in parsed_trees.items():
            imports = self._extract_imports(rel, tree, module_map, symbol_index)
            import_tables[rel] = imports

        for rel, tree in parsed_trees.items():
            self._extract_calls_and_tests(
                rel=rel,
                tree=tree,
                is_test=_is_test_filename(rel),
                imports=import_tables.get(rel, {}),
                symbol_index=symbol_index,
            )

        all_css_paths = set(css_files.keys())
        all_web_asset_paths = set(js_files.keys()) | all_css_paths

        if js_files:
            for rel, source in js_files.items():
                self._extract_js_ts_edges(
                    rel=rel,
                    source=source,
                    is_test=_is_test_filename(rel),
                    known_js_paths=all_web_asset_paths,
                    symbol_index=symbol_index,
                    req_mentions=file_req_mentions.get(rel, set()),
                )

        if html_files:
            for rel, source in html_files.items():
                self._extract_html_edges(
                    rel=rel,
                    source=source,
                    known_asset_paths=all_web_asset_paths,
                    req_mentions=file_req_mentions.get(rel, set()),
                )

        if css_files:
            for rel, source in css_files.items():
                self._extract_css_edges(
                    rel=rel,
                    source=source,
                    known_css_paths=all_css_paths,
                    req_mentions=file_req_mentions.get(rel, set()),
                )

        self._extract_requirement_traces(norm_files, py_files, parsed_trees, file_req_mentions)
        return self

    def _extract_requirements(self, norm_files: Dict[str, str]) -> None:
        for req_rel in REQUIREMENT_DOC_PATHS:
            text = norm_files.get(req_rel)
            if not text:
                continue
            for line_no, line in enumerate(text.splitlines(), start=1):
                for req_id in REQ_MARKER_RE.findall(line):
                    node_id = f"requirement:{req_id}"
                    if node_id not in self.nodes:
                        self.add_node(
                            node_id,
                            kind="requirement",
                            name=req_id,
                            path=req_rel,
                            lineno=line_no,
                            text=line.strip()[:200],
                        )

    @staticmethod
    def _build_module_index(rel_paths: Iterable[str]) -> Dict[str, str]:
        """Map Python dotted module names (`pkg.mod`, `pkg`) to workspace relative file paths."""
        mapping: Dict[str, str] = {}
        for rel in rel_paths:
            p = Path(rel)
            parts = list(p.with_suffix("").parts)
            if not parts:
                continue
            variants = [parts]
            if parts[0] == "src" and len(parts) > 1:
                variants.append(parts[1:])
            for variant in variants:
                if variant[-1] == "__init__" and len(variant) > 1:
                    mapping.setdefault(".".join(variant[:-1]), rel)
                    mapping.setdefault(".".join(variant), rel)
                else:
                    mapping.setdefault(".".join(variant), rel)
        return mapping

    def _extract_file_symbols(self, rel: str, tree: ast.Module, *, is_test: bool) -> Dict[str, str]:
        """Register class/function/test_case nodes and DEFINES edges for one Python file."""
        file_node = f"file:{rel}"
        local_symbols: Dict[str, str] = {}

        for stmt in tree.body:
            if isinstance(stmt, ast.ClassDef):
                cls_id = f"class:{rel}::{stmt.name}"
                self.add_node(
                    cls_id,
                    kind="class",
                    name=stmt.name,
                    qualname=stmt.name,
                    path=rel,
                    lineno=stmt.lineno,
                    end_lineno=getattr(stmt, "end_lineno", stmt.lineno),
                    docstring=(ast.get_docstring(stmt) or "").splitlines()[0][:160]
                    if ast.get_docstring(stmt)
                    else "",
                )
                self.add_edge(file_node, cls_id, "DEFINES")
                local_symbols[stmt.name] = cls_id

                is_test_cls = is_test or stmt.name.startswith("Test")
                for member in stmt.body:
                    if isinstance(member, (ast.FunctionDef, ast.AsyncFunctionDef)):
                        qual = f"{stmt.name}.{member.name}"
                        kind = "test_case" if (is_test_cls and member.name.startswith("test_")) else "function"
                        fn_id = f"{kind}:{rel}::{qual}"
                        self.add_node(
                            fn_id,
                            kind=kind,
                            name=member.name,
                            qualname=qual,
                            path=rel,
                            lineno=member.lineno,
                            end_lineno=getattr(member, "end_lineno", member.lineno),
                            signature=_format_signature(member),
                            docstring=(ast.get_docstring(member) or "").splitlines()[0][:160]
                            if ast.get_docstring(member)
                            else "",
                        )
                        self.add_edge(file_node, fn_id, "DEFINES")
                        self.add_edge(cls_id, fn_id, "DEFINES")
                        local_symbols[qual] = fn_id

            elif isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
                kind = "test_case" if (is_test or stmt.name.startswith("test_")) and is_test else "function"
                fn_id = f"{kind}:{rel}::{stmt.name}"
                self.add_node(
                    fn_id,
                    kind=kind,
                    name=stmt.name,
                    qualname=stmt.name,
                    path=rel,
                    lineno=stmt.lineno,
                    end_lineno=getattr(stmt, "end_lineno", stmt.lineno),
                    signature=_format_signature(stmt),
                    docstring=(ast.get_docstring(stmt) or "").splitlines()[0][:160]
                    if ast.get_docstring(stmt)
                    else "",
                )
                self.add_edge(file_node, fn_id, "DEFINES")
                local_symbols[stmt.name] = fn_id

        return local_symbols

    @staticmethod
    def _strip_js_comments(source: str) -> str:
        """Blank out /*...*/ and //... comments while preserving line count."""
        no_block = re.sub(
            r"/\*[\s\S]*?\*/",
            lambda m: "\n" * m.group(0).count("\n"),
            source,
        )
        return re.sub(r"//[^\n]*", "", no_block)

    def _extract_js_ts_symbols(self, rel: str, source: str, *, is_test: bool) -> Dict[str, str]:
        """Register class, function, and test_case nodes and DEFINES edges for a JS/TS file."""
        file_node = f"file:{rel}"
        local_symbols: Dict[str, str] = {}
        cleaned = self._strip_js_comments(source)

        for lineno, line in enumerate(cleaned.splitlines(), start=1):
            m_cls = _JS_CLASS_RE.match(line)
            if m_cls:
                cls_name = m_cls.group(1)
                cls_id = f"class:{rel}::{cls_name}"
                self.add_node(
                    cls_id,
                    kind="class",
                    name=cls_name,
                    qualname=cls_name,
                    path=rel,
                    lineno=lineno,
                    end_lineno=lineno,
                    docstring="",
                )
                self.add_edge(file_node, cls_id, "DEFINES")
                local_symbols[cls_name] = cls_id
                continue

            m_test = _JS_TEST_CASE_RE.match(line)
            if m_test:
                raw_title = m_test.group(2).strip()
                tc_name = re.sub(r"\s+", "_", raw_title)[:64] or f"case_{lineno}"
                tc_id = f"test_case:{rel}::{tc_name}"
                if tc_id in local_symbols.values():
                    tc_id = f"test_case:{rel}::{tc_name}_{lineno}"
                self.add_node(
                    tc_id,
                    kind="test_case",
                    name=tc_name,
                    qualname=tc_name,
                    path=rel,
                    lineno=lineno,
                    end_lineno=lineno,
                    signature=f"test({raw_title!r})",
                    docstring="",
                )
                self.add_edge(file_node, tc_id, "DEFINES")
                local_symbols[tc_name] = tc_id
                continue

            m_fn = _JS_FUNC_RE.match(line) or _JS_CONST_FN_RE.match(line)
            if m_fn:
                fn_name = m_fn.group(1)
                params = (m_fn.group(2) or "").strip()
                kind = "test_case" if (is_test and fn_name.lower().startswith("test")) else "function"
                fn_id = f"{kind}:{rel}::{fn_name}"
                self.add_node(
                    fn_id,
                    kind=kind,
                    name=fn_name,
                    qualname=fn_name,
                    path=rel,
                    lineno=lineno,
                    end_lineno=lineno,
                    signature=f"function {fn_name}({params})",
                    docstring="",
                )
                self.add_edge(file_node, fn_id, "DEFINES")
                local_symbols[fn_name] = fn_id
                continue

            m_arr = _JS_ARROW_RE.match(line)
            if m_arr:
                fn_name = m_arr.group(1)
                params = (m_arr.group(2) or m_arr.group(3) or "").strip()
                kind = "test_case" if (is_test and fn_name.lower().startswith("test")) else "function"
                fn_id = f"{kind}:{rel}::{fn_name}"
                self.add_node(
                    fn_id,
                    kind=kind,
                    name=fn_name,
                    qualname=fn_name,
                    path=rel,
                    lineno=lineno,
                    end_lineno=lineno,
                    signature=f"const {fn_name} = ({params}) =>",
                    docstring="",
                )
                self.add_edge(file_node, fn_id, "DEFINES")
                local_symbols[fn_name] = fn_id

        return local_symbols

    @staticmethod
    def _resolve_js_ts_import(current_rel: str, spec: str, known_js_paths: Set[str]) -> Optional[str]:
        """Resolve relative JS/TS module specifier (`./app`, `../lib/math.js`) to a tracked file path."""
        cleaned = (spec or "").strip()
        if not cleaned or not cleaned.startswith("."):
            return None
        base_dir = Path(current_rel).parent
        raw_path = Path(os.path.normpath((base_dir / cleaned).as_posix())).as_posix()
        raw_path = _normalize_rel_path(raw_path)
        candidates = [raw_path]
        stem_no_ext = raw_path
        if Path(raw_path).suffix.lower() in JS_TS_EXTENSIONS:
            stem_no_ext = raw_path[: -len(Path(raw_path).suffix)]
        for ext in (".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs", ".mts", ".cts"):
            candidates.append(f"{raw_path}{ext}")
            if stem_no_ext != raw_path:
                candidates.append(f"{stem_no_ext}{ext}")
        for idx_ext in (".ts", ".tsx", ".js", ".jsx"):
            candidates.append(f"{raw_path}/index{idx_ext}")
        for cand in candidates:
            if cand in known_js_paths:
                return cand
        return None

    def _extract_js_ts_edges(
        self,
        *,
        rel: str,
        source: str,
        is_test: bool,
        known_js_paths: Set[str],
        symbol_index: Dict[str, Dict[str, str]],
        req_mentions: Set[str],
    ) -> None:
        """Populate IMPORTS, CALLS, TESTS, and TRACES_TO edges for a JS/TS file."""
        file_node = f"file:{rel}"
        cleaned = self._strip_js_comments(source)
        imported_symbols: Dict[str, Tuple[str, Optional[str]]] = {}
        imported_files: Set[str] = set()

        def _bind_named_bindings(binding_spec: str, target_rel: str) -> None:
            for braced in re.findall(r"\{([^}]+)\}", binding_spec):
                for item in braced.split(","):
                    part = item.strip()
                    if not part:
                        continue
                    part = re.sub(r"^type\s+", "", part)
                    if " as " in part:
                        orig, alias = [s.strip() for s in part.split(" as ", 1)]
                    else:
                        orig = alias = part.strip()
                    if orig and alias:
                        imported_symbols[alias] = (target_rel, orig)
            ns_m = re.search(r"\*\s+as\s+([A-Za-z_$][A-Za-z0-9_$]*)", binding_spec)
            if ns_m:
                imported_symbols[ns_m.group(1)] = (target_rel, None)
            def_part = re.sub(r"\{[^}]*\}", "", binding_spec)
            def_part = re.sub(r"\*\s+as\s+[A-Za-z_$][A-Za-z0-9_$]*", "", def_part).replace(",", " ").strip()
            if def_part and re.match(r"^[A-Za-z_$][A-Za-z0-9_$]*$", def_part):
                imported_symbols[def_part] = (target_rel, def_part)

        for m in _JS_IMPORT_FROM_RE.finditer(cleaned):
            clause, mod_spec = m.group(1), m.group(2)
            target_rel = self._resolve_js_ts_import(rel, mod_spec, known_js_paths)
            if target_rel and target_rel != rel:
                imported_files.add(target_rel)
                self.add_edge(file_node, f"file:{target_rel}", "IMPORTS")
                _bind_named_bindings(clause, target_rel)

        for m in _JS_REQUIRE_RE.finditer(cleaned):
            clause, mod_spec = (m.group(1) or ""), m.group(2)
            target_rel = self._resolve_js_ts_import(rel, mod_spec, known_js_paths)
            if target_rel and target_rel != rel:
                imported_files.add(target_rel)
                self.add_edge(file_node, f"file:{target_rel}", "IMPORTS")
                if clause.startswith("{"):
                    _bind_named_bindings(clause, target_rel)
                elif clause:
                    imported_symbols[clause] = (target_rel, None)

        for m in _JS_IMPORT_SIDE_RE.finditer(cleaned):
            target_rel = self._resolve_js_ts_import(rel, m.group(1), known_js_paths)
            if target_rel and target_rel != rel:
                imported_files.add(target_rel)
                self.add_edge(file_node, f"file:{target_rel}", "IMPORTS")

        for m in _JS_EXPORT_FROM_RE.finditer(cleaned):
            clause, mod_spec = m.group(1), m.group(2)
            target_rel = self._resolve_js_ts_import(rel, mod_spec, known_js_paths)
            if target_rel and target_rel != rel:
                imported_files.add(target_rel)
                self.add_edge(file_node, f"file:{target_rel}", "IMPORTS")
                _bind_named_bindings(clause, target_rel)

        local_syms = symbol_index.get(rel, {})
        for target_rel, orig in imported_symbols.values():
            if orig and orig in symbol_index.get(target_rel, {}):
                target_nid = symbol_index[target_rel][orig]
                self.add_edge(file_node, target_nid, "IMPORTS")
                if is_test:
                    self.add_edge(file_node, target_nid, "TESTS")

        if is_test:
            for target_rel in imported_files:
                self.add_edge(file_node, f"file:{target_rel}", "TESTS")

        # Resolve function/method calls across imported and local symbols
        for call_m in _JS_MEMBER_CALL_RE.finditer(cleaned):
            obj_name, attr_name = call_m.group(1), call_m.group(2)
            if obj_name in imported_symbols:
                target_rel, orig = imported_symbols[obj_name]
                sym_map = symbol_index.get(target_rel, {})
                lookup_name = attr_name if orig is None else f"{orig}.{attr_name}"
                target_nid = sym_map.get(lookup_name) or sym_map.get(attr_name)
                if target_nid:
                    self.add_edge(file_node, target_nid, "CALLS")
                    if is_test:
                        self.add_edge(file_node, target_nid, "TESTS")

        for call_m in _JS_CALL_RE.finditer(cleaned):
            fn_name = call_m.group(1)
            if fn_name in _JS_KEYWORDS:
                continue
            target_nid: Optional[str] = None
            if fn_name in imported_symbols:
                target_rel, orig = imported_symbols[fn_name]
                sym_map = symbol_index.get(target_rel, {})
                target_nid = sym_map.get(orig or fn_name) or f"file:{target_rel}"
            elif fn_name in local_syms:
                target_nid = local_syms[fn_name]
            if target_nid and target_nid != file_node:
                self.add_edge(file_node, target_nid, "CALLS")
                if is_test and target_nid.split(":", 2)[0] != "test_case":
                    self.add_edge(file_node, target_nid, "TESTS")

        for req_id in req_mentions:
            req_nid = f"requirement:{req_id}"
            if req_nid in self.nodes:
                self.add_edge(file_node, req_nid, "TRACES_TO")

    @staticmethod
    def _resolve_local_asset_ref(current_rel: str, raw_ref: str, known_paths: Set[str]) -> Optional[str]:
        """Resolve a local HTML/CSS asset URL (relative or root-relative) against `known_paths`."""
        cleaned = (raw_ref or "").strip().strip("'\"")
        if not cleaned or _EXTERNAL_URL_RE.match(cleaned):
            return None
        if any(marker in cleaned for marker in ("{{", "{%", "<%", "${")):
            return None
        no_query = cleaned.split("#", 1)[0].split("?", 1)[0].strip()
        if not no_query:
            return None
        if no_query.startswith("/"):
            candidate = _normalize_rel_path(no_query.lstrip("/"))
        else:
            base_dir = Path(current_rel).parent
            candidate = _normalize_rel_path((base_dir / no_query).as_posix())
        if candidate and candidate in known_paths:
            return candidate
        return None

    def _extract_html_edges(
        self,
        *,
        rel: str,
        source: str,
        known_asset_paths: Set[str],
        req_mentions: Set[str],
    ) -> None:
        """Populate IMPORTS edges from `<script src>` / `<link href>` and TRACES_TO edges for HTML files."""
        file_node = f"file:{rel}"
        parser = _HTMLAssetParser()
        try:
            parser.feed(source)
            parser.close()
        except Exception:
            pass
        for _tag, ref in parser.refs:
            target_rel = self._resolve_local_asset_ref(rel, ref, known_asset_paths)
            if target_rel and target_rel != rel:
                self.add_edge(file_node, f"file:{target_rel}", "IMPORTS")
        for req_id in req_mentions:
            req_nid = f"requirement:{req_id}"
            if req_nid in self.nodes:
                self.add_edge(file_node, req_nid, "TRACES_TO")

    def _extract_css_edges(
        self,
        *,
        rel: str,
        source: str,
        known_css_paths: Set[str],
        req_mentions: Set[str],
    ) -> None:
        """Populate IMPORTS edges from `@import` rules and TRACES_TO edges for CSS files."""
        file_node = f"file:{rel}"
        cleaned = re.sub(
            r"/\*[\s\S]*?\*/",
            lambda m: "\n" * m.group(0).count("\n"),
            source,
        )
        for m in _CSS_IMPORT_RE.finditer(cleaned):
            ref = m.group(2) or m.group(3) or m.group(5) or ""
            target_rel = self._resolve_local_asset_ref(rel, ref, known_css_paths)
            if target_rel and target_rel != rel:
                self.add_edge(file_node, f"file:{target_rel}", "IMPORTS")
        for req_id in req_mentions:
            req_nid = f"requirement:{req_id}"
            if req_nid in self.nodes:
                self.add_edge(file_node, req_nid, "TRACES_TO")

    def _resolve_import_module(
        self,
        current_rel: str,
        module_name: Optional[str],
        level: int,
        module_map: Dict[str, str],
    ) -> Optional[str]:
        if level > 0:
            pkg_parts = list(Path(current_rel).parent.parts)
            up = level - 1
            if up > len(pkg_parts):
                return None
            base_parts = pkg_parts[: len(pkg_parts) - up] if up else pkg_parts
            if module_name:
                candidate = ".".join([*base_parts, *module_name.split(".")])
            else:
                candidate = ".".join(base_parts)
            return module_map.get(candidate)
        if not module_name:
            return None
        if module_name in module_map:
            return module_map[module_name]
        # Walk prefix in case `import pkg.sub.attr` refers to symbol inside `pkg.sub`
        parts = module_name.split(".")
        while len(parts) > 1:
            parts.pop()
            cand = ".".join(parts)
            if cand in module_map:
                return module_map[cand]
        return None

    def _extract_imports(
        self,
        rel: str,
        tree: ast.Module,
        module_map: Dict[str, str],
        symbol_index: Dict[str, Dict[str, str]],
    ) -> Dict[str, Tuple[str, Optional[str]]]:
        """Emit IMPORTS edges and return `{local_alias: (target_rel, target_symbol_id)}`."""
        src_file = f"file:{rel}"
        alias_map: Dict[str, Tuple[str, Optional[str]]] = {}
        is_test_src = _is_test_filename(rel)

        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    target_rel = self._resolve_import_module(rel, alias.name, 0, module_map)
                    if target_rel and target_rel != rel:
                        self.add_edge(src_file, f"file:{target_rel}", "IMPORTS")
                        if is_test_src and not _is_test_filename(target_rel):
                            self.add_edge(src_file, f"file:{target_rel}", "TESTS")
                        local_name = alias.asname or alias.name.split(".")[0]
                        alias_map[local_name] = (target_rel, None)

            elif isinstance(node, ast.ImportFrom):
                base_rel = self._resolve_import_module(rel, node.module, node.level, module_map)
                for alias in node.names:
                    if alias.name == "*":
                        if base_rel and base_rel != rel:
                            self.add_edge(src_file, f"file:{base_rel}", "IMPORTS")
                            if is_test_src and not _is_test_filename(base_rel):
                                self.add_edge(src_file, f"file:{base_rel}", "TESTS")
                        continue

                    target_rel = base_rel
                    target_sym_id: Optional[str] = None
                    if target_rel and target_rel in symbol_index:
                        target_sym_id = symbol_index[target_rel].get(alias.name)
                    if target_rel is None and node.module:
                        # e.g. `from pkg import submod`
                        submod_name = f"{node.module}.{alias.name}" if node.level == 0 else alias.name
                        target_rel = self._resolve_import_module(rel, submod_name, node.level, module_map)
                    elif target_rel is None and node.level > 0:
                        target_rel = self._resolve_import_module(rel, alias.name, node.level, module_map)

                    if target_rel and target_rel != rel:
                        self.add_edge(src_file, f"file:{target_rel}", "IMPORTS")
                        if is_test_src and not _is_test_filename(target_rel):
                            self.add_edge(src_file, f"file:{target_rel}", "TESTS")
                        local_name = alias.asname or alias.name
                        alias_map[local_name] = (target_rel, target_sym_id)

        return alias_map

    def _resolve_call_target(
        self,
        call_node: ast.Call,
        rel: str,
        class_name: Optional[str],
        local_vars: Dict[str, str],
        imports: Dict[str, Tuple[str, Optional[str]]],
        symbol_index: Dict[str, Dict[str, str]],
    ) -> Optional[str]:
        dotted = _dotted_name(call_node.func)
        if not dotted:
            return None
        parts = dotted.split(".")
        local_syms = symbol_index.get(rel, {})

        if len(parts) == 1:
            name = parts[0]
            if class_name and f"{class_name}.{name}" in local_syms:
                return local_syms[f"{class_name}.{name}"]
            if name in local_syms:
                return local_syms[name]
            imp = imports.get(name)
            if imp:
                target_rel, target_sym = imp
                if target_sym:
                    return target_sym
                return f"file:{target_rel}"
            return None

        head, tail = parts[0], parts[1]
        if head in {"self", "cls"} and class_name:
            return local_syms.get(f"{class_name}.{tail}")

        if head in local_vars:
            cls_id = local_vars[head]
            cls_node = self.nodes.get(cls_id)
            if cls_node:
                cls_rel = cls_node["path"]
                cls_qname = cls_node["qualname"]
                return symbol_index.get(cls_rel, {}).get(f"{cls_qname}.{tail}")

        imp = imports.get(head)
        if imp:
            target_rel, target_sym = imp
            if target_sym and target_sym.startswith("class:"):
                cls_node = self.nodes.get(target_sym)
                if cls_node:
                    return symbol_index.get(target_rel, {}).get(f"{cls_node['qualname']}.{tail}")
            target_syms = symbol_index.get(target_rel, {})
            if tail in target_syms:
                return target_syms[tail]
            if len(parts) >= 3 and f"{tail}.{parts[2]}" in target_syms:
                return target_syms[f"{tail}.{parts[2]}"]
            return f"file:{target_rel}"

        if head in local_syms and local_syms[head].startswith("class:"):
            return local_syms.get(f"{head}.{tail}")

        return None

    def _collect_local_var_classes(
        self,
        stmts: List[ast.stmt],
        rel: str,
        imports: Dict[str, Tuple[str, Optional[str]]],
        symbol_index: Dict[str, Dict[str, str]],
    ) -> Dict[str, str]:
        """Track simple `var = ClassName(...)` bindings inside a scope for method resolution."""
        local_vars: Dict[str, str] = {}
        local_syms = symbol_index.get(rel, {})
        for stmt in stmts:
            for node in ast.walk(stmt):
                if isinstance(node, ast.Assign) and isinstance(node.value, ast.Call):
                    ctor = _dotted_name(node.value.func)
                    if not ctor:
                        continue
                    cls_id: Optional[str] = None
                    if ctor in local_syms and local_syms[ctor].startswith("class:"):
                        cls_id = local_syms[ctor]
                    elif ctor in imports:
                        _, sym_id = imports[ctor]
                        if sym_id and sym_id.startswith("class:"):
                            cls_id = sym_id
                    if cls_id:
                        for target in node.targets:
                            if isinstance(target, ast.Name):
                                local_vars[target.id] = cls_id
        return local_vars

    def _walk_scope_calls(
        self,
        caller_id: str,
        body: List[ast.stmt],
        rel: str,
        class_name: Optional[str],
        is_test_caller: bool,
        imports: Dict[str, Tuple[str, Optional[str]]],
        symbol_index: Dict[str, Dict[str, str]],
    ) -> None:
        local_vars = self._collect_local_var_classes(body, rel, imports, symbol_index)
        file_src_id = f"file:{rel}"
        for stmt in body:
            for node in ast.walk(stmt):
                if not isinstance(node, ast.Call):
                    continue
                target_id = self._resolve_call_target(
                    node,
                    rel=rel,
                    class_name=class_name,
                    local_vars=local_vars,
                    imports=imports,
                    symbol_index=symbol_index,
                )
                if not target_id or target_id == caller_id:
                    continue
                self.add_edge(caller_id, target_id, "CALLS")
                if is_test_caller:
                    target_node = self.nodes.get(target_id)
                    if target_node and not _is_test_filename(target_node.get("path", "")):
                        self.add_edge(caller_id, target_id, "TESTS")
                        target_path = target_node.get("path")
                        if target_path:
                            self.add_edge(file_src_id, f"file:{target_path}", "TESTS")

    def _extract_calls_and_tests(
        self,
        *,
        rel: str,
        tree: ast.Module,
        is_test: bool,
        imports: Dict[str, Tuple[str, Optional[str]]],
        symbol_index: Dict[str, Dict[str, str]],
    ) -> None:
        file_id = f"file:{rel}"
        local_syms = symbol_index.get(rel, {})

        top_level_stmts = [
            s
            for s in tree.body
            if not isinstance(s, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef))
        ]
        if top_level_stmts:
            self._walk_scope_calls(
                caller_id=file_id,
                body=top_level_stmts,
                rel=rel,
                class_name=None,
                is_test_caller=is_test,
                imports=imports,
                symbol_index=symbol_index,
            )

        for stmt in tree.body:
            if isinstance(stmt, ast.ClassDef):
                is_test_cls = is_test or stmt.name.startswith("Test")
                for member in stmt.body:
                    if isinstance(member, (ast.FunctionDef, ast.AsyncFunctionDef)):
                        qual = f"{stmt.name}.{member.name}"
                        caller_id = local_syms.get(qual)
                        if caller_id:
                            self._walk_scope_calls(
                                caller_id=caller_id,
                                body=member.body,
                                rel=rel,
                                class_name=stmt.name,
                                is_test_caller=is_test_cls and member.name.startswith("test_"),
                                imports=imports,
                                symbol_index=symbol_index,
                            )
            elif isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
                caller_id = local_syms.get(stmt.name)
                if caller_id:
                    self._walk_scope_calls(
                        caller_id=caller_id,
                        body=stmt.body,
                        rel=rel,
                        class_name=None,
                        is_test_caller=is_test and stmt.name.startswith("test_"),
                        imports=imports,
                        symbol_index=symbol_index,
                    )

    def _extract_requirement_traces(
        self,
        norm_files: Dict[str, str],
        py_files: Dict[str, str],
        parsed_trees: Dict[str, ast.Module],
        file_req_mentions: Dict[str, Set[str]],
    ) -> None:
        if not any(n["kind"] == "requirement" for n in self.nodes.values()):
            return

        # Trace symbol docstrings and `test_req_<N>` names in Python files
        for rel, tree in parsed_trees.items():
            file_id = f"file:{rel}"
            for req_id in sorted(file_req_mentions.get(rel, set())):
                req_node_id = f"requirement:{req_id}"
                if req_node_id in self.nodes:
                    self.add_edge(file_id, req_node_id, "TRACES_TO")

            lines = py_files.get(rel, "").splitlines()
            for node in ast.walk(tree):
                if not isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
                    continue
                node_id = self._find_symbol_node_id(rel, node)
                if not node_id:
                    continue
                start = max(0, node.lineno - 1)
                end = min(len(lines), getattr(node, "end_lineno", node.lineno))
                snippet = "\n".join(lines[start:end])
                doc = ast.get_docstring(node) or ""
                corpus = f"{node.name}\n{doc}\n{snippet}"
                for req_id in REQ_MARKER_RE.findall(corpus):
                    req_node_id = f"requirement:{req_id}"
                    if req_node_id in self.nodes:
                        self.add_edge(node_id, req_node_id, "TRACES_TO")
                # Also match `test_req_1` / `req_1` style function names
                for m in re.finditer(r"(?:^|_)req_(\d+)(?:_|$)", node.name, re.IGNORECASE):
                    req_node_id = f"requirement:REQ-{m.group(1)}"
                    if req_node_id in self.nodes:
                        self.add_edge(node_id, req_node_id, "TRACES_TO")

        # Trace markdown task/arch links where a line cites both REQ-N and a workspace file
        known_files = [n["path"] for n in self.nodes.values() if n["kind"] == "file"]
        for doc_rel, doc_text in norm_files.items():
            if not doc_rel.endswith(".md") or doc_rel in REQUIREMENT_DOC_PATHS:
                continue
            for line in doc_text.splitlines():
                reqs_on_line = REQ_MARKER_RE.findall(line)
                if not reqs_on_line:
                    continue
                for fpath in known_files:
                    if fpath in line or Path(fpath).name in line:
                        for req_id in reqs_on_line:
                            req_node_id = f"requirement:{req_id}"
                            if req_node_id in self.nodes:
                                self.add_edge(f"file:{fpath}", req_node_id, "TRACES_TO")

    def _find_symbol_node_id(self, rel: str, ast_node: ast.AST) -> Optional[str]:
        lineno = getattr(ast_node, "lineno", None)
        name = getattr(ast_node, "name", None)
        if lineno is None or name is None:
            return None
        for nid, attrs in self.nodes.items():
            if attrs.get("path") == rel and attrs.get("name") == name and attrs.get("lineno") == lineno:
                return nid
        return None

    def _normalize_target_rel(self, raw: str) -> str:
        """Normalize a relative or workspace-contained absolute path to canonical POSIX relative form."""
        text = str(raw or "").strip()
        if not text:
            return ""
        candidate = Path(text)
        if candidate.is_absolute():
            try:
                resolved = candidate.resolve()
                ws_root = self.workspace_dir.resolve()
                if resolved.is_relative_to(ws_root):
                    return _normalize_rel_path(resolved.relative_to(ws_root).as_posix())
            except (OSError, ValueError):
                pass
        return _normalize_rel_path(text)

    def _find_file_node(self, raw_path: str) -> Tuple[str, Optional[str]]:
        """Return `(normalized_rel, file_node_id_or_None)` matching exact or Windows case-folded path."""
        norm_rel = self._normalize_target_rel(raw_path)
        if not norm_rel:
            return "", None
        file_node_id = f"file:{norm_rel}"
        if file_node_id in self.nodes:
            return norm_rel, file_node_id
        norm_cf = norm_rel.casefold()
        for nid, attrs in self.nodes.items():
            if attrs.get("kind") == "file":
                node_path = _normalize_rel_path(attrs.get("path", ""))
                if node_path and node_path.casefold() == norm_cf:
                    return node_path, nid
        return norm_rel, None

    def impacted_tests(self, changed_files: List[str], *, include_cases: bool = False) -> List[str]:
        """Return sorted direct and transitive test files (or cases) affected by `changed_files`."""
        seed_nodes: Set[str] = set()
        for raw_path in changed_files:
            rel, file_id = self._find_file_node(raw_path)
            if not rel:
                continue
            if file_id is not None:
                seed_nodes.add(file_id)
                for edge in self._outgoing.get(file_id, []):
                    if edge["type"] == "DEFINES":
                        seed_nodes.add(edge["target"])
            # Also match requirement nodes if a requirement doc was edited
            for nid, attrs in self.nodes.items():
                if attrs.get("kind") == "requirement" and _normalize_rel_path(attrs.get("path", "")) == rel:
                    seed_nodes.add(nid)

        if not seed_nodes:
            return []

        visited: Set[str] = set(seed_nodes)
        queue: List[str] = list(seed_nodes)
        impacted_test_files: Set[str] = set()
        impacted_test_cases: Set[str] = set()

        while queue:
            curr = queue.pop(0)
            curr_node = self.nodes.get(curr, {})
            kind = curr_node.get("kind")
            if kind == "file" and curr_node.get("is_test"):
                impacted_test_files.add(curr_node["path"])
            elif kind == "test_case":
                impacted_test_cases.add(f"{curr_node['path']}::{curr_node['qualname']}")
                if curr_node.get("path"):
                    impacted_test_files.add(curr_node["path"])

            # Reverse-traverse incoming dependencies without bubbling arbitrary symbol calls
            # up to unrelated symbols in container files.
            for edge in self._incoming.get(curr, []):
                etype = edge["type"]
                dep = edge["source"]
                if etype in {"CALLS", "TESTS", "TRACES_TO"}:
                    if dep not in visited:
                        visited.add(dep)
                        queue.append(dep)
                elif etype == "DEFINES" and kind == "test_case":
                    if dep not in visited:
                        visited.add(dep)
                        queue.append(dep)
                elif etype == "IMPORTS":
                    dep_node = self.nodes.get(dep, {})
                    dep_path = dep_node.get("path", "")
                    is_reexport_facade = dep_path.endswith("__init__.py") or dep_path == "tools.py"
                    # Propagate file-level IMPORTS directly to test files or re-export facades;
                    # non-test application modules propagate through actual CALLS/TESTS edges.
                    if dep_node.get("is_test") or is_reexport_facade:
                        if dep not in visited:
                            visited.add(dep)
                            queue.append(dep)

        if include_cases:
            return sorted(impacted_test_cases or impacted_test_files)
        return sorted(impacted_test_files)

    def _resolve_target_nodes(self, target: str) -> List[str]:
        cleaned = str(target or "").strip()
        if not cleaned:
            return []
        if cleaned in self.nodes:
            return [cleaned]

        norm_path = self._normalize_target_rel(cleaned)
        matches: List[str] = []
        for nid, attrs in self.nodes.items():
            if (
                _normalize_rel_path(attrs.get("path", "")) == norm_path
                or attrs.get("name") == cleaned
                or attrs.get("qualname") == cleaned
            ):
                matches.append(nid)
        return sorted(matches)

    def _score_prompt_nodes(self, prompt: str) -> Tuple[Dict[str, int], Dict[str, int]]:
        """Score KG nodes and direct file hits against prompt terms."""
        node_scores: Dict[str, int] = {}
        file_direct_scores: Dict[str, int] = {}
        if not self.nodes or not (prompt or "").strip():
            return node_scores, file_direct_scores
        exact_terms, sub_terms = _extract_prompt_terms(prompt)
        if not exact_terms and not sub_terms:
            return node_scores, file_direct_scores

        for nid, attrs in self.nodes.items():
            kind = attrs.get("kind", "")
            path = str(attrs.get("path") or "")
            name = str(attrs.get("name") or "")
            qualname = str(attrs.get("qualname") or "")
            score = 0
            if path:
                path_low = path.lower()
                base_low = Path(path).name.lower()
                stem_low = Path(path).stem.lower()
                if path_low in exact_terms or base_low in exact_terms:
                    score += 12
                elif stem_low in exact_terms or stem_low in sub_terms:
                    score += 6
                elif any(t in path_low for t in sub_terms if len(t) >= 3):
                    score += 3
            if name or qualname:
                name_low = name.lower()
                qual_low = qualname.lower()
                if name_low in exact_terms or qual_low in exact_terms:
                    score += 10
                elif name_low in sub_terms:
                    score += 6
                elif any(t in qual_low for t in sub_terms if len(t) >= 3):
                    score += 3
            if kind == "file" and attrs.get("is_test") and score == 0:
                continue
            if score > 0:
                node_scores[nid] = score
                if path:
                    file_direct_scores[path] = max(file_direct_scores.get(path, 0), score)
        return node_scores, file_direct_scores

    def _expand_and_rank_targets(
        self,
        node_scores: Dict[str, int],
        file_direct_scores: Dict[str, int],
        *,
        max_files: int = 10,
        seed_limit: int = 8,
    ) -> List[str]:
        """Expand top seed nodes 1-hop across KG edges and rank file targets."""
        if not node_scores and not file_direct_scores:
            return []

        file_hop_scores: Dict[str, int] = {}
        ranked_seeds = sorted(node_scores.keys(), key=lambda n: (-node_scores[n], n))[: max(1, int(seed_limit))]
        expansion_roots: Set[str] = set(ranked_seeds)
        for seed in list(ranked_seeds):
            if self.nodes.get(seed, {}).get("kind") == "file":
                for e in self._outgoing.get(seed, []):
                    if e.get("type") == "DEFINES":
                        expansion_roots.add(e["target"])

        edge_weights = {"TESTS": 5, "CALLS": 4, "IMPORTS": 4, "TRACES_TO": 3}
        for root_id in expansion_roots:
            for e in self._outgoing.get(root_id, []):
                etype = e.get("type", "")
                if etype not in edge_weights:
                    continue
                nb_path = str(self.nodes.get(e["target"], {}).get("path") or "")
                if nb_path:
                    file_hop_scores[nb_path] = file_hop_scores.get(nb_path, 0) + edge_weights[etype]
            for e in self._incoming.get(root_id, []):
                etype = e.get("type", "")
                if etype not in edge_weights:
                    continue
                nb_path = str(self.nodes.get(e["source"], {}).get("path") or "")
                if nb_path:
                    file_hop_scores[nb_path] = file_hop_scores.get(nb_path, 0) + edge_weights[etype]

        candidate_paths = set(file_direct_scores.keys()) | set(file_hop_scores.keys())
        ranked_paths = sorted(
            candidate_paths,
            key=lambda p: (
                0 if p in file_direct_scores else 1,
                -file_direct_scores.get(p, 0),
                -file_hop_scores.get(p, 0),
                p,
            ),
        )
        return ranked_paths[: max(1, int(max_files))]

    def select_relevant_targets_for_prompt(
        self,
        prompt: str,
        *,
        max_files: int = 10,
    ) -> List[str]:
        """Rank relevant workspace files for `prompt` by symbol/file match + 1-hop KG edge expansion."""
        node_scores, file_direct_scores = self._score_prompt_nodes(prompt)
        return self._expand_and_rank_targets(node_scores, file_direct_scores, max_files=max_files)

    def select_hybrid_targets_for_prompt(
        self,
        prompt: str,
        vector_store: Optional[Any] = None,
        *,
        max_files: int = 10,
        top_k: int = 5,
    ) -> List[str]:
        """Merge semantic vector hits with KG symbol/file matches and expand 1-hop for linked tests/imports."""
        if not (prompt or "").strip():
            return []

        node_scores, file_direct_scores = self._score_prompt_nodes(prompt)
        semantic_hits: List[Dict[str, Any]] = []
        if vector_store is not None:
            try:
                semantic_hits = list(vector_store.search_semantic(prompt, top_k=top_k) or [])
            except Exception:
                semantic_hits = []

        for hit in semantic_hits:
            if not isinstance(hit, dict):
                continue
            rel_path = _normalize_rel_path(str(hit.get("file_path") or ""))
            if not rel_path:
                continue
            raw_score = float(hit.get("score") or 0.0)
            sem_bonus = max(1, round(max(0.0, min(1.0, raw_score)) * 10))
            file_direct_scores[rel_path] = file_direct_scores.get(rel_path, 0) + sem_bonus

            file_nid = f"file:{rel_path}"
            if file_nid in self.nodes:
                node_scores[file_nid] = node_scores.get(file_nid, 0) + sem_bonus

            symbol = str(hit.get("symbol") or "").strip()
            if symbol and symbol != "<module>":
                for nid, attrs in self.nodes.items():
                    if attrs.get("path") == rel_path and (
                        attrs.get("qualname") == symbol or attrs.get("name") == symbol
                    ):
                        node_scores[nid] = node_scores.get(nid, 0) + sem_bonus + 2

        seed_limit = max(8, len(semantic_hits) + 4)
        return self._expand_and_rank_targets(
            node_scores,
            file_direct_scores,
            max_files=max_files,
            seed_limit=seed_limit,
        )

    def get_subgraph_context(
        self,
        targets: List[str],
        depth: int = 1,
        max_chars: int = 6000,
    ) -> str:
        """Format a compact, token-budgeted dependency slice around `targets`."""
        budget = max(120, int(max_chars))
        seed_ids: List[str] = []
        seen_seeds: Set[str] = set()
        for t in targets:
            for nid in self._resolve_target_nodes(t):
                if nid not in seen_seeds:
                    seen_seeds.add(nid)
                    seed_ids.append(nid)

        if not seed_ids:
            msg = "No matching files, symbols, or requirements found in the knowledge graph."
            return msg[:budget]

        hop_limit = max(0, int(depth))
        visited_depth: Dict[str, int] = {nid: 0 for nid in seed_ids}
        frontier: List[str] = list(seed_ids)

        while frontier:
            curr = frontier.pop(0)
            d = visited_depth[curr]
            if d >= hop_limit:
                continue
            neighbors = [e["target"] for e in self._outgoing.get(curr, [])] + [
                e["source"] for e in self._incoming.get(curr, [])
            ]
            for nb in neighbors:
                if nb not in visited_depth:
                    visited_depth[nb] = d + 1
                    frontier.append(nb)

        ordered_nodes = sorted(
            visited_depth.keys(),
            key=lambda nid: (visited_depth[nid], self.nodes[nid].get("kind", ""), nid),
        )

        lines: List[str] = [
            f"### Knowledge Graph Subgraph (targets={len(seed_ids)}, depth={hop_limit}, nodes={len(ordered_nodes)})",
        ]

        for nid in ordered_nodes:
            node = self.nodes[nid]
            kind = node.get("kind", "node")
            if kind == "file":
                tag = "test-file" if node.get("is_test") else "file"
                header = f"- [{tag}] `{node.get('path')}`"
            elif kind == "requirement":
                header = f"- [requirement] `{node.get('name')}` ({node.get('path')}:{node.get('lineno')}) — {node.get('text', '')}"
            elif kind in {"function", "test_case"}:
                header = f"- [{kind}] `{node.get('path')}:{node.get('lineno')}` `{node.get('signature') or node.get('qualname')}`"
            else:
                header = f"- [{kind}] `{node.get('path')}:{node.get('lineno')}` `{node.get('qualname') or node.get('name')}`"
            lines.append(header)

            out_edges = [e for e in self._outgoing.get(nid, []) if e["target"] in visited_depth]
            in_edges = [e for e in self._incoming.get(nid, []) if e["source"] in visited_depth]

            for etype, label in (
                ("DEFINES", "defines"),
                ("IMPORTS", "imports"),
                ("CALLS", "calls"),
                ("TESTS", "tests"),
                ("TRACES_TO", "traces_to"),
            ):
                targets_for_type = [self._short_label(e["target"]) for e in out_edges if e["type"] == etype]
                if targets_for_type:
                    lines.append(f"  - {label}: {', '.join(sorted(set(targets_for_type))[:12])}")

            for etype, label in (
                ("CALLS", "called_by"),
                ("IMPORTS", "imported_by"),
                ("TESTS", "tested_by"),
                ("TRACES_TO", "traced_by"),
            ):
                sources_for_type = [self._short_label(e["source"]) for e in in_edges if e["type"] == etype]
                if sources_for_type:
                    lines.append(f"  - {label}: {', '.join(sorted(set(sources_for_type))[:12])}")

        text = "\n".join(lines)
        if len(text) <= budget:
            return text

        footer = f"\n... [truncated to {budget} chars]"
        cutoff = max(0, budget - len(footer))
        trimmed = text[:cutoff]
        last_nl = trimmed.rfind("\n")
        if last_nl > cutoff // 2:
            trimmed = trimmed[:last_nl]
        result = trimmed.rstrip() + footer
        return result[:budget]

    def _short_label(self, node_id: str) -> str:
        node = self.nodes.get(node_id)
        if not node:
            return node_id
        kind = node.get("kind")
        if kind == "file":
            return node.get("path", node_id)
        if kind == "requirement":
            return node.get("name", node_id)
        return f"{node.get('path')}:{node.get('qualname') or node.get('name')}"

    def summary_stats(self, max_items: int = 20) -> Dict[str, Any]:
        """Return node/edge counts and capped unlinked requirements/symbols lists."""
        limit = max(0, int(max_items))
        nodes_by_kind: Dict[str, int] = {k: 0 for k in NODE_KINDS}
        for node in self.nodes.values():
            kind = node.get("kind", "other")
            nodes_by_kind[kind] = nodes_by_kind.get(kind, 0) + 1

        edges_by_type: Dict[str, int] = {e: 0 for e in EDGE_TYPES}
        for edge in self.edges:
            etype = edge.get("type", "OTHER")
            edges_by_type[etype] = edges_by_type.get(etype, 0) + 1

        all_unlinked_requirements: List[str] = []
        all_unlinked_symbols: List[str] = []

        for nid, node in sorted(self.nodes.items()):
            kind = node.get("kind")
            incoming = self._incoming.get(nid, [])
            if kind == "requirement":
                if not any(e["type"] == "TRACES_TO" for e in incoming):
                    all_unlinked_requirements.append(node.get("name", nid))
            elif kind in {"class", "function"}:
                path = node.get("path", "")
                if _is_test_filename(path):
                    continue
                has_link = any(e["type"] in {"TESTS", "CALLS", "TRACES_TO"} for e in incoming)
                if not has_link:
                    all_unlinked_symbols.append(f"{path}::{node.get('qualname') or node.get('name')}")

        capped_requirements = all_unlinked_requirements[:limit]
        capped_symbols = all_unlinked_symbols[:limit]
        remaining_requirements = max(0, len(all_unlinked_requirements) - len(capped_requirements))
        remaining_symbols = max(0, len(all_unlinked_symbols) - len(capped_symbols))
        remaining_total = remaining_requirements + remaining_symbols
        total_nodes = len(self.nodes)
        total_edges = len(self.edges)

        return {
            "workspace": str(self.workspace_dir),
            "node_count": total_nodes,
            "edge_count": total_edges,
            "total_nodes": total_nodes,
            "total_edges": total_edges,
            "nodes_by_kind": nodes_by_kind,
            "edges_by_type": edges_by_type,
            "unlinked_count": len(all_unlinked_requirements) + len(all_unlinked_symbols),
            "unlinked_requirements_count": len(all_unlinked_requirements),
            "unlinked_symbols_count": len(all_unlinked_symbols),
            "unlinked_requirements": capped_requirements,
            "unlinked_symbols": capped_symbols,
            "max_items": limit,
            "truncated": remaining_total > 0,
            "remaining": remaining_total,
            "remaining_requirements": remaining_requirements,
            "remaining_symbols": remaining_symbols,
        }

    def _rebuild_edge_indices(self) -> None:
        """Prune dangling edges and rebuild `_edge_keys`, `_outgoing`, and `_incoming`."""
        valid_edges: List[Dict[str, str]] = []
        edge_keys: Set[Tuple[str, str, str]] = set()
        outgoing: Dict[str, List[Dict[str, str]]] = {}
        incoming: Dict[str, List[Dict[str, str]]] = {}
        for edge in self.edges:
            src = edge.get("source", "")
            dst = edge.get("target", "")
            etype = edge.get("type", "")
            if src not in self.nodes or dst not in self.nodes or not etype:
                continue
            key = (src, dst, etype)
            if key in edge_keys:
                continue
            edge_keys.add(key)
            clean_edge = {"source": src, "target": dst, "type": etype}
            valid_edges.append(clean_edge)
            outgoing.setdefault(src, []).append(clean_edge)
            incoming.setdefault(dst, []).append(clean_edge)
        self.edges = valid_edges
        self._edge_keys = edge_keys
        self._outgoing = outgoing
        self._incoming = incoming

    def _scan_workspace_py_and_reqs(self) -> Tuple[Dict[str, Path], Dict[str, Path]]:
        """Return `(code_files_by_rel, req_docs_by_rel)` present in `self.workspace_dir`."""
        code_map: Dict[str, Path] = {}
        req_map: Dict[str, Path] = {}
        if not self.workspace_dir.is_dir():
            return code_map, req_map
        for root, dirs, filenames in os.walk(self.workspace_dir):
            root_path = Path(root)
            dirs[:] = sorted(
                d
                for d in dirs
                if not _is_ignored_dir(d)
                and not (root_path / d).is_symlink()
            )
            for fname in sorted(filenames):
                fpath = root_path / fname
                if fpath.is_symlink() or _is_env_name(fname):
                    continue
                rel = _normalize_rel_path(fpath.relative_to(self.workspace_dir).as_posix())
                if not rel or _has_ignored_part(rel):
                    continue
                if _is_supported_code_file(fname) and not rel.startswith(".factory/"):
                    code_map[rel] = fpath
                elif rel in REQUIREMENT_DOC_PATHS:
                    req_map[rel] = fpath
        return code_map, req_map

    @staticmethod
    def _read_utf8_if_text(fpath: Path) -> Optional[str]:
        try:
            raw = fpath.read_bytes()
        except OSError:
            return None
        if b"\x00" in raw[:1024]:
            return None
        return raw.decode("utf-8", errors="replace")

    def _build_symbol_index_from_nodes(self) -> Dict[str, Dict[str, str]]:
        symbol_index: Dict[str, Dict[str, str]] = {}
        for nid, attrs in self.nodes.items():
            kind = attrs.get("kind")
            path = attrs.get("path")
            if kind in {"class", "function", "test_case"} and path:
                qual = attrs.get("qualname") or attrs.get("name")
                if qual:
                    symbol_index.setdefault(path, {})[qual] = nid
        return symbol_index

    @staticmethod
    def _normalize_node_id(raw_id: str) -> str:
        """Normalize path segments inside `<kind>:<path>` or `<kind>:<path>::<qual>` node IDs."""
        if not raw_id or ":" not in raw_id:
            return raw_id
        kind, rest = raw_id.split(":", 1)
        if kind == "requirement":
            return raw_id
        if "::" in rest:
            raw_path, qual = rest.split("::", 1)
            norm_path = _normalize_rel_path(raw_path)
            return f"{kind}:{norm_path}::{qual}" if norm_path else raw_id
        norm_path = _normalize_rel_path(rest)
        return f"{kind}:{norm_path}" if norm_path else raw_id

    def _load_persisted_into_self(self) -> bool:
        for candidate in (self.storage_path, self.juno_storage_path):
            if not candidate.is_file():
                continue
            try:
                data = json.loads(candidate.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            self.clear()
            raw_hashes = data.get("file_hashes")
            if isinstance(raw_hashes, dict):
                self.file_hashes = {
                    _normalize_rel_path(k): str(v)
                    for k, v in raw_hashes.items()
                    if isinstance(k, str)
                    and isinstance(v, str)
                    and _normalize_rel_path(k)
                    and not _has_ignored_part(k)
                }
            id_remap: Dict[str, str] = {}
            dropped_any = False
            for node in data.get("nodes", []):
                raw_nid = node.get("id")
                if not raw_nid:
                    continue
                attrs = {k: v for k, v in node.items() if k != "id"}
                raw_path = attrs.get("path")
                if isinstance(raw_path, str):
                    norm_path = _normalize_rel_path(raw_path)
                    if attrs.get("kind") != "requirement" and _has_ignored_part(norm_path):
                        dropped_any = True
                        continue
                    attrs["path"] = norm_path
                norm_nid = self._normalize_node_id(str(raw_nid))
                id_remap[str(raw_nid)] = norm_nid
                self.add_node(norm_nid, **attrs)
            for edge in data.get("edges", []):
                raw_src, raw_dst, etype = edge.get("source"), edge.get("target"), edge.get("type")
                if raw_src and raw_dst and etype:
                    src = id_remap.get(str(raw_src), self._normalize_node_id(str(raw_src)))
                    dst = id_remap.get(str(raw_dst), self._normalize_node_id(str(raw_dst)))
                    self.add_edge(src, dst, etype)
            if dropped_any:
                self._rebuild_edge_indices()
            return True
        return False

    def update_incremental(
        self,
        changed_files: Optional[List[str]] = None,
        *,
        persist: bool = True,
        _from_cache: bool = False,
    ) -> "CodeKnowledgeGraph":
        """Re-parse only added/modified Python & JS/TS files and prune deleted files."""
        if not self.nodes and not self.file_hashes:
            if not self._load_persisted_into_self():
                return self.build(persist=persist)

        dirty_code: Dict[str, Tuple[str, str]] = {}
        deleted_code: Set[str] = set()
        reqs_changed = False

        if changed_files is None:
            disk_code, disk_reqs = self._scan_workspace_py_and_reqs()
            known_code = {
                rel for rel in self.file_hashes if _is_supported_code_file(rel)
            } | {
                attrs["path"]
                for attrs in self.nodes.values()
                if attrs.get("kind") == "file" and _is_supported_code_file(attrs.get("path", ""))
            }
            deleted_code = {rel for rel in known_code if rel not in disk_code}
            for rel, fpath in disk_code.items():
                try:
                    stat = fpath.stat()
                    mtime_sig = (stat.st_mtime_ns, stat.st_size)
                except OSError:
                    continue
                if (
                    rel in self.file_hashes
                    and self.file_mtimes.get(rel) == mtime_sig
                    and f"file:{rel}" in self.nodes
                ):
                    continue
                text = self._read_utf8_if_text(fpath)
                if text is None:
                    continue
                self.file_mtimes[rel] = mtime_sig
                sha = _sha256_text(text)
                if self.file_hashes.get(rel) != sha or f"file:{rel}" not in self.nodes:
                    dirty_code[rel] = (text, sha)

            known_reqs = {rel for rel in self.file_hashes if rel in REQUIREMENT_DOC_PATHS}
            if known_reqs != set(disk_reqs.keys()):
                reqs_changed = True
            else:
                for rel, fpath in disk_reqs.items():
                    try:
                        stat = fpath.stat()
                        mtime_sig = (stat.st_mtime_ns, stat.st_size)
                    except OSError:
                        continue
                    if rel in self.file_hashes and self.file_mtimes.get(rel) == mtime_sig:
                        continue
                    text = self._read_utf8_if_text(fpath)
                    if text is not None:
                        self.file_mtimes[rel] = mtime_sig
                        if self.file_hashes.get(rel) != _sha256_text(text):
                            reqs_changed = True
                            break
        else:
            for raw_path in changed_files:
                rel = _normalize_rel_path(raw_path)
                if not rel:
                    continue
                if rel in REQUIREMENT_DOC_PATHS:
                    reqs_changed = True
                    continue
                if not _is_supported_code_file(rel) or rel.startswith(".factory/"):
                    continue
                if _has_ignored_part(rel):
                    continue
                fpath = self.workspace_dir / rel
                if not fpath.is_file() or fpath.is_symlink():
                    if rel in self.file_hashes or f"file:{rel}" in self.nodes:
                        deleted_code.add(rel)
                    continue
                text = self._read_utf8_if_text(fpath)
                if text is None:
                    continue
                try:
                    stat = fpath.stat()
                    self.file_mtimes[rel] = (stat.st_mtime_ns, stat.st_size)
                except OSError:
                    pass
                sha = _sha256_text(text)
                if self.file_hashes.get(rel) != sha or f"file:{rel}" not in self.nodes:
                    dirty_code[rel] = (text, sha)

        if not dirty_code and not deleted_code and not reqs_changed:
            if persist and not self.storage_path.is_file():
                self.save()
            if not _from_cache:
                with _GRAPH_CACHE_LOCK:
                    _GRAPH_CACHE[self.workspace_dir] = self._clone()
            return self

        if reqs_changed:
            return self.build(persist=persist)

        if deleted_code:
            deleted_node_ids = {
                nid
                for nid, attrs in self.nodes.items()
                if attrs.get("kind") != "requirement" and attrs.get("path") in deleted_code
            }
            for nid in deleted_node_ids:
                self.nodes.pop(nid, None)
            for rel in deleted_code:
                self.file_hashes.pop(rel, None)
                self.file_mtimes.pop(rel, None)
            self.edges = [
                e
                for e in self.edges
                if e.get("source") not in deleted_node_ids and e.get("target") not in deleted_node_ids
            ]

        dirty_paths = set(dirty_code.keys())
        if dirty_paths:
            dirty_node_ids = {
                nid
                for nid, attrs in self.nodes.items()
                if attrs.get("kind") != "requirement" and attrs.get("path") in dirty_paths
            }
            for nid in dirty_node_ids:
                self.nodes.pop(nid, None)
            # Drop only outgoing edges from modified files; incoming edges to surviving
            # symbol IDs remain intact and dangling edges are pruned in _rebuild_edge_indices().
            self.edges = [
                e
                for e in self.edges
                if e.get("source") not in dirty_node_ids
            ]

        # Sync _edge_keys/_outgoing/_incoming before re-extracting dirty files so add_edge
        # never skips re-creating DEFINES/IMPORTS/CALLS edges that were removed from self.edges.
        self._edge_keys = {
            (e["source"], e["target"], e["type"])
            for e in self.edges
            if e.get("source") and e.get("target") and e.get("type")
        }

        parsed_trees: Dict[str, ast.Module] = {}
        file_req_mentions: Dict[str, Set[str]] = {}
        py_sources: Dict[str, str] = {}
        dirty_js: Dict[str, str] = {}
        dirty_html: Dict[str, str] = {}
        dirty_css: Dict[str, str] = {}
        for rel, (source, sha) in dirty_code.items():
            self.file_hashes[rel] = sha
            is_test = _is_test_filename(rel)
            self.add_node(
                f"file:{rel}",
                kind="file",
                name=Path(rel).name,
                path=rel,
                is_test=is_test,
                lines=len(source.splitlines()),
            )
            file_req_mentions[rel] = set(REQ_MARKER_RE.findall(source))
            if rel.endswith(".py"):
                py_sources[rel] = source
                try:
                    tree = ast.parse(source, filename=rel)
                except SyntaxError:
                    continue
                parsed_trees[rel] = tree
                self._extract_file_symbols(rel, tree, is_test=is_test)
            elif _is_js_ts_filename(rel):
                dirty_js[rel] = source
                self._extract_js_ts_symbols(rel, source, is_test=is_test)
            elif _is_html_filename(rel):
                dirty_html[rel] = source
            elif _is_css_filename(rel):
                dirty_css[rel] = source

        if parsed_trees or dirty_js or dirty_html or dirty_css:
            symbol_index = self._build_symbol_index_from_nodes()
            if parsed_trees:
                all_py_paths = [
                    attrs["path"]
                    for attrs in self.nodes.values()
                    if attrs.get("kind") == "file" and attrs.get("path", "").endswith(".py")
                ]
                module_map = self._build_module_index(all_py_paths)
                import_tables: Dict[str, Dict[str, Tuple[str, Optional[str]]]] = {}
                for rel, tree in parsed_trees.items():
                    import_tables[rel] = self._extract_imports(rel, tree, module_map, symbol_index)
                for rel, tree in parsed_trees.items():
                    self._extract_calls_and_tests(
                        rel=rel,
                        tree=tree,
                        is_test=_is_test_filename(rel),
                        imports=import_tables.get(rel, {}),
                        symbol_index=symbol_index,
                    )
                self._extract_requirement_traces({}, py_sources, parsed_trees, file_req_mentions)

            if dirty_js or dirty_html or dirty_css:
                all_css_paths = {
                    attrs["path"]
                    for attrs in self.nodes.values()
                    if attrs.get("kind") == "file" and _is_css_filename(attrs.get("path", ""))
                }
                all_js_paths = {
                    attrs["path"]
                    for attrs in self.nodes.values()
                    if attrs.get("kind") == "file" and _is_js_ts_filename(attrs.get("path", ""))
                }
                all_web_asset_paths = all_js_paths | all_css_paths
                for rel, source in dirty_js.items():
                    self._extract_js_ts_edges(
                        rel=rel,
                        source=source,
                        is_test=_is_test_filename(rel),
                        known_js_paths=all_web_asset_paths,
                        symbol_index=symbol_index,
                        req_mentions=file_req_mentions.get(rel, set()),
                    )
                for rel, source in dirty_html.items():
                    self._extract_html_edges(
                        rel=rel,
                        source=source,
                        known_asset_paths=all_web_asset_paths,
                        req_mentions=file_req_mentions.get(rel, set()),
                    )
                for rel, source in dirty_css.items():
                    self._extract_css_edges(
                        rel=rel,
                        source=source,
                        known_css_paths=all_css_paths,
                        req_mentions=file_req_mentions.get(rel, set()),
                    )

        self._rebuild_edge_indices()
        if persist:
            self.save()
        if not _from_cache:
            with _GRAPH_CACHE_LOCK:
                _GRAPH_CACHE[self.workspace_dir] = self._clone()
        return self

    def get_requirement_traceability(
        self,
        req_ids: Optional[Iterable[str]] = None,
    ) -> List[Dict[str, Any]]:
        """Return structured Requirement -> Code -> Test traceability records."""
        filter_set = {r for r in req_ids} if req_ids is not None else None
        records: List[Dict[str, Any]] = []
        req_nodes = sorted(
            (
                (nid, attrs)
                for nid, attrs in self.nodes.items()
                if attrs.get("kind") == "requirement"
                and (filter_set is None or attrs.get("name") in filter_set or nid in filter_set)
            ),
            key=lambda item: item[1].get("name", item[0]),
        )
        for req_nid, req_attrs in req_nodes:
            implementing_symbols: List[str] = []
            implementing_files: Set[str] = set()
            covering_tests: List[str] = []
            covering_test_files: Set[str] = set()

            for edge in self._incoming.get(req_nid, []):
                if edge["type"] != "TRACES_TO":
                    continue
                src_node = self.nodes.get(edge["source"])
                if not src_node:
                    continue
                kind = src_node.get("kind")
                path = src_node.get("path", "")
                if kind == "test_case" or (kind == "file" and src_node.get("is_test")):
                    label = (
                        f"{path}::{src_node.get('qualname') or src_node.get('name')}"
                        if kind == "test_case"
                        else path
                    )
                    if label not in covering_tests:
                        covering_tests.append(label)
                    if path:
                        covering_test_files.add(path)
                elif kind in {"class", "function"}:
                    label = f"{path}::{src_node.get('qualname') or src_node.get('name')}"
                    if label not in implementing_symbols:
                        implementing_symbols.append(label)
                    if path:
                        implementing_files.add(path)
                elif kind == "file" and path:
                    implementing_files.add(path)

            # Also discover covering tests via TESTS edges targeting implementing symbols/files
            impl_node_ids = {
                edge["source"]
                for edge in self._incoming.get(req_nid, [])
                if edge["type"] == "TRACES_TO"
                and self.nodes.get(edge["source"], {}).get("kind") in {"class", "function", "file"}
                and not self.nodes.get(edge["source"], {}).get("is_test")
            }
            for impl_nid in impl_node_ids:
                for t_edge in self._incoming.get(impl_nid, []):
                    if t_edge["type"] != "TESTS":
                        continue
                    tnode = self.nodes.get(t_edge["source"])
                    if not tnode:
                        continue
                    tpath = tnode.get("path", "")
                    if tnode.get("kind") == "test_case":
                        tlabel = f"{tpath}::{tnode.get('qualname') or tnode.get('name')}"
                        if tlabel not in covering_tests:
                            covering_tests.append(tlabel)
                    if tpath:
                        covering_test_files.add(tpath)

            records.append(
                {
                    "id": req_attrs.get("name", req_nid),
                    "source_doc": req_attrs.get("path", ""),
                    "lineno": req_attrs.get("lineno"),
                    "text": req_attrs.get("text", ""),
                    "implementing_files": sorted(implementing_files),
                    "implementing_symbols": sorted(implementing_symbols),
                    "covering_tests": sorted(covering_tests),
                    "covering_test_files": sorted(covering_test_files),
                    "covered": bool(covering_tests or covering_test_files),
                }
            )
        return records

    def get_blast_radius(self, target_file: str) -> Dict[str, Any]:
        """Compute defined symbols, direct/transitive dependents, impacted tests, and REQ-* links for `target_file`."""
        norm_rel, matched_file_node_id = self._find_file_node(target_file)
        file_exists = matched_file_node_id is not None

        defined_symbols: List[Dict[str, Any]] = []
        seed_nodes: Set[str] = set()
        if file_exists and matched_file_node_id is not None:
            seed_nodes.add(matched_file_node_id)
            for nid, attrs in sorted(
                self.nodes.items(),
                key=lambda item: (item[1].get("lineno") or 0, item[0]),
            ):
                if (
                    _normalize_rel_path(attrs.get("path", "")) == norm_rel
                    and attrs.get("kind") in {"class", "function", "test_case"}
                ):
                    seed_nodes.add(nid)
                    defined_symbols.append(
                        {
                            "id": nid,
                            "kind": attrs["kind"],
                            "name": attrs.get("name", ""),
                            "qualname": attrs.get("qualname") or attrs.get("name", ""),
                            "lineno": attrs.get("lineno"),
                            "signature": attrs.get("signature", ""),
                        }
                    )

        direct_dependents: Set[str] = set()
        for seed in seed_nodes:
            for edge in self._incoming.get(seed, []):
                if edge["type"] not in {"IMPORTS", "CALLS", "TESTS"}:
                    continue
                src_node = self.nodes.get(edge["source"], {})
                src_path = src_node.get("path", "")
                if src_path and src_path != norm_rel:
                    direct_dependents.add(src_path)

        transitive_dependents: Set[str] = set(direct_dependents)
        visited: Set[str] = set(seed_nodes)
        queue: List[str] = list(seed_nodes)
        while queue:
            curr = queue.pop(0)
            curr_node = self.nodes.get(curr, {})
            curr_path = curr_node.get("path", "")
            if curr_path and curr_path != norm_rel:
                transitive_dependents.add(curr_path)
                # Expand from a reached symbol to its container file so upstream IMPORTS are traversed too
                container_id = f"file:{curr_path}"
                if container_id in self.nodes and container_id not in visited:
                    visited.add(container_id)
                    queue.append(container_id)

            for edge in self._incoming.get(curr, []):
                etype = edge["type"]
                src = edge["source"]
                if etype in {"IMPORTS", "CALLS", "TESTS"} and src not in visited:
                    visited.add(src)
                    queue.append(src)
                elif etype == "DEFINES" and curr_node.get("kind") in {"class", "function", "test_case"}:
                    if src not in visited:
                        visited.add(src)
                        queue.append(src)

        impacted_test_files = self.impacted_tests([norm_rel])
        impacted_test_cases = self.impacted_tests([norm_rel], include_cases=True)

        linked_req_ids: Set[str] = set()
        for seed in seed_nodes:
            for edge in self._outgoing.get(seed, []):
                if edge["type"] == "TRACES_TO":
                    req_node = self.nodes.get(edge["target"], {})
                    if req_node.get("kind") == "requirement":
                        linked_req_ids.add(req_node.get("name", edge["target"]))
        linked_requirements = (
            self.get_requirement_traceability(linked_req_ids) if linked_req_ids else []
        )

        return {
            "target_file": norm_rel,
            "exists": file_exists,
            "defined_symbols": defined_symbols,
            "direct_dependents": sorted(direct_dependents),
            "transitive_dependents": sorted(transitive_dependents),
            "impacted_tests": impacted_test_files,
            "impacted_test_cases": impacted_test_cases,
            "linked_requirements": linked_requirements,
        }

    def to_dict(self) -> Dict[str, Any]:
        return {
            "workspace": str(self.workspace_dir),
            "stats": self.summary_stats(),
            "file_hashes": dict(sorted(self.file_hashes.items())),
            "nodes": [self.nodes[k] for k in sorted(self.nodes)],
            "edges": list(self.edges),
        }

    def save(self, output_path: Optional[Path] = None) -> Path:
        """Persist the knowledge graph JSON to `.factory/knowledge_graph.json` and `.juno/knowledge_graph.json`."""
        payload_text = json.dumps(self.to_dict(), indent=2) + "\n"
        target = output_path or self.storage_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(payload_text, encoding="utf-8")
        if output_path is None:
            juno_target = self.juno_storage_path
            juno_target.parent.mkdir(parents=True, exist_ok=True)
            juno_target.write_text(payload_text, encoding="utf-8")
        return target

    @classmethod
    def load(cls, workspace_dir: Optional[Path | str] = None) -> "CodeKnowledgeGraph":
        """Load persisted Knowledge Graph JSON, or build if missing."""
        graph = cls(workspace_dir=workspace_dir)
        if graph._load_persisted_into_self():
            return graph
        return graph.build(persist=False)
