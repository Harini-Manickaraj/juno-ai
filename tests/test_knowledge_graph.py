"""Unit tests for AST CodeKnowledgeGraph, JUNO.md repo context, and GET /api/knowledge-graph."""

from __future__ import annotations

import json
import os
from pathlib import Path
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

from tests._helpers import IsolatedWorkspaceTestCase
from tooling.knowledge_graph import CodeKnowledgeGraph
from tooling.repo_context import generate_default_juno_md, init_juno_md, load_repo_context
import web_server


class TestKnowledgeGraphAndRepoContext(IsolatedWorkspaceTestCase):
    """Offline tests for CodeKnowledgeGraph, JUNO.md support, and /api/knowledge-graph."""

    def _seed_multi_module_workspace(self, ws: Path) -> None:
        (ws / ".factory").mkdir(parents=True, exist_ok=True)
        (ws / ".factory" / "01_requirements.md").write_text(
            "# Requirements\n"
            "- REQ-1: Core math helper adds integers.\n"
            "- REQ-2: Service formats results.\n"
            "- REQ-3: Unlinked future requirement.\n",
            encoding="utf-8",
        )
        (ws / "intent.md").write_text(
            "# Intent\n- REQ-4: Support CLI entrypoint.\n",
            encoding="utf-8",
        )
        (ws / "spec.md").write_text(
            "# Spec\n- REQ-5: Track audit logs.\n",
            encoding="utf-8",
        )

        (ws / "core.py").write_text(
            '"""Core primitives (REQ-1)."""\n\n'
            "def add_nums(a: int, b: int) -> int:\n"
            '    """Implements REQ-1 addition."""\n'
            "    return a + b\n\n"
            "def orphan_helper() -> int:\n"
            "    return 99\n",
            encoding="utf-8",
        )
        (ws / "service.py").write_text(
            "from core import add_nums\n\n"
            "class CalculatorService:\n"
            '    """Formats calculations for REQ-2."""\n\n'
            "    def compute(self, x: int, y: int) -> str:\n"
            "        total = self._combine(x, y)\n"
            "        return f'total={total}'\n\n"
            "    def _combine(self, x: int, y: int) -> int:\n"
            "        return add_nums(x, y)\n",
            encoding="utf-8",
        )
        (ws / "other.py").write_text(
            "def ping() -> str:\n"
            "    return 'pong'\n",
            encoding="utf-8",
        )
        (ws / "test_service.py").write_text(
            "import unittest\n"
            "from service import CalculatorService\n\n"
            "class TestCalculatorService(unittest.TestCase):\n"
            "    def test_req_2_compute(self):\n"
            '        """Verifies REQ-2 and REQ-1."""\n'
            "        svc = CalculatorService()\n"
            "        self.assertEqual(svc.compute(2, 3), 'total=5')\n",
            encoding="utf-8",
        )
        (ws / "test_other.py").write_text(
            "import unittest\n"
            "from other import ping\n\n"
            "class TestOther(unittest.TestCase):\n"
            "    def test_ping(self):\n"
            "        self.assertEqual(ping(), 'pong')\n",
            encoding="utf-8",
        )

        # Ignored directories that must never be indexed
        for ignored in (".git", ".venv", "__pycache__", "node_modules"):
            d = ws / ignored
            d.mkdir(parents=True, exist_ok=True)
            (d / "ignored_mod.py").write_text("def should_not_appear():\n    return 1\n", encoding="utf-8")

    def test_ast_graph_construction_persistence_and_stats(self):
        self._seed_multi_module_workspace(self._temp_dir)

        kg = CodeKnowledgeGraph.from_workspace(self._temp_dir, persist=True)
        self.assertTrue(kg.storage_path.is_file())
        persisted = json.loads(kg.storage_path.read_text(encoding="utf-8"))
        self.assertIn("nodes", persisted)
        self.assertIn("edges", persisted)

        # Ignored dirs excluded
        node_paths = {n.get("path", "") for n in kg.nodes.values()}
        for ignored in (".git", ".venv", "__pycache__", "node_modules"):
            self.assertFalse(any(ignored in p for p in node_paths))

        # Verify expected node kinds exist
        self.assertIn("file:core.py", kg.nodes)
        self.assertIn("class:service.py::CalculatorService", kg.nodes)
        self.assertIn("function:core.py::add_nums", kg.nodes)
        self.assertIn("test_case:test_service.py::TestCalculatorService.test_req_2_compute", kg.nodes)
        for req_id in ("REQ-1", "REQ-2", "REQ-3", "REQ-4", "REQ-5"):
            self.assertIn(f"requirement:{req_id}", kg.nodes)

        # Verify directed edges
        edge_set = {(e["source"], e["target"], e["type"]) for e in kg.edges}
        self.assertIn(("file:core.py", "function:core.py::add_nums", "DEFINES"), edge_set)
        self.assertIn(("file:service.py", "file:core.py", "IMPORTS"), edge_set)
        self.assertIn(("function:service.py::CalculatorService._combine", "function:core.py::add_nums", "CALLS"), edge_set)
        self.assertIn(
            ("function:service.py::CalculatorService.compute", "function:service.py::CalculatorService._combine", "CALLS"),
            edge_set,
        )
        self.assertIn(
            (
                "test_case:test_service.py::TestCalculatorService.test_req_2_compute",
                "function:service.py::CalculatorService.compute",
                "TESTS",
            ),
            edge_set,
        )
        self.assertIn(("function:core.py::add_nums", "requirement:REQ-1", "TRACES_TO"), edge_set)
        self.assertIn(
            ("test_case:test_service.py::TestCalculatorService.test_req_2_compute", "requirement:REQ-2", "TRACES_TO"),
            edge_set,
        )

        # Verify summary_stats reports unlinked requirements and orphan symbols
        stats = kg.summary_stats()
        self.assertGreater(stats["node_count"], 0)
        self.assertGreater(stats["edge_count"], 0)
        self.assertEqual(stats["total_nodes"], stats["node_count"])
        self.assertEqual(stats["total_edges"], stats["edge_count"])
        self.assertFalse(stats["truncated"])
        self.assertEqual(stats["remaining"], 0)
        self.assertIn("REQ-3", stats["unlinked_requirements"])
        self.assertIn("REQ-4", stats["unlinked_requirements"])
        self.assertIn("core.py::orphan_helper", stats["unlinked_symbols"])
        self.assertNotIn("core.py::add_nums", stats["unlinked_symbols"])

        # Reload from persisted JSON preserves graph
        reloaded = CodeKnowledgeGraph.load(self._temp_dir)
        self.assertEqual(set(reloaded.nodes.keys()), set(kg.nodes.keys()))
        self.assertEqual(len(reloaded.edges), len(kg.edges))

    def test_summary_stats_caps_large_unlinked_lists_with_exact_counts(self):
        sources = {
            ".factory/01_requirements.md": "\n".join(f"- REQ-{i}: Requirement {i}" for i in range(1, 31)),
        }
        for i in range(1, 61):
            sources[f"mod_{i:02d}.py"] = f"def orphan_{i:02d}():\n    return {i}\n"

        kg = CodeKnowledgeGraph(self._temp_dir).build_from_sources(sources)
        stats = kg.summary_stats(max_items=20)

        self.assertEqual(stats["total_nodes"], len(kg.nodes))
        self.assertEqual(stats["total_edges"], len(kg.edges))
        self.assertEqual(stats["nodes_by_kind"]["requirement"], 30)
        self.assertEqual(stats["nodes_by_kind"]["function"], 60)
        self.assertEqual(stats["unlinked_requirements_count"], 30)
        self.assertEqual(stats["unlinked_symbols_count"], 60)
        self.assertEqual(stats["unlinked_count"], 90)
        self.assertEqual(len(stats["unlinked_requirements"]), 20)
        self.assertEqual(len(stats["unlinked_symbols"]), 20)
        self.assertTrue(stats["truncated"])
        self.assertEqual(stats["remaining_requirements"], 10)
        self.assertEqual(stats["remaining_symbols"], 40)
        self.assertEqual(stats["remaining"], 50)

    def test_transitive_impacted_tests(self):
        self._seed_multi_module_workspace(self._temp_dir)
        kg = CodeKnowledgeGraph.from_workspace(self._temp_dir, persist=False)

        # Changing core.py transitively impacts test_service.py (via service.py), NOT test_other.py
        impacted_from_core = kg.impacted_tests(["core.py"])
        self.assertEqual(impacted_from_core, ["test_service.py"])

        # Test cases mode returns specific test case
        impacted_cases = kg.impacted_tests(["core.py"], include_cases=True)
        self.assertEqual(impacted_cases, ["test_service.py::TestCalculatorService.test_req_2_compute"])

        # Changing other.py only impacts test_other.py
        self.assertEqual(kg.impacted_tests(["other.py"]), ["test_other.py"])

        # Changing an unknown file returns empty list
        self.assertEqual(kg.impacted_tests(["nonexistent.py"]), [])

    def test_get_subgraph_context_is_token_bounded_and_informative(self):
        self._seed_multi_module_workspace(self._temp_dir)
        kg = CodeKnowledgeGraph.from_workspace(self._temp_dir, persist=False)

        ctx = kg.get_subgraph_context(["service.py::CalculatorService._combine", "core.py"], depth=1, max_chars=6000)
        self.assertIn("Knowledge Graph Subgraph", ctx)
        self.assertIn("core.py", ctx)
        self.assertIn("add_nums", ctx)
        self.assertIn("REQ-1", ctx)
        self.assertLessEqual(len(ctx), 6000)

        tight_ctx = kg.get_subgraph_context(["service.py", "core.py", "test_service.py"], depth=2, max_chars=240)
        self.assertLessEqual(len(tight_ctx), 240)
        self.assertIn("truncated to 240 chars", tight_ctx)

        missing_ctx = kg.get_subgraph_context(["does_not_exist.py"], depth=1, max_chars=500)
        self.assertIn("No matching", missing_ctx)

    def test_juno_md_loading_and_default_generation(self):
        self._seed_multi_module_workspace(self._temp_dir)
        (self._temp_dir / "pyproject.toml").write_text("[tool.ruff]\nline-length = 100\n", encoding="utf-8")

        # Preview without creating on disk
        preview = load_repo_context(self._temp_dir, create_if_missing=False)
        self.assertFalse(preview["exists"])
        self.assertFalse(preview["generated"])
        self.assertFalse((self._temp_dir / "JUNO.md").exists())
        self.assertIn("ruff check .", preview["content"])
        self.assertIn("python -m unittest discover -v", preview["content"])
        self.assertIn("Protected Paths", preview["content"])
        self.assertIn("Knowledge Graph Snapshot", preview["content"])

        # Initialize JUNO.md on disk
        juno_path = init_juno_md(self._temp_dir)
        self.assertTrue(juno_path.is_file())
        loaded = load_repo_context(self._temp_dir)
        self.assertTrue(loaded["exists"])
        self.assertFalse(loaded["generated"])
        self.assertEqual(loaded["content"], preview["content"])

        # Custom JUNO.md is preserved verbatim
        custom = "# JUNO.md Custom\nRun `pytest -q`.\n"
        juno_path.write_text(custom, encoding="utf-8")
        init_juno_md(self._temp_dir, overwrite=False)
        self.assertEqual(load_repo_context(self._temp_dir)["content"], custom)
        self.assertIn("Nodes:", generate_default_juno_md(self._temp_dir))

    def test_api_knowledge_graph_endpoint_and_demo_mode(self):
        self._seed_multi_module_workspace(self._temp_dir)
        client = TestClient(web_server.app)

        res = client.get("/api/knowledge-graph")
        self.assertEqual(res.status_code, 200)
        data = res.json()
        self.assertEqual(data["workspace_path"], str(self._temp_dir))
        self.assertGreater(data["stats"]["node_count"], 0)
        self.assertGreater(data["stats"]["edge_count"], 0)
        self.assertTrue(any(n["id"] == "function:core.py::add_nums" for n in data["nodes"]))
        self.assertTrue(any(e["type"] == "TRACES_TO" for e in data["edges"]))
        self.assertFalse(data["juno_md"]["exists"])
        self.assertIn("Knowledge Graph Snapshot", data["juno_md"]["content"])
        # Read-only GET must not create .factory/knowledge_graph.json or JUNO.md
        self.assertFalse((self._temp_dir / ".factory" / "knowledge_graph.json").exists())
        self.assertFalse((self._temp_dir / "JUNO.md").exists())

        # Demo mode allows GET /api/knowledge-graph read-only even with JUNO_APP_PASSWORD set
        with patch.dict(
            os.environ,
            {"JUNO_DEMO_MODE": "1", "JUNO_APP_PASSWORD": "strong-app-password-99"},
        ):
            demo_res = client.get("/api/knowledge-graph")
            self.assertEqual(demo_res.status_code, 200)
            self.assertGreater(demo_res.json()["stats"]["node_count"], 0)

        # Auth mode protects /api/knowledge-graph when not in demo mode
        with patch.dict(
            os.environ,
            {"JUNO_DEMO_MODE": "", "JUNO_APP_PASSWORD": "strong-app-password-99"},
        ):
            unauth_res = client.get("/api/knowledge-graph")
            self.assertEqual(unauth_res.status_code, 401)


if __name__ == "__main__":
    unittest.main()
