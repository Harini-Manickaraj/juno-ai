"""Lightweight Hybrid Retrieval (KG-only vs. KG + Vector) Hit@5 benchmark."""

from __future__ import annotations

import argparse
from dataclasses import dataclass
from datetime import datetime, timezone
import json
from pathlib import Path
import re
import shutil
import sys
import time
from typing import Any, Dict, List, Optional

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from tooling.knowledge_graph import CodeKnowledgeGraph  # noqa: E402
from tooling.sandbox import get_gemini_api_key, load_app_env  # noqa: E402
from tooling.vector_store import CodeVectorStore, _is_indexable_rel_path  # noqa: E402

DEFAULT_OUTPUT_PATH = ROOT_DIR / "benchmarks" / "results" / "retrieval_eval.json"
DEFAULT_EVAL_WS_DIR = ROOT_DIR / ".factory" / "retrieval_eval_ws"
CORE_SCOPE_FILES = frozenset({
    "agents/base_agent.py",
    "agents/roles.py",
    "harness/artifacts.py",
    "harness/hooks.py",
    "harness/loop.py",
    "harness/planner.py",
    "harness/skills.py",
    "harness/subagents.py",
    "pipeline/gates.py",
    "pipeline/prompts.py",
    "server/demo_replay.py",
    "server/security.py",
    "server/slash_commands.py",
    "server/terminal_ws.py",
    "tooling/git_export.py",
    "tooling/repo_context.py",
    "tooling/sandbox.py",
    "tools.py",
})


@dataclass(frozen=True)
class RetrievalCase:
    """One labeled retrieval benchmark query."""

    id: str
    category: str  # "exact" | "semantic"
    query: str
    expected_file: str


RETRIEVAL_CASES: List[RetrievalCase] = [
    # Exact symbol / identifier queries (KG exact matching shines)
    RetrievalCase(
        id="exact_01",
        category="exact",
        query="Fix compact_conversation_history when preserving recent tool turns",
        expected_file="harness/loop.py",
    ),
    RetrievalCase(
        id="exact_02",
        category="exact",
        query="Update PlanModeGuardHook before_tool to allow spec.md edits",
        expected_file="harness/hooks.py",
    ),
    RetrievalCase(
        id="exact_03",
        category="exact",
        query="Adjust export_workspace_to_branch pull request formatting",
        expected_file="tooling/git_export.py",
    ),
    RetrievalCase(
        id="exact_04",
        category="exact",
        query="Fix snapshot_workspace_test_hashes helper coverage",
        expected_file="harness/hooks.py",
    ),
    RetrievalCase(
        id="exact_05",
        category="exact",
        query="Tune build_docker_command memory and CPU resource flags",
        expected_file="tooling/sandbox.py",
    ),
    RetrievalCase(
        id="exact_06",
        category="exact",
        query="Inspect _check_anti_cheat_and_rollback rollback logic",
        expected_file="pipeline/gates.py",
    ),
    RetrievalCase(
        id="exact_07",
        category="exact",
        query="Update register_security_middlewares host header validation",
        expected_file="server/security.py",
    ),
    # Conceptual / semantic queries (no exact function, class, or filename in query)
    RetrievalCase(
        id="sem_01",
        category="semantic",
        query="Strip sensitive credentials and user profile variables before spawning child processes",
        expected_file="tooling/sandbox.py",
    ),
    RetrievalCase(
        id="sem_02",
        category="semantic",
        query="Recognize chat shortcuts starting with a leading / and route built-in helpers",
        expected_file="server/slash_commands.py",
    ),
    RetrievalCase(
        id="sem_03",
        category="semantic",
        query="Interactive shell session over a persistent socket rejecting dangerous console inputs",
        expected_file="server/terminal_ws.py",
    ),
    RetrievalCase(
        id="sem_04",
        category="semantic",
        query="Save repository snapshot commits and open an upstream code review pull request",
        expected_file="tooling/git_export.py",
    ),
    RetrievalCase(
        id="sem_05",
        category="semantic",
        query="Summarize project layout, test runner, and lint tooling into a markdown handbook",
        expected_file="tooling/repo_context.py",
    ),
    RetrievalCase(
        id="sem_06",
        category="semantic",
        query="Break complex multi-step objectives into an ordered execution plan with dependency validation",
        expected_file="harness/planner.py",
    ),
    RetrievalCase(
        id="sem_07",
        category="semantic",
        query="Isolate black-box specification QA writers so they cannot inspect implementation source",
        expected_file="harness/subagents.py",
    ),
]


def _stage_eval_workspace(scope: str, *, eval_ws: Path, fresh: bool = False) -> Path:
    """Sync selected repository files into a persistent `.factory/retrieval_eval_ws` directory."""
    if fresh and eval_ws.exists():
        CodeVectorStore.clear_cache(eval_ws)
        shutil.rmtree(eval_ws, ignore_errors=True)
    eval_ws.mkdir(parents=True, exist_ok=True)

    probe = CodeVectorStore(ROOT_DIR)
    all_files = probe._scan_workspace_files()
    selected: Dict[str, Path] = {}
    for rel, src_path in sorted(all_files.items()):
        if scope == "core" and rel not in CORE_SCOPE_FILES:
            continue
        if not _is_indexable_rel_path(rel):
            continue
        selected[rel] = src_path

    # Remove stale files no longer in selected scope
    for existing in list(eval_ws.rglob("*")):
        if not existing.is_file():
            continue
        rel = existing.relative_to(eval_ws).as_posix()
        if rel == ".factory" or rel.startswith(".factory/"):
            continue
        if rel not in selected:
            existing.unlink(missing_ok=True)

    for rel, src_path in selected.items():
        dst = eval_ws / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        if not dst.exists() or dst.read_bytes() != src_path.read_bytes():
            shutil.copy2(src_path, dst)
    return eval_ws


def _is_rate_limit_error(msg: Optional[str]) -> bool:
    if not msg:
        return False
    low = msg.lower()
    return any(tok in low for tok in ("429", "resource_exhausted", "rate limit", "quota"))


def _extract_retry_delay_sec(msg: Optional[str], fallback_sec: float) -> float:
    if not msg:
        return fallback_sec
    for pattern in (
        r"Please retry in ([\d.]+)s",
        r"'retryDelay':\s*'([\d.]+)s'",
        r'"retryDelay":\s*"([\d.]+)s"',
    ):
        m = re.search(pattern, msg)
        if m:
            try:
                return min(70.0, max(2.0, float(m.group(1)) + 2.0))
            except ValueError:
                pass
    return fallback_sec


def _index_with_rate_limit_guard(
    vs: CodeVectorStore,
    *,
    batch_delay_sec: float = 0.5,
    rpm_limit: int = 85,
    max_retries: int = 6,
) -> Dict[str, Any]:
    """Index files incrementally with RPM pacing and 429 retryDelay backoff."""
    files = sorted(vs._scan_workspace_files().keys())
    total_embedded = 0
    for idx, rel in enumerate(files):
        attempt = 0
        embedded_here = 0
        while True:
            res = vs.update_file(rel)
            if res.get("available"):
                embedded_here = int(res.get("embedded") or 0)
                total_embedded += embedded_here
                break
            err = str(res.get("error") or "")
            if _is_rate_limit_error(err) and attempt < max_retries:
                attempt += 1
                wait_s = _extract_retry_delay_sec(err, min(65.0, 4.0 * attempt))
                print(f"[rate-limit] Retrying {rel} in {wait_s:.1f}s (attempt {attempt}/{max_retries})...")
                time.sleep(wait_s)
                continue
            return {
                "available": False,
                "files_indexed": idx,
                "embedded": total_embedded,
                "error": err,
            }
        if idx + 1 < len(files) and embedded_here > 0:
            paced_wait = (embedded_here / max(1, rpm_limit)) * 60.0 if rpm_limit > 0 else 0.0
            sleep_for = max(batch_delay_sec, paced_wait)
            if sleep_for > 0:
                time.sleep(sleep_for)
    return {"available": True, "files_indexed": len(files), "embedded": total_embedded}


def _evaluate_query_hybrid(
    kg: CodeKnowledgeGraph,
    vs: Optional[CodeVectorStore],
    query: str,
    *,
    top_k: int = 5,
    max_retries: int = 3,
) -> tuple[List[str], float]:
    """Run hybrid retrieval with 429 retry handling, returning `(targets, latency_ms)`."""
    for attempt in range(max_retries + 1):
        t0 = time.perf_counter()
        targets = kg.select_hybrid_targets_for_prompt(
            query,
            vector_store=vs,
            max_files=top_k,
            top_k=top_k,
        )
        latency_ms = (time.perf_counter() - t0) * 1000.0
        if vs is not None and _is_rate_limit_error(vs.last_error) and attempt < max_retries:
            wait_s = _extract_retry_delay_sec(vs.last_error, min(65.0, 4.0 * (attempt + 1)))
            print(f"[rate-limit] Retrying query in {wait_s:.1f}s...")
            time.sleep(wait_s)
            continue
        return targets[:top_k], latency_ms
    return [], 0.0


def _summarize_mode(rows: List[Dict[str, Any]], key: str) -> Dict[str, Any]:
    def _stats(subset: List[Dict[str, Any]]) -> Dict[str, Any]:
        if not subset:
            return {"count": 0, "hits": 0, "hit_at_5": 0.0, "avg_latency_ms": 0.0}
        hits = sum(1 for r in subset if r[key]["hit_at_5"])
        avg_lat = sum(r[key]["latency_ms"] for r in subset) / len(subset)
        return {
            "count": len(subset),
            "hits": hits,
            "hit_at_5": round(hits / len(subset), 4),
            "avg_latency_ms": round(avg_lat, 2),
        }

    exact_rows = [r for r in rows if r["category"] == "exact"]
    sem_rows = [r for r in rows if r["category"] == "semantic"]
    return {
        "overall": _stats(rows),
        "exact": _stats(exact_rows),
        "semantic": _stats(sem_rows),
    }


def format_markdown_table(summary: Dict[str, Any]) -> str:
    """Format a README-ready Markdown comparison table."""
    kg = summary["kg_only"]
    hy = summary["hybrid"]

    def _pct(val: float) -> str:
        return f"{val * 100:.1f}%"

    lines = [
        "| Configuration | Exact Symbol Hit@5 | Semantic Hit@5 | Overall Hit@5 | Avg Query Latency (ms) |",
        "| :--- | :---: | :---: | :---: | :---: |",
        (
            f"| KG-only | {_pct(kg['exact']['hit_at_5'])} ({kg['exact']['hits']}/{kg['exact']['count']}) "
            f"| {_pct(kg['semantic']['hit_at_5'])} ({kg['semantic']['hits']}/{kg['semantic']['count']}) "
            f"| {_pct(kg['overall']['hit_at_5'])} ({kg['overall']['hits']}/{kg['overall']['count']}) "
            f"| {kg['overall']['avg_latency_ms']:.2f} |"
        ),
        (
            f"| Hybrid (KG + Vector) | {_pct(hy['exact']['hit_at_5'])} ({hy['exact']['hits']}/{hy['exact']['count']}) "
            f"| {_pct(hy['semantic']['hit_at_5'])} ({hy['semantic']['hits']}/{hy['semantic']['count']}) "
            f"| {_pct(hy['overall']['hit_at_5'])} ({hy['overall']['hits']}/{hy['overall']['count']}) "
            f"| {hy['overall']['avg_latency_ms']:.2f} |"
        ),
    ]
    return "\n".join(lines)


def run_eval(
    *,
    scope: str = "core",
    batch_delay_sec: float = 0.5,
    rpm_limit: int = 85,
    output_path: Path = DEFAULT_OUTPUT_PATH,
    eval_ws: Path = DEFAULT_EVAL_WS_DIR,
    fresh: bool = False,
    top_k: int = 5,
    use_mock: bool = False,
) -> Dict[str, Any]:
    """Run the KG-only vs. Hybrid retrieval evaluation and persist JSON results."""
    load_app_env()
    staged_ws = _stage_eval_workspace(scope, eval_ws=eval_ws, fresh=fresh or use_mock)
    vs: Optional[CodeVectorStore] = None
    try:
        kg = CodeKnowledgeGraph.from_workspace(staged_ws, persist=False)

        mock_client = _build_offline_mock_client() if use_mock else None
        if not use_mock and not get_gemini_api_key():
            raise RuntimeError(
                "GEMINI_API_KEY is missing in environment/.env. Set it or pass --mock for an offline dry-run."
            )

        vs = CodeVectorStore(staged_ws, genai_client=mock_client)
        idx_t0 = time.perf_counter()
        idx_res = _index_with_rate_limit_guard(
            vs,
            batch_delay_sec=0.0 if use_mock else batch_delay_sec,
            rpm_limit=0 if use_mock else rpm_limit,
        )
        idx_elapsed_s = round(time.perf_counter() - idx_t0, 2)
        if not idx_res.get("available"):
            raise RuntimeError(f"Vector store indexing failed: {idx_res.get('error')}")

        rows: List[Dict[str, Any]] = []
        for case in RETRIEVAL_CASES:
            t_kg0 = time.perf_counter()
            kg_targets = kg.select_relevant_targets_for_prompt(case.query, max_files=top_k)[:top_k]
            kg_ms = (time.perf_counter() - t_kg0) * 1000.0

            hy_targets, hy_ms = _evaluate_query_hybrid(
                kg,
                vs,
                case.query,
                top_k=top_k,
            )
            if not use_mock and batch_delay_sec > 0:
                time.sleep(min(0.8, batch_delay_sec))

            rows.append(
                {
                    "id": case.id,
                    "category": case.category,
                    "query": case.query,
                    "expected_file": case.expected_file,
                    "kg_only": {
                        "targets": kg_targets,
                        "hit_at_5": case.expected_file in kg_targets,
                        "latency_ms": round(kg_ms, 2),
                    },
                    "hybrid": {
                        "targets": hy_targets,
                        "hit_at_5": case.expected_file in hy_targets,
                        "latency_ms": round(hy_ms, 2),
                    },
                }
            )

        summary = {
            "kg_only": _summarize_mode(rows, "kg_only"),
            "hybrid": _summarize_mode(rows, "hybrid"),
        }
        payload = {
            "timestamp": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "scope": scope,
            "mode": "mock" if use_mock else "live_gemini_embedding_001",
            "top_k": top_k,
            "query_count": len(rows),
            "indexing": {**idx_res, "elapsed_sec": idx_elapsed_s},
            "summary": summary,
            "markdown_table": format_markdown_table(summary),
            "cases": rows,
        }
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
        return payload
    finally:
        if vs is not None:
            vs.close()
        CodeVectorStore.clear_cache(staged_ws)
        CodeKnowledgeGraph.invalidate_cache(staged_ws)
        if use_mock and staged_ws.exists():
            shutil.rmtree(staged_ws, ignore_errors=True)


def _build_offline_mock_client() -> Any:
    """Lightweight deterministic embedder for `--mock` dry-run verification."""
    from types import SimpleNamespace
    from unittest.mock import MagicMock

    topic_buckets = [
        ("credentials", "profile", "child", "processes", "sandbox", "docker"),
        ("leading", "shortcuts", "route", "built-in", "helpers", "slash", "command"),
        ("socket", "websocket", "shell", "interactive", "terminal", "pty", "console"),
        ("commit", "checkpoint", "pull request", "github", "branch", "snapshot", "upstream"),
        ("handbook", "onboarding", "juno.md", "lint", "unittest", "readme", "layout"),
        ("ordered", "execution", "dependency", "validation", "objectives", "acyclic", "dag"),
        ("black-box", "blind", "qa", "subagent", "specification", "isolate"),
        ("compact", "history", "turn", "trim"),
        ("plan", "guard", "hook", "spec.md"),
        ("anti_cheat", "rollback", "assertion", "gate"),
        ("security", "middleware", "host", "header"),
    ]

    def _embed(text: str) -> List[float]:
        low = text.lower()
        vec = [0.01] * 64
        for idx, kws in enumerate(topic_buckets):
            hits = sum(1 for kw in kws if kw in low)
            vec[idx] += float(hits) * 2.0
        return vec

    client = MagicMock()

    def _fake_embed_content(*, model: str, contents, config=None):
        texts = [contents] if isinstance(contents, str) else list(contents)
        return SimpleNamespace(embeddings=[SimpleNamespace(values=_embed(t)) for t in texts])

    client.models.embed_content.side_effect = _fake_embed_content
    return client


def _parse_args(argv: Optional[List[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Evaluate KG-only vs Hybrid Retrieval Hit@5.")
    parser.add_argument(
        "--scope",
        choices=("core", "full"),
        default="core",
        help="Repository scope to index ('core' indexes core Python modules; 'full' indexes all files).",
    )
    parser.add_argument(
        "--delay",
        type=float,
        default=0.8,
        help="Seconds to sleep between indexed files to respect Gemini Free Tier rate limits.",
    )
    parser.add_argument(
        "--rpm-limit",
        type=int,
        default=85,
        help="Target chunks-per-minute pacing budget for Gemini Free Tier (0 disables pacing).",
    )
    parser.add_argument(
        "--fresh",
        action="store_true",
        help="Rebuild the cached evaluation ChromaDB index from scratch.",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=DEFAULT_OUTPUT_PATH,
        help="Path to write JSON benchmark output.",
    )
    parser.add_argument(
        "--mock",
        action="store_true",
        help="Run with a deterministic offline mock embedder instead of live Gemini API calls.",
    )
    return parser.parse_args(argv)


def main(argv: Optional[List[str]] = None) -> int:
    args = _parse_args(argv)
    payload = run_eval(
        scope=args.scope,
        batch_delay_sec=max(0.0, args.delay),
        rpm_limit=max(0, args.rpm_limit),
        output_path=args.output,
        fresh=args.fresh,
        use_mock=args.mock,
    )
    print(f"\nIndexed {payload['indexing'].get('files_indexed', 0)} files "
          f"({payload['indexing'].get('embedded', 0)} chunks) in {payload['indexing'].get('elapsed_sec', 0)}s.\n")
    print(payload["markdown_table"])
    print(f"\nSaved results to {args.output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
