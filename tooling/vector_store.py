"""ChromaDB-backed AST-aware semantic vector store for Juno AI hybrid retrieval."""

from __future__ import annotations

import ast
from dataclasses import dataclass
import gc
import hashlib
import logging
import math
import os
from pathlib import Path
import threading
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

from google import genai
from google.genai import types

from tooling.knowledge_graph import IGNORED_DIRS, _normalize_rel_path
from tooling.sandbox import _is_env_name, get_gemini_api_key, get_workspace_dir

try:
    import chromadb
except Exception:  # pragma: no cover - graceful fallback when chromadb is missing
    chromadb = None  # type: ignore[assignment]

logger = logging.getLogger("juno.vector_store")

EMBEDDING_MODEL = "gemini-embedding-001"
DEFAULT_OUTPUT_DIMENSIONALITY = 768
FULL_EMBEDDING_DIMENSIONALITY = 3072
CHROMA_REL_DIR = ".factory/chroma_db"
MAX_INDEXABLE_BYTES = 512 * 1024
DEFAULT_CHUNK_TARGET_CHARS = 2000  # ~500 tokens at ~4 chars/token
DEFAULT_CHUNK_OVERLAP_CHARS = 400  # ~100-token overlap
MAX_AST_CHUNK_CHARS = 8000
EMBED_BATCH_SIZE = 32

INDEXABLE_TEXT_EXTENSIONS = frozenset({
    ".py",
    ".js",
    ".jsx",
    ".ts",
    ".tsx",
    ".mjs",
    ".cjs",
    ".mts",
    ".cts",
    ".md",
    ".txt",
    ".json",
    ".yml",
    ".yaml",
    ".toml",
    ".html",
    ".css",
    ".sql",
    ".sh",
})

_STORE_CACHE: Dict[Path, "CodeVectorStore"] = {}
_STORE_CACHE_LOCK = threading.RLock()


def _l2_normalize(vec: Sequence[float]) -> List[float]:
    """Return an L2-normalized float vector (preserving zero vectors safely)."""
    floats = [float(x) for x in vec]
    norm = math.sqrt(sum(x * x for x in floats))
    if norm <= 0.0:
        return floats
    return [x / norm for x in floats]


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", errors="replace")).hexdigest()


def _embeddings_disabled() -> bool:
    raw = (os.environ.get("JUNO_DISABLE_EMBEDDINGS") or "").strip().lower()
    return raw in {"1", "true", "yes", "on"}


def _auto_embed_enabled() -> bool:
    raw = (os.environ.get("JUNO_AUTO_EMBED") or "").strip().lower()
    return raw in {"1", "true", "yes", "on"}


def _clear_shared_chroma_systems(target_workspace: Optional[Path] = None) -> None:
    """Stop and evict ChromaDB SharedSystemClient entries for `target_workspace` (or all)."""
    try:
        from chromadb.api.client import SharedSystemClient
    except Exception:
        return
    registry = getattr(SharedSystemClient, "_identifier_to_system", None)
    if not isinstance(registry, dict) or not registry:
        return

    ws_resolved = target_workspace.expanduser().resolve() if target_workspace is not None else None
    to_remove: List[str] = []
    for key in list(registry.keys()):
        if ws_resolved is None:
            to_remove.append(key)
            continue
        try:
            key_path = Path(str(key)).expanduser().resolve()
            if key_path == ws_resolved or key_path.is_relative_to(ws_resolved):
                to_remove.append(key)
                continue
        except Exception:
            pass
        if str(ws_resolved) in str(key):
            to_remove.append(key)

    for key in to_remove:
        system = registry.pop(key, None)
        if system is not None and hasattr(system, "stop"):
            try:
                system.stop()
            except Exception:
                pass
    if to_remove:
        gc.collect()


def _is_indexable_rel_path(rel_posix: str) -> bool:
    norm = _normalize_rel_path(rel_posix)
    if not norm or norm.startswith(".factory/"):
        return False
    parts = Path(norm).parts
    if any(part in IGNORED_DIRS or _is_env_name(part) for part in parts):
        return False
    return Path(norm).suffix.lower() in INDEXABLE_TEXT_EXTENSIONS


@dataclass(frozen=True)
class CodeChunk:
    """One semantic code or documentation chunk with line bounds and content hash."""

    chunk_id: str
    file_path: str
    start_line: int
    end_line: int
    symbol: str
    text: str
    sha256: str


def _make_chunk(
    *,
    rel_path: str,
    symbol: str,
    start_line: int,
    end_line: int,
    raw_snippet: str,
    used_ids: Dict[str, int],
    fallback_idx: Optional[int] = None,
) -> CodeChunk:
    label = symbol or f"chunk_{fallback_idx if fallback_idx is not None else start_line}"
    base_id = f"{rel_path}::{label}"
    count = used_ids.get(base_id, 0) + 1
    used_ids[base_id] = count
    chunk_id = base_id if count == 1 else f"{base_id}#{count}"

    header = f"# File: {rel_path}" + (f" | Symbol: {symbol}" if symbol else "")
    embed_text = f"{header}\n{raw_snippet}"
    # Hash content + file/symbol identity (not line numbers) so line shifts don't force re-embedding.
    sha256 = _sha256_text(f"{rel_path}\n{symbol}\n{raw_snippet}")
    return CodeChunk(
        chunk_id=chunk_id,
        file_path=rel_path,
        start_line=start_line,
        end_line=end_line,
        symbol=symbol,
        text=embed_text,
        sha256=sha256,
    )


def _chunk_line_span_overlapping(
    rel_path: str,
    lines: List[str],
    *,
    span_start_line: int,
    span_end_line: int,
    symbol: str,
    used_ids: Dict[str, int],
    target_chars: int = DEFAULT_CHUNK_TARGET_CHARS,
    overlap_chars: int = DEFAULT_CHUNK_OVERLAP_CHARS,
) -> List[CodeChunk]:
    """Split a contiguous 1-based line span into overlapping ~500-token chunks."""
    if not lines or span_start_line > span_end_line:
        return []

    chunks: List[CodeChunk] = []
    idx = span_start_line - 1  # 0-based
    end_limit = min(len(lines), span_end_line)  # exclusive 0-based

    while idx < end_limit:
        cur_end = idx
        char_count = 0
        while cur_end < end_limit:
            line_len = len(lines[cur_end]) + 1
            if cur_end > idx and char_count + line_len > target_chars:
                break
            char_count += line_len
            cur_end += 1

        snippet = "\n".join(lines[idx:cur_end])
        if snippet.strip():
            chunks.append(
                _make_chunk(
                    rel_path=rel_path,
                    symbol=symbol,
                    start_line=idx + 1,
                    end_line=cur_end,
                    raw_snippet=snippet,
                    used_ids=used_ids,
                    fallback_idx=len(chunks) + 1,
                )
            )

        if cur_end >= end_limit:
            break

        overlap_acc = 0
        back_idx = cur_end
        while back_idx > idx + 1 and overlap_acc < overlap_chars:
            back_idx -= 1
            overlap_acc += len(lines[back_idx]) + 1
        next_idx = back_idx if back_idx > idx else cur_end
        idx = next_idx

    return chunks


def _ast_node_span(node: ast.AST, total_lines: int) -> Tuple[int, int]:
    start = int(getattr(node, "lineno", 1) or 1)
    decorators = getattr(node, "decorator_list", None) or []
    for dec in decorators:
        dec_line = getattr(dec, "lineno", None)
        if isinstance(dec_line, int) and dec_line < start:
            start = dec_line
    end = int(getattr(node, "end_lineno", start) or start)
    start = max(1, min(start, total_lines))
    end = max(start, min(end, total_lines))
    return start, end


def chunk_file_content(
    rel_path: str,
    source: str,
    *,
    target_chars: int = DEFAULT_CHUNK_TARGET_CHARS,
    overlap_chars: int = DEFAULT_CHUNK_OVERLAP_CHARS,
) -> List[CodeChunk]:
    """Chunk a source or documentation file into AST symbol chunks (`.py`) or overlapping token chunks."""
    norm_rel = _normalize_rel_path(rel_path)
    lines = source.splitlines()
    if not lines or not source.strip():
        return []

    used_ids: Dict[str, int] = {}
    if Path(norm_rel).suffix.lower() != ".py":
        return _chunk_line_span_overlapping(
            norm_rel,
            lines,
            span_start_line=1,
            span_end_line=len(lines),
            symbol="",
            used_ids=used_ids,
            target_chars=target_chars,
            overlap_chars=overlap_chars,
        )

    try:
        tree = ast.parse(source, filename=norm_rel)
    except SyntaxError:
        return _chunk_line_span_overlapping(
            norm_rel,
            lines,
            span_start_line=1,
            span_end_line=len(lines),
            symbol="",
            used_ids=used_ids,
            target_chars=target_chars,
            overlap_chars=overlap_chars,
        )

    total_lines = len(lines)
    chunks: List[CodeChunk] = []
    covered_lines: set[int] = set()

    def _emit_ast_span(start: int, end: int, symbol: str) -> None:
        snippet = "\n".join(lines[start - 1 : end])
        if not snippet.strip():
            return
        if len(snippet) > MAX_AST_CHUNK_CHARS:
            chunks.extend(
                _chunk_line_span_overlapping(
                    norm_rel,
                    lines,
                    span_start_line=start,
                    span_end_line=end,
                    symbol=symbol,
                    used_ids=used_ids,
                    target_chars=target_chars,
                    overlap_chars=overlap_chars,
                )
            )
        else:
            chunks.append(
                _make_chunk(
                    rel_path=norm_rel,
                    symbol=symbol,
                    start_line=start,
                    end_line=end,
                    raw_snippet=snippet,
                    used_ids=used_ids,
                )
            )

    for stmt in tree.body:
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
            start, end = _ast_node_span(stmt, total_lines)
            _emit_ast_span(start, end, stmt.name)
            covered_lines.update(range(start, end + 1))
        elif isinstance(stmt, ast.ClassDef):
            c_start, c_end = _ast_node_span(stmt, total_lines)
            methods = [m for m in stmt.body if isinstance(m, (ast.FunctionDef, ast.AsyncFunctionDef))]
            if not methods:
                _emit_ast_span(c_start, c_end, stmt.name)
            else:
                first_m_start, _ = _ast_node_span(methods[0], total_lines)
                if first_m_start > c_start:
                    _emit_ast_span(c_start, first_m_start - 1, stmt.name)
                for method in methods:
                    m_start, m_end = _ast_node_span(method, total_lines)
                    _emit_ast_span(m_start, m_end, f"{stmt.name}.{method.name}")
            covered_lines.update(range(c_start, c_end + 1))

    # Group contiguous uncovered module-level code (imports, constants, module docstrings)
    block_start: Optional[int] = None
    for line_no in range(1, total_lines + 1):
        if line_no not in covered_lines:
            if block_start is None:
                block_start = line_no
        elif block_start is not None:
            chunks.extend(
                _chunk_line_span_overlapping(
                    norm_rel,
                    lines,
                    span_start_line=block_start,
                    span_end_line=line_no - 1,
                    symbol="<module>",
                    used_ids=used_ids,
                    target_chars=target_chars,
                    overlap_chars=overlap_chars,
                )
            )
            block_start = None
    if block_start is not None:
        chunks.extend(
            _chunk_line_span_overlapping(
                norm_rel,
                lines,
                span_start_line=block_start,
                span_end_line=total_lines,
                symbol="<module>",
                used_ids=used_ids,
                target_chars=target_chars,
                overlap_chars=overlap_chars,
            )
        )

    chunks.sort(key=lambda c: (c.start_line, c.end_line, c.chunk_id))
    return chunks


class CodeVectorStore:
    """Workspace-scoped ChromaDB vector store using Gemini `gemini-embedding-001` embeddings."""

    def __init__(
        self,
        workspace_dir: Optional[Path | str] = None,
        *,
        embedding_model: str = EMBEDDING_MODEL,
        output_dimensionality: Optional[int] = DEFAULT_OUTPUT_DIMENSIONALITY,
        query_task_type: str = "CODE_RETRIEVAL_QUERY",
        genai_client: Optional[Any] = None,
        chroma_client: Optional[Any] = None,
    ) -> None:
        self.workspace_dir: Path = (
            Path(workspace_dir).expanduser().resolve()
            if workspace_dir is not None
            else get_workspace_dir().resolve()
        )
        self.embedding_model = embedding_model
        self.output_dimensionality = output_dimensionality
        self.query_task_type = query_task_type
        self._injected_genai_client = genai_client
        self._genai_client: Optional[Any] = genai_client
        self._injected_chroma_client = chroma_client
        self._chroma_client: Optional[Any] = chroma_client
        self._collection: Optional[Any] = None
        self._dirty_files: Set[str] = set()
        self._lock = threading.RLock()
        self.last_error: Optional[str] = None

        ws_hash = hashlib.sha256(str(self.workspace_dir).encode("utf-8")).hexdigest()[:16]
        self.collection_name = f"juno_code_{ws_hash}"

    @property
    def persist_dir(self) -> Path:
        return self.workspace_dir / CHROMA_REL_DIR

    @classmethod
    def for_workspace(cls, workspace_dir: Optional[Path | str] = None) -> "CodeVectorStore":
        """Return a cached `CodeVectorStore` instance keyed by resolved workspace path."""
        ws_root = (
            Path(workspace_dir).expanduser().resolve()
            if workspace_dir is not None
            else get_workspace_dir().resolve()
        )
        with _STORE_CACHE_LOCK:
            existing = _STORE_CACHE.get(ws_root)
            if existing is not None:
                return existing
            store = cls(workspace_dir=ws_root)
            _STORE_CACHE[ws_root] = store
            return store

    @classmethod
    def clear_cache(cls, workspace_dir: Optional[Path | str] = None) -> None:
        """Close and evict cached `CodeVectorStore` and ChromaDB SharedSystemClient handles."""
        ws_root = Path(workspace_dir).expanduser().resolve() if workspace_dir is not None else None
        with _STORE_CACHE_LOCK:
            if ws_root is None:
                stores = list(_STORE_CACHE.values())
                _STORE_CACHE.clear()
                for st in stores:
                    st.close()
            else:
                st = _STORE_CACHE.pop(ws_root, None)
                if st is not None:
                    st.close()
        _clear_shared_chroma_systems(ws_root)

    @classmethod
    def invalidate_cache(cls, workspace_dir: Optional[Path | str] = None) -> None:
        """Alias for `clear_cache(workspace_dir)`."""
        cls.clear_cache(workspace_dir)

    def close(self) -> None:
        """Release underlying ChromaDB client handles (important for Windows cleanup)."""
        with self._lock:
            client = self._chroma_client
            self._collection = None
            if self._injected_chroma_client is None:
                self._chroma_client = None
            if client is not None and self._injected_chroma_client is None:
                try:
                    system = getattr(client, "_system", None)
                    if system is not None and hasattr(system, "stop"):
                        system.stop()
                except Exception:
                    pass
                _clear_shared_chroma_systems(self.persist_dir)
                try:
                    del client
                    gc.collect()
                except Exception:
                    pass

    def _ensure_collection(self) -> Optional[Any]:
        if self._collection is not None:
            return self._collection
        if chromadb is None and self._injected_chroma_client is None:
            self.last_error = "chromadb is not installed"
            return None
        try:
            if self._chroma_client is None:
                self.persist_dir.mkdir(parents=True, exist_ok=True)
                self._chroma_client = chromadb.PersistentClient(path=str(self.persist_dir))
            self._collection = self._chroma_client.get_or_create_collection(
                name=self.collection_name,
                metadata={"hnsw:space": "cosine", "workspace": str(self.workspace_dir)},
            )
            return self._collection
        except Exception as exc:
            self.last_error = f"ChromaDB unavailable: {exc}"
            logger.debug("CodeVectorStore ChromaDB init fallback: %s", exc)
            return None

    def _get_genai_client(self) -> Optional[Any]:
        if self._injected_genai_client is not None:
            return self._injected_genai_client
        api_key = get_gemini_api_key()
        if not api_key:
            self.last_error = "GEMINI_API_KEY is missing"
            return None
        if self._genai_client is None:
            self._genai_client = genai.Client(
                api_key=api_key,
                http_options=types.HttpOptions(
                    timeout=15000,
                    retry_options=types.HttpRetryOptions(attempts=1),
                ),
            )
        return self._genai_client

    def _disabled_reason(self) -> Optional[str]:
        if chromadb is None and self._injected_chroma_client is None:
            return "chromadb is not installed"
        if self._injected_genai_client is not None:
            return None
        if _embeddings_disabled():
            return "Embeddings disabled (JUNO_DISABLE_EMBEDDINGS=1)"
        if not get_gemini_api_key():
            return "GEMINI_API_KEY is missing"
        return None

    def mark_dirty(self, file_path: str | Path) -> Optional[str]:
        """Record a modified workspace file for lazy incremental re-embedding."""
        raw_path = Path(file_path)
        try:
            if raw_path.is_absolute():
                resolved = raw_path.resolve()
                if not resolved.is_relative_to(self.workspace_dir):
                    return None
                rel_path = resolved.relative_to(self.workspace_dir).as_posix()
            else:
                rel_path = _normalize_rel_path(str(file_path))
                resolved = (self.workspace_dir / rel_path).resolve()
                if not resolved.is_relative_to(self.workspace_dir):
                    return None
        except Exception:
            return None
        if not rel_path or not _is_indexable_rel_path(rel_path):
            return None
        with self._lock:
            self._dirty_files.add(rel_path)
        return rel_path

    @property
    def dirty_files(self) -> List[str]:
        """Return sorted relative paths currently queued for lazy re-embedding."""
        with self._lock:
            return sorted(self._dirty_files)

    @property
    def available(self) -> bool:
        """Return True if ChromaDB and Gemini embeddings (or mock) are enabled and ready."""
        reason = self._disabled_reason()
        if reason is not None:
            self.last_error = reason
            return False
        return self._ensure_collection() is not None

    def _embed_texts(self, texts: List[str], *, task_type: str) -> List[List[float]]:
        if not texts:
            return []
        client = self._get_genai_client()
        if client is None:
            raise RuntimeError(self.last_error or "Gemini client unavailable")

        config_kwargs: Dict[str, Any] = {"task_type": task_type}
        if self.output_dimensionality is not None:
            config_kwargs["output_dimensionality"] = int(self.output_dimensionality)
        config = types.EmbedContentConfig(**config_kwargs)

        vectors: List[List[float]] = []
        for offset in range(0, len(texts), EMBED_BATCH_SIZE):
            batch = texts[offset : offset + EMBED_BATCH_SIZE]
            resp = client.models.embed_content(
                model=self.embedding_model,
                contents=batch,
                config=config,
            )
            embeddings = getattr(resp, "embeddings", None)
            if embeddings is None and isinstance(resp, dict):
                embeddings = resp.get("embeddings")
            if not embeddings or len(embeddings) != len(batch):
                raise RuntimeError(
                    f"embed_content returned {len(embeddings or [])} vectors for {len(batch)} inputs"
                )
            for emb in embeddings:
                raw_vals = getattr(emb, "values", None)
                if raw_vals is None and isinstance(emb, dict):
                    raw_vals = emb.get("values")
                if raw_vals is None:
                    raise RuntimeError("Embedding response missing values")
                if (
                    self.output_dimensionality is None
                    or int(self.output_dimensionality) < FULL_EMBEDDING_DIMENSIONALITY
                ):
                    vectors.append(_l2_normalize(raw_vals))
                else:
                    vectors.append(_l2_normalize(raw_vals))
        return vectors

    @staticmethod
    def _read_utf8_text(fpath: Path) -> Optional[str]:
        try:
            stat = fpath.stat()
            if stat.st_size > MAX_INDEXABLE_BYTES:
                return None
            raw = fpath.read_bytes()
        except OSError:
            return None
        if b"\x00" in raw[:1024]:
            return None
        return raw.decode("utf-8", errors="replace")

    def _scan_workspace_files(self) -> Dict[str, Path]:
        files: Dict[str, Path] = {}
        if not self.workspace_dir.is_dir():
            return files
        for root, dirs, filenames in os.walk(self.workspace_dir):
            root_path = Path(root)
            dirs[:] = sorted(
                d
                for d in dirs
                if d not in IGNORED_DIRS
                and d != ".factory"
                and not (root_path / d).is_symlink()
                and not _is_env_name(d)
            )
            for fname in sorted(filenames):
                fpath = root_path / fname
                if fpath.is_symlink() or _is_env_name(fname):
                    continue
                rel = fpath.relative_to(self.workspace_dir).as_posix()
                if _is_indexable_rel_path(rel):
                    files[rel] = fpath
        return files

    def _sync_file_chunks(
        self,
        collection: Any,
        rel_path: str,
        chunks: List[CodeChunk],
        existing_meta_by_id: Dict[str, Dict[str, Any]],
    ) -> Dict[str, int]:
        """Diff `chunks` for `rel_path` against `existing_meta_by_id`, returning action counts."""
        existing_ids = {
            cid for cid, meta in existing_meta_by_id.items() if meta.get("file_path") == rel_path
        }
        desired_by_id = {c.chunk_id: c for c in chunks}
        removed_ids = sorted(existing_ids - set(desired_by_id.keys()))

        to_embed: List[CodeChunk] = []
        to_update_meta: List[CodeChunk] = []
        unchanged_count = 0

        for chunk in chunks:
            prev_meta = existing_meta_by_id.get(chunk.chunk_id)
            if prev_meta is not None and prev_meta.get("sha256") == chunk.sha256:
                unchanged_count += 1
                if (
                    prev_meta.get("start_line") != chunk.start_line
                    or prev_meta.get("end_line") != chunk.end_line
                    or prev_meta.get("symbol", "") != chunk.symbol
                ):
                    to_update_meta.append(chunk)
            else:
                to_embed.append(chunk)

        if removed_ids:
            collection.delete(ids=removed_ids)

        if to_update_meta:
            collection.update(
                ids=[c.chunk_id for c in to_update_meta],
                documents=[c.text for c in to_update_meta],
                metadatas=[
                    {
                        "file_path": c.file_path,
                        "start_line": int(c.start_line),
                        "end_line": int(c.end_line),
                        "symbol": c.symbol,
                        "sha256": c.sha256,
                    }
                    for c in to_update_meta
                ],
            )

        embedded_count = 0
        if to_embed:
            vectors = self._embed_texts([c.text for c in to_embed], task_type="RETRIEVAL_DOCUMENT")
            collection.upsert(
                ids=[c.chunk_id for c in to_embed],
                embeddings=vectors,
                documents=[c.text for c in to_embed],
                metadatas=[
                    {
                        "file_path": c.file_path,
                        "start_line": int(c.start_line),
                        "end_line": int(c.end_line),
                        "symbol": c.symbol,
                        "sha256": c.sha256,
                    }
                    for c in to_embed
                ],
            )
            embedded_count = len(to_embed)

        return {
            "embedded": embedded_count,
            "unchanged": unchanged_count,
            "metadata_updated": len(to_update_meta),
            "pruned": len(removed_ids),
        }

    def index_workspace(self) -> Dict[str, Any]:
        """Incrementally index all supported workspace files and prune deleted files/chunks."""
        with self._lock:
            disabled_reason = self._disabled_reason()
            if disabled_reason is not None:
                self.last_error = disabled_reason
                return {"available": False, "embedded": 0, "pruned": 0, "error": disabled_reason}

            try:
                disk_files = self._scan_workspace_files()
                all_chunks: List[CodeChunk] = []
                for rel_path, fpath in disk_files.items():
                    text = self._read_utf8_text(fpath)
                    if text is None:
                        continue
                    all_chunks.extend(chunk_file_content(rel_path, text))

                # Fast path for uninitialized store: embed before creating PersistentClient on disk
                # so offline / bad-key fallback leaves no empty ChromaDB SQLite handles behind.
                if (
                    self._chroma_client is None
                    and self._injected_chroma_client is None
                    and not self.persist_dir.exists()
                ):
                    if not all_chunks:
                        self.last_error = None
                        return {
                            "available": True,
                            "files_scanned": len(disk_files),
                            "total_chunks": 0,
                            "embedded": 0,
                            "unchanged": 0,
                            "metadata_updated": 0,
                            "pruned": 0,
                        }
                    vectors = self._embed_texts([c.text for c in all_chunks], task_type="RETRIEVAL_DOCUMENT")
                    collection = self._ensure_collection()
                    if collection is None:
                        return {"available": False, "embedded": 0, "pruned": 0, "error": self.last_error}
                    collection.upsert(
                        ids=[c.chunk_id for c in all_chunks],
                        embeddings=vectors,
                        documents=[c.text for c in all_chunks],
                        metadatas=[
                            {
                                "file_path": c.file_path,
                                "start_line": int(c.start_line),
                                "end_line": int(c.end_line),
                                "symbol": c.symbol,
                                "sha256": c.sha256,
                            }
                            for c in all_chunks
                        ],
                    )
                    self.last_error = None
                    self._dirty_files.clear()
                    return {
                        "available": True,
                        "files_scanned": len(disk_files),
                        "total_chunks": len(all_chunks),
                        "embedded": len(all_chunks),
                        "unchanged": 0,
                        "metadata_updated": 0,
                        "pruned": 0,
                    }

                collection = self._ensure_collection()
                if collection is None:
                    return {"available": False, "embedded": 0, "pruned": 0, "error": self.last_error}

                existing_raw = collection.get(include=["metadatas"]) or {}
                existing_ids = existing_raw.get("ids") or []
                existing_metas = existing_raw.get("metadatas") or []
                existing_by_id: Dict[str, Dict[str, Any]] = {
                    cid: (meta or {})
                    for cid, meta in zip(existing_ids, existing_metas, strict=False)
                }

                # Prune chunks belonging to deleted or excluded files
                deleted_file_chunk_ids = [
                    cid
                    for cid, meta in existing_by_id.items()
                    if meta.get("file_path") not in disk_files
                ]
                if deleted_file_chunk_ids:
                    collection.delete(ids=deleted_file_chunk_ids)
                    for cid in deleted_file_chunk_ids:
                        existing_by_id.pop(cid, None)

                desired_by_id = {c.chunk_id: c for c in all_chunks}
                obsolete_chunk_ids = sorted(set(existing_by_id.keys()) - set(desired_by_id.keys()))
                if obsolete_chunk_ids:
                    collection.delete(ids=obsolete_chunk_ids)

                to_embed: List[CodeChunk] = []
                to_update_meta: List[CodeChunk] = []
                unchanged_count = 0

                for chunk in all_chunks:
                    prev_meta = existing_by_id.get(chunk.chunk_id)
                    if prev_meta is not None and prev_meta.get("sha256") == chunk.sha256:
                        unchanged_count += 1
                        if (
                            prev_meta.get("start_line") != chunk.start_line
                            or prev_meta.get("end_line") != chunk.end_line
                            or prev_meta.get("symbol", "") != chunk.symbol
                        ):
                            to_update_meta.append(chunk)
                    else:
                        to_embed.append(chunk)

                if to_update_meta:
                    collection.update(
                        ids=[c.chunk_id for c in to_update_meta],
                        documents=[c.text for c in to_update_meta],
                        metadatas=[
                            {
                                "file_path": c.file_path,
                                "start_line": int(c.start_line),
                                "end_line": int(c.end_line),
                                "symbol": c.symbol,
                                "sha256": c.sha256,
                            }
                            for c in to_update_meta
                        ],
                    )

                if to_embed:
                    vectors = self._embed_texts([c.text for c in to_embed], task_type="RETRIEVAL_DOCUMENT")
                    collection.upsert(
                        ids=[c.chunk_id for c in to_embed],
                        embeddings=vectors,
                        documents=[c.text for c in to_embed],
                        metadatas=[
                            {
                                "file_path": c.file_path,
                                "start_line": int(c.start_line),
                                "end_line": int(c.end_line),
                                "symbol": c.symbol,
                                "sha256": c.sha256,
                            }
                            for c in to_embed
                        ],
                    )

                self.last_error = None
                self._dirty_files.clear()
                return {
                    "available": True,
                    "files_scanned": len(disk_files),
                    "total_chunks": len(all_chunks),
                    "embedded": len(to_embed),
                    "unchanged": unchanged_count,
                    "metadata_updated": len(to_update_meta),
                    "pruned": len(deleted_file_chunk_ids) + len(obsolete_chunk_ids),
                }
            except Exception as exc:
                self.last_error = str(exc)
                logger.warning("CodeVectorStore.index_workspace fallback to KG-only: %s", exc)
                return {"available": False, "embedded": 0, "pruned": 0, "error": str(exc)}

    def update_file(self, file_path: str | Path) -> Dict[str, Any]:
        """Incrementally re-index a single workspace file (or prune if deleted)."""
        with self._lock:
            disabled_reason = self._disabled_reason()
            if disabled_reason is not None:
                self.last_error = disabled_reason
                return {"available": False, "embedded": 0, "pruned": 0, "error": disabled_reason}

            raw_path = Path(file_path)
            try:
                if raw_path.is_absolute():
                    resolved = raw_path.resolve()
                    if not resolved.is_relative_to(self.workspace_dir):
                        return {"available": True, "embedded": 0, "pruned": 0, "skipped": True}
                    rel_path = resolved.relative_to(self.workspace_dir).as_posix()
                else:
                    rel_path = _normalize_rel_path(str(file_path))
                    resolved = (self.workspace_dir / rel_path).resolve()
                    if not resolved.is_relative_to(self.workspace_dir):
                        return {"available": True, "embedded": 0, "pruned": 0, "skipped": True}
            except Exception:
                return {"available": True, "embedded": 0, "pruned": 0, "skipped": True}

            if not rel_path:
                return {"available": True, "embedded": 0, "pruned": 0, "skipped": True}

            try:
                if (
                    self._chroma_client is None
                    and self._injected_chroma_client is None
                    and not self.persist_dir.exists()
                ):
                    if (
                        not _is_indexable_rel_path(rel_path)
                        or not resolved.is_file()
                        or resolved.is_symlink()
                    ):
                        self._dirty_files.discard(rel_path)
                        return {"available": True, "embedded": 0, "unchanged": 0, "pruned": 0}
                    text = self._read_utf8_text(resolved)
                    if text is None:
                        self._dirty_files.discard(rel_path)
                        return {"available": True, "embedded": 0, "unchanged": 0, "pruned": 0}
                    chunks = chunk_file_content(rel_path, text)
                    if not chunks:
                        self._dirty_files.discard(rel_path)
                        return {"available": True, "embedded": 0, "unchanged": 0, "pruned": 0}
                    vectors = self._embed_texts([c.text for c in chunks], task_type="RETRIEVAL_DOCUMENT")
                    collection = self._ensure_collection()
                    if collection is None:
                        return {"available": False, "embedded": 0, "pruned": 0, "error": self.last_error}
                    collection.upsert(
                        ids=[c.chunk_id for c in chunks],
                        embeddings=vectors,
                        documents=[c.text for c in chunks],
                        metadatas=[
                            {
                                "file_path": c.file_path,
                                "start_line": int(c.start_line),
                                "end_line": int(c.end_line),
                                "symbol": c.symbol,
                                "sha256": c.sha256,
                            }
                            for c in chunks
                        ],
                    )
                    self._dirty_files.discard(rel_path)
                    self.last_error = None
                    return {
                        "available": True,
                        "embedded": len(chunks),
                        "unchanged": 0,
                        "metadata_updated": 0,
                        "pruned": 0,
                    }

                collection = self._ensure_collection()
                if collection is None:
                    return {"available": False, "embedded": 0, "pruned": 0, "error": self.last_error}

                existing_raw = collection.get(where={"file_path": rel_path}, include=["metadatas"]) or {}
                existing_ids = existing_raw.get("ids") or []
                existing_metas = existing_raw.get("metadatas") or []
                existing_by_id: Dict[str, Dict[str, Any]] = {
                    cid: (meta or {})
                    for cid, meta in zip(existing_ids, existing_metas, strict=False)
                }

                if (
                    not _is_indexable_rel_path(rel_path)
                    or not resolved.is_file()
                    or resolved.is_symlink()
                ):
                    if existing_ids:
                        collection.delete(ids=existing_ids)
                    self._dirty_files.discard(rel_path)
                    return {"available": True, "embedded": 0, "unchanged": 0, "pruned": len(existing_ids)}

                text = self._read_utf8_text(resolved)
                if text is None:
                    if existing_ids:
                        collection.delete(ids=existing_ids)
                    self._dirty_files.discard(rel_path)
                    return {"available": True, "embedded": 0, "unchanged": 0, "pruned": len(existing_ids)}

                chunks = chunk_file_content(rel_path, text)
                stats = self._sync_file_chunks(collection, rel_path, chunks, existing_by_id)
                self._dirty_files.discard(rel_path)
                self.last_error = None
                return {"available": True, **stats}
            except Exception as exc:
                self.last_error = str(exc)
                logger.warning("CodeVectorStore.update_file(%s) fallback to KG-only: %s", rel_path, exc)
                return {"available": False, "embedded": 0, "pruned": 0, "error": str(exc)}

    def search_semantic(self, query: str, top_k: int = 5) -> List[Dict[str, Any]]:
        """Return top-k semantic chunk matches `[{file_path, start_line, end_line, symbol, score}]`."""
        cleaned = (query or "").strip()
        if not cleaned:
            return []
        k = max(1, int(top_k))

        with self._lock:
            disabled_reason = self._disabled_reason()
            if disabled_reason is not None:
                self.last_error = disabled_reason
                return []
            if self._dirty_files:
                for dirty_rel in sorted(self._dirty_files):
                    self.update_file(dirty_rel)
            if (
                self._chroma_client is None
                and self._injected_chroma_client is None
                and not self.persist_dir.exists()
            ):
                return []
            collection = self._ensure_collection()
            if collection is None:
                return []

            try:
                count = int(collection.count() or 0)
                if count <= 0:
                    return []
                query_vecs = self._embed_texts([cleaned], task_type=self.query_task_type)
                if not query_vecs:
                    return []
                res = collection.query(
                    query_embeddings=[query_vecs[0]],
                    n_results=min(k, count),
                    include=["metadatas", "distances"],
                )
                metas_batch = (res or {}).get("metadatas") or [[]]
                dists_batch = (res or {}).get("distances") or [[]]
                metas = metas_batch[0] if metas_batch else []
                dists = dists_batch[0] if dists_batch else []

                hits: List[Dict[str, Any]] = []
                for meta, dist in zip(metas, dists, strict=False):
                    if not isinstance(meta, dict):
                        continue
                    similarity = max(0.0, min(1.0, 1.0 - float(dist))) if dist is not None else 0.0
                    hits.append(
                        {
                            "file_path": str(meta.get("file_path") or ""),
                            "start_line": int(meta.get("start_line") or 1),
                            "end_line": int(meta.get("end_line") or 1),
                            "symbol": str(meta.get("symbol") or ""),
                            "score": round(similarity, 4),
                        }
                    )
                self.last_error = None
                return hits
            except Exception as exc:
                self.last_error = str(exc)
                logger.warning("CodeVectorStore.search_semantic fallback to KG-only: %s", exc)
                return []
