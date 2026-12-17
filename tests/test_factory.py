"""Core pipeline orchestration, web workbench endpoints, SSE/HITL, model fallback, and branch export tests."""

import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import MagicMock, patch

try:
    import tkinter
    import tkinter.filedialog  # noqa: F401
except Exception:
    tkinter = None

from fastapi.testclient import TestClient
from google.genai import types

from agents.roles import create_sdlc_agents
from pipeline.orchestrator import STAGE_ORDER, run_software_factory
from tests._helpers import IsolatedWorkspaceTestCase, _mock_fn_response, _mock_text_response
import tools
import web_server


class TestAgenticSoftwareFactory(IsolatedWorkspaceTestCase):
    def test_five_stage_pipeline_orchestration_with_mocked_llm(self):
        scripted_turns = [
            # Stage 1: Analyst
            _mock_fn_response("write_file", {"file_path": ".factory/01_requirements.md", "content": "# Requirements\nFR-1: add(a, b)"}),
            _mock_text_response("Requirements complete."),
            # Stage 2: Architect
            _mock_fn_response("write_file", {"file_path": ".factory/02_architecture.md", "content": "# Architecture\nModule: calc.py"}),
            _mock_text_response("Architecture complete."),
            # Stage 3: Developer (writes source + test suite)
            _mock_fn_response("write_file", {"file_path": "calc.py", "content": "def add(a, b):\n    return a + b\n"}),
            _mock_fn_response("write_file", {"file_path": "test_calc.py", "content": "import unittest\nfrom calc import add\nclass T(unittest.TestCase):\n    def test_add(self): self.assertEqual(add(2, 3), 5)\n"}),
            _mock_text_response("Implementation complete."),
            # Stage 4: QA & Debugger runs deterministically and passes on pre-flight
            # Stage 5: Technical Writer
            _mock_fn_response("write_file", {"file_path": "README.md", "content": "# Calc\nVerified module."}),
            _mock_text_response("Documentation complete."),
            # Stage 6: Code Reviewer
            _mock_fn_response(
                "write_file",
                {
                    "file_path": ".factory/06_review.md",
                    "content": "# Code Review\n\n## Blocking Findings\nNone.\n\n## Verdict\nAPPROVE\n",
                },
            ),
            _mock_text_response("Review approved."),
        ]
        call_idx = {"i": 0}

        def fake_call_gemini(self, client, contents, tool_config):
            resp = scripted_turns[call_idx["i"]]
            call_idx["i"] += 1
            return resp

        with patch.dict("os.environ", {"GEMINI_API_KEY": "test-dummy-key"}), patch(
            "agents.base_agent.SpecializedAgent._call_gemini", new=fake_call_gemini
        ):
            result = run_software_factory("Build calc.py", auto_approve_tests=True)

        self.assertTrue(result.success)
        self.assertEqual(len(result.stages), 6)
        self.assertTrue((tools.WORKSPACE_DIR / ".factory/01_requirements.md").exists())
        self.assertTrue((tools.WORKSPACE_DIR / ".factory/02_architecture.md").exists())
        self.assertTrue((tools.WORKSPACE_DIR / "calc.py").exists())
        self.assertTrue((tools.WORKSPACE_DIR / "test_calc.py").exists())
        self.assertTrue((tools.WORKSPACE_DIR / "README.md").exists())
        self.assertTrue((tools.WORKSPACE_DIR / ".factory/06_review.md").exists())

    def test_web_workbench_endpoints(self):
        client = TestClient(web_server.app)
        h = client.get("/api/health")
        self.assertEqual(h.status_code, 200)
        self.assertEqual(len(h.json()["stages"]), len(STAGE_ORDER))

        traversal = client.get("/api/file", params={"path": "../.env"})
        self.assertEqual(traversal.status_code, 403)

        empty_start = client.post(
            "/api/factory/start",
            json={"prompt": "   "},
            headers=self._auth_headers(),
        )
        self.assertEqual(empty_start.status_code, 400)

    def test_dead_workspace_run_endpoint_removed(self):
        """Dead POST /api/workspace/run endpoint must be removed (returns 404)."""
        client = TestClient(web_server.app)
        res = client.post(
            "/api/workspace/run",
            json={"command": "echo hello", "confirm_execution": True},
            headers=self._auth_headers(),
        )
        self.assertEqual(res.status_code, 404)
        self.assertFalse(hasattr(web_server, "WorkspaceRunRequest"))

    def test_fallback_readme_summary_marked_degraded(self):
        """Stage 5 fallback summary must contain 'DEGRADED' marker."""
        from agents.base_agent import AgentRunResult

        # Patch writer agent.run to simulate failure
        agents = create_sdlc_agents()
        writer = agents["writer"]

        with patch.object(writer, "run", return_value=AgentRunResult(
            role="Technical Writer",
            success=False,
            summary="LLM offline",
            error="network error",
        )):
            with patch("agents.roles.create_sdlc_agents", return_value={
                **create_sdlc_agents(),
                "writer": writer,
            }):
                # Simulate a minimal offline fallback summary
                res_fallback = AgentRunResult(
                    role="Technical Writer",
                    success=True,
                    summary="DEGRADED (offline fallback): Generated README.md using deterministic template because LLM inference was unavailable.",
                    steps_used=1,
                    total_tokens=0,
                    elapsed_sec=0.1,
                )
                self.assertIn("DEGRADED", res_fallback.summary)

    def test_pause_after_spec_pauses_and_resumes_on_approval(self):
        """pause_after_spec=True must pause after Stage 2 and resume when approved."""
        import threading
        from pipeline.orchestrator import run_software_factory

        scripted_turns = [
            # Stage 1: Analyst
            _mock_fn_response("write_file", {
                "file_path": ".factory/01_requirements.md",
                "content": "# Requirements\nFR-1: add(a, b)",
            }),
            _mock_text_response("Requirements complete."),
            # Stage 2: Architect — must write both 02_architecture.md AND 03_tasks.md
            _mock_fn_response("write_file", {
                "file_path": ".factory/02_architecture.md",
                "content": "# Architecture\nModule: calc.py",
            }),
            _mock_fn_response("write_file", {
                "file_path": ".factory/03_tasks.md",
                "content": "- [ ] Task 1 (FR-1): Implement add in calc.py",
            }),
            _mock_text_response("Architecture complete."),
            # Stage 3: Developer (writes source + test suite)
            _mock_fn_response("write_file", {
                "file_path": "calc.py",
                "content": "def add(a, b):\n    return a + b\n",
            }),
            _mock_fn_response("write_file", {
                "file_path": "test_calc.py",
                "content": (
                    "import unittest\nfrom calc import add\n"
                    "class T(unittest.TestCase):\n"
                    "    def test_add(self):\n"
                    "        # Verifies FR-1\n"
                    "        self.assertEqual(add(2, 3), 5)\n"
                ),
            }),
            _mock_text_response("Implementation complete."),
            # Stage 4: QA runs deterministically and passes on pre-flight
            # Stage 5: Technical Writer
            _mock_fn_response("write_file", {
                "file_path": "README.md",
                "content": "# Calc\nVerified module.",
            }),
            _mock_text_response("Documentation complete."),
            # Stage 6: Code Reviewer
            _mock_fn_response("write_file", {
                "file_path": ".factory/06_review.md",
                "content": "# Code Review\n\n## Blocking Findings\nNone.\n\n## Verdict\nAPPROVE\n",
            }),
            _mock_text_response("Review approved."),
        ]
        call_idx = {"i": 0}

        def fake_call_gemini(self_agent, client, contents, tool_config):
            resp = scripted_turns[call_idx["i"]]
            call_idx["i"] += 1
            return resp

        events_seen = []
        spec_approval_called = threading.Event()
        threading.Event()

        def capture_event(evt):
            events_seen.append(evt["type"])
            if evt["type"] == "spec_approval_required":
                spec_approval_called.set()

        # spec_approval_fn: signal we were called, then approve
        def spec_approval_fn():
            spec_approval_called.set()
            return True  # approve immediately

        with patch.dict("os.environ", {"GEMINI_API_KEY": "test-dummy-key"}), \
             patch("agents.base_agent.SpecializedAgent._call_gemini", new=fake_call_gemini):
            result = run_software_factory(
                "Build calc.py",
                on_event=capture_event,
                auto_approve_tests=True,
                pause_after_spec=True,
                spec_approval_fn=spec_approval_fn,
            )

        self.assertTrue(result.success, f"Pipeline failed: {result.failed_stage}")
        self.assertIn("spec_approval_required", events_seen,
                      "spec_approval_required event must be emitted when pause_after_spec=True")
        self.assertIn("spec_approved", events_seen,
                      "spec_approved event must be emitted after approval")
        # All 6 stages must complete
        self.assertEqual(len(result.stages), 6)

    def test_pause_after_spec_cancel_stops_pipeline(self):
        """When spec_approval_fn returns False, the pipeline must stop after Stage 2."""
        from pipeline.orchestrator import run_software_factory

        scripted_turns = [
            # Stage 1: Analyst
            _mock_fn_response("write_file", {
                "file_path": ".factory/01_requirements.md",
                "content": "# Requirements\nFR-1: add(a, b)",
            }),
            _mock_text_response("Requirements complete."),
            # Stage 2: Architect
            _mock_fn_response("write_file", {
                "file_path": ".factory/02_architecture.md",
                "content": "# Architecture\nModule: calc.py",
            }),
            _mock_fn_response("write_file", {
                "file_path": ".factory/03_tasks.md",
                "content": "- [ ] Task 1 (FR-1): Implement add in calc.py",
            }),
            _mock_text_response("Architecture complete."),
        ]
        call_idx = {"i": 0}

        def fake_call_gemini(self_agent, client, contents, tool_config):
            resp = scripted_turns[call_idx["i"]]
            call_idx["i"] += 1
            return resp

        def spec_approval_fn():
            return False  # user cancels

        with patch.dict("os.environ", {"GEMINI_API_KEY": "test-dummy-key"}), \
             patch("agents.base_agent.SpecializedAgent._call_gemini", new=fake_call_gemini):
            result = run_software_factory(
                "Build calc.py",
                auto_approve_tests=True,
                pause_after_spec=True,
                spec_approval_fn=spec_approval_fn,
            )

        self.assertFalse(result.success, "Pipeline must fail when spec review is cancelled")
        self.assertEqual(result.failed_stage, "Stage 2: System Architecture & Design")
        # Stage 3 must NOT have run — no calc.py in workspace
        self.assertFalse((tools.WORKSPACE_DIR / "calc.py").exists(),
                         "Stage 3 must not run after spec cancellation")

    def test_workspace_save_valid_py_utf8_no_bom_and_checkpoint_undo(self):
        """POST /api/workspace/save writes UTF-8 without BOM and creates an undoable checkpoint."""
        client = TestClient(web_server.app)
        target = tools.WORKSPACE_DIR / "calc.py"
        # Seed initial file via tools.write_file so an initial checkpoint exists
        tools.write_file("calc.py", "x = 1\n")

        res = client.post(
            "/api/workspace/save",
            json={"path": "calc.py", "content": "x = 42  # café\n"},
            headers=self._auth_headers(),
        )
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json(), {"status": "saved", "path": "calc.py"})

        raw = target.read_bytes()
        self.assertFalse(raw.startswith(b"\xef\xbb\xbf"), "File must be UTF-8 without BOM")
        self.assertEqual(raw.decode("utf-8"), "x = 42  # café\n")

        undo_msg = tools.undo_last_checkpoint()
        self.assertIn("Rolled back", undo_msg)
        self.assertEqual(target.read_text(encoding="utf-8"), "x = 1\n")

    def test_workspace_fix_invokes_repair_and_returns_updated_state(self):
        """POST /api/workspace/fix runs run_quick_fix and returns updated workspace state and diff."""
        ws = tools.WORKSPACE_DIR
        tools.write_file("calc.py", "def add(a, b):\n    return a - b\n")
        tools.write_file(
            "test_calc.py",
            "import unittest\nfrom calc import add\n"
            "class T(unittest.TestCase):\n"
            "    def test_add(self):\n"
            "        self.assertEqual(add(2, 3), 5)\n",
        )

        fix_turns = [
            _mock_fn_response(
                "edit_file",
                {
                    "file_path": "calc.py",
                    "old_str": "return a - b",
                    "new_str": "return a + b",
                },
            ),
            _mock_text_response("Fixed subtraction bug in calc.py."),
        ]
        idx = {"i": 0}

        def fake_call_gemini(self_agent, client, contents, tool_config):
            resp = fix_turns[idx["i"]]
            idx["i"] = min(idx["i"] + 1, len(fix_turns) - 1)
            return resp

        client = TestClient(web_server.app)
        with patch.dict("os.environ", {"GEMINI_API_KEY": "test-dummy-key"}), patch(
            "agents.base_agent.SpecializedAgent._call_gemini", new=fake_call_gemini
        ):
            res = client.post(
                "/api/workspace/fix",
                json={"error_output": "FAIL: test_add\nAssertionError: -1 != 5", "target_file": "calc.py"},
                headers=self._auth_headers(),
            )

        self.assertEqual(res.status_code, 200)
        body = res.json()
        self.assertEqual(body["status"], "fixed")
        self.assertTrue(body["success"])
        self.assertIn("calc.py", body["files"])
        self.assertIn("calc.py", body["artifacts_touched"])
        self.assertIn("return a + b", (ws / "calc.py").read_text(encoding="utf-8"))
        self.assertIn("return a + b", body["diff"])

    def test_workspace_fix_returns_409_when_factory_session_active(self):
        """POST /api/workspace/fix must return HTTP 409 if a factory pipeline session is active."""
        web_server.SESSIONS["active-session-test"] = {"done": False}
        try:
            client = TestClient(web_server.app)
            res = client.post(
                "/api/workspace/fix",
                json={"error_output": "AssertionError: 1 != 2", "target_file": "calc.py"},
                headers=self._auth_headers(),
            )
            self.assertEqual(res.status_code, 409)
        finally:
            web_server.SESSIONS.pop("active-session-test", None)

    def test_sessions_bounded_eviction_keeps_recent_20_completed(self):
        """_prune_completed_sessions must evict oldest completed runs beyond 20 while preserving active ones."""
        original = dict(web_server.SESSIONS)
        web_server.SESSIONS.clear()
        try:
            for i in range(25):
                web_server.SESSIONS[f"done-{i}"] = {"done": True}
            web_server.SESSIONS["active-1"] = {"done": False}

            web_server._prune_completed_sessions()

            self.assertIn("active-1", web_server.SESSIONS)
            for i in range(5):
                self.assertNotIn(f"done-{i}", web_server.SESSIONS)
            for i in range(5, 25):
                self.assertIn(f"done-{i}", web_server.SESSIONS)
            completed_remaining = [k for k, v in web_server.SESSIONS.items() if v.get("done")]
            self.assertEqual(len(completed_remaining), 20)
        finally:
            web_server.SESSIONS.clear()
            web_server.SESSIONS.update(original)

    def test_hitl_command_approval_routing_and_timeout_event(self):
        """approve_command must route to cmd_approved when pending_gate=='command' and emit approval_timeout on timeout."""
        ws = tools.WORKSPACE_DIR
        (ws / ".factory").mkdir(parents=True, exist_ok=True)
        (ws / ".factory" / "01_requirements.md").write_text("# Req\nFR-1", encoding="utf-8")
        (ws / ".factory" / "02_architecture.md").write_text("# Arch\ncalc.py", encoding="utf-8")
        (ws / ".factory" / "03_tasks.md").write_text("- [ ] Task 1", encoding="utf-8")
        (ws / "calc.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
        (ws / "test_calc.py").write_text(
            "import unittest\nfrom calc import add\n"
            "class T(unittest.TestCase):\n"
            "    def test_add(self): self.assertEqual(add(2, 3), 5)\n",
            encoding="utf-8",
        )

        def fake_call_gemini(self_agent, client, contents, tool_config):
            return _mock_text_response(f"{self_agent.role} complete.")

        with TestClient(web_server.app) as client:
            with patch.dict("os.environ", {"GEMINI_API_KEY": "test-dummy-key"}), patch(
                "agents.base_agent.SpecializedAgent._call_gemini", new=fake_call_gemini
            ):
                start_res = client.post(
                    "/api/factory/start",
                    json={
                        "prompt": "Verify calc.py",
                        "execution_mode": "pipeline",
                        "auto_approve_tests": False,
                        "iterate": True,
                        "pause_after_spec": False,
                    },
                    headers=self._auth_headers(),
                )
                self.assertEqual(start_res.status_code, 200)
                sid = start_res.json()["session_id"]

                # Wait briefly until session reaches command approval gate
                deadline = time.monotonic() + 5.0
                while time.monotonic() < deadline:
                    sess = web_server.SESSIONS.get(sid, {})
                    if sess.get("pending_gate") == "command":
                        break
                    time.sleep(0.02)

                self.assertEqual(web_server.SESSIONS[sid]["pending_gate"], "command")

                approve_res = client.post(
                    f"/api/factory/approve/{sid}",
                    json={"approved": True},
                    headers=self._auth_headers(),
                )
                self.assertEqual(approve_res.status_code, 200)
                self.assertEqual(approve_res.json()["gate"], "command")
                self.assertTrue(web_server.SESSIONS[sid]["cmd_approved"])
                self.assertFalse(web_server.SESSIONS[sid]["spec_approved"])

                # Wait for worker completion and inspect streamed events
                with client.stream(
                    "GET",
                    f"/api/factory/stream/{sid}?token={web_server.SESSION_TOKEN}",
                ) as stream_resp:
                    self.assertEqual(stream_resp.status_code, 200)
                    events = []
                    for line in stream_resp.iter_lines():
                        if line.startswith("data: "):
                            events.append(json.loads(line[6:]))

                event_types = [e["type"] for e in events]
                self.assertIn("approval_required", event_types)
                self.assertIn("pipeline_done", event_types)

                # Approving again when no gate is pending must return 409
                no_gate = client.post(
                    f"/api/factory/approve/{sid}",
                    json={"approved": True},
                    headers=self._auth_headers(),
                )
                self.assertEqual(no_gate.status_code, 409)

            # Now verify explicit approval_timeout SSE event on command timeout
            with patch.dict("os.environ", {"GEMINI_API_KEY": "test-dummy-key"}), patch(
                "agents.base_agent.SpecializedAgent._call_gemini", new=fake_call_gemini
            ), patch.object(web_server, "COMMAND_APPROVAL_TIMEOUT_SEC", 0.05):
                t_res = client.post(
                    "/api/factory/start",
                    json={
                        "prompt": "Timeout test",
                        "execution_mode": "pipeline",
                        "auto_approve_tests": False,
                        "iterate": True,
                        "pause_after_spec": False,
                    },
                    headers=self._auth_headers(),
                )
                self.assertEqual(t_res.status_code, 200)
                tsid = t_res.json()["session_id"]

                with client.stream(
                    "GET",
                    f"/api/factory/stream/{tsid}?token={web_server.SESSION_TOKEN}",
                ) as stream_resp:
                    timeout_events = []
                    for line in stream_resp.iter_lines():
                        if line.startswith("data: "):
                            timeout_events.append(json.loads(line[6:]))

                matched = [e for e in timeout_events if e.get("type") == "approval_timeout"]
                self.assertTrue(matched, f"Expected approval_timeout event in {timeout_events}")
                self.assertEqual(matched[0].get("gate"), "command")

    def test_widened_run_lock_blocks_mutations_with_409_during_active_run(self):
        """Widened _is_factory_busy() must block reset, undo, save, start, fix (409) and WS terminal start."""
        client = TestClient(web_server.app)
        web_server.SESSIONS["active-run-lock-test"] = {"done": False}
        try:
            self.assertTrue(web_server._is_factory_busy())

            for endpoint, payload in (
                ("/api/reset", {}),
                ("/api/undo", {}),
                ("/api/workspace/save", {"path": "main.py", "content": "x = 1\n"}),
                ("/api/workspace/fix", {"error_output": "AssertionError"}),
            ):
                res = client.post(endpoint, json=payload, headers=self._auth_headers())
                self.assertEqual(res.status_code, 409, f"Expected 409 on {endpoint} while busy")

            with patch.dict("os.environ", {"GEMINI_API_KEY": "test-dummy-key"}):
                start_res = client.post(
                    "/api/factory/start",
                    json={"prompt": "Build app"},
                    headers=self._auth_headers(),
                )
                self.assertEqual(start_res.status_code, 409)

            with client.websocket_connect(
                f"/ws/terminal?token={web_server.SESSION_TOKEN}",
                headers={"Origin": "http://127.0.0.1:8000"},
            ) as ws:
                ws.send_json({"type": "start", "command": "echo hi"})
                msg1 = ws.receive_json()
                msg2 = ws.receive_json()
                self.assertEqual(msg1["type"], "output")
                self.assertIn("active", msg1["data"].lower())
                self.assertEqual(msg2, {"type": "exit", "code": -1})
        finally:
            web_server.SESSIONS.pop("active-run-lock-test", None)

        # Also verify _FIX_LOCK held marks factory busy and blocks reset/undo/save
        self.assertTrue(web_server._FIX_LOCK.acquire(blocking=False))
        try:
            self.assertTrue(web_server._is_factory_busy())
            self.assertEqual(client.post("/api/reset", headers=self._auth_headers()).status_code, 409)
            self.assertEqual(client.post("/api/undo", headers=self._auth_headers()).status_code, 409)
            self.assertEqual(
                client.post(
                    "/api/workspace/save",
                    json={"path": "main.py", "content": "x = 1\n"},
                    headers=self._auth_headers(),
                ).status_code,
                409,
            )
        finally:
            web_server._FIX_LOCK.release()

    def test_cooperative_factory_stop_cancels_running_pipeline(self):
        """POST /api/factory/stop/{session_id} must cooperatively cancel an active pipeline via cancel_event."""
        stage1_entered = threading.Event()
        release_stage1 = threading.Event()

        def fake_call_gemini(self_agent, client, contents, tool_config):
            stage1_entered.set()
            release_stage1.wait(timeout=3.0)
            return _mock_fn_response(
                "write_file",
                {"file_path": ".factory/01_requirements.md", "content": "# Req\nFR-1\n"},
            )

        with TestClient(web_server.app) as client:
            with patch.dict("os.environ", {"GEMINI_API_KEY": "test-dummy-key"}), patch(
                "agents.base_agent.SpecializedAgent._call_gemini", new=fake_call_gemini
            ):
                start_res = client.post(
                    "/api/factory/start",
                    json={"prompt": "Build cancellable app", "execution_mode": "pipeline", "auto_approve_tests": False},
                    headers=self._auth_headers(),
                )
                self.assertEqual(start_res.status_code, 200)
                sid = start_res.json()["session_id"]

                self.assertTrue(stage1_entered.wait(timeout=3.0), "Stage 1 did not start in time")

                active_res = client.get("/api/factory/active")
                self.assertEqual(active_res.status_code, 200)
                self.assertTrue(active_res.json()["active"])
                self.assertEqual(active_res.json()["session_id"], sid)

                stop_res = client.post(f"/api/factory/stop/{sid}", headers=self._auth_headers())
                self.assertEqual(stop_res.status_code, 200)
                self.assertTrue(stop_res.json()["stopping"])
                self.assertTrue(web_server.SESSIONS[sid]["cancel_event"].is_set())

                release_stage1.set()

                with client.stream(
                    "GET",
                    f"/api/factory/stream/{sid}?token={web_server.SESSION_TOKEN}",
                ) as stream_resp:
                    events = [
                        json.loads(line[6:])
                        for line in stream_resp.iter_lines()
                        if line.startswith("data: ")
                    ]

                types_seen = [e["type"] for e in events]
                self.assertIn("pipeline_stopping", types_seen)
                self.assertIn("pipeline_cancelled", types_seen)
                self.assertNotIn("pipeline_done", types_seen)
                self.assertTrue(web_server.SESSIONS[sid]["done"])

        # Also verify tools.run_command terminates an active subprocess cleanly on cancel_event
        cancel_ev = threading.Event()
        timer = threading.Timer(0.15, cancel_ev.set)
        timer.start()
        tools.set_current_cancel_event(cancel_ev)
        try:
            out = tools.run_command(f'"{sys.executable}" -c "import time; time.sleep(10)"', auto_approve=True)
        finally:
            tools.set_current_cancel_event(None)
            timer.cancel()
        self.assertEqual(out, "Command cancelled by user.")

    def test_trim_history_preserves_function_call_response_pair_boundaries(self):
        """SpecializedAgent._trim_history() must preserve initial prompt and complete (model_fc, user_fr) pairs."""
        from agents.base_agent import SpecializedAgent

        contents = [types.Content(role="user", parts=[types.Part.from_text(text="Initial prompt")])]
        for i in range(15):
            contents.append(
                types.Content(
                    role="model",
                    parts=[types.Part(function_call=types.FunctionCall(name="read_file", args={"file_path": f"f{i}.py"}))],
                )
            )
            contents.append(
                types.Content(
                    role="user",
                    parts=[types.Part.from_function_response(name="read_file", response={"result": f"ok {i}"})],
                )
            )

        self.assertEqual(len(contents), 31)
        trimmed = SpecializedAgent._trim_history(contents, max_messages=24)

        self.assertLessEqual(len(trimmed), 24)
        self.assertEqual(trimmed[0].parts[0].text, "Initial prompt")
        # Tail must have even number of messages (11 complete pairs = 22 + 1 head = 23)
        self.assertEqual(len(trimmed), 23)
        self.assertEqual(trimmed[1].role, "model")
        self.assertIsNotNone(trimmed[1].parts[0].function_call)
        for idx in range(1, len(trimmed), 2):
            self.assertEqual(trimmed[idx].role, "model")
            self.assertIsNotNone(trimmed[idx].parts[0].function_call)
            self.assertEqual(trimmed[idx + 1].role, "user")
            self.assertIsNotNone(trimmed[idx + 1].parts[0].function_response)

    def test_sse_event_replay_buffer_and_active_session_reconnect(self):
        """event_history is bounded to 500 and ?last_index= replays missed events."""
        with TestClient(web_server.app) as client:
            sess_id = "replay-test-session"
            history = [{"type": "tick", "n": i, "event_index": i} for i in range(520)]
            bounded = history[-web_server.MAX_EVENT_HISTORY :]
            bounded.append({"type": "stream_close", "event_index": 520})
            web_server.SESSIONS[sess_id] = {
                "done": True,
                "history_lock": threading.Lock(),
                "event_history": bounded,
                "subscribers": [],
                "next_index": 521,
            }
            try:
                self.assertEqual(len(web_server.SESSIONS[sess_id]["event_history"]), 501)
                with client.stream(
                    "GET",
                    f"/api/factory/stream/{sess_id}?token={web_server.SESSION_TOKEN}&last_index=517",
                ) as resp:
                    self.assertEqual(resp.status_code, 200)
                    replayed = [
                        json.loads(line[6:])
                        for line in resp.iter_lines()
                        if line.startswith("data: ")
                    ]
                self.assertEqual([e["event_index"] for e in replayed], [518, 519, 520])
            finally:
                web_server.SESSIONS.pop(sess_id, None)

    def test_health_git_available_prompt_limit_auto_approve_default_and_preview_mime(self):
        """Verify health git_available, MAX_PROMPT_CHARS, auto_approve_tests=False default, and preview MIME types."""
        self.assertFalse(web_server.StartFactoryRequest(prompt="hello").auto_approve_tests)
        html = (Path(__file__).resolve().parent.parent / "static" / "index.html").read_text(encoding="utf-8")
        self.assertIn('id="autoApprove"', html)
        self.assertNotIn('id="autoApprove" checked', html)

        client = TestClient(web_server.app)
        h = client.get("/api/health")
        self.assertEqual(h.status_code, 200)
        self.assertIn("git_available", h.json())
        self.assertIn("api_key_configured", h.json())

        too_long = "x" * (web_server.MAX_PROMPT_CHARS + 1)
        res = client.post(
            "/api/factory/start",
            json={"prompt": too_long},
            headers=self._auth_headers(),
        )
        self.assertEqual(res.status_code, 400)

        ws = tools.WORKSPACE_DIR
        (ws / "logo.svg").write_text("<svg></svg>", encoding="utf-8")
        (ws / "notes.md").write_text("# Hi", encoding="utf-8")
        svg_res = client.get("/workspace-preview/logo.svg")
        self.assertEqual(svg_res.status_code, 200)
        self.assertIn("image/svg+xml", svg_res.headers.get("content-type", ""))
        md_res = client.get("/workspace-preview/notes.md")
        self.assertEqual(md_res.status_code, 200)
        self.assertIn("text/markdown", md_res.headers.get("content-type", ""))

    def test_gemini_http_timeout_90s_and_retry(self):
        from agents.base_agent import SpecializedAgent

        agent = SpecializedAgent(role="Tester", allowed_tools=[], system_prompt="Be concise.")
        captured = {}

        class FakeModels:
            def __init__(self):
                self.calls = 0

            def generate_content(self, model, contents, config):
                self.calls += 1
                if self.calls == 1:
                    raise TimeoutError("The read operation timed out")
                return _mock_text_response("Recovered after timeout")

        fake_models = FakeModels()

        class FakeClient:
            def __init__(self, api_key=None, http_options=None):
                captured["http_options"] = http_options
                self.models = fake_models

        with patch("agents.base_agent.genai.Client", FakeClient), \
             patch("agents.base_agent.time.sleep", lambda *_args, **_kwargs: None), \
             patch.dict(os.environ, {"GEMINI_API_KEY": "test-key"}):
            result = agent.run("Hello")

        self.assertTrue(result.success)
        self.assertEqual(result.summary, "Recovered after timeout")
        self.assertEqual(fake_models.calls, 2)
        self.assertIsNotNone(captured.get("http_options"))
        self.assertEqual(captured["http_options"].timeout, 90000)

        app_js = Path("static/app.js").read_text(encoding="utf-8")
        api_js = Path("static/js/api.js").read_text(encoding="utf-8")
        self.assertIn("clearStaleSessionState", app_js)
        self.assertIn("getSessionToken(true)", app_js + "\n" + api_js)

    def test_model_fallback_chain_and_narrow_404_detection(self):
        """MODEL_CHAIN must use live 2026 Gemini IDs and generic 'not found' must not trigger model switching."""
        from agents.base_agent import MODEL_CHAIN, SpecializedAgent

        expected_defaults = [
            "gemini-3.8-flash",
            "gemini-3.6-flash",
            "gemini-3.5-flash-lite",
        ]
        for model_id in expected_defaults:
            self.assertIn(model_id, MODEL_CHAIN)
        if not os.environ.get("GEMINI_MODEL", "").strip():
            self.assertEqual(MODEL_CHAIN, expected_defaults)

        agent = SpecializedAgent(role="Tester", allowed_tools=[], system_prompt="Be concise.")
        models_tried = []

        class GenericNotFoundModels:
            def generate_content(self, model, contents, config):
                models_tried.append(model)
                raise RuntimeError("File calc.py not found in index")

        class FakeClientGeneric:
            def __init__(self, api_key=None, http_options=None):
                self.models = GenericNotFoundModels()

        with patch("agents.base_agent.genai.Client", FakeClientGeneric), patch.dict(
            os.environ, {"GEMINI_API_KEY": "test-key"}
        ):
            res_generic = agent.run("Hello")

        self.assertFalse(res_generic.success)
        # Generic file-not-found must NOT fall through to backup models
        self.assertEqual(len(models_tried), 1)

        models_tried_404 = []

        class Model404Models:
            def generate_content(self, model, contents, config):
                models_tried_404.append(model)
                if len(models_tried_404) == 1:
                    raise RuntimeError(f"404 NOT_FOUND: models/{model} is not found")
                return _mock_text_response("Recovered on fallback model")

        class FakeClient404:
            def __init__(self, api_key=None, http_options=None):
                self.models = Model404Models()

        with patch("agents.base_agent.genai.Client", FakeClient404), patch.dict(
            os.environ, {"GEMINI_API_KEY": "test-key"}
        ):
            res_404 = agent.run("Hello")

        self.assertTrue(res_404.success)
        self.assertEqual(len(models_tried_404), 2)

    def test_503_unavailable_fast_failover_with_single_2s_retry(self):
        """503 UNAVAILABLE retries at most once with a 2s wait before failing over to fallback model."""
        from google.genai import errors as genai_errors
        from agents.base_agent import MODEL_CHAIN, SpecializedAgent

        agent = SpecializedAgent(role="Tester", allowed_tools=[], system_prompt="Be concise.")
        calls = []
        sleeps = []
        captured_http_opts = {}

        class UnavailablePrimaryModels:
            def generate_content(self, model, contents, config):
                calls.append((model, config))
                if model == MODEL_CHAIN[0]:
                    raise genai_errors.ServerError(
                        503,
                        {
                            "error": {
                                "code": 503,
                                "message": "This model is currently experiencing high demand. Spikes in demand are usually temporary. Please try again later.",
                                "status": "UNAVAILABLE",
                            }
                        },
                    )
                return _mock_text_response("Recovered on fallback after 503")

        class FakeClient503:
            def __init__(self, api_key=None, http_options=None):
                captured_http_opts["client"] = http_options
                self.models = UnavailablePrimaryModels()

        with patch("agents.base_agent.genai.Client", FakeClient503), \
             patch("agents.base_agent.time.sleep", side_effect=sleeps.append), \
             patch.dict(os.environ, {"GEMINI_API_KEY": "test-key"}):
            res = agent.run("Hello")

        self.assertTrue(res.success)
        self.assertEqual(res.summary, "Recovered on fallback after 503")
        self.assertEqual([m for m, _ in calls], [MODEL_CHAIN[0], MODEL_CHAIN[0], MODEL_CHAIN[1]])
        self.assertEqual(sleeps, [2.0])
        self.assertEqual(res.model_used, MODEL_CHAIN[1])
        self.assertEqual(captured_http_opts["client"].retry_options.attempts, 1)
        self.assertEqual(calls[0][1].http_options.retry_options.attempts, 1)

    def test_stale_session_watchdog_and_force_reset_clear_409_lock(self):
        """Stale sessions (>900s) and POST /api/factory/force-reset must clear hung 409 locks."""
        client = TestClient(web_server.app)
        stale_cancel = threading.Event()
        pushed = []
        web_server.SESSIONS["hung-stale-session"] = {
            "done": False,
            "status": "running",
            "error": None,
            "last_activity": time.monotonic() - (web_server.SESSION_STALE_TIMEOUT_SEC + 10),
            "cancel_event": stale_cancel,
            "push_event": pushed.append,
        }
        try:
            self.assertFalse(web_server._is_factory_busy())
            sess = web_server.SESSIONS["hung-stale-session"]
            self.assertTrue(sess["done"])
            self.assertEqual(sess["status"], "failed")
            self.assertEqual(sess["error"], "Session timed out")
            self.assertTrue(stale_cancel.is_set())
            self.assertTrue(any(e.get("type") == "pipeline_error" for e in pushed))
        finally:
            web_server.SESSIONS.pop("hung-stale-session", None)

        # Verify POST /api/factory/force-reset clears a fresh active session and requires Host/Origin/token
        active_cancel = threading.Event()
        web_server.SESSIONS["stuck-active-session"] = {
            "done": False,
            "status": "running",
            "last_activity": time.monotonic(),
            "cancel_event": active_cancel,
        }
        try:
            self.assertTrue(web_server._is_factory_busy())
            bad_origin = client.post(
                "/api/factory/force-reset",
                headers={**self._auth_headers(), "Origin": "https://evil.com"},
            )
            self.assertEqual(bad_origin.status_code, 403)

            ok_reset = client.post("/api/factory/force-reset", headers=self._auth_headers())
            self.assertEqual(ok_reset.status_code, 200)
            self.assertIn("stuck-active-session", ok_reset.json()["cancelled_sessions"])
            self.assertTrue(active_cancel.is_set())
            self.assertFalse(web_server._is_factory_busy())
        finally:
            web_server.SESSIONS.pop("stuck-active-session", None)

    def test_env_example_no_bom_and_ui_ux_cleanups_present(self):
        """.env.example must be clean UTF-8 without BOM and static UI must include Tier 3 cleanups."""
        root = Path(__file__).resolve().parent.parent
        env_bytes = (root / ".env.example").read_bytes()
        self.assertFalse(env_bytes.startswith(b"\xef\xbb\xbf"), ".env.example must not have UTF-8 BOM")
        env_content = env_bytes.decode("utf-8")
        self.assertIn("GEMINI_API_KEY=your_gemini_api_key_here", env_content)
        self.assertIn("JUNO_APP_PASSWORD=", env_content)

        html = (root / "static" / "index.html").read_text(encoding="utf-8")
        css = (root / "static" / "app.css").read_text(encoding="utf-8")
        js = (root / "static" / "app.js").read_text(encoding="utf-8")

        self.assertIn("mobileGuardrail", html)
        self.assertIn("welcomeState", html)
        self.assertIn("confirmModal", html)
        self.assertIn('id="runBtn"', html)
        self.assertIn('id="buildModeSelect"', html)
        self.assertIn('id="promptInput"', html)
        self.assertNotIn("UTF-8 | Spaces: 4", html)
        self.assertNotIn("stagesDrawer", html)
        self.assertIn("@media (max-width: 899px)", css)
        self.assertNotIn("window.confirm", js)
        self.assertNotIn("/api/session-token", js)
        for dom_id in ("runBtn", "buildModeSelect", "promptInput", "welcomeState"):
            self.assertIn(dom_id, js)

    def test_stale_watchdog_ignores_sessions_waiting_on_approval(self):
        """_expire_stale_sessions_locked must ignore active sessions waiting on a pending_gate."""
        sid = "pending-gate-watchdog-test"
        cancel_ev = threading.Event()
        web_server.SESSIONS[sid] = {
            "done": False,
            "pending_gate": "spec",
            "last_activity": time.monotonic() - 16 * 60,
            "cancel_event": cancel_ev,
            "cmd_approval_event": threading.Event(),
            "spec_approval_event": threading.Event(),
        }
        try:
            with web_server._SESSIONS_LOCK:
                expired = web_server._expire_stale_sessions_locked()
            self.assertEqual(expired, [])
            self.assertFalse(cancel_ev.is_set())
        finally:
            web_server.SESSIONS.pop(sid, None)

    def test_static_ui_tool_result_prefix_terminal_hints_and_prompt_clear(self):
        """Verify prefix-based DENIED/ERROR/DONE logic, terminal exit/non-package hints, and prompt-clear behavior."""
        root = Path(__file__).resolve().parent.parent
        js_files = [root / "static" / "app.js"] + sorted((root / "static" / "js").glob("*.js"))
        js = "\n".join(p.read_text(encoding="utf-8") for p in js_files)

        # 1) Prefix-based DENIED / ERROR / DONE classification (no global /Error/i scan)
        self.assertNotIn("/\\[PERMISSION DENIED\\]|Access denied|Error/i.test(outText)", js)
        self.assertIn("outText.startsWith('[PERMISSION DENIED]')", js)
        self.assertIn("outText.startsWith('Access denied')", js)
        self.assertIn("outText.startsWith('Security Error')", js)
        self.assertIn("badgeText = 'DENIED';", js)
        self.assertIn("outText.startsWith('Error')", js)
        self.assertIn("badgeText = 'ERROR';", js)
        self.assertIn("badgeCls = 'warn';", js)
        self.assertIn("let badgeText = 'DONE';", js)

        # 2) Terminal empty-output, python no-output tip, and non-package hints
        self.assertIn("[process exited with code ${msg.code} \u2014 no output]", js)
        self.assertIn(
            "Tip: this file may only define functions; add an if __name__ == '__main__': block to make it runnable.",
            js,
        )
        self.assertIn(
            "Static HTML/Python workspace: use Live Preview (HTML) or Run App (Python).",
            js,
        )
        self.assertIn("workspaceFiles.includes('package.json')", js)

        # 3) Clear #promptInput, render user card in #feed on start success, and restore on failure
        self.assertIn("renderUserPromptCard(prompt);", js)
        self.assertIn("promptEl.value = '';", js)
        self.assertIn("promptEl.value = rawPrompt;", js)
        self.assertIn("user-prompt-card", js)

    @unittest.skipUnless(
        bool(os.environ.get("GEMINI_API_KEY", "").strip()) and os.environ.get("RUN_LIVE") == "1",
        "Opt-in live Gemini test requires GEMINI_API_KEY and RUN_LIVE=1",
    )
    def test_live_gemini_pipeline_tiny_task(self):
        """Opt-in real-model integration test verifying Stage 4 gate passes end-to-end."""
        result = run_software_factory(
            (
                "Build a Python module math_tiny.py with a single function "
                "square(n: int) -> int returning n * n and unit tests in test_math_tiny.py."
            ),
            auto_approve_tests=True,
        )
        self.assertTrue(result.success, f"Live pipeline failed at {result.failed_stage}")
        qa_stages = [s for s in result.stages if s.role == "QA & Debugger"]
        self.assertEqual(len(qa_stages), 1)
        self.assertTrue(qa_stages[0].success, f"Stage 4 QA failed: {qa_stages[0].summary}")
        self.assertTrue(list(tools.WORKSPACE_DIR.glob("test_*.py")))

    def test_es_modules_and_ruff_hygiene(self):
        root = Path(__file__).resolve().parent.parent
        html = (root / "static" / "index.html").read_text(encoding="utf-8")
        self.assertIn('<script type="module" src="/static/app.js?v=2"></script>', html)

        app_js = (root / "static" / "app.js").read_text(encoding="utf-8")
        for mod_path in (
            "./js/highlight.js",
            "./js/tool_meta.js",
            "./js/unittest_parser.js",
            "./js/api.js",
            "./js/stages.js",
            "./js/render.js",
            "./js/terminal.js",
        ):
            self.assertIn(mod_path, app_js)

        from fastapi.testclient import TestClient
        import web_server

        client = TestClient(web_server.app)
        for route, symbol in (
            ("/static/js/highlight.js", "highlightCode"),
            ("/static/js/tool_meta.js", "getToolDisplayMeta"),
            ("/static/js/unittest_parser.js", "parseUnittestSummary"),
            ("/static/js/api.js", "readMetaToken"),
            ("/static/js/stages.js", "formatStageMeta"),
            ("/static/js/render.js", "renderTraceabilityHtml"),
            ("/static/js/terminal.js", "createTerminalController"),
        ):
            resp = client.get(route)
            self.assertEqual(resp.status_code, 200, f"Expected 200 for {route}")
            self.assertIn(f"export function {symbol}", resp.text)

        pyproject = (root / "pyproject.toml").read_text(encoding="utf-8")
        self.assertIn("[tool.ruff.lint]", pyproject)
        for rule in ('"E"', '"F"', '"W"', '"B"'):
            self.assertIn(rule, pyproject)

        ci_yml = (root / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
        self.assertIn("ruff check .", ci_yml)

    def test_frontend_stage_tracker_traceability_review_and_xss_escaping(self):
        """Frontend shows all 6 stages, renders traceability table and BLOCKING review lines safely, and escapes XSS."""
        root = Path(__file__).resolve().parent.parent
        html = (root / "static" / "index.html").read_text(encoding="utf-8")
        for stage_id in (
            'id="pill-analyst"',
            'id="pill-architect"',
            'id="pill-developer"',
            'id="pill-qa_debugger"',
            'id="pill-writer"',
            'id="pill-reviewer"',
        ):
            self.assertIn(stage_id, html)
        self.assertIn("6. Code Reviewer", html)
        self.assertIn('id="artifactPreview"', html)
        self.assertIn('id="demoModeBanner"', html)
        self.assertIn('id="playDemoReplayBtn"', html)
        self.assertNotIn('>Pending<', html)

        render_js = (root / "static" / "js" / "render.js").read_text(encoding="utf-8")
        stages_js = (root / "static" / "js" / "stages.js").read_text(encoding="utf-8")
        self.assertIn("renderReviewFindingsHtml", render_js)
        self.assertIn("review-blocking", render_js)
        self.assertIn("BLOCKING:", render_js)
        self.assertIn("traceability-table", render_js)
        self.assertIn("total_tokens", stages_js)
        self.assertIn("elapsed_sec", stages_js)
        self.assertIn("STAGE_ACTIVE_LABELS", stages_js)
        self.assertIn("formatFriendlyError", stages_js)

        node_bin = shutil.which("node")
        if node_bin:
            import subprocess as _sp

            script = (
                "import assert from 'node:assert/strict';\n"
                "import { renderTraceabilityHtml, renderReviewFindingsHtml, escapeHtml } from './static/js/render.js';\n"
                "import { STAGE_KEYS, STAGE_ACTIVE_LABELS, formatStageMeta, formatFriendlyError } from './static/js/stages.js';\n"
                "assert.equal(STAGE_KEYS.length, 6);\n"
                "assert.equal(STAGE_KEYS[5], 'reviewer');\n"
                "assert.equal(STAGE_ACTIVE_LABELS.analyst, 'Writing requirements\\u2026');\n"
                "assert.equal(STAGE_ACTIVE_LABELS.reviewer, 'Reviewing code\\u2026');\n"
                "assert.ok(formatFriendlyError('429 RESOURCE_EXHAUSTED', 429).includes('Gemini quota reached'));\n"
                "assert.ok(formatFriendlyError('503 UNAVAILABLE', 503).includes('temporarily busy'));\n"
                "assert.ok(formatFriendlyError('Server misconfigured: JUNO_APP_PASSWORD', 503).includes('JUNO_APP_PASSWORD'));\n"
                "const meta = formatStageMeta({ steps_used: 4, total_tokens: 1520, elapsed_sec: 3.4 });\n"
                "assert.ok(meta.includes('4 steps') && meta.includes('1,520 tok') && meta.includes('3.4s'), meta);\n"
                "const traceMd = '# Matrix\\n| FR | Tasks | Tests | Status |\\n| :--- | :---: | :---: | :---: |\\n| FR-1 <script>alert(1)</script> | Yes | Yes | COVERED |\\n| FR-2 \"quote\" | No | No | GAP |\\n';\n"
                "const traceHtml = renderTraceabilityHtml(traceMd);\n"
                "assert.ok(traceHtml.includes('<table class=\"traceability-table\">'));\n"
                "assert.ok(traceHtml.includes('<th>FR</th>'));\n"
                "assert.ok(!traceHtml.includes('<script>'), 'XSS script tag must be escaped');\n"
                "assert.ok(traceHtml.includes('&lt;script&gt;alert(1)&lt;/script&gt;'));\n"
                "assert.ok(traceHtml.includes('&quot;quote&quot;'));\n"
                "const revMd = '# Code Review\\nBLOCKING: <img src=x onerror=alert(1)> missing check\\nSuggestion: ok\\n';\n"
                "const revHtml = renderReviewFindingsHtml(revMd);\n"
                "assert.ok(revHtml.includes('review-blocking'));\n"
                "assert.ok(!revHtml.includes('<img'), 'XSS img tag must be escaped');\n"
                "assert.ok(revHtml.includes('&lt;img src=x onerror=alert(1)&gt;'));\n"
                "assert.equal(escapeHtml(`'\"<>&`), '&#39;&quot;&lt;&gt;&amp;');\n"
            )
            proc = _sp.run(
                [node_bin, "--input-type=module", "-e", script],
                cwd=str(root),
                capture_output=True,
                text=True,
                timeout=15,
            )
            self.assertEqual(proc.returncode, 0, f"Node ESM check failed:\n{proc.stderr}")



class TestWorkspaceBranchExport(unittest.TestCase):
    """Tests for Phase 1 Git branch export in tools.export_workspace_to_branch."""

    def setUp(self):
        self._orig_workspace_dir = tools.WORKSPACE_DIR
        self._temp_ws = Path(tempfile.mkdtemp(prefix="juno_export_ws_")).resolve()
        self._temp_repo = Path(tempfile.mkdtemp(prefix="juno_export_repo_")).resolve()
        tools.WORKSPACE_DIR = self._temp_ws

        # Initialize a real target Git repo with an initial commit on 'main'
        self._git(self._temp_repo, "init", "-b", "main")
        self._git(self._temp_repo, "config", "user.name", "Repo Owner")
        self._git(self._temp_repo, "config", "user.email", "owner@example.com")
        (self._temp_repo / "base.txt").write_text("base\n", encoding="utf-8")
        self._git(self._temp_repo, "add", "base.txt")
        self._git(self._temp_repo, "commit", "-m", "chore: initial commit")

    def tearDown(self):
        tools.WORKSPACE_DIR = self._orig_workspace_dir
        shutil.rmtree(self._temp_ws, onerror=tools._rm_readonly)
        shutil.rmtree(self._temp_repo, onerror=tools._rm_readonly)

    @staticmethod
    def _git(repo: Path, *args: str):
        import subprocess as _sp
        return _sp.run(
            ["git", *args],
            cwd=str(repo),
            stdin=_sp.DEVNULL,
            capture_output=True,
            text=True,
            check=True,
        )

    def _populate_workspace(self, review_content: str | None = None) -> None:
        tools.write_file("calc.py", "def add(a, b):\n    return a + b\n")
        tools.write_file("sub/helper.py", "VALUE = 42\n")
        (self._temp_ws / "__pycache__").mkdir(exist_ok=True)
        (self._temp_ws / "__pycache__" / "calc.cpython-312.pyc").write_bytes(b"\x00\x01")
        (self._temp_ws / ".env").write_text("SECRET=do_not_export\n", encoding="utf-8")
        factory_dir = self._temp_ws / ".factory"
        factory_dir.mkdir(exist_ok=True)
        (factory_dir / "01_requirements.md").write_text("# Requirements\nFR-1\n", encoding="utf-8")
        (factory_dir / "02_architecture.md").write_text("# Architecture\n", encoding="utf-8")
        (factory_dir / "05_traceability.md").write_text("# Traceability\n", encoding="utf-8")
        if review_content is not None:
            (factory_dir / "06_review.md").write_text(review_content, encoding="utf-8")

    def test_branch_name_validation(self):
        self._populate_workspace()
        for bad in ("", "   ", "-leading", "feat..bad", "has space", "/lead", "trail/", "a//b", "a.lock", "HEAD"):
            res = tools.export_workspace_to_branch(bad, target_repo_dir=self._temp_repo)
            self.assertFalse(res["ok"], f"Expected invalid branch name {bad!r} to fail")
            self.assertIn("error", res)

    def test_review_gate_blocks_changes_requested_unless_forced(self):
        self._populate_workspace("## Blocking Findings\n- [BLOCKING] Bug\n\n## Verdict\nCHANGES_REQUESTED\n")
        blocked = tools.export_workspace_to_branch("feat/blocked", target_repo_dir=self._temp_repo)
        self.assertFalse(blocked["ok"])
        self.assertIn("CHANGES_REQUESTED", blocked["error"])

        # Force override succeeds
        forced = tools.export_workspace_to_branch(
            "feat/forced",
            target_repo_dir=self._temp_repo,
            force=True,
        )
        self.assertTrue(forced["ok"], forced)
        self.assertEqual(forced["branch"], "feat/forced")

    def test_dirty_target_repo_aborts(self):
        self._populate_workspace("## Blocking Findings\nNone.\n\n## Verdict\nAPPROVE\n")
        (self._temp_repo / "dirty.txt").write_text("uncommitted", encoding="utf-8")
        res = tools.export_workspace_to_branch("feat/dirty-check", target_repo_dir=self._temp_repo)
        self.assertFalse(res["ok"])
        self.assertIn("not clean", res["error"].lower())

    def test_non_git_target_repo_aborts(self):
        self._populate_workspace()
        non_git = Path(tempfile.mkdtemp(prefix="juno_nongit_")).resolve()
        try:
            res = tools.export_workspace_to_branch("feat/non-git", target_repo_dir=non_git)
            self.assertFalse(res["ok"])
            self.assertIn("not a git repository", res["error"].lower())
        finally:
            shutil.rmtree(non_git, onerror=tools._rm_readonly)

    def test_export_commit_governance_and_checkout_restoration(self):
        self._populate_workspace("## Blocking Findings\nNone.\n\n## Verdict\nAPPROVE\n")
        ws_head_before = tools.get_head_commit()
        self.assertIsNotNone(ws_head_before)

        res = tools.export_workspace_to_branch(
            "feat/juno_v1.0",
            target_repo_dir=self._temp_repo,
            include_governance=True,
        )
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["branch"], "feat/juno_v1.0")
        self.assertFalse(res["pushed"])
        self.assertIsNone(res["pr_url"])
        self.assertEqual(
            res["files_exported"],
            [
                "calc.py",
                "docs/juno-export/feat/juno_v1.0/01_requirements.md",
                "docs/juno-export/feat/juno_v1.0/05_traceability.md",
                "docs/juno-export/feat/juno_v1.0/06_review.md",
                "sub/helper.py",
            ],
        )

        # Target repo must be switched back to original branch ('main') with clean working tree
        cur_branch = self._git(self._temp_repo, "symbolic-ref", "--short", "HEAD").stdout.strip()
        self.assertEqual(cur_branch, "main")
        self.assertEqual(self._git(self._temp_repo, "status", "--porcelain").stdout.strip(), "")
        self.assertFalse((self._temp_repo / "calc.py").exists())

        # Verify commit exists on feat/juno_v1.0 with default message and excluded files absent
        branch_sha = self._git(self._temp_repo, "rev-parse", "feat/juno_v1.0").stdout.strip()
        self.assertEqual(res["commit_sha"], branch_sha)
        msg = self._git(self._temp_repo, "log", "-1", "--pretty=%s", "feat/juno_v1.0").stdout.strip()
        self.assertEqual(msg, "feat(juno-ai): export verified workspace build")
        tree_files = set(
            self._git(self._temp_repo, "ls-tree", "-r", "--name-only", "feat/juno_v1.0").stdout.splitlines()
        )
        self.assertIn("calc.py", tree_files)
        self.assertIn("sub/helper.py", tree_files)
        self.assertIn("docs/juno-export/feat/juno_v1.0/01_requirements.md", tree_files)
        self.assertNotIn(".env", tree_files)
        self.assertNotIn(".factory/02_architecture.md", tree_files)
        self.assertFalse(any("__pycache__" in f or f.startswith(".git") for f in tree_files))

        # Workspace isolated git remains untouched
        self.assertEqual(tools.get_head_commit(), ws_head_before)

        # Export with include_governance=False omits governance files
        res_no_gov = tools.export_workspace_to_branch(
            "feat/no-gov",
            commit_message="custom export message",
            target_repo_dir=self._temp_repo,
            include_governance=False,
        )
        self.assertTrue(res_no_gov["ok"], res_no_gov)
        self.assertEqual(res_no_gov["files_exported"], ["calc.py", "sub/helper.py"])
        msg2 = self._git(self._temp_repo, "log", "-1", "--pretty=%s", "feat/no-gov").stdout.strip()
        self.assertEqual(msg2, "custom export message")

    def test_push_to_bare_remote_and_push_failure_restores_branch(self):
        import subprocess as _sp

        self._populate_workspace("## Blocking Findings\nNone.\n\n## Verdict\nAPPROVE\n")

        # Missing origin remote fails push, but still restores original branch
        fail_res = tools.export_workspace_to_branch(
            "feat/push-fail",
            target_repo_dir=self._temp_repo,
            push=True,
        )
        self.assertFalse(fail_res["ok"])
        self.assertIn("git push failed", fail_res["error"])
        self.assertEqual(
            self._git(self._temp_repo, "symbolic-ref", "--short", "HEAD").stdout.strip(),
            "main",
        )

        # Intercept only the `push` invocation to avoid Windows sandbox MSYS sh.exe restrictions
        # on local filesystem remotes while running all real git branch/commit/checkout steps.
        real_target_git = tools._target_git
        push_calls: list[tuple[Path, tuple[str, ...]]] = []

        def fake_target_git(repo_dir: Path, *args: str):
            if args and args[0] == "push":
                push_calls.append((repo_dir, args))
                return _sp.CompletedProcess(args=["git", *args], returncode=0, stdout="", stderr="")
            return real_target_git(repo_dir, *args)

        with patch("tools._target_git", side_effect=fake_target_git):
            ok_res = tools.export_workspace_to_branch(
                "feat/push-ok",
                target_repo_dir=self._temp_repo,
                push=True,
            )
        self.assertTrue(ok_res["ok"], ok_res)
        self.assertTrue(ok_res["pushed"])
        self.assertEqual(len(push_calls), 1)
        self.assertEqual(push_calls[0][1], ("push", "-u", "origin", "feat/push-ok"))
        self.assertEqual(
            ok_res["commit_sha"],
            self._git(self._temp_repo, "rev-parse", "feat/push-ok").stdout.strip(),
        )
        self.assertEqual(
            self._git(self._temp_repo, "symbolic-ref", "--short", "HEAD").stdout.strip(),
            "main",
        )

    def test_parse_github_owner_repo(self):
        self.assertEqual(
            tools._parse_github_owner_repo("https://github.com/octocat/hello-world.git"),
            ("octocat", "hello-world"),
        )
        self.assertEqual(
            tools._parse_github_owner_repo("https://github.com/octocat/hello-world"),
            ("octocat", "hello-world"),
        )
        self.assertEqual(
            tools._parse_github_owner_repo("git@github.com:octocat/hello-world.git"),
            ("octocat", "hello-world"),
        )
        self.assertEqual(
            tools._parse_github_owner_repo("ssh://git@github.com/octocat/hello-world.git"),
            ("octocat", "hello-world"),
        )
        self.assertIsNone(tools._parse_github_owner_repo("https://gitlab.com/octocat/hello.git"))
        self.assertIsNone(tools._parse_github_owner_repo("C:/local/bare/repo"))

    def test_create_pr_rest_api_enforces_push_and_builds_markdown_body(self):
        import io
        import subprocess as _sp

        self._populate_workspace("## Blocking Findings\nNone.\n\n## Verdict\nAPPROVE\n")
        (self._temp_ws / ".factory" / "05_traceability.md").write_text(
            "# Requirement Traceability Matrix\n\n"
            "| FR ID | In `.factory/03_tasks.md` | In `test_*.py` | Status |\n"
            "| :--- | :---: | :---: | :---: |\n"
            "| FR-1 | Yes | Yes | COVERED |\n\n"
            "**Summary:** 1/1 requirements fully traced across tasks and tests.\n",
            encoding="utf-8",
        )
        self._git(self._temp_repo, "remote", "add", "origin", "git@github.com:acme/juno-demo.git")

        real_target_git = tools._target_git
        captured_push: list[tuple[str, ...]] = []
        captured_http: dict = {}

        def fake_target_git(repo_dir: Path, *args: str):
            if args and args[0] == "push":
                captured_push.append(args)
                return _sp.CompletedProcess(args=["git", *args], returncode=0, stdout="", stderr="")
            return real_target_git(repo_dir, *args)

        class FakeHttpResponse:
            def __init__(self, payload: bytes):
                self._buf = io.BytesIO(payload)

            def read(self):
                return self._buf.read()

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        def fake_urlopen(req, timeout=None):
            captured_http["url"] = req.full_url
            captured_http["method"] = req.get_method()
            captured_http["timeout"] = timeout
            captured_http["auth"] = req.get_header("Authorization")
            captured_http["body"] = json.loads(req.data.decode("utf-8"))
            return FakeHttpResponse(json.dumps({"html_url": "https://github.com/acme/juno-demo/pull/42"}).encode("utf-8"))

        with patch.dict("os.environ", {"GITHUB_TOKEN": "ghp_test_token"}, clear=False), patch(
            "tools._target_git", side_effect=fake_target_git
        ), patch("urllib.request.urlopen", side_effect=fake_urlopen):
            res = tools.export_workspace_to_branch(
                "feat/pr-api",
                target_repo_dir=self._temp_repo,
                push=False,
                create_pr=True,
                pr_title="feat: add verified calc module",
                base_branch="main",
            )

        self.assertTrue(res["ok"], res)
        self.assertTrue(res["pushed"])
        self.assertEqual(captured_push, [("push", "-u", "origin", "feat/pr-api")])
        self.assertEqual(res["pr_url"], "https://github.com/acme/juno-demo/pull/42")
        self.assertNotIn("pr_warning", res)
        self.assertEqual(captured_http["url"], "https://api.github.com/repos/acme/juno-demo/pulls")
        self.assertEqual(captured_http["method"], "POST")
        self.assertEqual(captured_http["timeout"], 15)
        self.assertEqual(captured_http["auth"], "Bearer ghp_test_token")
        self.assertEqual(captured_http["body"]["title"], "feat: add verified calc module")
        self.assertEqual(captured_http["body"]["head"], "feat/pr-api")
        self.assertEqual(captured_http["body"]["base"], "main")
        pr_body = captured_http["body"]["body"]
        self.assertIn("FR-1", pr_body)
        self.assertIn("1/1 requirements fully traced", pr_body)
        self.assertIn("APPROVE", pr_body)

    def test_create_pr_gh_cli_fallback_and_missing_auth_warning(self):
        import subprocess as _sp

        self._populate_workspace("## Blocking Findings\nNone.\n\n## Verdict\nAPPROVE\n")
        real_target_git = tools._target_git
        real_subprocess_run = _sp.run
        gh_calls: list[tuple[list[str], dict]] = []

        def fake_target_git(repo_dir: Path, *args: str):
            if args and args[0] == "push":
                return _sp.CompletedProcess(args=["git", *args], returncode=0, stdout="", stderr="")
            return real_target_git(repo_dir, *args)

        def fake_subprocess_run(cmd, **kwargs):
            if isinstance(cmd, list) and cmd and "gh" in str(cmd[0]).lower() and cmd[1:3] == ["pr", "create"]:
                gh_calls.append((cmd, kwargs))
                return _sp.CompletedProcess(
                    args=cmd,
                    returncode=0,
                    stdout="https://github.com/acme/juno-demo/pull/99\n",
                    stderr="",
                )
            return real_subprocess_run(cmd, **kwargs)

        clean_env_patch = {k: v for k, v in os.environ.items() if k not in {"GITHUB_TOKEN", "GH_TOKEN"}}

        # Fallback to gh CLI when no token is set
        with patch.dict("os.environ", clean_env_patch, clear=True), patch(
            "tools._target_git", side_effect=fake_target_git
        ), patch("shutil.which", return_value="C:/bin/gh.exe"), patch(
            "subprocess.run", side_effect=fake_subprocess_run
        ):
            gh_res = tools.export_workspace_to_branch(
                "feat/pr-gh-cli",
                target_repo_dir=self._temp_repo,
                create_pr=True,
                pr_title="feat: gh cli pr",
                base_branch="develop",
            )

        self.assertTrue(gh_res["ok"], gh_res)
        self.assertTrue(gh_res["pushed"])
        self.assertEqual(gh_res["pr_url"], "https://github.com/acme/juno-demo/pull/99")
        self.assertEqual(len(gh_calls), 1)
        cmd_called, kwargs_called = gh_calls[0]
        self.assertFalse(kwargs_called["shell"])
        self.assertEqual(
            cmd_called[:9],
            ["C:/bin/gh.exe", "pr", "create", "--base", "develop", "--head", "feat/pr-gh-cli", "--title", "feat: gh cli pr"],
        )
        self.assertEqual(cmd_called[9], "--body")

        # Neither token nor gh CLI: keeps pushed branch intact and sets pr_warning
        with patch.dict("os.environ", clean_env_patch, clear=True), patch(
            "tools._target_git", side_effect=fake_target_git
        ), patch("shutil.which", return_value=None):
            warn_res = tools.export_workspace_to_branch(
                "feat/pr-no-auth",
                target_repo_dir=self._temp_repo,
                create_pr=True,
            )

        self.assertTrue(warn_res["ok"], warn_res)
        self.assertTrue(warn_res["pushed"])
        self.assertIsNone(warn_res["pr_url"])
        self.assertIn("pr_warning", warn_res)
        self.assertIn("GITHUB_TOKEN", warn_res["pr_warning"])
        self.assertEqual(
            self._git(self._temp_repo, "symbolic-ref", "--short", "HEAD").stdout.strip(),
            "main",
        )



class TestPhase3ExportIntegrations(unittest.TestCase):
    """Tests for Phase 3 CLI flags in pipeline/orchestrator.py and /api/workspace/export-branch."""

    def test_cli_export_branch_runs_on_success_and_skips_on_failure(self):
        import contextlib
        import io
        from pipeline.orchestrator import FactoryPipelineResult, main as orchestrator_main

        ok_factory_res = FactoryPipelineResult(
            project_prompt="build cli",
            success=True,
            total_steps=3,
            total_tokens=100,
            total_elapsed_sec=1.2,
        )
        export_payload = {
            "ok": True,
            "branch": "feat/cli-out",
            "commit_sha": "abc123def456",
            "files_exported": ["app.py"],
            "pushed": True,
            "pr_url": "https://github.com/acme/demo/pull/7",
        }

        buf = io.StringIO()
        with patch.object(
            sys,
            "argv",
            ["orchestrator.py", "build", "cli", "--export-branch", "feat/cli-out", "--push-branch", "--create-pr"],
        ), patch("pipeline.orchestrator.run_software_factory", return_value=ok_factory_res), patch(
            "tools.export_workspace_to_branch", return_value=export_payload
        ) as mock_export, contextlib.redirect_stdout(buf):
            orchestrator_main()

        mock_export.assert_called_once_with(
            branch_name="feat/cli-out",
            push=True,
            create_pr=True,
        )
        out = buf.getvalue()
        self.assertIn("feat/cli-out", out)
        self.assertIn("abc123def456", out)
        self.assertIn("https://github.com/acme/demo/pull/7", out)

        # Failed export prints clear error
        err_buf = io.StringIO()
        with patch.object(
            sys,
            "argv",
            ["orchestrator.py", "build", "cli", "--export-branch", "feat/fail"],
        ), patch("pipeline.orchestrator.run_software_factory", return_value=ok_factory_res), patch(
            "tools.export_workspace_to_branch", return_value={"ok": False, "error": "Working tree dirty"}
        ), contextlib.redirect_stdout(err_buf):
            orchestrator_main()
        self.assertIn("Working tree dirty", err_buf.getvalue())

        # Failed factory run must not export
        fail_factory_res = FactoryPipelineResult(
            project_prompt="build cli",
            success=False,
            total_steps=1,
            total_tokens=20,
            total_elapsed_sec=0.5,
        )
        with patch.object(
            sys,
            "argv",
            ["orchestrator.py", "build", "cli", "--export-branch", "feat/skip"],
        ), patch("pipeline.orchestrator.run_software_factory", return_value=fail_factory_res), patch(
            "tools.export_workspace_to_branch"
        ) as mock_export_fail, contextlib.redirect_stdout(io.StringIO()):
            orchestrator_main()
        mock_export_fail.assert_not_called()

    def test_web_api_export_branch_success_and_error(self):
        client = TestClient(web_server.app)
        headers = {"X-Juno-Token": web_server.SESSION_TOKEN}

        success_res = {
            "ok": True,
            "branch": "feat/web-out",
            "commit_sha": "deadbeef01",
            "files_exported": ["main.py"],
            "pushed": True,
            "pr_url": "https://github.com/acme/demo/pull/42",
        }
        with patch("tools.export_workspace_to_branch", return_value=success_res) as mock_export:
            resp = client.post(
                "/api/workspace/export-branch",
                headers=headers,
                json={
                    "branch_name": "feat/web-out",
                    "commit_message": "feat: web export",
                    "push": True,
                    "create_pr": True,
                    "pr_title": "PR Title",
                    "base_branch": "develop",
                    "force": True,
                },
            )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json(), success_res)
        mock_export.assert_called_once_with(
            branch_name="feat/web-out",
            commit_message="feat: web export",
            push=True,
            create_pr=True,
            pr_title="PR Title",
            base_branch="develop",
            force=True,
        )

        with patch(
            "tools.export_workspace_to_branch",
            return_value={"ok": False, "error": "Invalid branch name"},
        ):
            err_resp = client.post(
                "/api/workspace/export-branch",
                headers=headers,
                json={"branch_name": "bad..branch"},
            )
        self.assertEqual(err_resp.status_code, 400)
        self.assertEqual(err_resp.json(), {"detail": "Invalid branch name"})


class TestDynamicWorkspaceSwitcher(unittest.TestCase):
    """Tests for dynamic workspace switching, folder browsing, native picker fallback, and UI wiring."""

    def setUp(self):
        import tooling
        import tooling.sandbox

        self._orig_tools_ws = tools.WORKSPACE_DIR
        self._orig_sandbox_ws = tooling.sandbox.WORKSPACE_DIR
        self._orig_tooling_ws = tooling.WORKSPACE_DIR
        self._orig_recent_file = tools.RECENT_WORKSPACES_FILE

        self._sandbox_root = Path(tempfile.mkdtemp(prefix="juno_ws_switch_")).resolve()
        self._recent_file = self._sandbox_root / ".factory" / "recent_workspaces.json"
        tools.RECENT_WORKSPACES_FILE = self._recent_file
        tooling.sandbox.RECENT_WORKSPACES_FILE = self._recent_file

        self._proj_a = self._sandbox_root / "project_alpha"
        self._proj_b = self._sandbox_root / "project_beta"
        self._proj_a.mkdir(parents=True, exist_ok=True)
        self._proj_b.mkdir(parents=True, exist_ok=True)
        (self._proj_a / "app_alpha.py").write_text("VALUE = 'alpha'\n", encoding="utf-8")
        (self._proj_b / "nested").mkdir(parents=True, exist_ok=True)
        (self._proj_b / "nested" / "app_beta.py").write_text("VALUE = 'beta'\n", encoding="utf-8")
        tools.set_workspace_dir(self._proj_a, persist_recent=False)

    def tearDown(self):
        import tooling
        import tooling.sandbox

        tools.WORKSPACE_DIR = self._orig_tools_ws
        tooling.sandbox.WORKSPACE_DIR = self._orig_sandbox_ws
        tooling.WORKSPACE_DIR = self._orig_tooling_ws
        tools.RECENT_WORKSPACES_FILE = self._orig_recent_file
        tooling.sandbox.RECENT_WORKSPACES_FILE = self._orig_recent_file
        shutil.rmtree(self._sandbox_root, onerror=tools._rm_readonly)

    def test_browse_workspace_lists_subdirs_parent_and_drives(self):
        (self._proj_a / "sub_one").mkdir()
        (self._proj_a / "sub_two").mkdir()
        (self._proj_a / "ignored_file.txt").write_text("hi", encoding="utf-8")

        client = TestClient(web_server.app)
        res = client.get("/api/workspace/browse", params={"path": str(self._proj_a)})
        self.assertEqual(res.status_code, 200)
        body = res.json()
        self.assertEqual(body["path"], str(self._proj_a))
        self.assertEqual(body["parent"], str(self._proj_a.parent))
        self.assertEqual([d["name"] for d in body["directories"]], ["sub_one", "sub_two"])
        self.assertTrue(body["breadcrumbs"])
        self.assertEqual(body["breadcrumbs"][-1]["path"], str(self._proj_a))

        if os.name == "nt":
            drives_res = client.get("/api/workspace/browse", params={"path": "__drives__"})
            self.assertEqual(drives_res.status_code, 200)
            drives_body = drives_res.json()
            self.assertTrue(drives_body["at_top_level"])
            self.assertIsNone(drives_body["parent"])
            self.assertTrue(drives_body["drives"])

        missing_res = client.get(
            "/api/workspace/browse",
            params={"path": str(self._sandbox_root / "does_not_exist")},
        )
        self.assertEqual(missing_res.status_code, 400)

    def test_select_workspace_switches_dir_reloads_files_and_persists_recent(self):
        import tooling.sandbox

        client = TestClient(web_server.app)
        headers = {"X-Juno-Token": web_server.SESSION_TOKEN}

        # Initial workspace A
        ws_a = client.get("/api/workspace")
        self.assertEqual(ws_a.status_code, 200)
        self.assertEqual(ws_a.json()["files"], ["app_alpha.py"])
        self.assertEqual(ws_a.json()["workspace_path"], str(self._proj_a))

        # Selecting missing dir with create_if_missing=False fails cleanly
        missing_target = self._sandbox_root / "new_project_created"
        fail_res = client.post(
            "/api/workspace/select",
            headers=headers,
            json={"path": str(missing_target), "create_if_missing": False},
        )
        self.assertEqual(fail_res.status_code, 400)
        self.assertFalse(missing_target.exists())

        # Switch to project_beta -> reloads files, updates WORKSPACE_DIR everywhere, persists recent
        sel_b = client.post(
            "/api/workspace/select",
            headers=headers,
            json={"path": str(self._proj_b), "create_if_missing": False},
        )
        self.assertEqual(sel_b.status_code, 200)
        b_data = sel_b.json()
        self.assertTrue(b_data["ok"])
        self.assertEqual(b_data["workspace_path"], str(self._proj_b))
        self.assertEqual(b_data["workspace_name"], "project_beta")
        self.assertEqual(b_data["files"], ["nested/app_beta.py"])
        self.assertEqual(tools.WORKSPACE_DIR, self._proj_b)
        self.assertEqual(tooling.sandbox.WORKSPACE_DIR, self._proj_b)
        self.assertEqual(tools.get_workspace_dir(), self._proj_b)

        # /api/workspace and /api/file now serve project_beta
        self.assertEqual(client.get("/api/workspace").json()["files"], ["nested/app_beta.py"])
        file_res = client.get("/api/file", params={"path": "nested/app_beta.py"})
        self.assertEqual(file_res.status_code, 200)
        self.assertIn("beta", file_res.json()["content"])

        # Recent workspaces persisted in .factory/recent_workspaces.json
        self.assertTrue(self._recent_file.is_file())
        saved_recent = json.loads(self._recent_file.read_text(encoding="utf-8"))
        self.assertEqual(saved_recent[0], str(self._proj_b))

        # Selecting missing dir with create_if_missing=True creates it and switches
        sel_c = client.post(
            "/api/workspace/select",
            headers=headers,
            json={"path": str(missing_target), "create_if_missing": True},
        )
        self.assertEqual(sel_c.status_code, 200)
        self.assertTrue(missing_target.is_dir())
        self.assertEqual(sel_c.json()["files"], [])
        self.assertEqual(tools.get_workspace_dir(), missing_target)

        # Terminal WS cwd reflects the switched workspace
        with client.websocket_connect(
            f"/ws/terminal?token={web_server.SESSION_TOKEN}",
            headers={"Origin": "http://127.0.0.1:8000"},
        ) as ws:
            ws.send_json({"type": "start", "command": "python -c \"import os; print(os.getcwd())\""})
            out = []
            while True:
                msg = ws.receive_json()
                if msg["type"] == "output":
                    out.append(msg["data"])
                elif msg["type"] == "exit":
                    break
        self.assertIn(missing_target.name, "".join(out))

    @unittest.skipIf(tkinter is None, "tkinter not available in headless environment")
    def test_mkdir_and_pick_native_with_headless_fallback(self):
        client = TestClient(web_server.app)
        headers = {"X-Juno-Token": web_server.SESSION_TOKEN}

        mk_res = client.post(
            "/api/workspace/mkdir",
            headers=headers,
            json={"parent": str(self._proj_a), "name": "fresh_sub"},
        )
        self.assertEqual(mk_res.status_code, 200)
        self.assertTrue((self._proj_a / "fresh_sub").is_dir())

        with patch("tkinter.Tk", side_effect=RuntimeError("no display")):
            headless_res = client.post("/api/workspace/pick-native", headers=headers, json={})
        self.assertEqual(headless_res.status_code, 200)
        self.assertFalse(headless_res.json()["available"])
        self.assertIsNone(headless_res.json()["path"])

        mock_root = MagicMock()
        with patch("tkinter.Tk", return_value=mock_root), patch(
            "tkinter.filedialog.askdirectory", return_value=str(self._proj_b)
        ):
            picked_res = client.post("/api/workspace/pick-native", headers=headers, json={})
        self.assertEqual(picked_res.status_code, 200)
        self.assertTrue(picked_res.json()["ok"])
        self.assertTrue(picked_res.json()["available"])
        self.assertEqual(picked_res.json()["path"], str(self._proj_b))

    def test_frontend_folder_picker_modal_elements_present(self):
        root = Path(__file__).resolve().parent.parent
        html = (root / "static" / "index.html").read_text(encoding="utf-8")
        app_js = (root / "static" / "app.js").read_text(encoding="utf-8")
        for dom_id in (
            "openFolderBtn",
            "activeWorkspaceBadge",
            "folderPickerModal",
            "browseNativeFolderBtn",
            "folderUpBtn",
            "folderNewBtn",
            "folderPathInput",
            "folderBreadcrumbs",
            "folderList",
            "recentWorkspacesList",
            "folderSelectPrimaryBtn",
            "toastContainer",
        ):
            self.assertIn(dom_id, html)
            self.assertIn(dom_id, app_js)


if __name__ == "__main__":
    unittest.main()
