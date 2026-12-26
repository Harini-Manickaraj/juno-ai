"""Unit tests for AST CodeKnowledgeGraph, JUNO.md repo context, and GET /api/knowledge-graph."""

from __future__ import annotations

import ast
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

    def test_incremental_update_reparses_only_modified_files_and_prunes_deleted(self):
        self._seed_multi_module_workspace(self._temp_dir)
        kg = CodeKnowledgeGraph.from_workspace(self._temp_dir, persist=True)
        self.assertIn("core.py", kg.file_hashes)
        self.assertTrue((self._temp_dir / ".juno" / "knowledge_graph.json").is_file())
        persisted = json.loads((self._temp_dir / ".juno" / "knowledge_graph.json").read_text(encoding="utf-8"))
        self.assertEqual(persisted["file_hashes"]["core.py"], kg.file_hashes["core.py"])

        # Modify core.py (add sub_nums, remove orphan_helper) and delete other.py
        (self._temp_dir / "core.py").write_text(
            '"""Core primitives (REQ-1)."""\n\n'
            "def add_nums(a: int, b: int) -> int:\n"
            '    """Implements REQ-1 addition."""\n'
            "    return a + b\n\n"
            "def sub_nums(a: int, b: int) -> int:\n"
            "    return a - b\n",
            encoding="utf-8",
        )
        (self._temp_dir / "other.py").unlink()

        reloaded = CodeKnowledgeGraph.load(self._temp_dir)
        with patch("tooling.knowledge_graph.ast.parse", wraps=ast.parse) as mock_parse:
            reloaded.update_incremental(persist=True)

        # Only the 1 modified file (core.py) should be parsed
        self.assertEqual(mock_parse.call_count, 1)
        self.assertEqual(mock_parse.call_args.kwargs.get("filename"), "core.py")

        self.assertIn("function:core.py::sub_nums", reloaded.nodes)
        self.assertNotIn("function:core.py::orphan_helper", reloaded.nodes)
        self.assertNotIn("file:other.py", reloaded.nodes)
        self.assertNotIn("function:other.py::ping", reloaded.nodes)
        self.assertNotIn("other.py", reloaded.file_hashes)
        self.assertFalse(any(e["target"] == "function:other.py::ping" for e in reloaded.edges))
        # Unchanged service.py nodes and edges remain preserved
        self.assertIn("class:service.py::CalculatorService", reloaded.nodes)
        self.assertEqual(reloaded.impacted_tests(["core.py"]), ["test_service.py"])

        # Explicit changed_files list skips unchanged hashes and parses only dirty files
        (self._temp_dir / "service.py").write_text(
            (self._temp_dir / "service.py").read_text(encoding="utf-8") + "\n# trailing comment\n",
            encoding="utf-8",
        )
        with patch("tooling.knowledge_graph.ast.parse", wraps=ast.parse) as mock_parse_explicit:
            reloaded.update_incremental(["service.py", "core.py"], persist=True)
            self.assertEqual(mock_parse_explicit.call_count, 1)
            self.assertEqual(mock_parse_explicit.call_args.kwargs.get("filename"), "service.py")
            # Re-running with no further edits parses 0 files
            reloaded.update_incremental(["service.py", "core.py"], persist=False)
            self.assertEqual(mock_parse_explicit.call_count, 1)

    def test_api_blast_radius_dependents_traceability_and_security(self):
        self._seed_multi_module_workspace(self._temp_dir)
        client = TestClient(web_server.app)

        res = client.get("/api/workspace/knowledge-graph/blast-radius", params={"file": "core.py"})
        self.assertEqual(res.status_code, 200)
        body = res.json()
        self.assertEqual(body["target_file"], "core.py")
        self.assertTrue(body["exists"])
        sym_names = [s["name"] for s in body["defined_symbols"]]
        self.assertIn("add_nums", sym_names)
        self.assertEqual(body["direct_dependents"], ["service.py"])
        self.assertEqual(body["transitive_dependents"], ["service.py", "test_service.py"])
        self.assertEqual(body["impacted_tests"], ["test_service.py"])

        req_map = {r["id"]: r for r in body["linked_requirements"]}
        self.assertIn("REQ-1", req_map)
        self.assertIn("core.py::add_nums", req_map["REQ-1"]["implementing_symbols"])
        self.assertIn(
            "test_service.py::TestCalculatorService.test_req_2_compute",
            req_map["REQ-1"]["covering_tests"],
        )

        # Path traversal, .env, .git, and empty query rejections
        self.assertEqual(
            client.get("/api/workspace/knowledge-graph/blast-radius", params={"file": "../secret.py"}).status_code,
            403,
        )
        self.assertEqual(
            client.get("/api/workspace/knowledge-graph/blast-radius", params={"file": ".env"}).status_code,
            403,
        )
        self.assertEqual(
            client.get("/api/workspace/knowledge-graph/blast-radius", params={"file": ".git/config"}).status_code,
            403,
        )
        self.assertEqual(
            client.get("/api/workspace/knowledge-graph/blast-radius", params={"file": ""}).status_code,
            400,
        )

        # Demo mode allows read-only blast radius, auth mode protects it
        with patch.dict(
            os.environ,
            {"JUNO_DEMO_MODE": "1", "JUNO_APP_PASSWORD": "strong-app-password-99"},
        ):
            demo_res = client.get("/api/workspace/knowledge-graph/blast-radius", params={"file": "core.py"})
            self.assertEqual(demo_res.status_code, 200)
            self.assertEqual(demo_res.json()["impacted_tests"], ["test_service.py"])

        with patch.dict(
            os.environ,
            {"JUNO_DEMO_MODE": "", "JUNO_APP_PASSWORD": "strong-app-password-99"},
        ):
            self.assertEqual(
                client.get("/api/workspace/knowledge-graph/blast-radius", params={"file": "core.py"}).status_code,
                401,
            )

        # Verify UI modal and API wiring exist
        root = Path(__file__).resolve().parent.parent
        html = (root / "static" / "index.html").read_text(encoding="utf-8")
        app_js = (root / "static" / "app.js").read_text(encoding="utf-8")
        api_js = (root / "static" / "js" / "api.js").read_text(encoding="utf-8")
        for dom_id in ("kgModal", "kgFileSelect", "kgBlastRadiusView", "kgTraceabilityView"):
            self.assertIn(dom_id, html)
            self.assertIn(dom_id, app_js)
        self.assertIn("/api/workspace/knowledge-graph/blast-radius", api_js)

    def test_src_layout_import_resolution(self):
        """CodeKnowledgeGraph resolves `src/` package layouts (e.g., `src/pkg/mod.py` -> `import pkg.mod`)."""
        kg = CodeKnowledgeGraph(workspace_dir=self._temp_dir)
        kg.build_from_sources(
            {
                "src/mypkg/__init__.py": "from .core import calc\n__all__ = ['calc']\n",
                "src/mypkg/core.py": "def calc(x: int) -> int:\n    return x + 1\n",
                "tests/test_core.py": (
                    "import unittest\n"
                    "import mypkg\n\n"
                    "class TestCore(unittest.TestCase):\n"
                    "    def test_calc(self):\n"
                    "        self.assertEqual(mypkg.calc(2), 3)\n"
                ),
            }
        )
        self.assertEqual(kg.impacted_tests(["src/mypkg/core.py"]), ["tests/test_core.py"])

    def test_from_workspace_caches_graph_and_updates_incrementally_on_single_edit(self):
        """Querying from_workspace twice reuses memory cache and updates incrementally on single-file edits."""
        self._seed_multi_module_workspace(self._temp_dir)
        CodeKnowledgeGraph.invalidate_cache(self._temp_dir)

        with patch("tooling.knowledge_graph.ast.parse", wraps=ast.parse) as mock_parse_init:
            kg1 = CodeKnowledgeGraph.from_workspace(self._temp_dir, persist=False)
        file_nodes = [n for n in kg1.nodes.values() if n.get("kind") == "file"]
        self.assertGreaterEqual(len(file_nodes), 4)
        self.assertEqual(mock_parse_init.call_count, len(file_nodes))

        with patch("tooling.knowledge_graph.ast.parse", wraps=ast.parse) as mock_parse_hit, patch.object(
            CodeKnowledgeGraph, "build", autospec=True
        ) as mock_build:
            kg2 = CodeKnowledgeGraph.from_workspace(self._temp_dir, persist=False)
        self.assertEqual(mock_parse_hit.call_count, 0)
        self.assertEqual(mock_build.call_count, 0)
        self.assertEqual(len(kg2.nodes), len(kg1.nodes))
        self.assertEqual(len(kg2.edges), len(kg1.edges))

        (self._temp_dir / "core.py").write_text(
            (self._temp_dir / "core.py").read_text(encoding="utf-8") + "\ndef mul_nums(a, b):\n    return a * b\n",
            encoding="utf-8",
        )
        with patch("tooling.knowledge_graph.ast.parse", wraps=ast.parse) as mock_parse_inc, patch.object(
            CodeKnowledgeGraph, "build", autospec=True
        ) as mock_build_inc:
            kg3 = CodeKnowledgeGraph.from_workspace(self._temp_dir, persist=False)
        self.assertEqual(mock_build_inc.call_count, 0)
        self.assertEqual(mock_parse_inc.call_count, 1)
        self.assertEqual(mock_parse_inc.call_args.kwargs.get("filename"), "core.py")
        self.assertIn("function:core.py::mul_nums", kg3.nodes)
        self.assertEqual(kg3.impacted_tests(["core.py"]), ["test_service.py"])

    def test_js_ts_repository_nodes_edges_and_incremental_update(self):
        """Lightweight JS/TS parser extracts files, classes, functions, tests, imports, calls, and transitive impacts."""
        src_dir = self._temp_dir / "src"
        src_dir.mkdir(parents=True, exist_ok=True)
        (src_dir / "helpers.ts").write_text(
            "export const formatPrice = (v: number): string => `$${v.toFixed(2)}`;\n",
            encoding="utf-8",
        )
        (src_dir / "app.js").write_text(
            "import { formatPrice } from './helpers';\n\n"
            "export class CartService {\n"
            "  constructor() {}\n"
            "}\n\n"
            "export function calcTotal(items) {\n"
            "  return formatPrice(items.length);\n"
            "}\n",
            encoding="utf-8",
        )
        (src_dir / "app.test.js").write_text(
            "import { calcTotal } from './app';\n\n"
            "test('computes total', () => {\n"
            "  return calcTotal([1, 2]);\n"
            "});\n",
            encoding="utf-8",
        )

        CodeKnowledgeGraph.invalidate_cache(self._temp_dir)
        kg = CodeKnowledgeGraph.from_workspace(self._temp_dir, persist=False)

        self.assertIn("file:src/app.js", kg.nodes)
        self.assertIn("file:src/helpers.ts", kg.nodes)
        self.assertIn("file:src/app.test.js", kg.nodes)
        self.assertIn("class:src/app.js::CartService", kg.nodes)
        self.assertIn("function:src/app.js::calcTotal", kg.nodes)
        self.assertIn("function:src/helpers.ts::formatPrice", kg.nodes)
        self.assertIn("test_case:src/app.test.js::computes_total", kg.nodes)
        self.assertTrue(any(e["type"] == "IMPORTS" and e["target"] == "file:src/helpers.ts" for e in kg.edges))
        self.assertTrue(any(e["type"] == "CALLS" and e["target"] == "function:src/helpers.ts::formatPrice" for e in kg.edges))
        self.assertTrue(any(e["type"] == "TESTS" and e["source"] == "file:src/app.test.js" for e in kg.edges))
        self.assertEqual(kg.impacted_tests(["src/helpers.ts"]), ["src/app.test.js"])

        # Incremental update picks up newly added JS symbol
        (src_dir / "app.js").write_text(
            (src_dir / "app.js").read_text(encoding="utf-8") + "\nexport function resetCart() { return []; }\n",
            encoding="utf-8",
        )
        kg_updated = CodeKnowledgeGraph.from_workspace(self._temp_dir, persist=False)
        self.assertIn("function:src/app.js::resetCart", kg_updated.nodes)

    def test_html_js_css_web_graph_and_blast_radius(self):
        """HTML (<script>/<link>), JS/TS (import/export/defs/calls), and CSS (@import) build edges and blast radius."""
        static_dir = self._temp_dir / "static"
        js_dir = static_dir / "js"
        js_dir.mkdir(parents=True, exist_ok=True)

        (static_dir / "tokens.css").write_text(":root { --fg: #111; }\n", encoding="utf-8")
        (static_dir / "base.css").write_text("body { color: var(--fg); }\n", encoding="utf-8")
        (static_dir / "unused.css").write_text("/* never imported */\n", encoding="utf-8")
        (static_dir / "app.css").write_text(
            "/* @import 'unused.css'; */\n"
            "@import url('https://fonts.googleapis.com/css2?family=Inter');\n"
            "@import url('tokens.css?v=1');\n"
            "@import \"/static/base.css\";\n"
            ".card { color: var(--fg); }\n",
            encoding="utf-8",
        )
        (js_dir / "api.js").write_text(
            "export function fetchData(url) {\n"
            "  return url;\n"
            "}\n",
            encoding="utf-8",
        )
        (js_dir / "highlight.js").write_text(
            "export function highlightCode(src) {\n"
            "  return src;\n"
            "}\n",
            encoding="utf-8",
        )
        (static_dir / "app.js").write_text(
            "import { fetchData } from './js/api.js';\n"
            "import './tokens.css';\n"
            "export { highlightCode } from './js/highlight.js';\n\n"
            "export class AppController {\n"
            "  constructor() {}\n"
            "}\n\n"
            "export function bootApp() {\n"
            "  return fetchData('/api/health');\n"
            "}\n",
            encoding="utf-8",
        )
        (static_dir / "index.html").write_text(
            "<!DOCTYPE html>\n"
            "<html>\n<head>\n"
            "  <link rel=\"canonical\" href=\"/static/unused.css\" />\n"
            "  <link rel=\"stylesheet\" href=\"https://cdn.example.com/reset.css\" />\n"
            "  <link rel=\"stylesheet\" href=\"/static/app.css?v=2\" />\n"
            "  <script type=\"module\" src=\"/static/app.js?v=2\"></script>\n"
            "  <script src=\"https://cdn.example.com/vendor.js\"></script>\n"
            "</head>\n<body></body>\n</html>\n",
            encoding="utf-8",
        )

        # Ignored venv/node_modules web assets must never be indexed
        for ignored in ("venv", "node_modules"):
            d = self._temp_dir / ignored
            d.mkdir(parents=True, exist_ok=True)
            (d / "noise.html").write_text("<script src='x.js'></script>", encoding="utf-8")
            (d / "noise.css").write_text("body {}", encoding="utf-8")

        CodeKnowledgeGraph.invalidate_cache(self._temp_dir)
        kg = CodeKnowledgeGraph.from_workspace(self._temp_dir, persist=False)

        # File nodes exist and ignored dirs are excluded
        for rel in (
            "static/index.html",
            "static/app.js",
            "static/app.css",
            "static/tokens.css",
            "static/base.css",
            "static/js/api.js",
            "static/js/highlight.js",
        ):
            self.assertIn(f"file:{rel}", kg.nodes)
        self.assertNotIn("file:venv/noise.html", kg.nodes)
        self.assertNotIn("file:node_modules/noise.css", kg.nodes)

        edge_set = {(e["source"], e["target"], e["type"]) for e in kg.edges}
        # HTML -> JS/CSS edges (query strings stripped, root-relative resolved)
        self.assertIn(("file:static/index.html", "file:static/app.js", "IMPORTS"), edge_set)
        self.assertIn(("file:static/index.html", "file:static/app.css", "IMPORTS"), edge_set)
        self.assertNotIn(("file:static/index.html", "file:static/unused.css", "IMPORTS"), edge_set)
        # CSS @import edges (commented-out & external ignored)
        self.assertIn(("file:static/app.css", "file:static/tokens.css", "IMPORTS"), edge_set)
        self.assertIn(("file:static/app.css", "file:static/base.css", "IMPORTS"), edge_set)
        self.assertNotIn(("file:static/app.css", "file:static/unused.css", "IMPORTS"), edge_set)
        # JS import / re-export / CSS import / defs / calls
        self.assertIn(("file:static/app.js", "file:static/js/api.js", "IMPORTS"), edge_set)
        self.assertIn(("file:static/app.js", "file:static/js/highlight.js", "IMPORTS"), edge_set)
        self.assertIn(("file:static/app.js", "function:static/js/highlight.js::highlightCode", "IMPORTS"), edge_set)
        self.assertIn(("file:static/app.js", "file:static/tokens.css", "IMPORTS"), edge_set)
        self.assertIn(("file:static/app.js", "function:static/js/api.js::fetchData", "CALLS"), edge_set)
        self.assertIn("class:static/app.js::AppController", kg.nodes)
        self.assertIn("function:static/app.js::bootApp", kg.nodes)

        # Blast radius for HTML, JS, and CSS
        br_app_js = kg.get_blast_radius("static/app.js")
        self.assertTrue(br_app_js["exists"])
        self.assertIn("bootApp", [s["name"] for s in br_app_js["defined_symbols"]])
        self.assertEqual(br_app_js["direct_dependents"], ["static/index.html"])
        self.assertEqual(br_app_js["transitive_dependents"], ["static/index.html"])

        br_api_js = kg.get_blast_radius("static/js/api.js")
        self.assertEqual(br_api_js["direct_dependents"], ["static/app.js"])
        self.assertEqual(br_api_js["transitive_dependents"], ["static/app.js", "static/index.html"])

        br_app_css = kg.get_blast_radius("static/app.css")
        self.assertTrue(br_app_css["exists"])
        self.assertEqual(br_app_css["direct_dependents"], ["static/index.html"])

        br_tokens_css = kg.get_blast_radius("static/tokens.css")
        self.assertEqual(br_tokens_css["direct_dependents"], ["static/app.css", "static/app.js"])
        self.assertEqual(
            br_tokens_css["transitive_dependents"],
            ["static/app.css", "static/app.js", "static/index.html"],
        )

        br_html = kg.get_blast_radius("static/index.html")
        self.assertTrue(br_html["exists"])
        self.assertEqual(br_html["direct_dependents"], [])

        # Incremental update picks up newly added CSS @import and HTML <link>
        (static_dir / "base.css").write_text("@import 'unused.css';\nbody {}\n", encoding="utf-8")
        kg_inc = CodeKnowledgeGraph.from_workspace(self._temp_dir, persist=False)
        br_unused = kg_inc.get_blast_radius("static/unused.css")
        self.assertEqual(br_unused["direct_dependents"], ["static/base.css"])
        self.assertEqual(
            br_unused["transitive_dependents"],
            ["static/app.css", "static/base.css", "static/index.html"],
        )


if __name__ == "__main__":
    unittest.main()
