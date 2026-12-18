"""Offline unit tests for ChromaDB CodeVectorStore and Hybrid Retrieval (KG + Vector)."""

from __future__ import annotations

import math
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, patch

from harness.artifacts import inspect_workspace_snapshot
from harness.hooks import HookContext, PostEditKnowledgeGraphHook
from harness.loop import AgenticSDLC
from tests._helpers import IsolatedWorkspaceTestCase, _mock_fn_response
from tooling.knowledge_graph import CodeKnowledgeGraph
from tooling.vector_store import CodeVectorStore, chunk_file_content


def _topic_vector(text: str, dims: int = 768) -> list[float]:
    """Build a deterministic unnormalized vector whose orientation encodes topic keywords."""
    low = (text or "").lower()
    # Unnormalized magnitudes (e.g., 5.0 / 3.0) so L2 normalization is exercised.
    vec = [0.01] * dims
    if any(k in low for k in ("loyalty", "discount", "surcharge", "fare", "pricing", "rebate")):
        vec[0] += 5.0
        vec[1] += 2.0
    if any(k in low for k in ("auth", "token", "jwt", "login", "password", "session")):
        vec[2] += 5.0
        vec[3] += 2.0
    if any(k in low for k in ("math", "add", "multiply", "subtract", "calculator")):
        vec[4] += 5.0
        vec[5] += 2.0
    if any(k in low for k in ("markdown", "architecture", "deployment", "guide")):
        vec[6] += 5.0
    return vec


def _make_fake_genai_client(embed_calls: list[dict], *, dims: int = 768) -> MagicMock:
    """Create a mock `genai.Client` recording `models.embed_content()` calls."""
    client = MagicMock()

    def fake_embed_content(*, model: str, contents, config=None):
        texts = [contents] if isinstance(contents, str) else list(contents)
        embed_calls.append(
            {
                "model": model,
                "contents": list(texts),
                "task_type": getattr(config, "task_type", None) if config else None,
                "output_dimensionality": getattr(config, "output_dimensionality", None) if config else None,
            }
        )
        return SimpleNamespace(
            embeddings=[SimpleNamespace(values=_topic_vector(t, dims=dims)) for t in texts]
        )

    client.models.embed_content.side_effect = fake_embed_content
    return client


class TestVectorStoreAndHybridRetrieval(IsolatedWorkspaceTestCase):
    """Offline tests covering AST chunking, SHA-256 incremental indexing, hybrid retrieval, and fallbacks."""

    def setUp(self):
        super().setUp()
        self._stores: list[CodeVectorStore] = []

    def tearDown(self):
        for st in self._stores:
            st.close()
        CodeVectorStore.invalidate_cache()
        CodeKnowledgeGraph.invalidate_cache(self._temp_dir)
        super().tearDown()

    def _new_store(self, *, genai_client=None, dims: int = 768) -> CodeVectorStore:
        st = CodeVectorStore(
            self._temp_dir,
            output_dimensionality=dims,
            genai_client=genai_client,
        )
        self._stores.append(st)
        return st

    def test_ast_chunking_and_incremental_sha256_reindexing(self):
        """AST-aware chunking splits Python symbols and non-Py overlapping chunks; unchanged chunks never re-embed."""
        (self._temp_dir / "calc.py").write_text(
            '"""Math utilities."""\n\n'
            "class Calculator:\n"
            '    """Performs arithmetic."""\n\n'
            "    def add(self, a: int, b: int) -> int:\n"
            "        return a + b\n\n"
            "    def multiply(self, a: int, b: int) -> int:\n"
            "        return a * b\n\n"
            "def standalone_helper(x: int) -> int:\n"
            "    return x + 1\n",
            encoding="utf-8",
        )
        (self._temp_dir / "unused.py").write_text(
            "def legacy_stub():\n    return None\n",
            encoding="utf-8",
        )
        long_md = "\n".join(
            f"Paragraph {i}: Architecture deployment guide notes about caching and workers."
            for i in range(60)
        )
        (self._temp_dir / "NOTES.md").write_text(long_md, encoding="utf-8")
        (self._temp_dir / ".env").write_text("GEMINI_API_KEY=secret\n", encoding="utf-8")

        py_chunks = chunk_file_content("calc.py", (self._temp_dir / "calc.py").read_text(encoding="utf-8"))
        py_symbols = {c.symbol: (c.start_line, c.end_line) for c in py_chunks}
        self.assertIn("Calculator.add", py_symbols)
        self.assertIn("Calculator.multiply", py_symbols)
        self.assertIn("standalone_helper", py_symbols)
        self.assertEqual(py_symbols["standalone_helper"], (12, 13))

        md_chunks = chunk_file_content("NOTES.md", long_md)
        self.assertGreater(len(md_chunks), 1)
        self.assertLess(md_chunks[1].start_line, md_chunks[0].end_line)

        embed_calls: list[dict] = []
        fake_client = _make_fake_genai_client(embed_calls, dims=768)
        store = self._new_store(genai_client=fake_client, dims=768)

        with patch.dict("os.environ", {"GEMINI_API_KEY": "dummy-key"}):
            res1 = store.index_workspace()
        self.assertTrue(res1["available"])
        self.assertGreater(res1["embedded"], 0)
        self.assertTrue((self._temp_dir / ".factory" / "chroma_db").is_dir())
        self.assertEqual(embed_calls[0]["model"], "gemini-embedding-001")
        self.assertEqual(embed_calls[0]["task_type"], "RETRIEVAL_DOCUMENT")
        self.assertEqual(embed_calls[0]["output_dimensionality"], 768)

        # Verify stored embeddings are L2-normalized and .env was never indexed
        coll = store._ensure_collection()
        stored = coll.get(include=["embeddings", "metadatas"])
        self.assertFalse(any(m.get("file_path") == ".env" for m in stored["metadatas"]))
        for vec in stored["embeddings"]:
            norm = math.sqrt(sum(float(x) * float(x) for x in vec))
            self.assertAlmostEqual(norm, 1.0, places=4)

        # Second index pass with no changes makes 0 embed_content() calls
        calls_before_noop = len(embed_calls)
        with patch.dict("os.environ", {"GEMINI_API_KEY": "dummy-key"}):
            res2 = store.index_workspace()
        self.assertEqual(res2["embedded"], 0)
        self.assertEqual(len(embed_calls), calls_before_noop)

        # Edit only standalone_helper in calc.py and delete unused.py -> only that 1 chunk re-embeds
        (self._temp_dir / "calc.py").write_text(
            '"""Math utilities."""\n\n'
            "class Calculator:\n"
            '    """Performs arithmetic."""\n\n'
            "    def add(self, a: int, b: int) -> int:\n"
            "        return a + b\n\n"
            "    def multiply(self, a: int, b: int) -> int:\n"
            "        return a * b\n\n"
            "def standalone_helper(x: int) -> int:\n"
            "    return x + 42\n",
            encoding="utf-8",
        )
        (self._temp_dir / "unused.py").unlink()

        calls_before_edit = len(embed_calls)
        with patch.dict("os.environ", {"GEMINI_API_KEY": "dummy-key"}):
            res3 = store.index_workspace()
        self.assertEqual(res3["embedded"], 1)
        self.assertGreaterEqual(res3["pruned"], 1)
        new_embed_batches = embed_calls[calls_before_edit:]
        self.assertEqual(len(new_embed_batches), 1)
        self.assertEqual(len(new_embed_batches[0]["contents"]), 1)
        self.assertIn("standalone_helper", new_embed_batches[0]["contents"][0])

        remaining_files = {
            m.get("file_path")
            for m in coll.get(include=["metadatas"])["metadatas"]
        }
        self.assertNotIn("unused.py", remaining_files)

        # Verify search_semantic returns structured hits with CODE_RETRIEVAL_QUERY task_type
        with patch.dict("os.environ", {"GEMINI_API_KEY": "dummy-key"}):
            hits = store.search_semantic("multiply calculator arithmetic", top_k=3)
        self.assertTrue(hits)
        self.assertEqual(embed_calls[-1]["task_type"], "CODE_RETRIEVAL_QUERY")
        self.assertEqual(
            set(hits[0].keys()),
            {"file_path", "start_line", "end_line", "symbol", "score"},
        )
        self.assertTrue(any(h["file_path"] == "calc.py" for h in hits))

    def test_hybrid_merging_semantic_hits_with_kg_one_hop_and_harness_wiring(self):
        """Hybrid retrieval merges semantic hits with KG 1-hop linked tests/imports and wires into hooks/loop."""
        (self._temp_dir / "pricing.py").write_text(
            "def compute_fare(base_cents: int, tier: str) -> int:\n"
            '    """Calculate customer loyalty discount and seasonal rebate."""\n'
            "    if tier == 'gold':\n"
            "        return int(base_cents * 0.8)\n"
            "    return base_cents\n",
            encoding="utf-8",
        )
        (self._temp_dir / "auth.py").write_text(
            "def verify_session(token: str) -> bool:\n"
            '    """Validate JWT login session token."""\n'
            "    return bool(token)\n",
            encoding="utf-8",
        )
        (self._temp_dir / "tests").mkdir(exist_ok=True)
        (self._temp_dir / "tests" / "test_pricing.py").write_text(
            "import unittest\n"
            "from pricing import compute_fare\n\n"
            "class TestPricing(unittest.TestCase):\n"
            "    def test_gold_fare(self):\n"
            "        self.assertEqual(compute_fare(100, 'gold'), 80)\n",
            encoding="utf-8",
        )
        (self._temp_dir / "tests" / "test_auth.py").write_text(
            "import unittest\n"
            "from auth import verify_session\n\n"
            "class TestAuth(unittest.TestCase):\n"
            "    def test_session(self):\n"
            "        self.assertTrue(verify_session('tok'))\n",
            encoding="utf-8",
        )

        embed_calls: list[dict] = []
        fake_client = _make_fake_genai_client(embed_calls, dims=768)
        store = self._new_store(genai_client=fake_client, dims=768)
        with patch.dict("os.environ", {"GEMINI_API_KEY": "dummy-key"}):
            idx_res = store.index_workspace()
        self.assertTrue(idx_res["available"])

        kg = CodeKnowledgeGraph.from_workspace(self._temp_dir, persist=False)
        # Prompt uses docstring concept ("loyalty discount") absent from symbol/file names -> KG-only misses it
        prompt = "Fix loyalty discount rebate bug"
        self.assertEqual(kg.select_relevant_targets_for_prompt(prompt, max_files=6), [])

        with patch.dict("os.environ", {"GEMINI_API_KEY": "dummy-key"}):
            hybrid = kg.select_hybrid_targets_for_prompt(prompt, vector_store=store, max_files=6, top_k=2)

        self.assertIn("pricing.py", hybrid)
        self.assertIn("tests/test_pricing.py", hybrid)
        self.assertNotIn("tests/test_auth.py", hybrid)

        # PostEditKnowledgeGraphHook marks vector_store dirty lazily by default (0 immediate embed calls)
        # and only embeds eagerly when JUNO_AUTO_EMBED=1, flushing dirty files on next search_semantic.
        (self._temp_dir / "pricing.py").write_text(
            (self._temp_dir / "pricing.py").read_text(encoding="utf-8")
            + "\ndef loyalty_bonus(points: int) -> int:\n    return points * 2\n",
            encoding="utf-8",
        )
        with patch("harness.hooks.CodeVectorStore.for_workspace", return_value=store):
            hook = PostEditKnowledgeGraphHook()
            ctx = HookContext(
                tool_name="edit_file",
                args={"path": "pricing.py"},
                mode="execute",
                workspace_dir=self._temp_dir,
            )
            calls_before_hook = len(embed_calls)
            dec = hook.after_tool(ctx, "Successfully edited code file 'pricing.py'.")
        self.assertTrue(dec.allowed)
        self.assertTrue(dec.metadata.get("knowledge_graph_refreshed"))
        self.assertTrue(dec.metadata.get("vector_store_dirty"))
        self.assertFalse(dec.metadata.get("vector_store_updated"))
        self.assertEqual(len(embed_calls), calls_before_hook)
        self.assertEqual(store.dirty_files, ["pricing.py"])

        # Lazy flush embeds the dirty chunk right before search_semantic runs
        lazy_hits = store.search_semantic("loyalty bonus discount", top_k=3)
        self.assertTrue(lazy_hits)
        self.assertEqual(store.dirty_files, [])
        self.assertEqual(len(embed_calls), calls_before_hook + 2)  # 1 doc chunk + 1 query
        self.assertIn("loyalty_bonus", embed_calls[-2]["contents"][0])

        # With JUNO_AUTO_EMBED=1, the post-edit hook updates embeddings eagerly
        (self._temp_dir / "pricing.py").write_text(
            (self._temp_dir / "pricing.py").read_text(encoding="utf-8")
            + "\ndef tier_rebate(amount: int) -> int:\n    return amount - 1\n",
            encoding="utf-8",
        )
        with patch("harness.hooks.CodeVectorStore.for_workspace", return_value=store), patch.dict(
            "os.environ", {"JUNO_AUTO_EMBED": "1"}
        ):
            calls_before_auto = len(embed_calls)
            dec_auto = hook.after_tool(ctx, "Successfully edited code file 'pricing.py'.")
        self.assertTrue(dec_auto.metadata.get("vector_store_updated"))
        self.assertFalse(dec_auto.metadata.get("vector_store_dirty"))
        self.assertEqual(len(embed_calls), calls_before_auto + 1)
        self.assertIn("tier_rebate", embed_calls[-1]["contents"][0])

        # AgenticSDLC exposes semantic_search tool and seeds hybrid targets into system prompt
        harness = AgenticSDLC(self._temp_dir, mode="execute")
        with patch.object(harness, "_get_vector_store", return_value=store), patch.dict(
            "os.environ", {"GEMINI_API_KEY": "dummy-key"}
        ):
            snap = inspect_workspace_snapshot(self._temp_dir)
            sys_prompt = harness._build_system_prompt(snap, prompt=prompt)
            self.assertIn("pricing.py", sys_prompt.split("## Initial Knowledge Graph Slice", 1)[1])
            self.assertIn("tests/test_pricing.py", sys_prompt.split("## Initial Knowledge Graph Slice", 1)[1])

            tools_map = harness._make_tools()
            self.assertIn("semantic_search", tools_map)
            sem_out = tools_map["semantic_search"](query="loyalty discount rebate", top_k=2)
            self.assertIn("pricing.py", sem_out)

        # Also verify AgenticSDLC ReAct loop can invoke semantic_search directly
        turns = [
            _mock_fn_response("semantic_search", {"query": "loyalty discount rebate", "top_k": 2}),
            _mock_fn_response("finish_turn", {"summary": "Located pricing logic via semantic_search."}),
        ]
        tool_events: list[tuple[str, str]] = []
        with patch.dict("os.environ", {"GEMINI_API_KEY": "dummy-key"}), patch.object(
            harness, "_get_vector_store", return_value=store
        ), patch(
            "harness.loop.AgenticSDLC._call_gemini",
            new=lambda *_a, **_k: turns.pop(0),
        ):
            run_res = harness.run(
                prompt,
                use_planner=False,
                on_event=lambda ev: tool_events.append((ev.get("tool", ""), ev.get("output", "")))
                if ev.get("type") == "tool_result"
                else None,
            )
        self.assertTrue(run_res.success)
        self.assertTrue(any(t == "semantic_search" and "pricing.py" in out for t, out in tool_events))

    def test_graceful_fallback_to_kg_only_when_embeddings_disabled_or_error(self):
        """Missing API key, embed_content errors, and unavailable chromadb fall back cleanly to KG-only."""
        (self._temp_dir / "billing.py").write_text(
            "def compute_invoice_total(amount: int) -> int:\n    return amount + 5\n",
            encoding="utf-8",
        )
        (self._temp_dir / "test_billing.py").write_text(
            "import unittest\nfrom billing import compute_invoice_total\n"
            "class TB(unittest.TestCase):\n"
            "    def test_inv(self): self.assertEqual(compute_invoice_total(10), 15)\n",
            encoding="utf-8",
        )
        kg = CodeKnowledgeGraph.from_workspace(self._temp_dir, persist=False)

        # 1a. JUNO_DISABLE_EMBEDDINGS=1 disables unmocked live embeddings even when API key exists
        disabled_store = self._new_store()
        with patch.dict("os.environ", {"JUNO_DISABLE_EMBEDDINGS": "1", "GEMINI_API_KEY": "dummy-key"}):
            self.assertFalse(disabled_store.available)
            dis_res = disabled_store.index_workspace()
            self.assertFalse(dis_res["available"])
            self.assertIn("JUNO_DISABLE_EMBEDDINGS", dis_res.get("error", ""))
            self.assertEqual(disabled_store.search_semantic("compute_invoice_total"), [])
            targets_dis = kg.select_hybrid_targets_for_prompt(
                "Fix compute_invoice_total bug",
                vector_store=disabled_store,
                max_files=6,
            )
        self.assertIn("billing.py", targets_dis)
        self.assertIn("test_billing.py", targets_dis)

        # 1b. Missing GEMINI_API_KEY -> vector store degrades cleanly and KG still selects targets
        no_key_store = self._new_store()
        with patch.dict(
            "os.environ",
            {"JUNO_DISABLE_EMBEDDINGS": "0", "GEMINI_API_KEY": "", "GOOGLE_API_KEY": ""},
        ):
            self.assertFalse(no_key_store.available)
            idx_res = no_key_store.index_workspace()
            self.assertFalse(idx_res["available"])
            self.assertEqual(no_key_store.last_error, "GEMINI_API_KEY is missing")
            self.assertEqual(no_key_store.search_semantic("compute_invoice_total"), [])
            targets = kg.select_hybrid_targets_for_prompt(
                "Fix compute_invoice_total bug",
                vector_store=no_key_store,
                max_files=6,
            )
        self.assertIn("billing.py", targets)
        self.assertIn("test_billing.py", targets)

        # 2. Rate-limited / failing embed_content() -> falls back to KG-only without raising
        failing_client = MagicMock()
        failing_client.models.embed_content.side_effect = RuntimeError("429 RESOURCE_EXHAUSTED")
        err_store = self._new_store(genai_client=failing_client)
        with patch.dict("os.environ", {"GEMINI_API_KEY": "dummy-key"}):
            err_idx = err_store.index_workspace()
            self.assertFalse(err_idx["available"])
            self.assertIn("429", err_idx.get("error", ""))
            self.assertEqual(err_store.search_semantic("compute_invoice_total"), [])
            targets_err = kg.select_hybrid_targets_for_prompt(
                "Fix compute_invoice_total bug",
                vector_store=err_store,
                max_files=6,
            )
        self.assertEqual(targets_err, ["billing.py", "test_billing.py"])

        # 3. Missing chromadb dependency -> falls back cleanly
        with patch("tooling.vector_store.chromadb", None), patch.dict(
            "os.environ", {"GEMINI_API_KEY": "dummy-key"}
        ):
            no_chroma_store = self._new_store()
            self.assertFalse(no_chroma_store.available)
            self.assertFalse(no_chroma_store.update_file("billing.py")["available"])
            self.assertEqual(no_chroma_store.search_semantic("invoice"), [])
            targets_no_chroma = kg.select_hybrid_targets_for_prompt(
                "Fix compute_invoice_total bug",
                vector_store=no_chroma_store,
                max_files=6,
            )
        self.assertEqual(targets_no_chroma, ["billing.py", "test_billing.py"])


if __name__ == "__main__":
    unittest.main()
