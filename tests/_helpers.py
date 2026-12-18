"""Shared test base classes and Gemini response mock helpers for Juno AI tests."""

from __future__ import annotations

from pathlib import Path
import os
import shutil
import tempfile
import unittest

from google.genai import types

import tools


def _mock_fn_response(fn_name: str, args: dict) -> types.GenerateContentResponse:
    part = types.Part(function_call=types.FunctionCall(name=fn_name, args=args))
    return types.GenerateContentResponse(
        candidates=[types.Candidate(content=types.Content(role="model", parts=[part]))]
    )


def _mock_text_response(text: str) -> types.GenerateContentResponse:
    part = types.Part.from_text(text=text)
    return types.GenerateContentResponse(
        candidates=[types.Candidate(content=types.Content(role="model", parts=[part]))]
    )


class IsolatedWorkspaceTestCase(unittest.TestCase):
    """TestCase base providing an isolated temporary `tools.WORKSPACE_DIR` per test."""

    def setUp(self):
        self._orig_workspace_dir = tools.WORKSPACE_DIR
        self._orig_disable_embeddings = os.environ.get("JUNO_DISABLE_EMBEDDINGS")
        os.environ["JUNO_DISABLE_EMBEDDINGS"] = "1"
        self._temp_dir = Path(tempfile.mkdtemp(prefix="juno_test_ws_")).resolve()
        tools.WORKSPACE_DIR = self._temp_dir

    def tearDown(self):
        try:
            from tooling.vector_store import CodeVectorStore

            CodeVectorStore.clear_cache(self._temp_dir)
        except Exception:
            pass
        if self._orig_disable_embeddings is None:
            os.environ.pop("JUNO_DISABLE_EMBEDDINGS", None)
        else:
            os.environ["JUNO_DISABLE_EMBEDDINGS"] = self._orig_disable_embeddings
        tools.WORKSPACE_DIR = self._orig_workspace_dir
        shutil.rmtree(self._temp_dir, onerror=tools._rm_readonly)

    @staticmethod
    def _auth_headers() -> dict[str, str]:
        import web_server

        return {"X-Juno-Token": web_server.SESSION_TOKEN}
